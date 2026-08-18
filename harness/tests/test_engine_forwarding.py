"""Promoted params must reach the routine that runs.

Without forwarding, the improvement loop writes a config into ``AGENT.md`` and
nothing changes: the strategy runs on its own declared defaults, and the loop
is optimizing a config nobody executes. These pin the three-layer merge and the
two call paths an agent reaches a routine through.
"""

from __future__ import annotations

import pytest
from hagent.agents.routine_config import config_fields, resolve_routine_config
from pydantic import BaseModel, Field


class _Config(BaseModel):
    coin: str = Field(default="BTC")
    interval: str = Field(default="1h")
    fast: int = Field(default=20)


def test_the_agents_config_beats_the_routines_declared_defaults():
    """The middle layer is the promoted one — the whole point of the loop."""
    resolved = resolve_routine_config(
        _Config,
        default_config={"coin": "ETH", "fast": 35},
        explicit=None,
    ).config

    assert resolved == {"coin": "ETH", "fast": 35}
    assert _Config(**resolved).interval == "1h"  # undeclared falls through


def test_an_explicit_call_still_wins():
    """A one-off override is deliberate, not a mistake. It is now an override
    of the agent's config rather than of nothing at all."""
    resolved = resolve_routine_config(
        _Config,
        default_config={"coin": "ETH", "fast": 35},
        explicit={"coin": "SOL"},
    ).config

    assert resolved == {"coin": "SOL", "fast": 35}


def test_run_plumbing_is_not_forwarded():
    """default_config also carries frequency_sec, execution_mode, risk_limits.

    Forwarding those would fail validation or be dropped depending on the
    model's extra policy — neither is a behavior worth depending on.
    """
    resolved = resolve_routine_config(
        _Config,
        default_config={
            "coin": "ETH",
            "frequency_sec": 45,
            "execution_mode": "loop",
            "risk_limits": {"max_open_positions": 2},
        },
        explicit=None,
    ).config

    assert resolved == {"coin": "ETH"}


def test_an_undeclared_key_is_reported_and_the_routine_still_runs():
    """Refusing the call looked honest and was much worse.

    An agent's config legitimately carries keys that are not routine params —
    perp_market_maker passes `venue`, which identifies where executors trade,
    not what the signal computes. Raising on it killed EVERY signal call for a
    whole run: no decision section, so no paper_decision, so a behavioral gate
    with nothing to replay. Found only by running the loop for real.
    """
    resolved = resolve_routine_config(
        _Config, default_config={}, explicit={"coin": "SOL", "venue": "hyperliquid"}
    )

    assert resolved.config == {"coin": "SOL"}
    assert resolved.ignored == ("venue",)
    assert "venue" in resolved.note()


def test_nothing_ignored_means_no_note():
    resolved = resolve_routine_config(_Config, default_config={}, explicit={"fast": 9})

    assert resolved.ignored == ()
    assert resolved.note() == ""


def test_config_fields_requires_a_declared_config():
    with pytest.raises(TypeError, match="must declare its parameters"):
        config_fields(dict)


def test_a_scheduled_run_forwards_the_same_config_an_interactive_call_does(
    tmp_path, monkeypatch
):
    """A collector running different params than the agent records
    observations for a different strategy than the one being improved."""
    import hagent.agents.agent as agent_module
    from hagent.agents.agent import AgentStore
    from hagent.agents.scheduler import Scheduler

    monkeypatch.setattr(agent_module, "_DATA_ROOT", tmp_path / "agents")
    agents = AgentStore()
    agent = agents.create(
        name="Forwarder",
        description="test",
        instructions="Run mean_reversion_signal.",
        agent_key="test-model",
        tools=["manage_routines"],
        risk_limits={"max_position_size_quote": 25, "max_open_positions": 1},
        denomination="USDC",
        default_config={"coin": "BTC", "lookback": 200, "frequency_sec": 45},
        routines=["mean_reversion_signal"],
    )

    resolved = Scheduler._resolved_config(
        {"routine": "mean_reversion_signal", "agent_slug": agent.slug, "config": {}}
    )

    assert resolved["coin"] == "BTC"
    assert resolved["lookback"] == 200
    assert "frequency_sec" not in resolved


def test_a_schedule_with_no_owning_agent_forwards_only_its_own_config():
    from hagent.agents.scheduler import Scheduler

    entry = {
        "routine": "mean_reversion_signal",
        "agent_slug": "",
        "config": {"coin": "SOL"},
    }

    assert Scheduler._resolved_config(entry) == {"coin": "SOL"}


