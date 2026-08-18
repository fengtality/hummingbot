"""S3 experiment lineage and the only improvement-loop mutation surface."""

import copy

import pytest
from hagent.agents.agent import AgentStore, render_agent_source
from hagent.agents.spec import source_spec_hash
from hagent.experiments import ExperimentConflictError, ExperimentStore


def _evidence(experiments, agents, agent, patch, experiment_id="exp-1"):
    """Put the two gates' evidence on the log for the candidate ``patch`` renders.

    ``apply_experiment`` refuses without behavioral parity for the exact
    candidate bytes and a baseline delta for the experiment — so every test
    that legitimately applies seeds both, the way run_sweep and
    verify_candidate would have.
    """
    candidate = copy.deepcopy(agents.get(agent.slug))
    candidate.default_config = {**candidate.default_config, **patch}
    candidate_hash = source_spec_hash(render_agent_source(candidate))
    experiments.append(
        agent.slug,
        "baseline_compared",
        experiment_id=experiment_id,
        iteration=1,
        summary="candidate +4.00 vs the running config",
        actor="improve",
    )
    experiments.append(
        agent.slug,
        "candidate_verified",
        experiment_id=experiment_id,
        iteration=1,
        candidate_spec_hash=candidate_hash,
        execution_claim="execution_unmeasured",
        actor="improve",
    )
    return candidate_hash


def _agent_store(tmp_path, monkeypatch):
    import hagent.agents.agent as agent_module

    root = tmp_path / "agents"
    monkeypatch.setattr(agent_module, "_DATA_ROOT", root)
    store = AgentStore()
    agent = store.create(
        name="R0 Candidate",
        description="test agent",
        instructions="Trade only the declared signal.",
        agent_key="test-model",
        tools=["manage_executors"],
        risk_limits={"max_position_size_quote": 25, "max_open_positions": 1},
        denomination="USDC",
        default_config={"venue": "hyperliquid", "rsi_period": 14},
    )
    return store, agent


def test_apply_experiment_versions_both_specs_and_appends_lineage(
    tmp_path, monkeypatch
):
    agents, agent = _agent_store(tmp_path, monkeypatch)
    experiments = ExperimentStore(tmp_path / "data")
    parent_text = agents.source_text(agent.slug)
    parent_hash = source_spec_hash(parent_text)
    _evidence(experiments, agents, agent, {"rsi_period": 21})

    applied = experiments.apply_experiment(
        agents,
        agent.slug,
        spec_patch={"default_config": {"rsi_period": 21}},
        expected_parent_hash=parent_hash,
        why="best walk-forward candidate",
        evidence=["optimize/report.json"],
        actor="improve",
        outcome="paper_candidate",
        experiment_id="exp-1",
        iteration=1,
    )

    changed = agents.get(agent.slug)
    assert changed.default_config["rsi_period"] == 21
    assert applied["parent_spec_hash"] == parent_hash
    assert applied["new_spec_hash"] == source_spec_hash(agents.source_text(agent.slug))
    assert applied["iteration"] == 1
    # The label rides the applied event, defaulted from the verified evidence.
    assert applied["execution_claim"] == "execution_unmeasured"
    assert experiments.version_path(agent.slug, parent_hash).read_text() == parent_text
    assert experiments.version_path(agent.slug, applied["new_spec_hash"]).exists()
    assert [e["type"] for e in experiments.events(agent.slug)] == [
        "baseline_compared",
        "candidate_verified",
        "experiment_prepared",
        "experiment_applied",
    ]


def test_apply_experiment_rejects_stale_parent_without_mutation(tmp_path, monkeypatch):
    agents, agent = _agent_store(tmp_path, monkeypatch)
    experiments = ExperimentStore(tmp_path / "data")
    before = agents.source_text(agent.slug)

    with pytest.raises(ExperimentConflictError, match="parent"):
        experiments.apply_experiment(
            agents,
            agent.slug,
            spec_patch={"default_config": {"rsi_period": 7}},
            expected_parent_hash="0" * 64,
            why="stale candidate",
            actor="improve",
        )

    assert agents.source_text(agent.slug) == before
    assert experiments.events(agent.slug) == []


