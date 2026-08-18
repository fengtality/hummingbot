"""``hbot trades`` — recorded fills as data rows (the harness ingestion feed).

Reads the bot's trades sqlite DB out-of-process (no running engine required).
Row shape is stable and quote-oriented: ``ts`` is unix **seconds**, ``fee`` is
the recorded fee JSON (``flat_fees`` list + ``percent``), ``fee_in_quote`` the
recorded quote-denominated fee when present.
"""
from typing import Optional

import typer

from hummingbot.cli import bot
from hummingbot.cli.commands._common import resolve_db_for_command
from hummingbot.cli.data import get_trades
from hummingbot.cli.output import emit, json_option, render_table

_COLUMNS = ["ts", "market", "pair", "side", "price", "amount", "position", "trade_id"]


def _row(t) -> dict:
    fee = t.trade_fee if isinstance(t.trade_fee, dict) else {}
    return {
        "ts": float(t.timestamp) / 1e3,
        "market": t.market,
        "pair": t.symbol,
        "base_asset": t.base_asset,
        "quote_asset": t.quote_asset,
        "side": t.trade_type,
        "order_type": t.order_type,
        "price": float(t.price),
        "amount": float(t.amount),
        "leverage": t.leverage,
        "fee": fee,
        "fee_in_quote": float(t.trade_fee_in_quote) if t.trade_fee_in_quote is not None else None,
        "trade_id": t.exchange_trade_id,
        "order_id": t.order_id,
        "position": t.position,
    }


def trades(
    name: Optional[str] = typer.Argument(
        None, help="A past bot's name (defaults to the current bot)."),
    since: Optional[float] = typer.Option(
        None, "--since", help="Only fills at/after this unix time (seconds, inclusive)."),
    limit: Optional[int] = typer.Option(None, "--limit", help="At most this many rows (newest kept)."),
    as_json: bool = json_option(),
) -> None:
    """Recorded fills, oldest first — the machine-readable feed behind ``hbot history``."""
    if name is None and bot.exists() and bot.resolve_db_path() is None:
        # A bot with no DB yet has no fills: an empty feed, not an error.
        emit({"count": 0, "running": bot.running(), "trades": []}, "No trades.", as_json)
        return
    db_path, config_filter, running = resolve_db_for_command(name)
    rows = [_row(t) for t in get_trades(
        str(db_path), config_file_path=config_filter, since_s=since, limit=limit)]
    record = {"count": len(rows), "running": running, "trades": rows}
    emit(record,
         render_table([{k: r[k] for k in _COLUMNS} for r in rows],
                      columns=_COLUMNS, title="trades") if rows else "No trades.",
         as_json)
