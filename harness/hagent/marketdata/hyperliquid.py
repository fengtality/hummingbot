"""Credential-free public reads over the Hyperliquid info API.

Everything here is keyed by coin — no private key is ever needed, so
routines and other read-only consumers can import this without touching
credentials. There is deliberately NO execution or account surface here:
trading goes through the hbot CLI (session engine), and user state
(positions, open orders) is hummingbot's to report.

Self-contained: a tiny stdlib-``urllib`` REST client (:class:`Info`) stands
in for the Hyperliquid SDK's ``Info`` handle — same ``.post("/info", ...)``
shape, REST only, no websocket. All functions are synchronous (blocking
HTTP); async callers wrap them in ``asyncio.to_thread``.
"""

from __future__ import annotations

import json
import time
import urllib.request

MAINNET_API_URL = "https://api.hyperliquid.xyz"

_TIMEOUT_S = 15.0


class Info:
    """Minimal REST client for the Hyperliquid public info API.

    API-compatible with the SDK ``Info`` handle for the calls this module
    makes: ``post(path, payload)`` and ``meta()``.
    """

    def __init__(self, base_url: str = MAINNET_API_URL):
        self.base_url = base_url.rstrip("/")

    def post(self, path: str, payload: dict):
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            return json.loads(resp.read())

    def meta(self) -> dict:
        return self.post("/info", {"type": "meta"})


def make_info(base_url: str = MAINNET_API_URL) -> Info:
    """A fresh info handle (REST only, no websocket)."""
    return Info(base_url)


def dex_of(coin: str) -> str:
    """The builder dex a coin lives on: "xyz:SPCX" -> "xyz"; main -> ""."""
    return coin.split(":", 1)[0] if ":" in coin else ""


def resolve_coin(info: Info, raw: str) -> str:
    """Canonical Hyperliquid coin id for any user-facing spelling.

    Builder-deployed (HIP-3) assets live on their own perp dex and are
    identified as '<dex>:<COIN>' (lowercase dex): 'XYZ:SPCX-USD' and
    'xyz:SPCX' both resolve to 'xyz:SPCX'; a bare name missing from the main
    universe is searched across every builder dex. Unknown coins raise with
    what was searched — acting on unresolved data is never an option.
    """
    name = raw.strip()
    for suffix in ("-USD", "-USDC", "-PERP"):
        if name.upper().endswith(suffix):
            name = name[: -len(suffix)]
            break
    if ":" in name:
        dex, coin = name.split(":", 1)
        candidate = f"{dex.lower()}:{coin.upper()}"
        universe = info.post("/info", {"type": "meta", "dex": dex.lower()}).get(
            "universe", []
        )
        live = {a["name"] for a in universe if not a.get("isDelisted")}
        if candidate in live:
            return candidate
        raise ValueError(
            f"{candidate!r} is not a live asset on builder dex {dex.lower()!r} "
            f"(has: {sorted(live)})"
        )
    coin = name.upper()
    if coin in {a["name"] for a in info.meta().get("universe", [])}:
        return coin
    searched = []
    for dex_info in info.post("/info", {"type": "perpDexs"}):
        if not dex_info:
            continue
        dex = dex_info.get("name", "")
        searched.append(dex)
        universe = info.post("/info", {"type": "meta", "dex": dex}).get("universe", [])
        for a in universe:
            if not a.get("isDelisted") and a["name"].split(":", 1)[-1].upper() == coin:
                return a["name"]
    raise ValueError(
        f"{raw!r} not found on the Hyperliquid main universe or any builder "
        f"dex (searched: {searched})"
    )


def candles(info: Info, coin: str, interval: str, lookback_ms: int) -> list[dict]:
    """Candles normalized to {timestamp, open, high, low, close, volume}."""
    now = int(time.time() * 1000)
    raw = info.post(
        "/info",
        {
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": interval,
                "startTime": now - lookback_ms,
                "endTime": now,
            },
        },
    ) or []
    return [
        {
            "timestamp": c.get("t"),
            "open": float(c.get("o", 0)),
            "high": float(c.get("h", 0)),
            "low": float(c.get("l", 0)),
            "close": float(c.get("c", 0)),
            "volume": float(c.get("v", 0)),
        }
        for c in raw
    ]


def l2_book(info: Info, coin: str) -> tuple[list[list[float]], list[list[float]]]:
    """(bids, asks) as best-first [[price, size], ...]."""
    book = info.post("/info", {"type": "l2Book", "coin": coin}) or {}
    levels = book.get("levels") or [[], []]

    def _side(rows):
        return [[float(r["px"]), float(r["sz"])] for r in rows]

    return _side(levels[0]), _side(levels[1])


def mid_price(info: Info, coin: str) -> float:
    """Book mid ((best bid + best ask) / 2); raises when a side is empty."""
    bids, asks = l2_book(info, coin)
    if not bids or not asks:
        raise ValueError(f"{coin}: order book has an empty side — no mid")
    return (bids[0][0] + asks[0][0]) / 2


def funding_oi(info: Info, coin: str) -> dict:
    """Funding, open interest, mark and premium from metaAndAssetCtxs — on
    the coin's own dex (builder-deployed assets have their own contexts)."""
    dex = dex_of(coin)
    meta, ctxs = info.post(
        "/info", {"type": "metaAndAssetCtxs", **({"dex": dex} if dex else {})}
    )
    names = [a["name"] for a in meta["universe"]]
    ctx = ctxs[names.index(coin)]
    return {
        "funding_rate": (
            f"{float(ctx['funding']) * 100:.4f}%/hr"
            if ctx.get("funding") is not None
            else "n/a"
        ),
        "funding_raw_hourly": float(ctx.get("funding") or 0),
        "open_interest_base": float(ctx.get("openInterest") or 0),
        "day_notional_volume": float(ctx.get("dayNtlVlm") or 0),
        "mark_px": float(ctx.get("markPx") or 0),
        "premium": float(ctx.get("premium") or 0),
    }
