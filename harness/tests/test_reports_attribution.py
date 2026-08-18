"""Reports live where their producer lives: the chat's in the root store,
an agent's in agents/{slug}/reports/ — readers merge across all stores."""

import asyncio

import hagent.reports as rep
import pytest


@pytest.fixture
def reports_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(rep, "CHARTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(rep, "AGENTS_ROOT", tmp_path / "agents")
    return tmp_path


def _save(title: str) -> None:
    async def go():
        b = rep.ReportBuilder(title)
        b.source("routine", "r")
        b.markdown("body")
        await b.save()

    asyncio.run(go())


def test_default_attribution_is_hagent(reports_dir):
    _save("Plain report")
    entries, _ = rep.list_reports()
    assert entries[0]["agent"] == "hagent"
    # The chat's report lands in the root store.
    assert (reports_dir / "reports" / entries[0]["filename"]).exists()


def test_agent_report_lands_in_agent_dir(reports_dir):
    async def go():
        with rep.attribute_to("executor_manager"):
            b = rep.ReportBuilder("From expert")
            b.source("routine", "grid_check")
            b.markdown("y")
            await b.save()

    asyncio.run(go())

    entries, _ = rep.list_reports(agent="executor_manager")
    assert [e["title"] for e in entries] == ["From expert"]
    store = reports_dir / "agents" / "executor_manager" / "reports"
    assert (store / entries[0]["filename"]).exists()
    assert (store / rep.INDEX_NAME).exists()
    # Nothing leaked into the root store.
    assert not (reports_dir / "reports" / entries[0]["filename"]).exists()


def test_attribute_to_stamps_and_filters(reports_dir):
    _save("From chat")  # default -> hagent

    async def go():
        with rep.attribute_to("executor_manager"):
            b = rep.ReportBuilder("From expert")
            b.source("routine", "grid_check")
            b.markdown("y")
            await b.save()

    asyncio.run(go())

    assert sorted(e["agent"] for e in rep.list_reports()[0]) == [
        "executor_manager",
        "hagent",
    ]
    expert, _ = rep.list_reports(agent="executor_manager")
    assert [e["title"] for e in expert] == ["From expert"]
    chat, _ = rep.list_reports(agent="hagent")
    assert [e["title"] for e in chat] == ["From chat"]


def test_lookup_delete_and_raw_html_resolve_agent_store(reports_dir):
    async def go():
        with rep.attribute_to("mm"):
            b = rep.ReportBuilder("Spread report")
            b.source("routine", "analyzer")
            b.markdown("z")
            await b.save()
        return rep.get_last_report_id()

    rid = asyncio.run(go())

    assert rep.get_report(rid)["agent"] == "mm"
    raw, filename = rep.get_report_raw_html(rid)
    assert "Spread report" in raw

    assert asyncio.run(rep.delete_report(rid)) is True
    assert rep.get_report(rid) is None
    assert not (reports_dir / "agents" / "mm" / "reports" / filename).exists()


def test_update_in_place_stays_in_agent_store(reports_dir):
    async def go():
        with rep.attribute_to("mm"):
            b = rep.ReportBuilder("v1")
            b.source("routine", "analyzer")
            b.markdown("one")
            await b.save()
            rid = rep.get_last_report_id()
        # Update from OUTSIDE the attribution block — the entry's own store wins.
        b2 = rep.ReportBuilder("v2")
        b2.source("routine", "analyzer")
        b2.markdown("two")
        await b2.save(report_id=rid)
        return rid

    rid = asyncio.run(go())
    entry = rep.get_report(rid)
    assert entry["title"] == "v2"
    assert (reports_dir / "agents" / "mm" / "reports" / entry["filename"]).exists()


def test_per_store_cap_is_independent(reports_dir, monkeypatch):
    monkeypatch.setattr(rep, "MAX_REPORTS", 2)

    async def go():
        for i in range(3):
            with rep.attribute_to("mm"):
                b = rep.ReportBuilder(f"agent {i}")
                b.source("routine", "r")
                b.markdown("x")
                await b.save()
        b = rep.ReportBuilder("chat")
        b.source("routine", "r")
        b.markdown("x")
        await b.save()

    asyncio.run(go())
    agent_entries, _ = rep.list_reports(agent="mm")
    assert [e["title"] for e in agent_entries] == ["agent 2", "agent 1"]
    chat_entries, _ = rep.list_reports(agent="hagent")
    assert [e["title"] for e in chat_entries] == ["chat"]


def test_attribution_resets_after_block(reports_dir):
    async def go():
        with rep.attribute_to("executor_manager"):
            pass
        b = rep.ReportBuilder("After block")
        b.source("routine", "r")
        b.markdown("z")
        await b.save()

    asyncio.run(go())
    assert rep.list_reports()[0][0]["agent"] == "hagent"


def test_mcp_runner_stamps_agent_slug(reports_dir, tmp_path, monkeypatch):
    """The MCP routine runner must attribute an agent-targeted run's report to
    the agent slug — the same ``list_reports(agent=...)`` bucket the
    web runner uses. Regression test for CORR-027 (originally about
    composite strategy keys leaking into attribution)."""
    import hagent.agents.agent as agent_mod
    import routines.base as routines_base
    from mcp_servers.hagent.tools import routines as mcp_routines

    # Point both data roots (agents/, routines resolved relative to the
    # project root) at an isolated tmp tree.
    monkeypatch.setattr(agent_mod, "_DATA_ROOT", tmp_path / "agents")
    monkeypatch.setattr(routines_base, "_PROJECT_ROOT", tmp_path)

    # A real agent on disk so AgentStore().get(...) resolves.
    agent_dir = tmp_path / "agents" / "market_making_expert"
    agent_dir.mkdir(parents=True)
    (agent_dir / "AGENT.md").write_text(
        "---\nname: market_making_expert\n---\n\nBody.\n"
    )

    # A one-shot routine in the agent's routines dir, producing a report.
    routines_dir = routines_base.assistant_routines_dir("market_making_expert")
    routines_dir.mkdir(parents=True, exist_ok=True)
    (routines_dir / "probe.py").write_text(
        "from pydantic import BaseModel\n"
        "import hagent.reports as rep\n"
        "class Config(BaseModel):\n"
        '    """probe"""\n'
        "async def run(config, context):\n"
        "    b = rep.ReportBuilder('Probe report')\n"
        "    b.source('routine', 'probe')\n"
        "    b.markdown('body')\n"
        "    await b.save()\n"
        "    return 'done'\n"
    )

    # The routine normally runs in a disposable worker subprocess (§7.2),
    # which cannot see this test's monkeypatched tmp roots — dispatch the
    # worker's own logic in-process instead (same code path minus the fork),
    # so the attribution the worker applies is what gets asserted.
    import hagent.routines_worker as worker

    async def _inline_spawn(payload, timeout_s):
        return await worker._do_run(payload)

    monkeypatch.setattr(worker, "_spawn", _inline_spawn)

    asyncio.run(
        mcp_routines.run_routine("probe", {}, agent_slug="market_making_expert")
    )

    bare, _ = rep.list_reports(agent="market_making_expert")
    assert [e["title"] for e in bare] == ["Probe report"]
    # And the file itself is inside the agent's own reports dir.
    assert (
        reports_dir / "agents" / "market_making_expert" / "reports"
    ).is_dir()


def test_per_source_cap_recycles_own_slots(reports_dir, monkeypatch):
    """A high-frequency routine keeps only its newest N reports and never
    evicts other routines' reports from the store cap."""
    monkeypatch.setattr(rep, "MAX_REPORTS_PER_SOURCE", 2)

    async def go():
        for i in range(5):
            b = rep.ReportBuilder(f"tick {i}")
            b.source("routine", "position_checks")
            b.markdown("x")
            await b.save()
        b = rep.ReportBuilder("scan")
        b.source("routine", "market_scanner")
        b.markdown("y")
        await b.save()

    asyncio.run(go())
    entries, _ = rep.list_reports()
    titles = sorted(e["title"] for e in entries)
    assert titles == ["scan", "tick 3", "tick 4"]
