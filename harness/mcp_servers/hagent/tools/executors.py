"""manage_executors — the full hummingbot executor catalog over the session
engine (harness-architecture §3.2).

`place_order`/`swap` cover the common one-off shapes; this tool exposes the
rest (grid, twap, dca, xemm, arbitrage, lp) plus session-engine management.
Everything shells to the hbot CLI; hagent holds no execution state.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from mcp_servers.hagent.settings import settings


def _paper() -> bool:
    return settings.execution_mode == "paper"


async def manage_executors(
    action: str,
    executor_id: str = "",
    config: Optional[dict] = None,
    keep_position: bool = False,
    markets: str = "",
    connector: str = "",
    pair: str = "",
) -> dict | list:
    from hagent.bots.session import ensure_session, restart_session, session_hbot, stop_session

    def _work() -> Any:
        hbot = session_hbot(paper=_paper())
        if action == "list":
            return hbot.executors()
        if action == "status":
            if not executor_id:
                return {"error": "status needs executor_id"}
            return hbot.executor_status(executor_id)
        if action == "stop":
            if not executor_id:
                return {"error": "stop needs executor_id"}
            return hbot.stop_executor(executor_id, keep_position=keep_position)
        if action == "spawn":
            if not isinstance(config, dict) or not config.get("type"):
                return {"error": "spawn needs a config dict with a 'type' "
                                 "(order_executor | position_executor | grid_executor | "
                                 "twap_executor | dca_executor | xemm_executor | "
                                 "arbitrage_executor | lp_executor)"}
            market = ""
            if config.get("connector_name") and config.get("trading_pair"):
                market = f"{config['connector_name']}.{config['trading_pair']}"
            if market:
                ensure_session(market, paper=_paper(), hbot=hbot)
            result = hbot.spawn_executor(config)
            return {"id": result.get("executor_id"), **result}
        if action == "price":
            if not connector or not pair:
                return {"error": "price needs connector and pair"}
            return hbot.price(connector, pair)
        if action == "session_status":
            return hbot.status()
        if action == "session_restart":
            if not markets:
                return {"error": "session_restart needs markets, e.g. "
                                 "'hyperliquid_perpetual.ETH-USD,BTC-USD'"}
            return restart_session(markets, paper=_paper())
        if action == "session_stop":
            return stop_session(paper=_paper())
        return {"error": f"unknown action {action!r} (list | status | stop | spawn | "
                         "price | session_status | session_restart | session_stop)"}

    try:
        return await asyncio.to_thread(_work)
    except Exception as e:
        return {"error": str(e)}
