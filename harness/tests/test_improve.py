"""Improvement-stage tests — the lane-neutral rules.

The bot lane's end-to-end mechanics (sweep expectations from hbot, live
rollover on apply) live in test_improve_bot_lane.py; what these tests pin is
everything that must be true regardless of how an expectation was produced:
the §3.5 verification rule, the refutation memory, the gates at the mutation
surface, the experiment lifecycle — and that the retired direct-policy lane
answers with a loud refusal everywhere it could once be reached.
"""

import pytest
from hagent.agents.agent import AgentStore
from hagent.agents.spec import source_spec_hash
from hagent.experiments import ExperimentError, ExperimentStore
from hagent.improve import (
    ImprovementError,
    _params_key,
    abandon_experiment,
    apply_candidate,
    compare_metrics,
    improvement_status,
    refuted_params,
    stage_and_smoke,
    verify_candidate,
)

CANDIDATE = {"buy_spreads": "[0.002]"}
EXPECTATION = {"source": "hbot-backtest", "metrics": {"net_pnl_quote": 5.0}}


def _stores(tmp_path, monkeypatch):
    import hagent.agents.agent as agent_module

    monkeypatch.setattr(agent_module, "_DATA_ROOT", tmp_path / "agents")
    agents = AgentStore()
    agent = agents.create(
        name="Improve Me",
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


def _open_experiment(
    agents,
    agent,
    experiments,
    *,
    experiment_id="EXP1",
    candidate_type="bot-config",
    with_baseline=True,
):
    """Forge a swept bot-config experiment on the log — the state run_bot_sweep
    leaves behind, without needing a running bot."""
    parent = source_spec_hash(agents.source_text(agent.slug))
    experiments.append(
        agent.slug,
        "experiment_started",
        experiment_id=experiment_id,
        iteration=1,
        parent_spec_hash=parent,
        candidate_type=candidate_type,
        strategy="conf.yml",
        bot_fields={"buy_spreads": "[0.001]"},
        actor="improve",
    )
    experiments.append(
        agent.slug,
        "variant_evaluated",
        experiment_id=experiment_id,
        iteration=1,
        params=dict(CANDIDATE),
        expectation=dict(EXPECTATION),
        outcome="selected",
        actor="improve",
    )
    if with_baseline:
        experiments.append(
            agent.slug,
            "baseline_compared",
            experiment_id=experiment_id,
            iteration=1,
            summary="+4.00 net quote vs the running config (better)",
            actor="improve",
        )
    return experiment_id, parent


def _smoke_fn(net):
    def fn(*, config, fields):
        return {"run_id": "bot-paper:test", "observed": {"net_pnl_quote": net}}

    return fn


def _stage(agents, experiments, agent, experiment_id, net=4.5, **kwargs):
    return stage_and_smoke(
        agent.slug,
        experiment_id,
        params=kwargs.pop("params", dict(CANDIDATE)),
        why=kwargs.pop("why", "walk-forward winner, pending smoke"),
        agent_store=agents,
        experiment_store=experiments,
        bot_smoke_fn=_smoke_fn(net),
        **kwargs,
    )


# -- compare_metrics: the one verification rule (§3.5) ------------------------


def test_within_tolerance_when_every_metric_lands_inside_the_band():
    verdict = compare_metrics(EXPECTATION, {"net_pnl_quote": 4.5}, 20.0)
    assert verdict["outcome"] == "within_tolerance"
    assert verdict["deviations"]["net_pnl_quote"]["within"] is True
    assert verdict["deviations"]["net_pnl_quote"]["deviation_pct"] == 10.0


def test_one_metric_outside_the_band_exceeds_tolerance():
    expectation = {
        "source": "hbot-backtest",
        "metrics": {"net_pnl_quote": 5.0, "volume_quote": 100.0},
    }
    verdict = compare_metrics(
        expectation, {"net_pnl_quote": 4.9, "volume_quote": 10.0}, 20.0
    )
    assert verdict["outcome"] == "tolerance_exceeded"
    assert verdict["deviations"]["net_pnl_quote"]["within"] is True
    assert verdict["deviations"]["volume_quote"]["within"] is False


def test_a_near_zero_expectation_is_scaled_against_the_floor():
    """max(|expected|, floor) keeps a tiny expectation from reading every
    observation as infinitely wrong."""
    verdict = compare_metrics(
        {"metrics": {"net_pnl_quote": 0.01}}, {"net_pnl_quote": 0.11}, 20.0
    )
    # |0.11 - 0.01| / max(0.01, 1.0) = 10% — within, not 1000% off.
    assert verdict["deviations"]["net_pnl_quote"]["deviation_pct"] == 10.0
    assert verdict["outcome"] == "within_tolerance"


def test_no_comparable_metrics_is_insufficient_evidence_not_a_refutation():
    verdict = compare_metrics(EXPECTATION, {}, 20.0)
    assert verdict["outcome"] == "insufficient_evidence"
    assert verdict["diagnosis"] == "no_comparable_metrics"
    assert verdict["deviations"] == {}


# -- the refutation memory ----------------------------------------------------


def test_a_judged_rejection_refutes_but_an_unmeasured_one_does_not():
    judged = {
        "type": "candidate_rejected",
        "params": dict(CANDIDATE),
        "outcome": "tolerance_exceeded",
    }
    unmeasured = {
        "type": "candidate_rejected",
        "params": {"buy_spreads": "[0.003]"},
        "outcome": "insufficient_evidence",
    }
    assert refuted_params([judged, unmeasured]) == {_params_key(CANDIDATE)}


def test_ordinary_non_winners_are_not_refuted():
    events = [
        {"type": "variant_evaluated", "params": dict(CANDIDATE),
         "outcome": "not_selected"},
        {"type": "variant_evaluated", "params": {"a": 1}, "outcome": "failed"},
    ]
    assert refuted_params(events) == {_params_key({"a": 1})}


# -- stage and smoke: one step ------------------------------------------------


def test_staging_a_candidate_smokes_it_without_mutating_the_authored_spec(
    tmp_path, monkeypatch
):
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    before = source_spec_hash(agents.source_text(agent.slug))
    experiment_id, _ = _open_experiment(agents, agent, experiments)

    staged = _stage(agents, experiments, agent, experiment_id)

    assert staged["status"] == "smoke_running"
    assert staged["candidate_spec_hash"] != before
    assert source_spec_hash(agents.source_text(agent.slug)) == before
    assert staged["expectation"] == EXPECTATION
    assert [
        e["type"]
        for e in experiments.events(agent.slug)
        if e["type"].startswith("candidate")
    ] == ["candidate_prepared", "candidate_smoked"]
    smoked = next(
        e for e in experiments.events(agent.slug) if e["type"] == "candidate_smoked"
    )
    # The bot smoke is synchronous: its observation lands with the smoke.
    assert smoked["observed"] == {"net_pnl_quote": 4.5}
    assert smoked["execution_mode"] == "paper"


def test_staging_requires_a_baseline_comparison_on_the_log(tmp_path, monkeypatch):
    """A candidate with no recorded delta has no case to stage."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(
        agents, agent, experiments, with_baseline=False
    )

    with pytest.raises(ImprovementError, match="no baseline comparison"):
        _stage(agents, experiments, agent, experiment_id)


def test_staging_refuted_params_is_refused(tmp_path, monkeypatch):
    """A recorded rejection is not re-litigated by staging it again."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(agents, agent, experiments)
    experiments.append(
        agent.slug,
        "candidate_rejected",
        experiment_id=experiment_id,
        iteration=1,
        params=dict(CANDIDATE),
        actor="improve",
    )

    with pytest.raises(ImprovementError, match="already refuted"):
        _stage(agents, experiments, agent, experiment_id)


def test_staging_a_direct_policy_experiment_is_a_loud_refusal(
    tmp_path, monkeypatch
):
    """The retired lane answers with its retirement, not a crash downstream."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(
        agents, agent, experiments, candidate_type="direct-policy"
    )

    with pytest.raises(ImprovementError, match="direct-policy candidates are retired"):
        _stage(agents, experiments, agent, experiment_id)


# -- verify: the behavioral gate ----------------------------------------------


def test_within_tolerance_verifies_with_the_recorded_expectation(
    tmp_path, monkeypatch
):
    """The §3.5 standard: observed smoke metrics within tolerance of the
    sweep's recorded expectation → candidate_verified, evidence still
    labelled execution_unmeasured (a paper smoke says nothing about fills)."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(agents, agent, experiments)
    _stage(agents, experiments, agent, experiment_id, net=4.5)

    out = verify_candidate(agent.slug, experiment_id, experiment_store=experiments)
    assert out["status"] == "candidate_verified"
    verified = next(
        e for e in experiments.events(agent.slug)
        if e["type"] == "candidate_verified"
    )
    assert verified["expectation"] == EXPECTATION
    assert verified["observed"] == {"net_pnl_quote": 4.5}
    assert verified["deviations"]["net_pnl_quote"]["within"] is True
    assert verified["execution_claim"] == "execution_unmeasured"

    # Idempotent per smoke: asking again returns the recorded verdict.
    again = verify_candidate(agent.slug, experiment_id, experiment_store=experiments)
    assert again.get("already_recorded") is True


def test_tolerance_failure_rejects_and_refuses_promotion(tmp_path, monkeypatch):
    """A smoke outside tolerance records candidate_rejected — and apply
    refuses through the same candidate_verified gate, spec untouched."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    before = source_spec_hash(agents.source_text(agent.slug))
    experiment_id, _ = _open_experiment(agents, agent, experiments)
    _stage(agents, experiments, agent, experiment_id, net=2.0)  # 60% off 5.0

    out = verify_candidate(agent.slug, experiment_id, experiment_store=experiments)
    assert out["status"] == "candidate_rejected"
    assert out["outcome"] == "tolerance_exceeded"
    rejected = next(
        e for e in experiments.events(agent.slug)
        if e["type"] == "candidate_rejected"
    )
    assert rejected["deviations"]["net_pnl_quote"]["within"] is False
    # A judged rejection refutes: the next sweep excludes these params.
    assert _params_key(CANDIDATE) in refuted_params(experiments.events(agent.slug))

    with pytest.raises(ExperimentError, match="candidate_verified"):
        apply_candidate(
            agent.slug,
            experiment_id,
            agent_store=agents,
            experiment_store=experiments,
        )
    assert source_spec_hash(agents.source_text(agent.slug)) == before


def test_a_smoke_with_no_comparable_metrics_is_retryable(tmp_path, monkeypatch):
    """insufficient_evidence = the smoke observed nothing the expectation
    could be compared against — recorded, but the params are NOT refuted;
    the next sweep may propose them again."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(agents, agent, experiments)
    stage_and_smoke(
        agent.slug,
        experiment_id,
        params=dict(CANDIDATE),
        why="w",
        agent_store=agents,
        experiment_store=experiments,
        bot_smoke_fn=lambda **kw: {"run_id": "bot-paper:test", "observed": {}},
    )

    out = verify_candidate(agent.slug, experiment_id, experiment_store=experiments)
    assert out["status"] == "candidate_rejected"
    assert out["outcome"] == "insufficient_evidence"
    assert "NOT refuted" in out["reason"]
    assert _params_key(CANDIDATE) not in refuted_params(
        experiments.events(agent.slug)
    )


# -- the gates live at the mutation surface -----------------------------------


def test_apply_without_a_behavioral_verdict_is_refused(tmp_path, monkeypatch):
    """An approval cannot conjure evidence that was never collected.

    The gate is ExperimentStore.apply_experiment itself — no sequencing code
    stands between the caller and the refusal.
    """
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(agents, agent, experiments)
    _stage(agents, experiments, agent, experiment_id)

    with pytest.raises(ExperimentError, match="candidate_verified"):
        apply_candidate(
            agent.slug,
            experiment_id,
            agent_store=agents,
            experiment_store=experiments,
        )


def test_apply_without_a_baseline_comparison_is_refused(tmp_path, monkeypatch):
    """Both gates are checked at apply, independently.

    Forges a lineage with parity evidence but no recorded delta — the state
    an out-of-band append could produce — and the store still refuses.
    """
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    parent_hash = source_spec_hash(agents.source_text(agent.slug))
    experiments.append(
        agent.slug,
        "experiment_started",
        experiment_id="EXP1",
        iteration=1,
        parent_spec_hash=parent_hash,
        candidate_type="bot-config",
        strategy="conf.yml",
        actor="improve",
    )
    staged = experiments.stage_candidate(
        agent_store=agents,
        agent_slug=agent.slug,
        default_config_patch=dict(CANDIDATE),
        expected_parent_hash=parent_hash,
        experiment_id="EXP1",
        iteration=1,
        why="forged lineage for the gate test",
    )
    experiments.append(
        agent.slug,
        "candidate_verified",
        experiment_id="EXP1",
        iteration=1,
        candidate_spec_hash=staged["candidate_spec_hash"],
        execution_claim="execution_unmeasured",
        actor="improve",
    )

    with pytest.raises(ExperimentError, match="baseline_compared"):
        apply_candidate(
            agent.slug,
            "EXP1",
            agent_store=agents,
            experiment_store=experiments,
        )


def test_applying_a_direct_policy_experiment_is_a_loud_refusal(
    tmp_path, monkeypatch
):
    """A legacy direct-policy lineage cannot be promoted — the answer is the
    retirement, before any mutation is attempted."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, parent_hash = _open_experiment(
        agents, agent, experiments, candidate_type="direct-policy"
    )
    experiments.stage_candidate(
        agent_store=agents,
        agent_slug=agent.slug,
        default_config_patch=dict(CANDIDATE),
        expected_parent_hash=parent_hash,
        experiment_id=experiment_id,
        iteration=1,
        why="legacy lineage",
    )
    before = agents.source_text(agent.slug)

    with pytest.raises(ImprovementError, match="direct-policy candidates are retired"):
        apply_candidate(
            agent.slug,
            experiment_id,
            agent_store=agents,
            experiment_store=experiments,
        )
    assert agents.source_text(agent.slug) == before


# -- closing an iteration -----------------------------------------------------


def test_abandonment_closes_an_iteration_not_the_loop(tmp_path, monkeypatch):
    """"Abandonment with evidence is a first-class outcome" is only true if
    the log records it as closed — closed, not erased, and not closable
    twice."""
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(agents, agent, experiments)

    closed = abandon_experiment(
        agent.slug,
        experiment_id,
        why="objective unsupported by the recorded era",
        experiment_store=experiments,
    )
    assert closed["status"] == "abandoned"
    assert any(
        e["type"] == "experiment_abandoned" for e in experiments.events(agent.slug)
    )

    with pytest.raises(ImprovementError, match="already closed"):
        abandon_experiment(
            agent.slug,
            experiment_id,
            why="again",
            experiment_store=experiments,
        )


def test_abandonment_needs_a_stated_reason(tmp_path, monkeypatch):
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(agents, agent, experiments)

    with pytest.raises(ImprovementError, match="stated reason"):
        abandon_experiment(
            agent.slug,
            experiment_id,
            why="   ",
            experiment_store=experiments,
        )


# -- status: where the loop stands, read from the stores ----------------------


def test_status_reads_the_log(tmp_path, monkeypatch):
    agents, agent, experiments = _stores(tmp_path, monkeypatch)
    experiment_id, _ = _open_experiment(agents, agent, experiments)
    experiments.append(
        agent.slug,
        "variant_evaluated",
        experiment_id=experiment_id,
        iteration=1,
        params={"buy_spreads": "[0.003]"},
        expectation=dict(EXPECTATION),
        outcome="not_selected",
        actor="improve",
    )
    _stage(agents, experiments, agent, experiment_id)

    status = improvement_status(agent.slug, experiment_store=experiments)
    assert status["agent_slug"] == agent.slug
    entry = status["experiments"][0]
    assert entry["experiment_id"] == experiment_id
    assert entry["phase"] == "candidate_smoked"
    assert "variant_evaluated" in " ".join(entry["events"])
    assert entry["candidate_spec_hash"] is not None


# -- one metrics implementation -----------------------------------------------


def test_the_smoke_metrics_are_the_canonical_performance_metrics():
    """improve._metrics_from_trades IS hagent.bots.performance
    .metrics_from_trades — one implementation of the canonical schema."""
    from hagent.bots.performance import metrics_from_trades
    from hagent.improve import _metrics_from_trades

    rows = [
        {"market": "m", "pair": "ETH-USD", "side": "buy",
         "price": 3000.0, "amount": 0.5, "fee_in_quote": "0.3"},
        {"market": "m", "pair": "ETH-USD", "side": "sell",
         "price": 3100.0, "amount": 0.5, "fee_in_quote": "0.3"},
    ]
    assert _metrics_from_trades(rows) == metrics_from_trades(rows)
    metrics = _metrics_from_trades(rows)
    assert metrics["net_pnl_quote"] == pytest.approx(50.0 - 0.6)
    assert metrics["n_trades"] == 2
