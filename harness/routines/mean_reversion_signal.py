"""Structured Hyperliquid mean-reversion signal for one perpetual coin."""
import asyncio
import logging
import math
import time

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)
CATEGORY = "Analysis"


class Config(BaseModel):
    coin: str = Field(default="ETH", description="Hyperliquid perpetual coin")
    interval: str = Field(default="5m", description="Candle interval")
    lookback: int = Field(default=120, ge=40, le=500, description="Candles to analyze")


def _info():
    from hagent.marketdata.hyperliquid import make_info
    return make_info()


def _fetch(coin: str, interval: str, lookback: int) -> list[dict]:
    info = _info()
    names = {row["name"] for row in info.meta().get("universe", []) if not row.get("isDelisted")}
    canonical = coin.strip().upper()
    if canonical not in names:
        raise ValueError(f"{canonical!r} is not a live Hyperliquid main-dex perpetual")
    interval_ms = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}.get(interval)
    if interval_ms is None:
        raise ValueError("interval must be one of 1m, 5m, 15m, 1h")
    now = int(time.time() * 1000)
    raw = info.post("/info", {"type": "candleSnapshot", "req": {
        "coin": canonical,
        "interval": interval,
        "startTime": now - interval_ms * (lookback + 5),
        "endTime": now,
    }}) or []
    candles = []
    for row in raw[-lookback:]:
        try:
            candles.append({
                "timestamp": int(row["t"]),
                "open": float(row["o"]),
                "high": float(row["h"]),
                "low": float(row["l"]),
                "close": float(row["c"]),
                "volume": float(row["v"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return candles


def _rsi(values: list[float], period: int = 14) -> float:
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0.0) for x in changes[-period:]]
    losses = [max(-x, 0.0) for x in changes[-period:]]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def _atr(candles: list[dict], period: int = 14) -> float:
    values = []
    for i in range(1, len(candles)):
        high, low = candles[i]["high"], candles[i]["low"]
        prev = candles[i - 1]["close"]
        values.append(max(high - low, abs(high - prev), abs(low - prev)))
    return sum(values[-period:]) / period


def _adx(candles: list[dict], period: int = 14) -> float:
    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        up = cur["high"] - prev["high"]
        down = prev["low"] - cur["low"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        trs.append(max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]), abs(cur["low"] - prev["close"])))
    tr = sum(trs[-period:])
    if tr <= 0:
        return 0.0
    plus_di = 100 * sum(plus_dm[-period:]) / tr
    minus_di = 100 * sum(minus_dm[-period:]) / tr
    total = plus_di + minus_di
    return 100 * abs(plus_di - minus_di) / total if total else 0.0


async def run(config: Config, context=None) -> str:
    try:
        candles = await asyncio.to_thread(_fetch, config.coin, config.interval, config.lookback)
        if len(candles) < 40:
            return f"ERROR: only {len(candles)} valid candles; need at least 40"
        closes = [c["close"] for c in candles]
        window = closes[-20:]
        mean = sum(window) / len(window)
        variance = sum((x - mean) ** 2 for x in window) / len(window)
        std = math.sqrt(variance)
        price = closes[-1]
        zscore = (price - mean) / std if std else 0.0
        rsi = _rsi(closes)
        atr = _atr(candles)
        atr_pct = atr / price
        adx = _adx(candles)
        lower, upper = mean - 2 * std, mean + 2 * std
        stabilizing_long = closes[-1] > closes[-2]
        stabilizing_short = closes[-1] < closes[-2]

        side = "WAIT"
        reason = "no qualifying two-standard-deviation stretch with stabilization"
        if zscore <= -2 and rsi <= 35 and adx < 25 and stabilizing_long:
            side, reason = "LONG", "oversold stretch, weak-trend regime, and upward stabilization"
        elif zscore >= 2 and rsi >= 65 and adx < 25 and stabilizing_short:
            side, reason = "SHORT", "overbought stretch, weak-trend regime, and downward stabilization"

        tp_pct = abs(mean - price) / price
        three_sigma = mean - 3 * std if side == "LONG" else mean + 3 * std
        structure_sl = abs(price - three_sigma) / price if side != "WAIT" else 0.0
        sl_pct = max(0.006, min(0.025, max(structure_sl, 1.2 * atr_pct))) if side != "WAIT" else 0.0
        tp_pct = max(0.006, min(0.04, tp_pct)) if side != "WAIT" else 0.0
        reward_risk = tp_pct / sl_pct if sl_pct else 0.0
        if side != "WAIT" and reward_risk < 1.2:
            side = "WAIT"
            reason = f"stretch detected but reward/risk {reward_risk:.2f} is below 1.20"

        rows = [{
            "Coin": config.coin.upper(), "Signal": side, "Price": round(price, 4),
            "SMA20": round(mean, 4), "Z": round(zscore, 3), "RSI14": round(rsi, 1),
            "ADX14": round(adx, 1), "ATR%": round(atr_pct * 100, 3),
            "BB Lower": round(lower, 4), "BB Upper": round(upper, 4),
            "TP%": round(tp_pct * 100, 3), "SL%": round(sl_pct * 100, 3),
            "R/R": round(reward_risk, 2),
        }]
        text = (
            f"signal: {side}\ncoin: {config.coin.upper()}\nprice: {price:.4f}\n"
            f"zscore: {zscore:.3f}\nrsi14: {rsi:.1f}\nadx14: {adx:.1f}\n"
            f"sma20: {mean:.4f}\nbb_lower: {lower:.4f}\nbb_upper: {upper:.4f}\n"
            f"take_profit_pct: {tp_pct:.4f}\nstop_loss_pct: {sl_pct:.4f}\n"
            f"reward_risk: {reward_risk:.2f}\nreason: {reason}\ncandles: {len(candles)}"
        )
        try:
            from hagent.reports import ReportBuilder
            builder = ReportBuilder(f"Hyperliquid Mean Reversion: {config.coin.upper()}")
            builder.source("routine", "mean_reversion_signal").tags(["hyperliquid", "mean-reversion", config.coin.lower()])
            builder.kpi("Signal", side)
            builder.kpi("Z-score", f"{zscore:.3f}")
            builder.kpi("RSI / ADX", f"{rsi:.1f} / {adx:.1f}")
            builder.kpi("TP / SL", f"{tp_pct * 100:.2f}% / {sl_pct * 100:.2f}%")
            builder.table(rows, list(rows[0].keys()))
            builder.markdown(text)
            builder.manual_order()
            await builder.save()
        except Exception as exc:
            logger.warning("Report generation failed: %s", exc)
        return text
    except Exception as exc:
        return f"ERROR: mean-reversion analysis failed: {exc}"
