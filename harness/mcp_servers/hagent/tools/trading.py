"""Trading tools — hummingbot executors are the only execution surface.

Every verb here maps to the resident session engine (harness-architecture
§3.2): ``place_order``/``swap`` spawn an ``order_executor`` (or a
``position_executor`` when barriers are declared) via ``hbot executor``,
``cancel_order`` early-stops one, ``open_orders``/``positions`` read the
engine's snapshot, ``trades`` reads the session's recorded fills. hagent
holds no venue client and no trade store — hummingbot's records are the
record.

Paper mode routes the SAME verbs to a separate paper session engine
(``hbot executor session --paper``): simulated fills against live books, no
keys, no venue writes. There is no projection ledger and no ``paper_price``.

Pre-trade guards (:mod:`hagent.guards`) run before anything reaches the CLI;
a guard rejection is an error and nothing is spawned. Only a LIVE run may
place in live mode — ``run_id`` must name an open run.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from mcp_servers.hagent.hagent_client import call_control
from mcp_servers.hagent.settings import settings


def _paper_mode() -> bool:
    return settings.execution_mode == "paper"


def _hbot():
    from hagent.bots.session import session_hbot

    return session_hbot(paper=_paper_mode())


def _connector(venue: str, instrument: str) -> str:
    from hagent.bots.session import connector_for

    return connector_for(venue, instrument)


async def _require_live_run(agent: str, run_id: str) -> Optional[dict]:
    """Live mode only: the run must exist and not be ended. Returns an error
    dict to surface, or None when the gate passes."""
    if _paper_mode():
        return None
    if not run_id:
        return {"error": "run_id is required — only a live run may place"}
    try:
        record = await call_control("run.get", {"run_id": run_id})
    except Exception as e:
        return {"error": f"cannot verify run {run_id!r}: {e}"}
    meta = record.get("run") or record
    if meta.get("ended_at"):
        return {"error": f"run {run_id!r} has ended — a closed run cannot place"}
    return None


def _risk_limits(agent: str) -> dict:
    from hagent.agents.agent import AgentStore

    spec = AgentStore().get(agent)
    return dict(getattr(spec, "risk_limits", None) or {})


def _session_state(hbot) -> tuple[list[dict], dict]:
    """(active executors, positions-by-controller) from the session snapshot."""
    try:
        listing = hbot.executors()
    except Exception:
        return [], {}
    executors = [e for e in listing.get("executors", []) if e.get("is_active")]
    try:
        status = hbot.status()
    except Exception:
        status = {}
    return executors, status.get("positions") or {}


def _position_notional(positions: dict, connector: str, pair: str) -> float:
    total = 0.0
    for bucket in positions.values():
        for pos in bucket:
            if pos.get("connector_name") == connector and pos.get("trading_pair") == pair:
                total += abs(float(pos.get("amount", 0)) * float(pos.get("breakeven_price", 0)))
    return total


def _barriers_config(barriers: dict) -> dict:
    """Barrier fractions (0.02 = 2%) → a TripleBarrierConfig dict."""
    tb: dict[str, Any] = {}
    if barriers.get("take_profit_pct") is not None:
        tb["take_profit"] = str(barriers["take_profit_pct"])
    if barriers.get("stop_loss_pct") is not None:
        tb["stop_loss"] = str(barriers["stop_loss_pct"])
    if barriers.get("time_limit_s") is not None:
        tb["time_limit"] = int(barriers["time_limit_s"])
    trailing = barriers.get("trailing_stop")
    if trailing is not None:
        if not isinstance(trailing, dict) or "activation_pct" not in trailing \
                or "delta_pct" not in trailing:
            raise ValueError(
                "trailing_stop must be {'activation_pct': ..., 'delta_pct': ...} "
                "(fractions)")
        tb["trailing_stop"] = {"activation_price": str(trailing["activation_pct"]),
                               "trailing_delta": str(trailing["delta_pct"])}
    if barriers.get("trailing_stop_pct") is not None:
        raise ValueError(
            "trailing_stop_pct is retired — pass trailing_stop "
            "{'activation_pct', 'delta_pct'} instead")
    unknown = set(barriers) - {"take_profit_pct", "stop_loss_pct", "time_limit_s",
                               "trailing_stop"}
    if unknown:
        raise ValueError(f"unknown barrier keys: {sorted(unknown)}")
    return tb


def _spawn(hbot, market: str, config: dict) -> dict:
    """Ensure the session engine, spawn, and shape the response."""
    from hagent.bots.session import ensure_session

    ensure_session(market, paper=_paper_mode(), hbot=hbot)
    result = hbot.spawn_executor(config)
    return {"id": result.get("executor_id"), **result}


async def place_order(
    agent: str,
    run_id: str,
    venue: str,
    pair: str,
    side: str,
    notional_quote: float,
    instrument: str,
    price: float | None = None,
    barriers: dict | None = None,
    expiry_s: float | None = None,
    reduce_only: bool = False,
    leverage: int | None = None,
    slippage_pct: float | None = None,
    tag: str = "",
    meta: dict | None = None,
    order_id: str | None = None,
    paper_price: str | float | None = None,
) -> dict | list:
    from hagent.guards import GuardRejection, check_order

    if paper_price is not None:
        return {"error": "paper_price is retired — paper mode fills against live books"}
    if expiry_s is not None:
        return {"error": "expiry_s is retired — cancel_order the executor instead"}
    if slippage_pct is not None:
        return {"error": "slippage_pct is retired — market orders fill at the book"}
    gate = await _require_live_run(agent, run_id)
    if gate:
        return gate
    try:
        connector = _connector(venue, instrument)
    except ValueError as e:
        return {"error": str(e)}
    market = f"{connector}.{pair}"

    def _work() -> dict:
        hbot = _hbot()
        from hagent.bots.session import ensure_session

        ensure_session(market, paper=_paper_mode(), hbot=hbot)
        executors, position_buckets = _session_state(hbot)
        here = [e for e in executors
                if (e.get("config") or {}).get("connector_name") == connector
                and (e.get("config") or {}).get("trading_pair") == pair]
        try:
            reference = float(hbot.price(connector, pair)["mid"])
        except Exception:
            reference = None
        check_order(
            limits=_risk_limits(agent),
            notional_quote=float(notional_quote),
            price=float(price) if price is not None else None,
            reference_price=reference,
            open_orders=len(here),
            position_notional_quote=_position_notional(position_buckets, connector, pair),
            instrument=instrument,
            shares=None,
        )
        config: dict[str, Any] = {
            "connector_name": connector,
            "trading_pair": pair,
            "side": side.upper(),
            "amount_quote": str(notional_quote),
            "level_id": tag or None,
        }
        if leverage is not None:
            config["leverage"] = int(leverage)
        if barriers:
            if reduce_only:
                raise ValueError("reduce_only cannot combine with barriers — "
                                 "a position executor manages a fresh position")
            config["type"] = "position_executor"
            config["triple_barrier_config"] = _barriers_config(barriers)
            if price is not None:
                config["entry_price"] = str(price)
        else:
            config["type"] = "order_executor"
            if price is not None:
                config["price"] = str(price)
                config["execution_strategy"] = "LIMIT"
            else:
                config["execution_strategy"] = "MARKET"
            if reduce_only:
                config["position_action"] = "CLOSE"
        return _spawn(hbot, market, config)

    try:
        return await asyncio.to_thread(_work)
    except GuardRejection as e:
        return {"error": f"guard rejection: {e}"}
    except Exception as e:
        return {"error": str(e)}


async def cancel_order(
    agent: str,
    run_id: str,
    venue: str,
    id: str,
    pair: str | None = None,
    paper_price: str | float | None = None,
) -> dict | list:
    if paper_price is not None:
        return {"error": "paper_price is retired — paper mode fills against live books"}
    try:
        return await asyncio.to_thread(
            lambda: _hbot().stop_executor(id, keep_position=False))
    except Exception as e:
        return {"error": str(e)}


async def open_orders(
    agent: str, venue: str, pair: str | None = None
) -> dict | list:
    def _work():
        executors, _ = _session_state(_hbot())
        rows = []
        for e in executors:
            config = e.get("config") or {}
            if pair and config.get("trading_pair") != pair:
                continue
            rows.append({
                "id": e.get("id"),
                "type": e.get("type"),
                "connector": config.get("connector_name"),
                "pair": config.get("trading_pair"),
                "side": config.get("side"),
                "is_trading": e.get("is_trading"),
                "filled_amount_quote": e.get("filled_amount_quote"),
                "net_pnl_quote": e.get("net_pnl_quote"),
            })
        return {"open": rows}

    try:
        return await asyncio.to_thread(_work)
    except Exception as e:
        return {"error": str(e)}


async def positions(agent: str, venue: str) -> dict | list:
    def _work():
        _, buckets = _session_state(_hbot())
        rows = []
        for controller_id, bucket in buckets.items():
            for pos in bucket:
                rows.append({**pos, "controller_id": controller_id})
        return {"positions": rows}

    try:
        return await asyncio.to_thread(_work)
    except Exception as e:
        return {"error": str(e)}


async def trades(
    agent: str, since_ts: float | None = None, run_id: str | None = None
) -> dict | list:
    def _work():
        rows = _hbot().trades(since=since_ts)
        return {"count": len(rows), "trades": rows}

    try:
        return await asyncio.to_thread(_work)
    except Exception as e:
        return {"error": str(e)}


async def swap(
    agent: str,
    run_id: str,
    base_token: str,
    quote_token: str,
    amount: float,
    side: str,
    slippage_pct: float | None = None,
    paper_price: str | float | None = None,
) -> dict | list:
    """A spot market order: ``amount`` is BASE size, priced at the book."""
    from hagent.guards import GuardRejection, check_swap

    if paper_price is not None:
        return {"error": "paper_price is retired — paper mode fills against live books"}
    gate = await _require_live_run(agent, run_id)
    if gate:
        return gate
    connector = "hyperliquid"
    pair = f"{base_token}-{quote_token}"
    market = f"{connector}.{pair}"

    def _work() -> dict:
        hbot = _hbot()
        from hagent.bots.session import ensure_session

        ensure_session(market, paper=_paper_mode(), hbot=hbot)
        mid = float(hbot.price(connector, pair)["mid"])
        notional = float(amount) * mid
        check_swap(limits=_risk_limits(agent), notional_quote=notional,
                   slippage_pct=slippage_pct)
        config = {
            "type": "order_executor",
            "connector_name": connector,
            "trading_pair": pair,
            "side": side.upper(),
            "amount": str(amount),
            "execution_strategy": "MARKET",
        }
        return _spawn(hbot, market, config)

    try:
        return await asyncio.to_thread(_work)
    except GuardRejection as e:
        return {"error": f"guard rejection: {e}"}
    except Exception as e:
        return {"error": str(e)}