def test_a_signal_call_carrying_an_undeclared_key_still_runs(
    tmp_path, monkeypatch
):
    """The end-to-end property the raise destroyed.

    An agent's config legitimately carries keys the routine does not declare
    (`venue` identifies where executors trade, not what the signal computes).
    The call must still run — the undeclared key is dropped and surfaced as a
    note, never an error. The worker boundary is faked; the real agent
    lookup, config merge, and note plumbing execute.
    """
    import asyncio

    import hagent.agents.agent as agent_module
    import hagent.routines_worker as worker_mod
    from hagent.agents.agent import AgentStore
    from mcp_servers.hagent.tools.routines import run_routine

    monkeypatch.setattr(agent_module, "_DATA_ROOT", tmp_path / "agents")
    agent = AgentStore().create(
        name="Signal Owner",
        instructions="body",
        agent_key="test-model",
        tools=["manage_routines"],
        risk_limits={"max_position_size_quote": 25, "max_open_positions": 1},
        denomination="USDC",
        default_config={"lookback": 200},
        routines=["mean_reversion_signal"],
    )

    seen = {}

    async def fake_worker(name, config, *, agent_slug="", attribute="", book=None,
                          **kw):
        seen["name"], seen["config"] = name, dict(config)
        return {"result": {"sections": [{"kind": "table", "rows": []}]}}

    monkeypatch.setattr(worker_mod, "run_routine_in_worker", fake_worker)
    out = asyncio.run(
        run_routine(
            "mean_reversion_signal",
            {"coin": "ETH", "venue": "hyperliquid"},
            agent_slug=agent.slug,
        )
    )

    assert "error" not in out, out.get("error")
    # The undeclared key never reaches the routine; declared config merged.
    assert seen["config"] == {"coin": "ETH", "lookback": 200}
    assert "venue" in (out["result"].get("notes") or "")


# -- which spec's config, during a behavioral smoke -------------------------


def test_a_smoke_forwards_the_candidates_params_not_the_agents(tmp_path, monkeypatch):
    """The gate grades the model on the candidate; the routine must run it.

    A behavioral smoke deliberately runs a spec that is NOT on disk — promotion
    happens after the gate passes. Resolving the middle layer from the store
    handed the routine the parent's params, so the smoke recorded decisions
    that could not be compared to the candidate at all.
    """
    from mcp_servers.hagent.tools.routines import _running_default_config

    class _Owner:
        slug = "an_agent"
        default_config = {"fast": 20}

    owner = _Owner()

    # No run: nothing to reconcile against, so the agent on disk is the answer.
    assert _running_default_config(owner, "") == {"fast": 20}

    import mcp_servers.hagent.tools.routines as mod

    class _Runs:
        def run_meta(self, slug, run_id):
            return {"source_spec_hash": "candidate-hash"}

    class _Experiments:
        def read_spec_version(self, slug, spec_hash):
            assert spec_hash == "candidate-hash"
            return "SOURCE"

    class _Store:
        def source_text(self, slug):
            return "on-disk agent"

    class _Candidate:
        default_config = {"fast": 5}

    monkeypatch.setattr("hagent.agents.runstore.get_run_store", lambda: _Runs())
    monkeypatch.setattr("hagent.experiments.get_experiment_store", lambda: _Experiments())
    monkeypatch.setattr("hagent.agents.agent.AgentStore", _Store)
    monkeypatch.setattr("hagent.agents.spec.source_spec_hash", lambda text: "disk-hash")
    monkeypatch.setattr(
        "hagent.agents.agent.agent_from_source", lambda slug, source: _Candidate()
    )

    assert _running_default_config(owner, "a-run-id") == {"fast": 5}
    assert mod is not None


def test_a_normal_run_still_reads_the_agent_on_disk(monkeypatch):
    from mcp_servers.hagent.tools.routines import _running_default_config

    class _Owner:
        slug = "an_agent"
        default_config = {"fast": 20}

    class _Runs:
        def run_meta(self, slug, run_id):
            return {"source_spec_hash": "disk-hash"}

    class _Store:
        def source_text(self, slug):
            return "on-disk agent"

    monkeypatch.setattr("hagent.agents.runstore.get_run_store", lambda: _Runs())
    monkeypatch.setattr("hagent.agents.agent.AgentStore", _Store)
    monkeypatch.setattr("hagent.agents.spec.source_spec_hash", lambda text: "disk-hash")

    assert _running_default_config(_Owner(), "a-run-id") == {"fast": 20}
