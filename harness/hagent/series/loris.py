"""loris.tools adapter — crypto-derivatives series across ~43 venues.

Series (name grammar ``loris:<series>:<symbol>``):

- ``funding``      → ``GET /funding/settlement`` — settlement-aligned rates
  (the backtest-grade series per loris docs; ``/funding/historical`` is
  charting-only). Requires an explicit exchange list — ``all`` 503s.
  Rows: ``{timestamp, exchange, rate_bps_8h, interval_minutes}``.
- ``oi``           → ``GET /oi/{symbol}/timeseries`` —
  ``{timestamp, exchange, open_interest, open_interest_usd}``.
- ``volume``       → ``GET /volume/{symbol}/timeseries`` —
  ``{timestamp, exchange, volume, volume_usd}``.
- ``liquidations`` → ``GET /liquidations/history`` — exchange-aggregated
  long/short USD buckets; NOT symbol-scoped, so the name's symbol must be
  ``ALL``. Rows: ``{timestamp, exchange, long_usd, short_usd}``.

Timestamps are epoch ms in rows; the API speaks ISO 8601. Provider tier
notices (range clamping on the 30-day Dev plan) are returned on the fetch,
never swallowed. loris is research-grade by its own docs — series are
signal inputs only, never money-path (S2b placement rule).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import requests
from hagent.series.registry import SeriesError, SeriesFetch, SeriesProvider

_TIMEOUT_S = 30
# Settlement funding requires explicit exchanges (omitting or "all" returns
# empty/503). Home venue + the three largest CEX books.
_DEFAULT_FUNDING_EXCHANGES = "hyperliquid,binance,bybit,okx"


def _api_key(provider: SeriesProvider) -> str:
    from hagent.vault import venue_config

    key = venue_config(provider.service_name).get("api_key", "") or os.environ.get(
        provider.key_env, ""
    )
    if not key:
        raise SeriesError(
            f"no loris API key — seal one with `{provider.key_env}=… hagent "
            f"accounts import-env` or export {provider.key_env}"
        )
    return key


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _to_ms(iso_ts: str) -> int:
    return int(
        datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).timestamp() * 1000
    )


def _get(provider: SeriesProvider, path: str, params: dict) -> dict:
    resp = requests.get(
        f"{provider.base_url}{path}",
        params=params,
        headers={"X-Api-Key": _api_key(provider)},
        timeout=_TIMEOUT_S,
    )
    if resp.status_code != 200:
        body = resp.text[:300]
        raise SeriesError(f"loris {path} returned {resp.status_code}: {body}")
    return resp.json()


def fetch(
    provider: SeriesProvider,
    series: str,
    symbol: str,
    start_ms: int,
    end_ms: int,
    exchanges: str = "",
) -> SeriesFetch:
    name = f"{provider.name}:{series}:{symbol}"
    if series == "funding":
        payload = _get(
            provider,
            "/funding/settlement",
            {
                "symbol": symbol,
                "exchanges": exchanges or _DEFAULT_FUNDING_EXCHANGES,
                "start": _iso(start_ms),
                "end": _iso(end_ms),
            },
        )
        rows = [
            {
                "timestamp": _to_ms(point["timestamp"]),
                "exchange": exchange,
                "rate_bps_8h": float(point["y"]),
                "interval_minutes": int(point["intervalMinutes"]),
            }
            for exchange, points in (payload.get("series") or {}).items()
            for point in points
        ]
    elif series in ("oi", "volume"):
        payload = _get(
            provider,
            f"/{series}/{symbol}/timeseries",
            {"start": _iso(start_ms), "end": _iso(end_ms)},
        )
        value_fields = (
            ("open_interest", "open_interest_usd")
            if series == "oi"
            else ("volume", "volume_usd")
        )
        rows = [
            {
                "timestamp": _to_ms(point["timestamp"]),
                "exchange": point["exchange"],
                **{f: (float(point[f]) if point.get(f) is not None else None)
                   for f in value_fields},
            }
            for point in payload.get("data") or []
        ]
    elif series == "liquidations":
        if symbol != "ALL":
            raise SeriesError(
                "loris liquidations are exchange-aggregated, not symbol-scoped "
                f"— use loris:liquidations:ALL, not {name!r}"
            )
        window_days = (end_ms - start_ms) / 86_400_000
        range_key = next(
            (r for r, days in (("1d", 1), ("7d", 7), ("30d", 30)) if window_days <= days),
            "90d",  # the API's maximum window; wider requests get its best
        )
        payload = _get(provider, "/liquidations/history", {"range": range_key})
        rows = [
            {
                "timestamp": _to_ms(bucket["timestamp"]),
                "exchange": exchange,
                "long_usd": float(values.get("long_usd") or 0.0),
                "short_usd": float(values.get("short_usd") or 0.0),
            }
            for bucket in payload.get("data") or []
            for exchange, values in (bucket.get("exchanges") or {}).items()
            if start_ms <= _to_ms(bucket["timestamp"]) <= end_ms
        ]
    else:
        raise SeriesError(f"loris adapter has no series {series!r}")

    notices = [str(n) for n in payload.get("notices") or []]
    if not rows:
        raise SeriesError(
            f"{name} returned no rows for {_iso(start_ms)}..{_iso(end_ms)}"
            + (f" — provider notices: {notices}" if notices else "")
        )
    rows.sort(key=lambda r: (r["timestamp"], r["exchange"]))
    return SeriesFetch(name=name, rows=rows, notices=notices)