def test_apply_recovers_crash_after_replace_and_is_idempotent(tmp_path, monkeypatch):
    agents, agent = _agent_store(tmp_path, monkeypatch)
    experiments = ExperimentStore(tmp_path / "data")
    parent_hash = source_spec_hash(agents.source_text(agent.slug))
    _evidence(experiments, agents, agent, {"rsi_period": 21}, experiment_id="exp-recover")
    original_append = experiments._append
    failed = False

    def fail_applied_once(stream, event):
        nonlocal failed
        if event.get("type") == "experiment_applied" and not failed:
            failed = True
            raise OSError("simulated crash after replace")
        return original_append(stream, event)

    monkeypatch.setattr(experiments, "_append", fail_applied_once)
    with pytest.raises(OSError, match="simulated crash"):
        experiments.apply_experiment(
            agents,
            agent.slug,
            spec_patch={"default_config": {"rsi_period": 21}},
            expected_parent_hash=parent_hash,
            why="paper-tested candidate",
            actor="improve",
            experiment_id="exp-recover",
            iteration=1,
        )

    changed_hash = source_spec_hash(agents.source_text(agent.slug))
    assert changed_hash != parent_hash
    monkeypatch.setattr(experiments, "_append", original_append)
    recovered = experiments.apply_experiment(
        agents,
        agent.slug,
        spec_patch={"default_config": {"rsi_period": 21}},
        expected_parent_hash=parent_hash,
        why="paper-tested candidate",
        actor="improve",
        experiment_id="exp-recover",
        iteration=1,
    )

    assert recovered["new_spec_hash"] == changed_hash
    assert recovered["recovered"] is True
    assert [event["type"] for event in experiments.events(agent.slug)] == [
        "baseline_compared",
        "candidate_verified",
        "experiment_prepared",
        "experiment_applied",
    ]


def test_rollback_restores_version_and_preserves_append_only_history(
    tmp_path, monkeypatch
):
    agents, agent = _agent_store(tmp_path, monkeypatch)
    experiments = ExperimentStore(tmp_path / "data")
    parent_hash = source_spec_hash(agents.source_text(agent.slug))
    _evidence(experiments, agents, agent, {"rsi_period": 21})
    applied = experiments.apply_experiment(
        agents,
        agent.slug,
        spec_patch={"default_config": {"rsi_period": 21}},
        expected_parent_hash=parent_hash,
        why="try slower RSI",
        actor="improve",
        experiment_id="exp-1",
        iteration=1,
    )

    rolled = experiments.rollback(
        agents,
        agent.slug,
        target_hash=parent_hash,
        expected_current_hash=applied["new_spec_hash"],
        why="behavioral smoke rejected the candidate",
        actor="improve",
    )

    assert source_spec_hash(agents.source_text(agent.slug)) == parent_hash
    assert rolled["type"] == "experiment_rolled_back"
    assert [e["type"] for e in experiments.events(agent.slug)] == [
        "baseline_compared",
        "candidate_verified",
        "experiment_prepared",
        "experiment_applied",
        "experiment_rolled_back",
    ]


def test_improvement_surface_rejects_non_r0_fields(tmp_path, monkeypatch):
    agents, agent = _agent_store(tmp_path, monkeypatch)
    experiments = ExperimentStore(tmp_path / "data")
    parent_hash = source_spec_hash(agents.source_text(agent.slug))

    with pytest.raises(ValueError, match="R0"):
        experiments.apply_experiment(
            agents,
            agent.slug,
            spec_patch={"risk_limits": {"max_position_size_quote": 1000}},
            expected_parent_hash=parent_hash,
            why="widen risk",
            actor="improve",
        )
