"""Confirmation registry + tool-call summary formatting.

Relocated from ``handlers/agents/confirmation.py`` (simplification plan §5.1):
the transport-agnostic half of the human-approval flow — an in-process
registry of pending confirmation futures plus the human-readable summary a
confirmation prompt renders. A transport (the web chat's WS renderer)
registers itself against this registry and imports the formatter directly.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)

# Pending confirmation futures: request_id -> Future
_pending: dict[str, asyncio.Future] = {}

CONFIRMATION_TIMEOUT = 120  # seconds

# Injected human-confirmation transport: async (chat_id, tool_call, options) ->
# permission outcome dict. A transport (e.g. the web chat) registers its
# renderer at startup; without a registered transport, human_gate FAILS CLOSED
# (deny_gate) — never auto-approve.
_transport = None


def set_confirmation_transport(fn) -> None:
    """Register the transport ``human_gate`` routes confirmations through."""
    global _transport
    _transport = fn


def get_confirmation_transport():
    return _transport


def register_confirmation(request_id: str) -> asyncio.Future:
    """Create and register the Future a confirmation transport will await."""
    future: asyncio.Future = asyncio.get_event_loop().create_future()
    _pending[request_id] = future
    return future


def discard_confirmation(request_id: str) -> None:
    """Drop a pending confirmation (timeout / cleanup)."""
    _pending.pop(request_id, None)


def resolve_confirmation(request_id: str, approved: bool) -> bool:
    """Called from a UI callback when the user approves/rejects.

    Returns True if the request was found and resolved.
    """
    future = _pending.get(request_id)
    if future and not future.done():
        future.set_result(approved)
        return True
    return False


def _format_tool_summary(tool_call: dict[str, Any]) -> str:
    """Format a tool call into a human-readable summary for the confirmation message."""
    from hagent.agents.gating import tool_call_input, tool_call_name

    tool_name = tool_call_name(tool_call) or "Unknown"
    input_data = tool_call_input(tool_call) or {}

    if tool_name in ("place_order", "swap"):
        intent = input_data.get("intent") or input_data
        pair = intent.get("pair") or (
            f"{intent.get('base_token', '?')}-{intent.get('quote_token', '?')}"
            if intent.get("base_token")
            else "?"
        )
        side = intent.get("side", "?")
        notional = intent.get("notional_quote") or intent.get("amount") or "?"
        return f"{tool_name}: {side} {pair} (~{notional} quote)"
    if tool_name == "cancel_order":
        order_id = str(input_data.get("id") or "?")
        return f"Cancel order {order_id[:12]}..."

    # Generic fallback
    return tool_name
