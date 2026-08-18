"""Phase-5 acceptance: the improve loop's one lane, end to end.

sweep → smoke → verify → apply for a ``bot-config`` candidate, with the
experiment log carrying the canonical stage shapes, and a tolerance failure
refusing promotion through the ``candidate_verified`` gate. hbot and the
venue are faked at their seams; the loop mechanics and gates are what these
tests pin.
"""

from __future__ import annotations

import pytest
from hagent.agents.agent import AgentStore
from hagent.bots import runlog, supervisor
from hagent.experiments import ExperimentError, ExperimentStore
from hagent.improve import apply_candidate, run_bot_sweep, stage_and_smoke, verify_candidate

WINDOWS = [{"start": "2026-07-20", "end": "2026-07-22"},
           {"start": "2026-07-22", "end": "2026-07-24"}]


class FakeHbot:
    """The hbot CLI faked at the :class:`hagent.bots.hbot.Hbot` boundary."""

    def __init__(self):
        self.fields = {"buy_spreads": [0.001], "cooldown_time": 15}
        self.updatable = {"buy_spreads"}
        self.rows: list[dict] = []
        self.running = True
        self.stopped = False

    def deploy(self, config, sets=None, **kw):
        return {"name": "pmm_bot", "pid": 42, "status": "running"}

    def config_listing(self):
        return {"strategy": {"fields": dict(self.fields)}}

    def config(self, key, value=None):
        if value is None:
            return {"key": key, "value": self.fields.get(key)}
        if key not in self.fields:
            raise supervisor.HbotError(["config"], 4, f"unknown key {key}")
        self.fields[key] = value
        live = key in self.updatable
        return {
            "key": key,
            "value": value,
            "scope": "controller:conf.yml",
            "applies": "live (~10s)" if live else "on next start",
        }

    def trades(self, since=None):
        rows = self.rows
        if since is not None:
            rows = [r for r in rows if r["ts"] >= since]
        return rows

    def status(self):
        return {"running": self.running}

    def stop(self, force=False, **kw):
        self.stopped = True
        self.running = False
        return {"stopped": True}


def _stores(tmp_path, monkeypatch):
    import hagent.agents.agent as agent_module

    monkeypatch.setattr(agent_module, "_DATA_ROOT", tmp_path / "agents")
    agents = AgentStore()
    agent = agents.create(
        name="Bot Improver",
        description="test",
        instructions="Supervise the bot.",
        agent_key="test-model",
        tools=["place_order"],
        risk_limits={"max_position_size_quote": 25, "max_open_positions": 1},
        denomination="USDC",
        default_config={"fast": 10, "slow": 30},
        objective={"metric": "return_pct", "target": 2, "horizon": "30d"},
        thesis={"edge": "spread capture", "market": "ETH perp"},
    )
    return agents, agent, ExperimentStore(tmp_path / "data")


def _backtest_fn(results_by_spread):
    """Deterministic hbot-backtest stand-in keyed off the candidate field."""

    def fn(*, config, fields, window, resolution):
        return {"net_pnl_quote": results_by_spread[str(fields["buy_spreads"])],
                "total_volume": 1000.0}

    return fn


def _smoke_fn(net):
    def fn(*, config, fields):
        return {"run_id": "bot-paper:test", "observed": {"net_pnl_quote": net}}

    return fn


def _sweep(agents, experiments, agent, fake, *, results=None):
    return run_bot_sweep(
        agent.slug,
        params={"buy_spreads": ["[0.002]", "[0.003]"]},
        why="widen the quoted spread against fee drag",
        windows=WINDOWS,
        agent_store=agents,
        experiment_store=experiments,
        hbot=fake,
        backtest_fn=_backtest_fn(
            results or {"[0.001]": 1.0, "[0.002]": 6.0, "[0.003]": 4.0}
        ),
    )


def _deploy(agent, fake):
    supervisor.deploy_bot(agent.slug, "conf.yml", hbot=fake)


