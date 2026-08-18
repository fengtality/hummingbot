"""`hagent doctor` must judge the agent backend this install actually uses.

An agent_key runs on one of two families — an ACP bridge (a local binary) or an
API-key provider — and neither is privileged: an install driven entirely by
OpenRouter never needs a bridge binary, and one on a local bridge never needs a
key. So the checks are keyed on the CONFIGURED default agent, and the inventory
row warns only when nothing at all is runnable.
"""

import pytest
from hagent.cli.commands import doctor


def _detail(row: dict) -> str:
    return row["detail"]


@pytest.fixture()
def no_bridges(monkeypatch):
    """PATH holds none of the ACP bridge binaries."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)


# ── the default agent: whichever family it names ───────────────────────────


def test_missing_bridge_for_a_bridge_default_fails(monkeypatch, no_bridges):
    monkeypatch.setattr("hagent.agents.context.DEFAULT_AGENT", "claude-code")
    row = doctor._default_agent_row()
    assert row["status"] == "fail"
    assert "claude-agent-acp" in _detail(row)
    assert "HAGENT_DEFAULT_AGENT" in _detail(row)  # the way out is offered


def test_provider_default_is_fine_without_any_bridge(monkeypatch, no_bridges):
    """The Claude/ACP path being absent must not fail an API-key install."""
    monkeypatch.setattr(
        "hagent.agents.context.DEFAULT_AGENT", "openrouter:some/model"
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    row = doctor._default_agent_row()
    assert row["status"] == "ok"
    assert "openrouter" in _detail(row)


def test_provider_default_without_key_fails(monkeypatch):
    monkeypatch.setattr("hagent.agents.context.DEFAULT_AGENT", "kimi:some-model")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    monkeypatch.setattr("hagent.providers.registry._repo_env_value", lambda name: "")
    row = doctor._default_agent_row()
    assert row["status"] == "fail"
    assert "KIMI_API_KEY" in _detail(row)


def test_provider_default_without_model_slug_fails(monkeypatch):
    """build_agent_client refuses a bare provider — say so here, not at run time."""
    monkeypatch.setattr("hagent.agents.context.DEFAULT_AGENT", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    row = doctor._default_agent_row()
    assert row["status"] == "fail"
    assert "model slug" in _detail(row)


def test_unknown_default_agent_fails(monkeypatch):
    monkeypatch.setattr("hagent.agents.context.DEFAULT_AGENT", "nonesuch:model")
    row = doctor._default_agent_row()
    assert row["status"] == "fail"


# ── the inventory row: informational, never Claude-centric ─────────────────


def test_backends_row_ok_on_providers_alone(monkeypatch, no_bridges):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    row = doctor._agent_backends_row()
    assert row["status"] == "ok"
    assert "openrouter" in _detail(row)


def test_backends_row_warns_only_when_nothing_is_runnable(monkeypatch, no_bridges):
    """Keyless local providers (ollama/lmstudio) count as runnable, so strip them."""
    monkeypatch.setattr(doctor, "_provider_state", lambda name: ("missing", "no key"))
    row = doctor._agent_backends_row()
    assert row["status"] == "warn"
    assert "no agent backend is runnable" in _detail(row)


def test_npx_bridges_are_reported_as_on_demand(monkeypatch):
    """npx being present proves nothing about the bridge package itself."""
    monkeypatch.setattr(
        doctor.shutil, "which", lambda name: "/usr/bin/npx" if name == "npx" else None
    )
    row = doctor._agent_backends_row()
    assert "on demand" in _detail(row)
    assert "gemini" in _detail(row)
