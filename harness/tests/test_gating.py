"""Tool-call classification across producer shapes (§9.5.4 regression).

Three dict shapes reach the gates: the web chat's ``tool``/``input``, the raw
ACP permission payload's ``title``/``rawInput``, and the engine's folded
stream dict's ``name``/``input``. Reading only one shape made the audit
``mutating`` flag permanently False and the risk gate a no-op for MCP-named
trading calls.
"""

from hagent.agents.gating import is_dangerous_tool_call, tool_call_input, tool_call_name


def test_name_resolution_across_shapes():
    assert tool_call_name({"tool": "place_order"}) == "place_order"
    assert tool_call_name({"title": "mcp__hagent__place_order"}) == "place_order"
    assert tool_call_name({"name": "mcp__hagent__place_order"}) == "place_order"
    assert tool_call_name({}) == ""


def test_input_resolution_across_shapes():
    assert tool_call_input({"rawInput": {"id": "x"}}) == {"id": "x"}
    assert tool_call_input({"input": {"id": "y"}}) == {"id": "y"}
    assert tool_call_input({}) is None
    assert tool_call_input({"input": "not-a-dict"}) is None


def test_trading_mutations_are_exactly_the_dangerous_tools():
    """The whole tool is the mutation: place_order/cancel_order/swap and
    nothing else."""
    for tool in ("place_order", "cancel_order", "swap"):
        assert is_dangerous_tool_call({"name": f"mcp__hagent__{tool}", "input": {}})
    for tool in ("open_orders", "positions", "trades", "manage_routines"):
        assert not is_dangerous_tool_call(
            {"name": f"mcp__hagent__{tool}", "input": {}}
        )


def test_folded_stream_place_is_dangerous():
    # The engine's audit shape — run 4 logged mutating: False for creates.
    assert is_dangerous_tool_call(
        {"name": "mcp__hagent__place_order", "input": {"intent": {"side": "buy"}}}
    )


def test_acp_permission_cancel_is_dangerous():
    assert is_dangerous_tool_call(
        {"title": "mcp__hagent__cancel_order", "rawInput": {"id": "x"}}
    )


def test_read_only_tools_are_safe():
    assert not is_dangerous_tool_call(
        {"name": "mcp__hagent__open_orders", "input": {}}
    )
    assert not is_dangerous_tool_call(
        {"name": "mcp__hagent__record_learning", "input": {"text": "x"}}
    )


def test_missing_arguments_fail_toward_dangerous():
    # Arguments unavailable → the gate must check, never auto-approve.
    assert is_dangerous_tool_call({"name": "mcp__hagent__place_order"})
    assert is_dangerous_tool_call({"title": "mcp__hagent__swap"})
