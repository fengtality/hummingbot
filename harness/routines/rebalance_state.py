"""Read an account's token/USDC allocation vs target and suggest the rebalancing swap.

Read-only, no keys touched by hagent: balances come from the session
engine's snapshot through the hbot CLI (``hbot status`` on the session
prefix — the engine's connectors read them with hummingbot's own keystore
credentials), and the target token is priced at its TOKEN/USDC spot book
mid from the venue's public info API.

Hyperliquid today (the Solana wallet flow left scope with the direct lane).
Remember HL is a unified account: spot USDC IS perp margin — selling spot
USDC reduces margin backing any open perps.

Returns JSON: balances, USD values, current vs target allocation, per-asset
drift, whether the tolerance is met, and ONE suggested swap (direction + base
amount) to move toward target — the operator judges and executes (see the
``rebalance`` skill), this routine never trades.
"""

import asyncio
import json
import logging

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

CATEGORY = "Analysis"


class Config(BaseModel):
    """Read a connector account's allocation vs targets and suggest the rebalancing swap."""

    connector: str = Field(
        default="hyperliquid",
        description="Connector whose balances to read from the session engine "
        "snapshot (hyperliquid spot: a unified account)",
    )
    targets: dict = Field(
        default={"SOL": 0.90, "USDC": 0.10},
        description="Target allocation fractions by symbol (must sum to ~1); "
        "exactly one non-USDC token plus USDC",
    )
    tolerance_pct: float = Field(
        default=1.0, description="Max abs drift in percentage points before a swap is suggested"
    )


def _split_targets(targets: dict) -> tuple[str, dict]:
    """Validate {TOKEN: x, USDC: y} shape; return (token, normalized targets)."""
    targets = {str(k).upper(): float(v) for k, v in (targets or {}).items()}
    non_usdc = [k for k in targets if k != "USDC"]
    if len(non_usdc) != 1:
        raise ValueError(
            f"targets must be exactly one non-USDC token plus USDC, got {sorted(targets)}"
        )
    total = sum(targets.values())
    if not 0.99 <= total <= 1.01:
        raise ValueError(f"target fractions must sum to ~1, got {total}")
    return non_usdc[0], targets


def _connector_balances(connector: str) -> dict:
    """{asset: amount} for one connector from the session engine snapshot."""
    from hagent.bots.session import session_hbot

    snapshot = session_hbot().status()
    all_balances = snapshot.get("balances") or {}
    if connector not in all_balances:
        raise RuntimeError(
            f"session engine snapshot has no balances for connector "
            f"{connector!r} (has: {sorted(all_balances)}) — is the session "
            "engine running with that connector? (`hbot executor session`)"
        )
    return {str(k).upper(): float(v) for k, v in all_balances[connector].items()}


async def _spot_mid_usdc(token: str) -> float:
    """TOKEN/USDC spot book mid from the public Hyperliquid info API."""
    from hagent.marketdata.hyperliquid import make_info

    info = make_info()
    sm = await asyncio.to_thread(info.post, "/info", {"type": "spotMeta"})
    by_idx = {t["index"]: t for t in sm["tokens"]}
    usdc_idx = next(t["index"] for t in sm["tokens"] if t["name"] == "USDC")
    pair_name = None
    for u in sm["universe"]:
        a, b = u["tokens"]
        base_idx = a if b == usdc_idx else (b if a == usdc_idx else None)
        if base_idx is not None and by_idx.get(base_idx, {}).get("name") == token:
            pair_name = u["name"]
            break
    if pair_name is None:
        raise RuntimeError(f"no Hyperliquid spot pair {token}/USDC")

    book = await asyncio.to_thread(
        info.post, "/info", {"type": "l2Book", "coin": pair_name}
    )
    levels = (book or {}).get("levels") or [[], []]
    bid = float(levels[0][0]["px"]) if levels[0] else None
    ask = float(levels[1][0]["px"]) if levels[1] else None
    if bid is None and ask is None:
        raise RuntimeError(f"no book for {pair_name}")
    return (bid + ask) / 2 if bid and ask else (bid or ask)


