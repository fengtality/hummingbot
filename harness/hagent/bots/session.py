"""The resident session engine — one-off executors without a strategy.

The session engine (``hbot executor session``) is a headless hummingbot
engine running connectors + the executor orchestrator and no controllers. It
lives in its own instance prefix (``data/hbot/session`` — or
``session-paper`` when paper) so it can run beside the agent's strategy bot,
which occupies the install's main slot.

Attended one-off orders (place_order / swap MCP verbs) spawn executors here.
The engine is started lazily on first use with exactly the markets the order
needs; adding a market later requires a session restart (surfaced as a clear
error — never done implicitly while executors may be active).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from hagent.bots.hbot import NOT_FOUND, NOT_RUNNING, Hbot, HbotError


def _data_root() -> Path:
    override = os.environ.get("HAGENT_DATA_ROOT")
    return (
        Path(override) if override else Path(__file__).resolve().parent.parent.parent / "data"
    )


def session_prefix(*, paper: bool = False) -> Path:
    """The session engine's instance dir — data/logs isolated, credentials
    shared: connector keys and the keystore password verification are
    symlinked from the repo's own ``conf/`` (``hbot connect`` is the ONE
    place credentials are managed; hagent injects nothing)."""
    from hagent.bots.hbot import resolve_install

    name = "session-paper" if paper else "session"
    prefix = _data_root() / "hbot" / name
    conf = prefix / "conf"
    for sub in ("scripts", "controllers", "strategies"):
        (conf / sub).mkdir(parents=True, exist_ok=True)
    main_conf = resolve_install() / "conf"
    for item in ("connectors", "conf_client.yml", ".password_verification"):
        target, link = main_conf / item, conf / item
        if target.exists() and not (link.exists() or link.is_symlink()):
            link.symlink_to(target)
    return prefix


def session_hbot(*, paper: bool = False) -> Hbot:
    return Hbot(prefix=str(session_prefix(paper=paper)))


def _running(hbot: Hbot) -> bool:
    try:
        return bool(hbot.status().get("running"))
    except HbotError:
        return False


def ensure_session(market: str, *, paper: bool = False,
                   hbot: Optional[Hbot] = None) -> Hbot:
    """The session engine for this mode, started if nothing is running.

    ``market`` is one ``connector.PAIR`` spec — what the pending order needs.
    A session already running keeps its own markets; if it lacks this one the
    subsequent spawn fails with the engine's clear restart message.
    """
    hbot = hbot or session_hbot(paper=paper)
    if not _running(hbot):
        hbot.session(markets=market, paper=paper, replace=True)
    return hbot


def stop_session(*, paper: bool = False, force: bool = False) -> dict:
    hbot = session_hbot(paper=paper)
    return hbot.stop(force=force)


def restart_session(markets: str, *, paper: bool = False) -> dict:
    """Restart the session engine with an explicit markets spec (the way to
    widen coverage; stops any executors currently attached first)."""
    hbot = session_hbot(paper=paper)
    return hbot.session(markets=markets, paper=paper, replace=True)


def connector_for(venue: str, instrument: str) -> str:
    """Map the tool-facing (venue, instrument) pair to a connector name.

    Connector names are the only venue vocabulary (harness-architecture
    §3.1); ``venue`` may already BE a connector name and passes through.
    The one convenience: perp instruments on a spot-named venue get the
    ``_perpetual`` suffix.
    """
    venue = (venue or "").strip()
    if not venue:
        raise ValueError("venue (connector name) is required")
    if venue in ("solana", "polymarket"):
        raise ValueError(
            f"venue {venue!r} left scope with the direct lane — no hummingbot "
            "connector exists for it (harness-architecture §1)")
    if instrument in ("perp", "perpetual") and not venue.endswith("_perpetual"):
        return f"{venue}_perpetual"
    return venue


__all__ = [
    "connector_for", "ensure_session", "restart_session", "session_hbot",
    "session_prefix", "stop_session", "NOT_FOUND", "NOT_RUNNING",
]
