"""``hbot executor`` — executor-granular control of a running engine.

The command group an agentic harness uses for one-off managed orders without a
strategy: ``session`` starts the resident session engine (connectors + the
executor orchestrator, no controllers — ``scripts/session_engine.py``), and
``spawn``/``stop`` submit executor commands to it through the file spool
(``hummingbot.cli.spool``). ``list``/``status`` read the engine's on-demand
status snapshot, so they work against ANY running V2 bot (controller bots
included), not just a session engine.
"""
import json
from typing import Optional

import typer
import yaml

from hummingbot.cli import bot, spool
from hummingbot.cli.commands import start as start_cmd
from hummingbot.cli.commands._common import read_json_object_from_stdin
from hummingbot.cli.commands.status import _request_fresh_snapshot
from hummingbot.cli.output import ExitCode, SortedCommandsGroup, emit, fail, json_option, render_kv, render_table
from hummingbot.cli.strategy_configs import config_path

app = typer.Typer(
    cls=SortedCommandsGroup,
    no_args_is_help=True,
    help="Spawn, stop, and inspect executors on a running engine.",
)

SESSION_CONFIG = "hbot_session.yml"
SESSION_SCRIPT = "session_engine.py"


def _require_running_engine() -> None:
    if not bot.exists():
        fail("no bot has been started", ExitCode.NOT_FOUND)
    if not bot.running():
        fail("the bot is not running", ExitCode.NOT_RUNNING)


def _submit(payload: dict, timeout: float) -> dict:
    _require_running_engine()
    try:
        response = spool.submit(payload, timeout=timeout)
    except TimeoutError as e:
        fail(str(e), ExitCode.TIMEOUT)
    if not response.get("ok"):
        fail(str(response.get("error") or "engine reported an unspecified error"),
             ExitCode.ERROR)
    return response.get("result") or {}


@app.command()
def session(
    markets: str = typer.Option(
        ..., "--markets",
        help="Connectors + pairs, e.g. 'hyperliquid_perpetual.ETH-USD,BTC-USD:hyperliquid.PURR-USDC'."),
    paper: bool = typer.Option(False, "--paper", help="Run every connector in paper-trade mode."),
    replace: bool = typer.Option(False, "--replace", help="Stop a running bot first."),
    password_stdin: bool = typer.Option(False, "--password-stdin",
                                        help="Read the keystore password from stdin."),
    timeout: float = typer.Option(120.0, "--timeout", help="Seconds to wait for readiness."),
    as_json: bool = json_option(),
) -> None:
    """Start the resident session engine (connectors + orchestrator, no strategy).

    Occupies the install's one bot slot; run it in its own prefix (HBOT_PREFIX)
    alongside strategy bots. Stop it with plain ``hbot stop``."""
    content = {"script_file_name": SESSION_SCRIPT, "markets": markets, "controllers_config": []}
    start_cmd._ensure_instance_tree()  # fresh prefixes have no conf tree yet
    session_conf = config_path("v2-script", SESSION_CONFIG)
    with open(session_conf, "w") as f:
        yaml.safe_dump(content, f, default_flow_style=False, sort_keys=False)
    record = start_cmd.launch(
        file=SESSION_CONFIG, v2=True, replace=replace, paper=paper,
        password_stdin=password_stdin, timeout=timeout)
    record["session"] = True
    record["markets"] = markets
    record["paper"] = paper
    emit(record, render_kv(record, title="session"), as_json)


@app.command()
def spawn(
    config: Optional[str] = typer.Option(
        None, "--config",
        help="Executor config as a JSON object with a 'type' (else read from stdin). "
             "'amount_quote' may replace 'amount' (sized at the declared price, else mid)."),
    timeout: float = typer.Option(15.0, "--timeout", help="Seconds to wait for the engine."),
    as_json: bool = json_option(),
) -> None:
    """Spawn one executor (order/position/twap/dca/grid/xemm/arbitrage/lp) on the running engine."""
    if config is not None:
        try:
            parsed = json.loads(config)
        except json.JSONDecodeError as e:
            fail(f"--config is not valid JSON: {e}", ExitCode.CONFIG_ERROR)
        if not isinstance(parsed, dict):
            fail("--config must be a JSON object", ExitCode.CONFIG_ERROR)
    else:
        parsed = read_json_object_from_stdin()
        if not parsed:
            fail("no executor config given (pass --config or pipe JSON to stdin)",
                 ExitCode.CONFIG_ERROR)
    result = _submit({"op": "spawn", "config": parsed}, timeout)
    emit(result, render_kv(result, title="spawn"), as_json)