async def run(config: Config, context=None) -> str:
    connector = config.connector.strip().lower()
    tol = float(config.tolerance_pct)

    try:
        token, targets = _split_targets(config.targets)
    except ValueError as e:
        return json.dumps({"error": str(e)})

    if not connector.startswith("hyperliquid"):
        return json.dumps({
            "error": f"connector {connector!r} is not supported — this routine "
            "prices at the Hyperliquid spot book mid (hyperliquid only)"
        })

    try:
        bals = await asyncio.to_thread(_connector_balances, connector)
        balances = {token: bals.get(token, 0.0), "USDC": bals.get("USDC", 0.0)}
        prices = {token: await _spot_mid_usdc(token), "USDC": 1.0}
        source = "hyperliquid-info"
    except Exception as e:
        return json.dumps({"error": f"rebalance_state failed ({connector}): {e}"})

    usd = {k: balances[k] * prices[k] for k in balances}
    total_usd = sum(usd.values())
    if total_usd <= 0:
        return json.dumps(
            {"error": f"account has no {token} or USDC value on {connector}"}
        )

    current = {k: v / total_usd for k, v in usd.items()}
    drift_pts = {
        k: round((current.get(k, 0.0) - targets.get(k, 0.0)) * 100, 3)
        for k in sorted(set(current) | set(targets))
    }
    goal_met = all(abs(v) <= tol for v in drift_pts.values())

    # ONE suggested swap toward target (TOKEN <-> USDC only).
    suggestion = None
    if not goal_met:
        token_gap_usd = (targets.get(token, 0.0) - current.get(token, 0.0)) * total_usd
        spendable_token = balances[token]
        if token_gap_usd < 0:  # too much of the token -> sell for USDC
            sell = min(-token_gap_usd / prices[token], spendable_token)
            suggestion = {
                "action": f"SELL {token} for USDC",
                "side": "SELL",
                "base": token,
                "quote": "USDC",
                "amount_base": round(sell, 4),
                "est_usd": round(sell * prices[token], 2),
            }
        else:  # too little of the token -> buy with USDC
            spend_usdc = min(token_gap_usd, balances["USDC"])
            suggestion = {
                "action": f"BUY {token} with USDC",
                "side": "BUY",
                "base": token,
                "quote": "USDC",
                "amount_base": round(spend_usdc / prices[token], 4),
                "est_usd": round(spend_usdc, 2),
            }

    result = {
        "connector": connector,
        "price_source": source,
        "prices_usd": {k: round(v, 4) for k, v in prices.items()},
        "balances": {k: round(v, 6) for k, v in balances.items()},
        "usd_values": {**{k: round(v, 2) for k, v in usd.items()},
                       "total": round(total_usd, 2)},
        "allocation_pct": {k: round(v * 100, 2) for k, v in current.items()},
        "target_pct": {k: round(v * 100, 2) for k, v in targets.items()},
        "drift_pts": drift_pts,
        "tolerance_pts": tol,
        "goal_met": goal_met,
        "suggested_swap": suggestion,
        "note": (
            "unified account: spot USDC is also perp margin — rebalancing "
            "changes the margin backing any open perps"
        ),
    }

    try:
        from hagent.reports import ReportBuilder

        builder = ReportBuilder("Rebalance State")
        builder.source("routine", "rebalance_state").tags(["rebalance", connector])
        builder.kpi("Total Value", f"${total_usd:,.2f}")
        builder.kpi(token, f"{current[token] * 100:.1f}% (target {targets.get(token, 0) * 100:.0f}%)")
        builder.kpi("USDC", f"{current['USDC'] * 100:.1f}% (target {targets.get('USDC', 0) * 100:.0f}%)")
        builder.kpi("Within tolerance", "yes" if goal_met else "no")
        builder.table(
            [
                {"Asset": k, "Balance": result["balances"].get(k, 0),
                 "USD": result["usd_values"].get(k, 0),
                 "Current %": result["allocation_pct"].get(k, 0),
                 "Target %": result["target_pct"].get(k, 0),
                 "Drift (pts)": drift_pts.get(k, 0)}
                for k in sorted(targets)
            ],
            ["Asset", "Balance", "USD", "Current %", "Target %", "Drift (pts)"],
        )
        if suggestion:
            builder.markdown(f"**Suggested swap:** {suggestion['action']} — "
                             f"{suggestion['amount_base']} {token} (~${suggestion['est_usd']})")
        builder.manual_order()
        await builder.save()
    except Exception as e:
        logger.warning(f"Report generation failed: {e}")

    return json.dumps(result, indent=2)
