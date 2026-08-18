"""Tick-context improvements from the hagent-bench framework audit:

- [LAST TICK ERROR] — a failed/timed-out tick is fed into the next tick's
  prompt instead of starting it blind.
- prompt-size telemetry on tick_started (bench Track C prerequisite).
- decision-line grounding — framework-authored mutation facts ride the
  model's own cross-tick narrative.
- DirectRunner tool-round budget — the API-key path can't loop unbounded.
"""

import asyncio
from types import SimpleNamespace

import pytest

# -- prompt suffix: [LAST TICK ERROR] -----------------------------------------


def test_suffix_carries_last_error_only_when_set():
    from hagent.agents.prompts import build_tick_prompt_suffix

    clean = build_tick_prompt_suffix({}, "", "", "", {}, tick_number=2)
    assert "[LAST TICK ERROR" not in clean

    hurt = build_tick_prompt_suffix(
        {}, "", "", "", {}, tick_number=2, last_error="422: coin field required"
    )
    assert "[LAST TICK ERROR — recover, don't repeat]" in hurt
    assert "422: coin field required" in hurt


# -- engine: error bookkeeping + telemetry + grounded decisions ----------------


def _make_engine(tmp_path, monkeypatch):
    from hagent.agents import agent as agent_module
    from hagent.agents.agent import Agent
    from hagent.agents.engine import TickEngine
    from hagent.agents.runstore import RunStore, set_run_store

    root = tmp_path / "agents"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(agent_module, "_DATA_ROOT", root)
    set_run_store(RunStore(root=root))
    agent = Agent(slug="acme", name="Acme", agent_key="claude-code")
    agent.agent_dir.mkdir(parents=True, exist_ok=True)
    return TickEngine(agent=agent, config={})


def _run_result(text="held", tool_calls=None, timed_out=False):
    from hagent.agents.run import RunResult

    return RunResult(text=text, tool_calls=tool_calls or [], timed_out=timed_out)


def test_failed_tick_error_reaches_next_prompt(tmp_path, monkeypatch):
    from hagent.agents import engine as engine_mod

    engine = _make_engine(tmp_path, monkeypatch)

    async def boom(*a, **kw):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(engine_mod, "run_agent", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(engine._tick())
    # The loop's exception handler owns this assignment in production.
    engine._last_error = "provider exploded"

    seen = {}

    async def ok(agent, prompt, **kw):
        seen["prompt"] = prompt
        return _run_result()

    monkeypatch.setattr(engine_mod, "run_agent", ok)
    asyncio.run(engine._tick())
    assert "[LAST TICK ERROR — recover, don't repeat]" in seen["prompt"]
    assert "provider exploded" in seen["prompt"]
    # A clean tick clears the slate.
    assert engine._last_error == ""

    asyncio.run(engine._tick())
    assert "[LAST TICK ERROR" not in seen["prompt"]


def test_timeout_recorded_for_next_tick(tmp_path, monkeypatch):
    from hagent.agents import engine as engine_mod

    engine = _make_engine(tmp_path, monkeypatch)

    async def slow(agent, prompt, **kw):
        return _run_result(text="partial", timed_out=True)

    monkeypatch.setattr(engine_mod, "run_agent", slow)
    asyncio.run(engine._tick())
    assert "timed out" in engine._last_error


def test_tick_started_carries_prompt_size(tmp_path, monkeypatch):
    from hagent.agents import engine as engine_mod

    engine = _make_engine(tmp_path, monkeypatch)
    events = []
    real_emit = engine._emit
    monkeypatch.setattr(
        engine,
        "_emit",
        lambda kind, payload, **kw: (events.append((kind, payload)), real_emit(kind, payload, **kw))[1],
    )

    async def ok(agent, prompt, **kw):
        return _run_result()

    monkeypatch.setattr(engine_mod, "run_agent", ok)
    asyncio.run(engine._tick())
    started = dict(events)["tick_started"]
    assert started["prompt_chars"] > started["prompt_prefix_chars"] > 0


def test_decision_line_grounded_in_tool_facts(tmp_path, monkeypatch):
    from hagent.agents import engine as engine_mod

    engine = _make_engine(tmp_path, monkeypatch)

    create_call = {
        "name": "mcp__hagent__place_order",
        "status": "completed",
        "input": {"venue": "hyperliquid", "pair": "ETH-USD", "side": "buy",
                  "notional_quote": 100, "instrument": "perp"},
        "output": {"id": "0xabc"},
    }

    async def fabricator(agent, prompt, **kw):
        return _run_result(text="Deployed a grid on SOL and it is live.")

    monkeypatch.setattr(engine_mod, "run_agent", fabricator)
    asyncio.run(engine._tick())
    assert engine._decisions[-1].endswith("[no mutations]")

    async def creator(agent, prompt, **kw):
        return _run_result(text="Opened a long.", tool_calls=[create_call])

    monkeypatch.setattr(engine_mod, "run_agent", creator)
    asyncio.run(engine._tick())
    assert engine._decisions[-1].endswith("[1 order placed]")


def test_mutation_note_counts_failures():
    from hagent.agents.engine import _mutation_note

    calls = [
        {
            "name": "place_order",
            "status": "completed",
            "input": {"pair": "ETH-USD"},
            "output": {"error": "422: validation"},
        },
        {
            "name": "cancel_order",
            "status": "completed",
            "input": {"id": "0xe1"},
            "output": {"cancelled": True},
        },
        {"name": "manage_routines", "input": {"action": "run"}},
    ]
    assert _mutation_note(calls) == "[1 cancel, 1 failed]"
    assert _mutation_note([]) == "[no mutations]"


# -- DirectRunner: tool-round budget -------------------------------------------


def test_direct_runner_tool_round_budget(monkeypatch):
    from hagent.acp.client import PromptDone, TextChunk
    from hagent.providers.registry import Provider
    from hagent.providers.runner import DirectRunner

    monkeypatch.setenv("HAGENT_MAX_TOOL_ROUNDS", "3")
    provider = Provider(
        name="fake", base_url="http://x", key_env="X", api_mode="chat_completions"
    )
    runner = DirectRunner(provider, "fake-model")

    async def endless_stream(self):
        yield (
            "done",
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "1", "function": {"name": "t", "arguments": "{}"}}
                ],
            },
            "tool_calls",
        )

    async def swallow_dispatch(self, tc):
        return
        yield  # pragma: no cover — makes this an async generator

    monkeypatch.setattr(DirectRunner, "_stream_completion", endless_stream)
    monkeypatch.setattr(DirectRunner, "_dispatch_tool", swallow_dispatch)

    async def collect():
        return [e async for e in runner.prompt_stream("go")]

    events = asyncio.run(collect())
    done = [e for e in events if isinstance(e, PromptDone)]
    assert done and done[0].stop_reason == "max_tool_rounds"
    notes = [e.text for e in events if isinstance(e, TextChunk)]
    assert any("tool-round budget" in n for n in notes)
