"""Performance on read — hummingbot's records are the trade record.

Nothing is ingested or mirrored: every number here is computed on demand from
``hbot trades --since`` rows for a run's window (the run register,
:mod:`hagent.bots.runlog`, supplies the window and artifact identity).
Funding is deliberately not tracked (harness-architecture §3.3); if it ever
matters it gets recorded in hummingbot's own db, not here.
"""

from __future__ import annotations

from typing import Optional

from hagent.bots import runlog
from hagent.bots.hbot import Hbot


def metrics_from_trades(rows: list[dict]) -> dict:
    """Canonical metrics from hbot trade rows, computed per pair and summed.

    Realized P&L via signed average-entry inventory per (market, pair), the
    open remainder marked at that pair's last trade price, fees subtracted,
    volume as traded quote value. Deliberately simple; the improve loop's
    tolerance verification absorbs the model's coarseness.
    """
    books: dict[tuple, dict] = {}
    volume = fees = 0.0
    for row in rows:
        price = float(row["price"])
        amount = float(row["amount"])
        volume += price * amount
        if row.get("fee_in_quote") is not None:
            fees += float(row["fee_in_quote"])
        book = books.setdefault((row.get("market"), row.get("pair")),
                                {"size": 0.0, "avg": 0.0, "realized": 0.0, "last": 0.0})
        book["last"] = price
        signed = amount if str(row.get("side", "")).lower() == "buy" else -amount
        size, avg = book["size"], book["avg"]
        if size == 0.0 or (size > 0) == (signed > 0):
            book["avg"] = (avg * abs(size) + price * abs(signed)) / (abs(size) + abs(signed))
            book["size"] = size + signed
        else:
            closing = min(abs(signed), abs(size))
            book["realized"] += (price - avg) * closing * (1.0 if size > 0 else -1.0)
            book["size"] = size + signed
            if (book["size"] > 0) == (signed > 0) and book["size"] != 0.0:
                book["avg"] = price  # the position flipped; the remainder opened here
    realized = sum(b["realized"] for b in books.values())
    unrealized = sum((b["last"] - b["avg"]) * b["size"] for b in books.values())
    return {
        "net_pnl_quote": realized + unrealized - fees,
        "volume_quote": volume,
        "fees_quote": fees,
        "n_trades": len(rows),
    }


def run_trades(run: dict, *, hbot: Optional[Hbot] = None) -> list[dict]:
    """The trade rows inside one bot run's window, straight from hbot."""
    hbot = hbot or Hbot()
    rows = hbot.trades(since=float(run.get("ts") or 0.0))
    stop_ts = run.get("stop_ts")
    if stop_ts:
        rows = [r for r in rows if float(r["ts"]) <= float(stop_ts)]
    return rows


def run_performance(agent: str, run_id: Optional[str] = None,
                    *, hbot: Optional[Hbot] = None) -> dict:
    """Metrics for the agent's open bot run (or a named past run's window).

    Reads the CURRENT install's trades db — a past run whose bot ran under a
    different name/prefix reports what this db holds for its window, which may
    be nothing. The register never lies about the window; the db is the record.
    """
    hbot = hbot or Hbot()
    records = runlog.read(agent)
    run = None
    if run_id is None:
        run = runlog.current(agent)
    else:
        for record in records:
            if record.get("type") == "run_start" and record.get("run_id") == run_id:
                run = dict(record)
        for record in records:
            if record.get("type") == "run_stop" and record.get("run_id") == run_id and run:
                run["stop_ts"] = record.get("ts")
    if run is None:
        return {"run": None, "metrics": metrics_from_trades([])}
    rows = run_trades(run, hbot=hbot)
    return {"run": run, "metrics": metrics_from_trades(rows)}


def objective_inputs(agent: str, *, hbot: Optional[Hbot] = None) -> tuple[float, float]:
    """(total_pnl_quote, total_volume_quote) for the agent's open bot run —
    the objective tracker's inputs. (0, 0) when no bot run is open."""
    report = run_performance(agent, hbot=hbot)
    metrics = report["metrics"]
    return float(metrics["net_pnl_quote"]), float(metrics["volume_quote"])
