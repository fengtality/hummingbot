"""``hbot backtest`` — run a controller config through hummingbot's own
backtesting engine and emit the canonical metrics.

The evidence source for config candidates: an agentic harness backtests a
controller config here (``--json``), then verifies a live/paper run's observed
metrics against this expectation. Candles are fetched by the backtesting data
provider at run time.
"""
import asyncio
import time
from datetime import datetime, timezone

import typer

from hummingbot.cli.output import ExitCode, emit, fail, json_option, render_kv
from hummingbot.cli.strategy_configs import config_path


def _parse_when(value: str, name: str) -> int:
    """Unix seconds, from a numeric string or an ISO date/datetime (UTC)."""
    try:
        return int(float(value))
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        fail(f"--{name} {value!r} is neither unix seconds nor an ISO date", ExitCode.CONFIG_ERROR)


def backtest(
    file: str = typer.Argument(..., help="A controller config file (conf/controllers)."),
    start: str = typer.Option(..., "--start", help="Window start — unix seconds or ISO date (UTC)."),
    end: str = typer.Option(..., "--end", help="Window end — unix seconds or ISO date (UTC)."),
    resolution: str = typer.Option("1m", "--resolution", help="Candle resolution (1m, 3m, 5m, 15m, 1h, ...)."),
    trade_cost: float = typer.Option(0.0006, "--trade-cost", help="Round-trip fee fraction assumed per fill."),
    as_json: bool = json_option(),
) -> None:
    """Backtest one controller config over a window; emits the canonical metrics."""
    start_s = _parse_when(start, "start")
    end_s = _parse_when(end, "end")
    if end_s <= start_s:
        fail("--end must be after --start", ExitCode.CONFIG_ERROR)
    if end_s > time.time():
        end_s = int(time.time())

    path = config_path("controller", file)
    if not path.exists():
        fail(f"no controller config at {path}", ExitCode.NOT_FOUND)

    from hummingbot.strategy_v2.backtesting.backtesting_engine_base import BacktestingEngineBase

    try:
        controller_config = BacktestingEngineBase.get_controller_config_instance_from_yml(
            config_path=path.name, controllers_conf_dir_path=str(path.parent))
    except Exception as e:
        fail(f"cannot load controller config: {e}", ExitCode.CONFIG_ERROR)

    engine = BacktestingEngineBase()
    try:
        result = asyncio.run(engine.run_backtesting(
            controller_config, start_s, end_s, resolution, trade_cost=trade_cost))
    except Exception as e:
        # The engine cannot model this config (unsupported connector/candles/
        # fields). CONFIG_ERROR is the harness's fall-back signal.
        fail(f"backtest failed for this config: {type(e).__name__}: {e}", ExitCode.CONFIG_ERROR)

    record = {
        "config": file,
        "controller": getattr(controller_config, "controller_name", None),
        "start": start_s,
        "end": end_s,
        "resolution": resolution,
        "trade_cost": trade_cost,
        "results": dict(result.get("results") or {}),
        "executors": len(result.get("executors") or []),
    }
    summary = {k: record["results"].get(k) for k in
               ("net_pnl_quote", "net_pnl", "total_volume", "total_executors",
                "sharpe_ratio", "profit_factor", "max_drawdown_usd")}
    emit(record, render_kv({"config": file, **summary}, title="backtest"), as_json)
