"""Permission policies — the explicit lattice every agent run picks from.

The one axis that genuinely differs between run kinds is *who approves
mutations* (refactor-02 §4.1). Instead of three hardwired callbacks::

    human_gate(chat_id)      strictest — every dangerous call goes to the user
                             for Approve/Reject (interactive chat sessions)
    risk_gate(limits, state) ONE shared policy — auto-approve within caps, block
                             breaches. The caller picks the state seed:
                             journal-derived for ticks, zero when the caps
                             act as a fresh per-run budget (consults,
                             dry-runs)
    AUTO                     loosest — permission_callback=None, the client
                             auto-approves everything (serverless specialists)

A policy is either ``None`` (AUTO) or an async ``callback(tool_call, options)``
compatible with ACPClient/PydanticAIClient ``permission_callback``.
"""

from __future__ import annotations

import functools
import logging

from .risk import RiskEngine, RiskLimits, RiskState, risk_gate as _risk_gate_callback

log = logging.getLogger(__name__)

# The loosest policy: no callback — the client auto-approves every tool call.
AUTO = None


def deny_gate(reason: str):
    """Fail-closed policy: safe tools auto-approve, dangerous tools cancel.

    The fallback when a human gate cannot reach a human. Returning ``None``
    here would be catastrophic — a ``None`` permission callback means the
    client AUTO-APPROVES everything (that is exactly how AUTO works), so a
    failed gate must deny, loudly, never downgrade.
    """
    from hagent.agents.gating import is_dangerous_tool_call, tool_call_name

    async def callback(tool_call: dict, options: list[dict]) -> dict:
        if is_dangerous_tool_call(tool_call):
            log.warning(
                "deny_gate cancelled %s: %s",
                tool_call_name(tool_call) or "tool call",
                reason,
            )
            return {"outcome": {"outcome": "cancelled"}}
        for opt in options:
            if opt.get("kind") in ("allow_once", "allow_always"):
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
        if options:
            return {
                "outcome": {"outcome": "selected", "optionId": options[0]["optionId"]}
            }
        return {"outcome": {"outcome": "cancelled"}}

    return callback


def human_gate(chat_id: int):
    """Route dangerous-tool confirmations to a human in an interactive chat.

    Uses the confirmation transport the UI layer registered at startup
    (the web chat's Approve/Reject); with no transport or no usable
    ``chat_id`` it FAILS CLOSED via :func:`deny_gate` — never ``None``
    (which would silently become full auto-approve).
    """
    if not chat_id:
        return deny_gate("no chat to confirm in (chat_id=0); mutations are denied")
    try:
        from hagent.agents.confirmation import get_confirmation_transport

        transport = get_confirmation_transport()
        if transport is not None:
            return functools.partial(transport, chat_id)
    except Exception:
        log.exception("Could not build human_gate callback")
    return deny_gate("no confirmation transport registered; mutations denied")


def scope_gate(policy, allowed_tools):
    """Enforce an agent's declared tool scope for system MUTATIONS and for
    TRADING mutations, over any underlying policy.

    ACP agents receive the full Hagent MCP surface — so agent/routine/skill
    *mutation* tools AND the trading tools (place_order/cancel_order/swap)
    are reachable even when never declared (#8). This wrapper denies a
    system-mutation call whose tool is not in ``allowed_tools``, and denies
    trading mutations for agents that never declared a trading tool — an
    agent without one has ``can_trade=False`` and therefore no enforced
    risk baseline, so letting it trade would be uncapped (the contrarian's
    unbaselined $30 entry). Everything else defers to ``policy`` (or
    auto-approves when ``policy`` is AUTO/None). An EMPTY allowlist means
    UNRESTRICTED, so the policy is returned unwrapped.
    """
    if not allowed_tools:
        return policy

    from hagent.agents.gating import is_dangerous_tool_call, system_mutation_tool, tool_call_name

    allowed_short = {t.rsplit("__", 1)[-1] for t in allowed_tools}

    def _auto_select(options: list[dict]) -> dict:
        for opt in options:
            if opt.get("kind") in ("allow_once", "allow_always"):
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
        if options:
            return {
                "outcome": {"outcome": "selected", "optionId": options[0]["optionId"]}
            }
        return {"outcome": {"outcome": "cancelled"}}

    async def callback(tool_call: dict, options: list[dict]) -> dict:
        mutated = system_mutation_tool(tool_call)
        if mutated is not None and mutated not in allowed_short:
            log.warning(
                "scope_gate denied undeclared system-mutation tool %s (allowed: %s)",
                mutated,
                sorted(allowed_short),
            )
            return {"outcome": {"outcome": "cancelled"}}
        short = tool_call_name(tool_call).rsplit("__", 1)[-1]
        from hagent.agents.gating import TRADING_MUTATION_TOOLS

        if (
            short in TRADING_MUTATION_TOOLS
            and short not in allowed_short
            and is_dangerous_tool_call(tool_call)
        ):
            log.warning(
                "scope_gate denied trading mutation: agent never declared "
                "%s (allowed: %s)",
                short,
                sorted(allowed_short),
            )
            return {"outcome": {"outcome": "cancelled"}}
        if policy is None:  # AUTO underlying — approve non-mutations
            return _auto_select(options)
        return await policy(tool_call, options)

    return callback


def risk_gate(
    limits: RiskLimits | dict,
    state: RiskState | None = None,
    dry_run: bool = False,
):
    """Auto-approve within risk caps; block breaches (the shared trading policy).

    ``limits`` may be a ``RiskLimits`` or a raw dict (per-call overrides, AGENT.md
    baselines). ``state`` defaults to a zero seed — a fresh per-run budget;
    ticks pass their journal-derived state.
    """
    if isinstance(limits, dict):
        limits = RiskLimits.from_dict(limits)
    return _risk_gate_callback(
        RiskEngine(limits), state or RiskState(), dry_run=dry_run
    )
