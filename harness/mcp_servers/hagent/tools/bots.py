"""Bot-lane MCP tools (§ phase 3): supervise ONE hummingbot engine.

Thin wrappers over :mod:`hagent.bots.supervisor` — the hbot CLI subprocess
runs in a worker thread so the server loop never blocks on an engine
spawn. ``update_bot_config`` is the ONLY config-change surface (§3.6):
live-applying fields roll the run; anything else is refused and the agent
stops the bot and deploys fresh.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional


async def deploy_bot(
    agent: str, config: str, sets: Optional[dict[str, Any]] = None
) -> dict:
    from hagent.bots import supervisor

    return await asyncio.to_thread(supervisor.deploy_bot, agent, config, sets)


async def update_bot_config(agent: str, key: str, value: str) -> dict:
    from hagent.bots import supervisor

    return await asyncio.to_thread(supervisor.update_bot_config, agent, key, value)


async def stop_bot(
    agent: str, reason: str = "stopped", detail: str = "", force: bool = False
) -> dict:
    from hagent.bots import supervisor

    return await asyncio.to_thread(
        supervisor.stop_bot, agent, reason=reason, detail=detail, force=force
    )


async def bot_status(agent: str) -> dict:
    from hagent.bots import supervisor
    from hagent.bots.hbot import Hbot

    def _status() -> dict:
        run = supervisor.current_bot_run(agent)
        status = Hbot().status()
        return {
            "run": run,
            "running": bool(status.get("running")),
            "status": status,
        }

    return await asyncio.to_thread(_status)