def test_bot_lane_full_loop_promotes_via_live_rollover(tmp_path, monkeypatch):
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    fake = FakeHbot()
    fake.fields = {"buy_spreads": "[0.001]", "cooldown_time": 15}
    _deploy(agent, fake)

    swept = _sweep(agents, experiments, agent, fake)
    assert swept["candidate_type"] == "bot-config"
    assert swept["selected_params"] == {"buy_spreads": "[0.002]"}
    assert swept["expectation"]["source"] == "hbot-backtest"
    assert swept["expectation"]["metrics"]["net_pnl_quote"] == 6.0
    assert swept["baseline_delta"]["verdict"] == "better"

    staged = stage_and_smoke(
        agent.slug,
        swept["experiment_id"],
        params=swept["selected_params"],
        why="best expectation over both windows",
        agent_store=agents,
        experiment_store=experiments,
        bot_smoke_fn=_smoke_fn(net=5.5),  # within 20% of 6.0
    )
    assert staged["candidate_type"] == "bot-config"

    verified = verify_candidate(
        agent.slug,
        swept["experiment_id"],
        experiment_store=experiments,
    )
    assert verified["status"] == "candidate_verified"

    applied = apply_candidate(
        agent.slug,
        swept["experiment_id"],
        agent_store=agents,
        experiment_store=experiments,
        hbot=fake,
    )
    # Every changed field applies live → the run ROLLED (no engine restart).
    assert applied["bot"]["mode"] == "tuned"
    assert fake.stopped is False
    assert fake.fields["buy_spreads"] == "[0.002]"
    run = supervisor.current_bot_run(agent.slug)
    stops = [r for r in runlog.read(agent.slug) if r["type"] == "run_stop"]
    assert stops[-1]["reason"] == "tuned"
    assert run["run_id"] != stops[-1]["run_id"]


def test_bot_lane_tolerance_failure_refuses_via_the_same_gate(
    tmp_path, monkeypatch
):
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    fake = FakeHbot()
    fake.fields = {"buy_spreads": "[0.001]", "cooldown_time": 15}
    _deploy(agent, fake)

    swept = _sweep(agents, experiments, agent, fake)
    stage_and_smoke(
        agent.slug,
        swept["experiment_id"],
        params=swept["selected_params"],
        why="best expectation over both windows",
        agent_store=agents,
        experiment_store=experiments,
        bot_smoke_fn=_smoke_fn(net=1.0),  # 83% off the 6.0 expectation
    )
    rejected = verify_candidate(
        agent.slug, swept["experiment_id"], experiment_store=experiments
    )
    assert rejected["status"] == "candidate_rejected"
    assert rejected["outcome"] == "tolerance_exceeded"
    with pytest.raises(ExperimentError, match="candidate_verified"):
        apply_candidate(
            agent.slug,
            swept["experiment_id"],
            agent_store=agents,
            experiment_store=experiments,
            hbot=fake,
        )
    assert fake.fields["buy_spreads"] == "[0.001]"  # the bot was never touched


def test_the_bot_lane_writes_the_canonical_stage_shapes(tmp_path, monkeypatch):
    """The phase-5 acceptance clause, single-lane form: the experiment log
    carries the canonical stage sequence and the §3.5 field set."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    fake = FakeHbot()
    fake.fields = {"buy_spreads": "[0.001]", "cooldown_time": 15}
    _deploy(agent, fake)

    swept = _sweep(agents, experiments, agent, fake)
    stage_and_smoke(
        agent.slug, swept["experiment_id"], params=swept["selected_params"],
        why="w", agent_store=agents, experiment_store=experiments,
        bot_smoke_fn=_smoke_fn(net=5.5),
    )
    verify_candidate(agent.slug, swept["experiment_id"],
                     experiment_store=experiments)
    bot_events = [e for e in experiments.events(agent.slug)
                  if e.get("experiment_id") == swept["experiment_id"]]

    assert [e["type"] for e in bot_events] == [
        "experiment_started", "variant_evaluated", "variant_evaluated",
        "baseline_compared", "candidate_prepared", "candidate_smoked",
        "candidate_verified",
    ]
    # The verification events carry the §3.5 field set. (`observed` rides
    # candidate_smoked because the bot smoke is synchronous; it also rides
    # the verdict, which is where it is compared.)
    checks = {
        "candidate_smoked": {"expectation", "tolerance_pct", "candidate_type",
                             "run_id", "candidate_spec_hash", "execution_mode",
                             "observed"},
        "candidate_verified": {"expectation", "observed", "tolerance_pct",
                               "deviations", "candidate_type", "run_id",
                               "candidate_spec_hash", "outcome"},
    }
    for stage, required in checks.items():
        event = next(e for e in bot_events if e["type"] == stage)
        assert required <= set(event), (
            f"{stage}: missing {required - set(event)}"
        )
    for event in bot_events:
        if event["type"] in ("candidate_smoked", "candidate_verified"):
            assert event["candidate_type"] == "bot-config"
