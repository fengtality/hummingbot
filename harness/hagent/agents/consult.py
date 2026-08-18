"""Run an Agent consult to completion in the main process.

``hagent`` (the coordinator) calls the ``consult`` MCP tool, which calls back
into the main process (where the agent runtime lives) and lands here. We load
the Agent, build its prompt, and drive :func:`hagent.agents.run.run_agent`
under the same ``risk_gate`` policy as every other verb — mutations
auto-approve within the agent's risk caps (a fresh per-consult budget) and
breaches are blocked. Human authorization happens one layer up: the
coordinator confirms a dangerous task with the user BEFORE invoking consult.

A consult is a QUESTION, not a run: the answer returns inline and NOTHING is
persisted — no run id, no event stream, no folder. The ephemeral ULID minted
here only keys the run capability that attributes any order created within
caps to this consult; the ledger remains the financial authority for
anything actually created.
"""

from __future__ import annotations

import logging

from hagent.agents.agent import AgentStore

log = logging.getLogger(__name__)

# Wall-clock budget for one consult; without it a hung backend blocks the
# caller forever.
CONSULT_TIMEOUT_S = 900


async def run_consult(
    slug: str,
    task: str,
    context: str = "",
) -> str:
    """Consult the Agent ``slug`` with ``task`` and return its answer.

    CONSULT is synchronous and risk-gated: mutating tools auto-approve
    within the agent's ``risk_limits`` baseline (seeded as a fresh zero
    budget for this consult) and cap breaches are blocked.
    """
    from hagent.agents.context import build_agent_context
    from hagent.agents.policies import risk_gate
    from hagent.agents.run import run_agent
    from hagent.agents.runstore import new_ulid

    store = AgentStore()
    agent = store.get(slug)
    if agent is None:
        index = store.list_consultable_index()
        available = f"\n\nAvailable agents:\n{index}" if index else ""
        return f"No agent named '{slug}' is available.{available}"

    prompt = build_agent_context(agent, task, context)

    account_ref = None
    if agent.can_trade:
        from hagent.agents.spec import resolve_agent_account

        account_ref = resolve_agent_account(agent)

    # Ephemeral identity: keys the order attribution capability. Never
    # lands on disk.
    consult_id = new_ulid()

    risk_limits = dict(agent.risk_limits or {})
    result = await run_agent(
        agent,
        prompt,
        permission_policy=risk_gate(risk_limits),
        timeout_s=CONSULT_TIMEOUT_S,
        agent_id=consult_id,
        risk_limits=risk_limits or None,
        account_ref=account_ref,
    )

    if result.timed_out:
        return f"(consult timed out after {CONSULT_TIMEOUT_S}s) {result.text}".strip()
    return result.text or "(the agent returned no answer)"
