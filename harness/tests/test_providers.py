"""Unit tests for the OpenAI-compatible provider registry."""

import pytest
from hagent.providers import ProviderError, get_provider, list_providers


def test_builtins_present_and_shaped():
    names = {p.name for p in list_providers()}
    assert {"openrouter", "kimi", "deepseek", "groq", "ollama"} <= names
    kimi = get_provider("kimi")
    assert kimi.base_url == "https://api.moonshot.ai/v1"
    assert kimi.key_env == "KIMI_API_KEY"
    assert kimi.api_mode == "chat_completions"
    assert not kimi.keyless


def test_local_providers_are_keyless():
    ollama = get_provider("ollama")
    assert ollama.keyless
    assert ollama.api_key() == ""  # keyless resolves to empty, never raises


def test_unknown_provider_raises():
    with pytest.raises(ProviderError) as exc:
        get_provider("nope")
    assert "unknown model provider" in str(exc.value)


def test_api_key_from_env(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-xyz")
    assert get_provider("deepseek").api_key() == "sk-deepseek-xyz"


def test_api_key_missing_raises_clearly(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    # Point .env lookup at a file with no GROQ key by using a provider whose key
    # is absent from both env and repo .env.
    with pytest.raises(ProviderError) as exc:
        get_provider("groq").api_key()
    assert "GROQ_API_KEY" in str(exc.value)


def test_openrouter_key_flows_through_registry(monkeypatch):
    """The OpenRouter advisor's key resolution delegates to the registry."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    from hagent.openrouter import openrouter_api_key

    assert openrouter_api_key() == "sk-or-test"


def test_direct_runner_rejects_non_chat_completions():
    from hagent.providers import Provider
    from hagent.providers.runner import DirectRunner

    resp_only = Provider("x", "https://x/v1", "X_KEY", "responses")
    with pytest.raises(NotImplementedError):
        DirectRunner(resp_only, "m")


async def _permits(policy, name, args):
    from hagent.providers import get_provider
    from hagent.providers.runner import DirectRunner

    r = DirectRunner(get_provider("ollama"), "m", permission_callback=policy)
    return await r._permitted(name, args)


def test_clean_tool_name_strips_harmony_tokens():
    from hagent.providers.runner import _clean_tool_name, _is_tool_search

    # gpt-oss Harmony leak -> real name recovered
    assert (
        _clean_tool_name("mcp__hagent__manage_executors<|channel|>commentary")
        == "mcp__hagent__manage_executors"
    )
    assert _clean_tool_name("  mcp__hagent__list_agents  ") == "mcp__hagent__list_agents"
    assert _is_tool_search("ToolSearch")
    assert _is_tool_search("mcp__hagent__toolsearch")
    assert not _is_tool_search("mcp__hagent__manage_executors")


def _drain(runner, tc):
    import asyncio

    async def go():
        return [ev async for ev in runner._dispatch_tool(tc)]

    return asyncio.run(go())


def test_dispatch_toolsearch_is_absorbed_not_failed():
    from hagent.acp.client import ToolCallUpdate
    from hagent.providers import get_provider
    from hagent.providers.runner import DirectRunner

    r = DirectRunner(get_provider("ollama"), "m", permission_callback=None)
    evs = _drain(r, {"id": "1", "function": {"name": "ToolSearch", "arguments": "{}"}})
    upd = [e for e in evs if isinstance(e, ToolCallUpdate)][-1]
    assert upd.status == "completed"  # absorbed, not a failed tool call
    assert r._messages[-1]["role"] == "tool"


def test_dispatch_unknown_tool_does_not_keyerror():
    from hagent.acp.client import ToolCallUpdate
    from hagent.providers import get_provider
    from hagent.providers.runner import DirectRunner

    r = DirectRunner(get_provider("ollama"), "m", permission_callback=None)
    # No sessions registered -> unknown tool must degrade gracefully (was KeyError: None)
    evs = _drain(r, {"id": "1", "function": {"name": "bogus__tool", "arguments": "{}"}})
    upd = [e for e in evs if isinstance(e, ToolCallUpdate)][-1]
    assert upd.status == "failed"
    assert "Unknown tool" in (upd.output or "")


def test_direct_runner_permission_bridge_honors_scope_gate():
    """The runner's toolCall shape must flow through gating.py exactly like the
    ACP permission payload — undeclared mutations denied, declared reads allowed."""
    import asyncio

    from hagent.agents.policies import scope_gate

    policy = scope_gate(None, allowed_tools={"list_agents"})

    async def check():
        # undeclared system mutation -> denied
        assert await _permits(policy, "mcp__hagent__create_agent", {"slug": "x"}) is False
        # declared read -> allowed
        assert await _permits(policy, "mcp__hagent__list_agents", {}) is True
        # undeclared trading mutation -> denied
        assert (
            await _permits(
                policy,
                "mcp__hagent__place_order",
                {"intent": {"pair": "ETH-USD", "side": "buy", "notional_quote": 10}},
            )
            is False
        )

    asyncio.run(check())
