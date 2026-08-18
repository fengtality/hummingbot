"""Emergency shutdown: declared policy → deterministic bot-run winddown.

The floor runs without any LLM: the agent's open bot run is stopped through
the hbot CLI (graceful, then forced), then the run register is re-read and
a run still open is loudly reported. The LLM pass is bounded nuance on top
and can only reduce risk.
"""

from __future__ import annotations

import asyncio

import hagent.agents.agent as agent_mod
import hagent.bots.supervisor as supervisor_mod
import pytest
from hagent.agents import shutdown as shutdown_mod
from hagent.agents.shutdown import (
    DEFAULT_POLICY,
    POLICY_FLATTEN_ALL,
    POLICY_KEEP_ALL,
    ShutdownPolicy,
    _stop_bot_run,
    load_shutdown_policy,
    open_bot_run,
    run_shutdown,
    winddown_slug,
)
from hagent.bots import runlog
from hagent.bots.supervisor import BotLaneError

SLUG = "test-agent"


@pytest.fixture(autouse=True)
def _isolated_agents_root(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_mod, "_DATA_ROOT", tmp_path)
    yield tmp_path


def _open_run(slug=SLUG, run_id="bot-pmm-1"):
    runlog.append(slug, {
        "type": "run_start", "run_id": run_id,
        "artifact_hash": "h", "bot_name": "pmm_bot", "mode": "live",
    })
    return run_id


def _close_run(slug, run_id, reason="shutdown"):
    runlog.append(slug, {"type": "run_stop", "run_id": run_id, "reason": reason})


class _FakeEngine:
    """The slice of TickEngine that run_shutdown touches."""

    def __init__(self, agent_dir, config=None):
        class _Agent:
            pass

        self.agent = _Agent()
        self.agent.slug = SLUG
        self.agent.agent_dir = agent_dir
        self.agent_id = f"{SLUG}-7"
        self.config = config or {"execution_mode": "loop"}
        self.decisions: list[tuple[str, str]] = []
        self.notified: list[str] = []

    def record_decision(self, action, note=""):
        self.decisions.append((action, note))

    async def _notify(self, message):
        self.notified.append(message)


# ---------------------------------------------------------------------------
# Policy parsing + resolution
# ---------------------------------------------------------------------------


def test_policy_parse_and_default():
    p = ShutdownPolicy.from_dict({"on_kill_switch": "flatten_all"})
    assert p.on_kill_switch == POLICY_FLATTEN_ALL
    assert p.cancel_open_orders is True
    bad = ShutdownPolicy.from_dict({"on_kill_switch": "nuke_everything"})
    assert bad.on_kill_switch == DEFAULT_POLICY
    assert ShutdownPolicy.from_dict({}).on_kill_switch == DEFAULT_POLICY


def test_load_policy_walks_agent_then_default(tmp_path):
    agent_dir = tmp_path / "slug"
    agent_dir.mkdir()
    (tmp_path / "_defaults").mkdir()
    (tmp_path / "_defaults" / "shutdown.md").write_text(
        "---\non_kill_switch: keep_all\n---\ndefault body"
    )

    class _Agent:
        pass

    agent = _Agent()
    agent.agent_dir = agent_dir
    policy, body = load_shutdown_policy(agent)
    assert policy.on_kill_switch == POLICY_KEEP_ALL
    assert body == "default body"
    (agent_dir / "shutdown.md").write_text(
        "---\non_kill_switch: flatten_all\ncancel_open_orders: false\n---\nagent body"
    )
    policy, body = load_shutdown_policy(agent)
    assert policy.on_kill_switch == POLICY_FLATTEN_ALL
    assert policy.cancel_open_orders is False
    assert body == "agent body"


def test_load_policy_builtin_default_when_nothing_on_disk(tmp_path):
    class _Agent:
        pass

    agent = _Agent()
    agent.agent_dir = tmp_path / "slug"
    policy, body = load_shutdown_policy(agent)
    assert policy.on_kill_switch == DEFAULT_POLICY
    assert body == ""


# ---------------------------------------------------------------------------
# The deterministic floor: _stop_bot_run
# ---------------------------------------------------------------------------


def test_stop_bot_run_no_open_run_is_clean_noop(monkeypatch):
    def never(*a, **k):
        raise AssertionError("stop_bot must not be called without an open run")

    monkeypatch.setattr(supervisor_mod, "stop_bot", never)
    assert _stop_bot_run(SLUG, "kill switch") == (0, [])


def test_stop_bot_run_graceful_stop(monkeypatch):
    run_id = _open_run()
    calls = []

    def fake_stop(slug, *, reason="stopped", detail="", force=False, hbot=None):
        calls.append((slug, reason, detail, force))
        _close_run(slug, run_id)
        return {"run_id": run_id, "reason": reason}

    monkeypatch.setattr(supervisor_mod, "stop_bot", fake_stop)
    assert _stop_bot_run(SLUG, "risk breach") == (1, [])
    assert calls == [(SLUG, "shutdown", "risk breach", False)]
    assert open_bot_run(SLUG) is None


