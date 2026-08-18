"""Policy lattice guardrails: a human gate that cannot reach a human must
fail CLOSED (deny mutations), never degrade to auto-approve — a None
permission callback IS auto-approve in both clients."""

import asyncio

from hagent.agents import policies

OPTIONS = [{"kind": "allow_once", "optionId": "ok"}]
DANGEROUS = {
    "tool": "place_order",
    "input": {"intent": {"pair": "ETH-USD", "side": "buy", "notional_quote": 10}},
}
SAFE = {"tool": "get_market_data", "input": {}}


def test_human_gate_never_returns_none_without_chat(monkeypatch):
    gate = policies.human_gate(0)  # no chat to confirm in
    assert gate is not None

    async def run():
        denied = await gate(DANGEROUS, OPTIONS)
        allowed = await gate(SAFE, OPTIONS)
        return denied, allowed

    denied, allowed = asyncio.run(run())
    assert denied["outcome"]["outcome"] == "cancelled"
    assert allowed["outcome"]["outcome"] == "selected"


def test_human_gate_fails_closed_without_bot(monkeypatch):
    import hagent.routine_store as rs

    monkeypatch.setattr(
        rs, "get_routine_store", lambda: type("S", (), {"get_bot": lambda self: None})()
    )
    gate = policies.human_gate(12345)
    assert gate is not None  # NOT None — None would auto-approve everything

    async def run():
        return await gate(DANGEROUS, OPTIONS)

    assert asyncio.run(run())["outcome"]["outcome"] == "cancelled"


def test_deny_gate_blocks_all_dangerous_kinds():
    gate = policies.deny_gate("test reason")

    async def run():
        results = []
        for tc in (
            DANGEROUS,
            {"tool": "mcp__hagent__place_order", "input": DANGEROUS["input"]},
            {"tool": "cancel_order", "input": {"id": "x"}},
            {"tool": "swap", "input": {"intent": {"notional_quote": 5}}},
        ):
            results.append(await gate(tc, OPTIONS))
        return results

    for res in asyncio.run(run()):
        assert res["outcome"]["outcome"] == "cancelled"


# -- scope_gate: enforce declared tool scope for system mutations (#8) ----------

CREATE_AGENT = {"tool": "mcp__hagent__create_agent",
                "input": {"name": "x"}}
CREATE_ROUTINE = {"tool": "manage_routines", "input": {"action": "create_routine"}}
RUN_ROUTINE = {"tool": "manage_routines", "input": {"action": "run", "name": "scan"}}
WRITE_MEMORY = {"tool": "manage_memory", "input": {"action": "write"}}


def _auto_approves(call, tools):
    gate = policies.scope_gate(policies.AUTO, tools)
    return asyncio.run(gate(call, OPTIONS))["outcome"]["outcome"] == "selected"


def test_scope_gate_denies_undeclared_agent_mutation():
    # An agent that does not declare create_agent cannot create agents.
    gate = policies.scope_gate(policies.AUTO, ["place_order", "manage_routines"])
    out = asyncio.run(gate(CREATE_AGENT, OPTIONS))
    assert out["outcome"]["outcome"] == "cancelled"


def test_scope_gate_allows_declared_mutation():
    # Declares manage_routines -> a routine mutation is permitted (auto-approved).
    assert _auto_approves(CREATE_ROUTINE, ["manage_routines"])


def test_scope_gate_allows_reads_runs_and_memory():
    tools = ["place_order"]  # narrow scope
    assert _auto_approves(RUN_ROUTINE, tools)     # run is not a mutation
    assert _auto_approves(WRITE_MEMORY, tools)    # own-memory write is not a system mutation
    assert _auto_approves(SAFE, tools)


def test_scope_gate_empty_tools_is_unrestricted():
    # Empty allowlist -> policy returned unwrapped (AUTO).
    assert policies.scope_gate(policies.AUTO, []) is policies.AUTO
    assert policies.scope_gate(policies.AUTO, None) is policies.AUTO


def test_scope_gate_denies_trading_mutation_without_declared_trading_tool():
    """An agent that never declared a trading tool has can_trade=False and
    no enforced risk baseline — its place/cancel/swap calls must be denied
    (the contrarian's unbaselined entry), while read-only trading views
    stay allowed."""
    tools = ["manage_routines", "web_search"]  # no trading tool
    gate = policies.scope_gate(policies.AUTO, tools)
    for call in (
        DANGEROUS,
        {"tool": "cancel_order", "input": {"id": "x"}},
        {"tool": "swap", "input": {"intent": {"notional_quote": 5}}},
    ):
        denied = asyncio.run(gate(call, OPTIONS))
        assert denied["outcome"]["outcome"] == "cancelled"
    listing = {"tool": "open_orders", "input": {}}
    assert _auto_approves(listing, tools)


def test_scope_gate_declared_trading_tool_defers_to_policy():
    # Declared -> the trading call passes scope and hits the underlying policy.
    assert _auto_approves(DANGEROUS, ["place_order"])


def test_scope_gate_defers_nonmutation_to_underlying_policy():
    # Underlying deny_gate cancels dangerous trades; scope_gate must defer to it
    # for non-mutation calls rather than auto-approving them.
    inner = policies.deny_gate("no human")
    gate = policies.scope_gate(inner, ["place_order"])
    denied = asyncio.run(gate(DANGEROUS, OPTIONS))       # declared, but inner denies
    assert denied["outcome"]["outcome"] == "cancelled"
