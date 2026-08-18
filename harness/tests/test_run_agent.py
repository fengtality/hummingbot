"""Unit tests for the run_agent primitive (refactor-02).

One execution core under tick / consult / dry run: event folding into both
views (transcript events + tool_calls), timeout semantics, and client reaping
(incl. the on_client cancellation hook). ACP is the only model runner (§9.3).
"""

import asyncio

import pytest
from hagent.acp.client import PromptDone, TextChunk, ThoughtChunk, ToolCallEvent, ToolCallUpdate
from hagent.agents import run as run_module
from hagent.agents.agent import Agent
from hagent.agents.run import run_agent


class _FakeClient:
    """Scripted client: yields canned events from prompt_stream."""

    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.script = list(type(self)._script)
        type(self).instances.append(self)

    _script: list = []

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True

    async def prompt_stream(self, prompt):
        for ev in self.script:
            if ev == "hang":
                await asyncio.sleep(60)
            else:
                yield ev


@pytest.fixture(autouse=True)
def _wire_fakes(monkeypatch):
    """Stub the client classes and MCP wiring; every test gets a clean slate."""
    _FakeClient.instances = []
    _FakeClient._script = []
    # run_agent builds its client via the factory now; stub that to the fake so
    # the ACP/provider routing is bypassed and prompt_stream is scripted.
    monkeypatch.setattr(
        run_module,
        "build_agent_client",
        lambda agent_key, **kw: _FakeClient(agent_key=agent_key, **kw),
    )

    import hagent.agents.context as shared

    monkeypatch.setattr(shared, "build_mcp_servers_for_session", lambda *a, **k: [])
    yield


def _agent(**kw):
    kw.setdefault("slug", "acme")
    kw.setdefault("name", "Acme")
    kw.setdefault("agent_key", "claude-code")  # ACP path → _FakeClient via ACPClient
    return Agent(**kw)


def test_paper_run_carries_mode_not_a_capability_token(monkeypatch):
    """Paper routing is by execution mode, never a minted token: the MCP
    server routes the same trading verbs to the paper session engine, and
    live authority is verified per-mutation by the control handlers."""
    import hagent.agents.context as shared

    captured = {}

    def capture_mcp(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(shared, "build_mcp_servers_for_session", capture_mcp)
    _FakeClient._script = [PromptDone(stop_reason="end_turn")]

    asyncio.run(
        run_agent(
            _agent(),
            "paper tick",
            permission_policy=None,
            execution_mode="paper",
            agent_id="RUN123",
        )
    )

    assert captured["capability"] is None
    assert captured["execution_mode"] == "paper"
    assert captured["agent_id"] == "RUN123"


def test_run_agent_folds_both_views_and_reaps():
    _FakeClient._script = [
        ThoughtChunk(text="thinking… "),
        ThoughtChunk(text="more"),
        ToolCallEvent(
            tool_call_id="t1",
            title="get_market_data",
            status="in_progress",
            kind="other",
            input={"pair": "SOL-USDC"},
        ),
        ToolCallUpdate(tool_call_id="t1", status="completed", output="ok"),
        TextChunk(text="Answer "),
        TextChunk(text="here."),
        PromptDone(stop_reason="end_turn"),
    ]

    result = asyncio.run(
        run_agent(
            _agent(),
            "do the thing",
            permission_policy=None,
        )
    )

    assert result.text == "Answer here."
    # tool_calls view: one folded call with the final status/output
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0]["status"] == "completed"
    assert result.tool_calls[0]["output"] == "ok"
    # events view: consecutive chunks merged, chronological order kept
    assert [e["type"] for e in result.events] == ["thought", "tool", "text"]
    assert result.events[0]["text"] == "thinking… more"
    assert result.error == ""
    # client always reaped
    client = _FakeClient.instances[0]
    assert client.started and client.stopped


