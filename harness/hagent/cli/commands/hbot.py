"""``hagent hbot`` — locate the hbot install the bot lane runs on.

The embedded-connector path (wheel build + ``hb:`` venues) is gone (§3.1):
hummingbot is an **engine hagent supervises through the hbot CLI**, never a
library in hagent's venv. The install is THIS repo — the harness lives at
``<hummingbot>/harness`` — resolved by ``hagent.bots.hbot.resolve_install``
(``HAGENT_HUMMINGBOT_REPO`` overrides). All this command does is report it.
"""

from __future__ import annotations

import os

from hagent.cli.output import emit, json_option, render_kv


def hbot(as_json: bool = json_option()) -> None:
    """Show the resolved hummingbot install (the bot lane's engine)."""
    from hagent.bots.hbot import resolve_install

    try:
        repo = resolve_install()
        record = {
            "install": str(repo),
            "resolved_from": (
                "HAGENT_HUMMINGBOT_REPO"
                if os.environ.get("HAGENT_HUMMINGBOT_REPO")
                else "harness repo root"
            ),
            "hint": None,
        }
    except Exception as e:
        record = {"install": None, "resolved_from": None, "hint": str(e)}
    emit(record, render_kv(record, title="hbot"), as_json)
