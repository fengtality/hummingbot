"""Phase 2 acceptance: AgentService tombstone-delete semantics (§5.2)."""

import hagent.agents.agent as agent_mod
import pytest
from hagent.agents.lifecycle import LifecycleError
from hagent.agents.service import AgentService


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_mod, "_DATA_ROOT", tmp_path)
    # service.py resolves the tombstone path through agents_data_root()
    monkeypatch.setattr("hagent.agents.service.agents_data_root", lambda: tmp_path)
    return AgentService()


def _create(svc, name="Tomb Test"):
    return svc.create(
        name=name,
        instructions="body",
        # A declared non-trading scope — no risk baseline required.
        tools=["manage_routines"],
        default_config={},
    )


def test_partial_config_patch_merges_not_replaces(svc):
    """A partial default_config/risk_limits patch preserves the other keys —
    editing one param must not silently strip the rest of the strategy block
    (the corruption a wholesale setattr caused)."""
    agent = svc.create(
        name="Merge Test",
        instructions="body",
        tools=["place_order"],
        denomination="SOL",
        risk_limits={"max_position_size_quote": 0.1, "max_open_positions": 3},
        default_config={
            "frequency_sec": 60,
            "take_profit_pct": 0.03,
            "stop_loss_pct": 0.05,
            "entry_guards": {"stop_loss_cooldown": {"hours": 4}},
        },
    )

    # Change ONE nested key via a partial patch.
    updated = svc.update(agent.slug, {"default_config": {"take_profit_pct": 0.05}})
    dc = updated.default_config
    assert dc["take_profit_pct"] == 0.05  # changed
    assert dc["frequency_sec"] == 60  # preserved
    assert dc["stop_loss_pct"] == 0.05  # preserved
    assert dc["entry_guards"] == {"stop_loss_cooldown": {"hours": 4}}  # preserved

    # Same for the top-level risk baseline.
    updated = svc.update(agent.slug, {"risk_limits": {"max_open_positions": 5}})
    assert updated.risk_limits["max_open_positions"] == 5  # changed
    assert updated.risk_limits["max_position_size_quote"] == 0.1  # preserved

    # Reload from disk to confirm the merge persisted, not just the in-memory obj.
    reloaded = svc.get(agent.slug)
    assert reloaded.default_config["frequency_sec"] == 60
    assert reloaded.risk_limits["max_position_size_quote"] == 0.1


def test_delete_tombstones_and_reserves_slug(svc):
    agent = _create(svc)
    slug = agent.slug

    result = svc.delete(slug)
    assert result["tombstoned"] is True
    assert svc.is_tombstoned(slug)

    # History readable: AGENT.md still on disk, get() still returns it.
    assert svc.get(slug).slug == slug
    # …but hidden from the default list.
    assert slug not in [a.slug for a in svc.list()]
    assert slug in [a.slug for a in svc.list(include_tombstoned=True)]

    # Slug reserved: recreate is rejected.
    with pytest.raises(LifecycleError) as ei:
        _create(svc)
    assert ei.value.status == 409
    assert "reserved" in ei.value.message


@pytest.mark.asyncio
async def test_tombstoned_agent_cannot_launch_or_edit(svc):
    agent = _create(svc)
    svc.delete(agent.slug)

    with pytest.raises(LifecycleError) as ei:
        await svc.run(agent.slug)
    assert ei.value.status == 409

    with pytest.raises(LifecycleError):
        svc.update(agent.slug, {"description": "new"})

    with pytest.raises(LifecycleError):
        await svc.consult(agent.slug, "hi")


def test_delete_rejected_while_running(svc, monkeypatch):
    created = _create(svc)

    from types import SimpleNamespace

    fake_engine = SimpleNamespace(
        agent_id=f"{created.slug}_1",
        is_running=True,
        agent=SimpleNamespace(slug=created.slug),
    )
    monkeypatch.setattr(
        "hagent.agents.engine.get_all_engines",
        lambda: {fake_engine.agent_id: fake_engine},
    )
    agent = created
    with pytest.raises(LifecycleError) as ei:
        svc.delete(agent.slug)
    assert ei.value.status == 409
    assert "running" in ei.value.message


def test_delete_rejected_with_open_financial_scope(svc, monkeypatch):
    agent = _create(svc)
    monkeypatch.setattr(
        AgentService,
        "_open_financial_scope",
        staticmethod(lambda slug: ["open bot run bot-x-1 (bot pmm_bot)"]),
    )
    with pytest.raises(LifecycleError) as ei:
        svc.delete(agent.slug)
    assert ei.value.status == 409
    assert "open financial scope" in ei.value.message
    assert "stop the bot run first" in ei.value.message


def test_open_bot_run_blocks_delete(svc):
    """The bot-run register is the financial truth (§3.3): an agent with an
    open bot run must not be deleted — deleting would orphan a running bot
    nothing manages."""
    from hagent.bots import runlog

    agent = _create(svc)
    runlog.append(agent.slug, {
        "type": "run_start", "run_id": "bot-pmm-1",
        "artifact_hash": "h", "bot_name": "pmm_bot", "mode": "live",
    })
    with pytest.raises(LifecycleError, match="open bot run bot-pmm-1"):
        svc.delete(agent.slug)
    # Closing the run releases the guard.
    runlog.append(agent.slug, {"type": "run_stop", "run_id": "bot-pmm-1",
                               "reason": "stopped"})
    assert svc.delete(agent.slug)["deleted"] is True


def test_update_rejects_unknown_fields(svc):
    agent = _create(svc)
    with pytest.raises(LifecycleError) as ei:
        svc.update(agent.slug, {"created_by": 42})
    assert ei.value.status == 422