def test_stop_bot_run_forces_after_graceful_failure(monkeypatch):
    run_id = _open_run()
    calls = []

    def fake_stop(slug, *, reason="stopped", detail="", force=False, hbot=None):
        calls.append(force)
        if not force:
            raise BotLaneError("hbot stop failed (engine wedged); run stays open")
        _close_run(slug, run_id)
        return {"run_id": run_id}

    monkeypatch.setattr(supervisor_mod, "stop_bot", fake_stop)
    stopped, failures = _stop_bot_run(SLUG, "kill switch")
    assert stopped == 1
    assert calls == [False, True]
    assert failures and "forced" in failures[0]
    assert open_bot_run(SLUG) is None


def test_stop_bot_run_reports_double_failure(monkeypatch):
    _open_run()

    def fake_stop(slug, **kw):
        raise BotLaneError("engine wedged; run stays open")

    monkeypatch.setattr(supervisor_mod, "stop_bot", fake_stop)
    stopped, failures = _stop_bot_run(SLUG, "kill switch")
    assert stopped == 0
    assert failures and "forced stop also failed" in failures[0]
    assert open_bot_run(SLUG) is not None  # still visible to the verify step


# ---------------------------------------------------------------------------
# run_shutdown: floor → verify (re-read the register) → report
# ---------------------------------------------------------------------------


def test_run_shutdown_stops_run_and_verifies_closed(tmp_path, monkeypatch):
    run_id = _open_run()

    def fake_stop(slug, *, reason="stopped", detail="", force=False, hbot=None):
        _close_run(slug, run_id)
        return {"run_id": run_id}

    monkeypatch.setattr(supervisor_mod, "stop_bot", fake_stop)
    engine = _FakeEngine(tmp_path / SLUG)
    asyncio.run(run_shutdown(engine, "manual emergency stop"))
    assert [d[0] for d in engine.decisions] == ["shutdown_start", "shutdown_done"]
    done = engine.decisions[-1][1]
    assert "stopped=1" in done and "verify=closed" in done
    assert engine.notified and "✅" in engine.notified[0]


def test_run_shutdown_verify_rereads_register_and_alerts_stranded(
    tmp_path, monkeypatch
):
    """The verify step is a fresh read of the run register, not the stop
    call's return value: a run still open is loudly surfaced."""
    run_id = _open_run()

    def fake_stop(slug, **kw):
        raise BotLaneError("engine wedged; run stays open")

    monkeypatch.setattr(supervisor_mod, "stop_bot", fake_stop)
    engine = _FakeEngine(tmp_path / SLUG)
    asyncio.run(run_shutdown(engine, "risk breach"))
    done = engine.decisions[-1][1]
    assert f"verify=run {run_id} open" in done
    assert engine.notified and "🚨" in engine.notified[0]
    assert run_id in engine.notified[0]
    assert "winddown error" in engine.notified[0]


def test_run_shutdown_paper_has_no_financial_scope(tmp_path, monkeypatch):
    _open_run()

    def never(*a, **k):
        raise AssertionError("paper shutdown must not touch the bot lane")

    monkeypatch.setattr(supervisor_mod, "stop_bot", never)
    engine = _FakeEngine(tmp_path / SLUG, config={"execution_mode": "paper"})
    asyncio.run(run_shutdown(engine, "manual"))
    assert engine.decisions[-1] == ("shutdown_done", "no financial scope (paper)")
    assert engine.notified == []


# ---------------------------------------------------------------------------
# winddown_slug: the engine-less floor
# ---------------------------------------------------------------------------


def _fake_agent(tmp_path):
    class _Agent:
        pass

    agent = _Agent()
    agent.slug = SLUG
    agent.agent_dir = tmp_path / SLUG
    return agent


def test_winddown_slug_unknown_agent_is_loud(monkeypatch):
    monkeypatch.setattr(agent_mod.AgentStore, "get", lambda self, slug: None)
    with pytest.raises(ValueError, match="unknown agent"):
        asyncio.run(winddown_slug("ghost"))


def test_winddown_slug_stops_and_reports(tmp_path, monkeypatch):
    run_id = _open_run()
    monkeypatch.setattr(
        agent_mod.AgentStore, "get", lambda self, slug: _fake_agent(tmp_path)
    )

    def fake_stop(slug, *, reason="stopped", detail="", force=False, hbot=None):
        _close_run(slug, run_id)
        return {"run_id": run_id}

    monkeypatch.setattr(supervisor_mod, "stop_bot", fake_stop)
    out = asyncio.run(winddown_slug(SLUG))
    assert out == {"stopped": 1, "failures": [], "stranded": 0}


def test_winddown_slug_reports_stranded_run(tmp_path, monkeypatch):
    _open_run()
    monkeypatch.setattr(
        agent_mod.AgentStore, "get", lambda self, slug: _fake_agent(tmp_path)
    )

    def fake_stop(slug, **kw):
        raise BotLaneError("engine wedged")

    monkeypatch.setattr(supervisor_mod, "stop_bot", fake_stop)
    out = asyncio.run(winddown_slug(SLUG))
    assert out["stopped"] == 0
    assert out["stranded"] == 1
    assert out["failures"]
