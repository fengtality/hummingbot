"""Nothing watched the one process everything else waits on.

Collection is the improvement loop's binding constraint, and it was the only
part of the system with no health surface. A collector stops the moment
``hagent serve`` stops, the scheduler deliberately does not backfill, and the
resulting hole is permanent — yet the loop's own data check reads ``ready``
off history it already holds, so an agent whose stream stopped growing keeps
reporting healthy.

The same shape as the staleness check in ``test_doctor_server_code``: what
matters is not that the row says ``ok`` when things are fine, but that it can
say something else when they are not.
"""

from __future__ import annotations

import pytest
from hagent.cli.commands import doctor as doctor_mod


def _entry(slug: str, *, cron: str = "*/5 * * * *", last_fired: str, collect=True):
    return {
        "agent_slug": slug,
        "routine": f"scan_{slug}",
        "cron": cron,
        "collect": collect,
        "disabled": False,
        "last_fired": last_fired,
    }


@pytest.fixture
def schedules(monkeypatch):
    def _install(entries: dict):
        monkeypatch.setattr(
            "hagent.agents.scheduler.RoutineScheduleStore.load",
            lambda self: entries,
        )
        # The remedy text asks the socket whether the server is up; keep the
        # test off the real one.
        monkeypatch.setattr(doctor_mod, "_server_up", lambda: True)

    return _install


def test_a_collector_that_stopped_firing_is_reported(schedules, monkeypatch):
    monkeypatch.setattr(doctor_mod.time, "time", lambda: 1785126000.0)  # 04:20 UTC
    schedules(
        {
            "a": _entry("fresh", last_fired="2026-07-27T04:15:00+00:00"),
            "b": _entry("stopped", last_fired="2026-07-27T03:00:00+00:00"),
        }
    )
    row = doctor_mod._collectors_row()
    assert row["status"] == "warn"
    assert "1 of 2" in row["detail"]
    assert "stopped" in row["detail"]
    # The cost is what makes this worth surfacing, so it belongs in the row.
    assert "permanent" in row["detail"]


def test_a_collector_inside_its_cadence_is_not_late(schedules, monkeypatch):
    monkeypatch.setattr(doctor_mod.time, "time", lambda: 1785126000.0)
    schedules({"a": _entry("fresh", last_fired="2026-07-27T04:15:00+00:00")})
    row = doctor_mod._collectors_row()
    assert row["status"] == "ok"
    assert "1 firing on cadence" in row["detail"]


def test_a_collector_that_never_fired_is_stale_not_fresh(schedules, monkeypatch):
    """An empty ``last_fired`` is the scheduled-but-never-ran case, which is
    exactly what a mis-scheduled collector looks like on day one."""
    monkeypatch.setattr(doctor_mod.time, "time", lambda: 1785126000.0)
    schedules({"a": _entry("never", last_fired="")})
    row = doctor_mod._collectors_row()
    assert row["status"] == "warn"
    assert "never fired" in row["detail"]


def test_a_cron_with_no_constant_spacing_is_not_judged(schedules, monkeypatch):
    """A weekly cron has no cadence. Inventing one would put a fabricated
    deadline underneath a staleness verdict — the same reason
    ``_cron_cadence_s`` refuses these for gap detection."""
    monkeypatch.setattr(doctor_mod.time, "time", lambda: 1785126000.0)
    schedules(
        {"a": _entry("weekly", cron="0 3 * * 1", last_fired="2026-01-01T00:00:00+00:00")}
    )
    row = doctor_mod._collectors_row()
    assert row["status"] == "ok"
    assert "not judged" in row["detail"]


def test_a_stale_row_still_reports_what_it_could_not_judge(schedules, monkeypatch):
    """A warn must not quietly drop the unjudged count — otherwise the row
    reads as a complete verdict over collectors it never looked at."""
    monkeypatch.setattr(doctor_mod.time, "time", lambda: 1785126000.0)
    schedules(
        {
            "a": _entry("stopped", last_fired="2026-07-27T03:00:00+00:00"),
            "b": _entry("weekly", cron="0 3 * * 1", last_fired="2026-01-01T00:00:00+00:00"),
        }
    )
    row = doctor_mod._collectors_row()
    assert row["status"] == "warn"
    assert "1 of 1" in row["detail"]
    assert "not judged" in row["detail"]


def test_no_collectors_scheduled_is_not_a_warning(schedules):
    schedules({})
    assert doctor_mod._collectors_row()["status"] == "ok"


def test_a_disabled_collector_is_not_judged_as_stale(schedules, monkeypatch):
    monkeypatch.setattr(doctor_mod.time, "time", lambda: 1785126000.0)
    entries = {"a": _entry("off", last_fired="2026-01-01T00:00:00+00:00")}
    entries["a"]["disabled"] = True
    schedules(entries)
    assert doctor_mod._collectors_row()["status"] == "ok"


def test_a_non_collecting_schedule_is_out_of_scope(schedules, monkeypatch):
    """Only collectors grow observation history; an ordinary routine schedule
    falling behind is not this row's question."""
    monkeypatch.setattr(doctor_mod.time, "time", lambda: 1785126000.0)
    schedules({"a": _entry("report", last_fired="2026-01-01T00:00:00+00:00", collect=False)})
    assert doctor_mod._collectors_row()["status"] == "ok"
