"""``hagent performance`` — bot-run P&L per agent (and per run), from hbot.

File-backed run identity (``agents/{slug}/bot_runs.jsonl``) plus on-demand
trade reads through the hbot CLI — hummingbot's records are the trade
record (§3.3); hagent keeps no ledger of its own. Numbers in the terminal;
curves stay in the read-only dashboard.
"""

from typing import Optional

import typer
from hagent.cli.output import ExitCode, emit, fail, json_option, render_table

COLUMNS = [
    "agent",
    "run_id",
    "trades",
    "net_pnl",
    "volume",
    "fees",
]


def _row(agent: str, run_id: Optional[str], report: dict) -> dict:
    metrics = report["metrics"]
    return {
        "agent": agent,
        "run_id": run_id or "(open run)",
        "trades": metrics["n_trades"],
        "net_pnl": metrics["net_pnl_quote"],
        "volume": metrics["volume_quote"],
        "fees": metrics["fees_quote"],
    }


def performance(
    slug: Optional[str] = typer.Argument(None, help="Filter to one agent slug."),
    per_run: bool = typer.Option(
        False, "--per-run", help="One row per bot run (the attribution unit, §3.6)."
    ),
    as_json: bool = json_option(),
) -> None:
    """Show net P&L, volume, and fees per agent's bot run (or per run)."""
    from hagent.bots import runlog
    from hagent.bots.performance import run_performance

    known = runlog.agents_with_runs()
    if slug and slug not in known:
        fail(f"no bot runs for agent {slug!r}", ExitCode.NOT_FOUND)
    agents = [slug] if slug else known

    rows: list[dict] = []
    reports: list[dict] = []
    for agent in agents:
        if per_run:
            run_ids = [
                r["run_id"]
                for r in runlog.read(agent)
                if r.get("type") == "run_start" and r.get("run_id")
            ]
            for run_id in run_ids:
                report = run_performance(agent, run_id)
                rows.append(_row(agent, run_id, report))
                reports.append({"agent": agent, "run_id": run_id, **report})
        else:
            report = run_performance(agent)
            run = report.get("run") or {}
            rows.append(_row(agent, run.get("run_id"), report))
            reports.append({"agent": agent, "run_id": run.get("run_id"), **report})

    if not rows:
        emit({"reports": []}, "_(no bot runs recorded)_", as_json)
        return
    emit({"reports": reports}, render_table(rows, COLUMNS), as_json)