def test_on_tool_call_fires_at_terminal_status_with_streamed_input():
    """MCP arguments stream in on tool_call_update AFTER the create event —
    the audit hook must fire once, at terminal status, with input+output
    present (firing at create recorded `input: {}`)."""
    _FakeClient._script = [
        ToolCallEvent(
            tool_call_id="t1",
            title="mcp__hagent__record_learning",
            status="pending",
            kind="other",
            input=None,  # not yet streamed
        ),
        ToolCallUpdate(tool_call_id="t1", input={"text": "JTO thins after 22:00"}),
        ToolCallUpdate(tool_call_id="t1", status="completed", output="ok"),
        # a second call that never reaches terminal status → flushed at end
        ToolCallEvent(
            tool_call_id="t2", title="slow_tool", status="in_progress", kind="other"
        ),
        PromptDone(stop_reason="end_turn"),
    ]

    persisted: list[dict] = []
    asyncio.run(
        run_agent(
            _agent(),
            "tick",
            permission_policy=None,
            on_tool_call=lambda tc: persisted.append(dict(tc)),
        )
    )

    assert [tc["id"] for tc in persisted] == ["t1", "t2"]
    t1 = persisted[0]
    assert t1["status"] == "completed"
    assert t1["input"] == {"text": "JTO thins after 22:00"}
    assert t1["output"] == "ok"
    t2 = persisted[1]  # flushed as-is, exactly once
    assert t2["status"] == "in_progress"


def test_run_agent_timeout_marks_result_and_reaps():
    _FakeClient._script = [TextChunk(text="partial "), "hang"]

    result = asyncio.run(
        run_agent(
            _agent(),
            "slow task",
            permission_policy=None,
            timeout_s=0,
        )
    )
    assert result.timed_out is True
    assert "Timed out" in result.error
    assert result.text.endswith("(timed out)")
    assert _FakeClient.instances[0].stopped


def test_run_agent_on_client_hook_for_cancellation_backstop():
    _FakeClient._script = [PromptDone(stop_reason="end_turn")]
    seen = []

    asyncio.run(
        run_agent(
            _agent(),
            "x",
            permission_policy=None,
            on_client=seen.append,
        )
    )
    # Hook fires with the live client, then with None after the reap.
    assert seen[0] is _FakeClient.instances[0]
    assert seen[1] is None


def test_model_override_wins_over_agent_default():
    _FakeClient._script = [PromptDone(stop_reason="end_turn")]

    result = asyncio.run(
        run_agent(
            _agent(agent_key="claude-code"),
            "x",
            permission_policy=None,
            model="claude-acp:sonnet",
        )
    )
    assert result.model == "claude-acp:sonnet"


def test_permission_policy_reaches_the_client():
    _FakeClient._script = [PromptDone(stop_reason="end_turn")]

    async def gate(tool_call, options):
        return {"outcome": {"outcome": "cancelled"}}

    asyncio.run(
        run_agent(
            _agent(),
            "x",
            permission_policy=gate,
        )
    )
    assert _FakeClient.instances[0].kwargs["permission_callback"] is gate


def test_run_agent_captures_usage_and_session_cost():
    """The bridge reports per-prompt tokens on PromptDone and running USD
    cost via usage_update events — both land normalized on RunResult.usage."""
    _FakeClient._script = [
        TextChunk(text="ok"),
        PromptDone(
            stop_reason="end_turn",
            usage={
                "inputTokens": 2,
                "outputTokens": 4,
                "cachedReadTokens": 100,
                "cachedWriteTokens": 38601,
                "totalTokens": 38707,
            },
        ),
    ]

    # Even if the bridge reports a USD cost on its last usage_update, runs track
    # TOKENS ONLY — no cost_usd is folded into result.usage.
    _FakeClient.last_usage = {
        "used": 38707,
        "size": 1_000_000,
        "cost": {"amount": 0.2414, "currency": "USD"},
    }
    try:
        result = asyncio.run(run_agent(_agent(), "hi", permission_policy=None))
    finally:
        del _FakeClient.last_usage
    assert result.usage == {
        "input_tokens": 2,
        "output_tokens": 4,
        "cached_read": 100,
        "cached_write": 38601,
        "total": 38707,
    }
    assert "cost_usd" not in result.usage


def test_run_agent_without_usage_reports_empty():
    _FakeClient._script = [TextChunk(text="ok"), PromptDone(stop_reason="end_turn")]
    result = asyncio.run(run_agent(_agent(), "hi", permission_policy=None))
    assert result.usage == {}