@app.command()
def stop(
    executor_id: str = typer.Argument(..., help="The executor id (from spawn/list)."),
    keep_position: bool = typer.Option(
        False, "--keep-position",
        help="Detach without closing: the position survives, barriers stop managing it."),
    timeout: float = typer.Option(15.0, "--timeout", help="Seconds to wait for the engine."),
    as_json: bool = json_option(),
) -> None:
    """Early-stop one executor (closes its position unless --keep-position)."""
    result = _submit(
        {"op": "stop", "executor_id": executor_id, "keep_position": keep_position}, timeout)
    emit(result, render_kv(result, title="stop"), as_json)


@app.command()
def price(
    connector: str = typer.Argument(..., help="Connector name (must be in the session's markets)."),
    pair: str = typer.Argument(..., help="Trading pair, e.g. ETH-USD."),
    timeout: float = typer.Option(15.0, "--timeout", help="Seconds to wait for the engine."),
    as_json: bool = json_option(),
) -> None:
    """Current mid price from the running engine's market data provider."""
    result = _submit({"op": "price", "connector": connector, "pair": pair}, timeout)
    emit(result, render_kv(result, title="price"), as_json)


def _snapshot_executors() -> list:
    _request_fresh_snapshot()
    snapshot = bot.read_status() or {}
    executors = snapshot.get("executors") or {}
    rows = []
    for controller_id, infos in executors.items():
        for info in infos:
            row = dict(info)
            row.setdefault("controller_id", controller_id)
            rows.append(row)
    return rows


_LIST_COLUMNS = ["id", "type", "controller_id", "trading_pair", "side", "status",
                 "is_active", "is_trading", "net_pnl_quote", "filled_amount_quote"]


def _table_row(info: dict) -> dict:
    config = info.get("config") or {}
    return {
        "id": info.get("id"),
        "type": info.get("type"),
        "controller_id": info.get("controller_id"),
        "trading_pair": config.get("trading_pair"),
        "side": config.get("side"),
        "status": info.get("status"),
        "is_active": info.get("is_active"),
        "is_trading": info.get("is_trading"),
        "net_pnl_quote": info.get("net_pnl_quote"),
        "filled_amount_quote": info.get("filled_amount_quote"),
    }


@app.command("list")
def list_(
    as_json: bool = json_option(),
) -> None:
    """Executors on the running engine (active + recently closed), from a fresh snapshot."""
    if not bot.exists():
        # Like `hbot status`: an empty answer, not an error.
        emit({"running": False, "executors": []}, "No bot has been started.", as_json)
        return
    if not bot.running():
        emit({"running": False, "executors": []}, "The bot is not running.", as_json)
        return
    rows = _snapshot_executors()
    record = {"running": True, "count": len(rows), "executors": rows}
    emit(record,
         render_table([_table_row(r) for r in rows], columns=_LIST_COLUMNS, title="executors")
         if rows else "No executors.",
         as_json)


@app.command()
def status(
    executor_id: str = typer.Argument(..., help="The executor id."),
    as_json: bool = json_option(),
) -> None:
    """One executor's full info (config, pnl, custom_info) — live snapshot, else the stored record."""
    if bot.exists() and bot.running():
        for row in _snapshot_executors():
            if row.get("id") == executor_id:
                emit(row, render_kv(_table_row(row), title=executor_id), as_json)
                return
    from hummingbot.cli.data import get_executor_records
    db_path = bot.resolve_db_path()
    if db_path:
        for row in get_executor_records(db_path, executor_id=executor_id):
            emit(row, render_kv(_table_row(row), title=executor_id), as_json)
            return
    fail(f"no executor {executor_id!r} on the running engine or in the trades DB",
         ExitCode.NOT_FOUND)
