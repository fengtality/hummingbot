"""Read-only access to a bot's trades sqlite DB, independent of any running process."""
import time
from typing import List, Optional

from sqlalchemy import create_engine
from sqlalchemy.orm import joinedload, sessionmaker

from hummingbot.model import get_declarative_base
from hummingbot.model.trade_fill import TradeFill


def get_trades(db_path: str,
               *,
               config_file_path: Optional[str] = None,
               days: Optional[float] = None,
               since_s: Optional[float] = None,
               limit: Optional[int] = None) -> List[TradeFill]:
    """Return TradeFill rows (ascending by timestamp), detached from the session."""
    get_declarative_base()  # register every model so the TradeFill -> Order mapper resolves
    engine = create_engine(f"sqlite:///{db_path}")
    session = sessionmaker(bind=engine)()
    try:
        # Eager-load the related Order so consumers (e.g. TradeFill.to_pandas, which reads
        # order.creation_timestamp) work after the rows are detached from the session.
        query = session.query(TradeFill).options(joinedload(TradeFill.order))
        if config_file_path:
            query = query.filter(TradeFill.config_file_path.like(f"%{config_file_path}%"))
        if days:
            start_ms = int((time.time() - days * 86400) * 1e3)
            query = query.filter(TradeFill.timestamp >= start_ms)
        if since_s is not None:
            query = query.filter(TradeFill.timestamp >= int(since_s * 1e3))
        query = query.order_by(TradeFill.timestamp.desc())
        if limit:
            query = query.limit(limit)
        trades = query.all()
        session.expunge_all()
        return list(reversed(trades))
    finally:
        session.close()
        engine.dispose()


def get_executor_records(db_path: str,
                         *,
                         executor_id: Optional[str] = None,
                         controller_id: Optional[str] = None,
                         limit: Optional[int] = None) -> List[dict]:
    """Stored executor rows (closed/persisted ones — live executors are in the
    engine's status snapshot, not the DB), newest first, as plain dicts."""
    from hummingbot.model.executors import Executors

    get_declarative_base()
    engine = create_engine(f"sqlite:///{db_path}")
    session = sessionmaker(bind=engine)()
    try:
        query = session.query(Executors)
        if executor_id:
            query = query.filter(Executors.id == executor_id)
        if controller_id:
            query = query.filter(Executors.controller_id == controller_id)
        query = query.order_by(Executors.timestamp.desc())
        if limit:
            query = query.limit(limit)
        rows = []
        for e in query.all():
            rows.append({
                "id": e.id,
                "timestamp": e.timestamp,
                "type": e.type,
                "status": e.status,
                "close_type": e.close_type,
                "close_timestamp": e.close_timestamp,
                "config": e.config,
                "net_pnl_pct": float(e.net_pnl_pct) if e.net_pnl_pct is not None else None,
                "net_pnl_quote": float(e.net_pnl_quote) if e.net_pnl_quote is not None else None,
                "cum_fees_quote": float(e.cum_fees_quote) if e.cum_fees_quote is not None else None,
                "filled_amount_quote": (float(e.filled_amount_quote)
                                        if e.filled_amount_quote is not None else None),
                "is_active": bool(e.is_active),
                "is_trading": bool(e.is_trading),
                "custom_info": e.custom_info,
                "controller_id": e.controller_id,
            })
        return rows
    finally:
        session.close()
        engine.dispose()
