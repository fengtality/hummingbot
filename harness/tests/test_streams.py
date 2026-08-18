"""A collector is a scheduled routine whose output is kept.

The gap was one line: the scheduler fired a routine and discarded the result.
Everything else already existed. These pin what "kept" means, and the two
honesty rules the store carries — provenance and gaps.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from hagent.streams import StreamError, coverage, persist_rows, read, stream_name_for


def test_an_observation_records_when_it_looked_and_what_it_saw(tmp_path):
    persist_rows(
        [{"mint": "ABC", "volume": 1000}],
        routine="scan_trending",
        agent_slug="memecoin",
        ts_ms=1_700_000_000_000,
        root=tmp_path,
    )

    entries = read("memecoin__scan_trending", tmp_path)

    assert len(entries) == 1
    assert entries[0]["rows"] == [{"mint": "ABC", "volume": 1000}]
    assert entries[0]["ts_ms"] == 1_700_000_000_000


def test_every_row_is_marked_observed_not_backfilled(tmp_path):
    """A provider's history endpoint may serve revised values nobody could
    have seen live. Marking provenance per observation is what stops a
    backfilled span from later passing as a watched one."""
    persist_rows([], routine="scan", agent_slug="a", ts_ms=1, root=tmp_path)

    assert read("a__scan", tmp_path)[0]["provenance"] == "observed"


def test_seeing_nothing_is_an_observation(tmp_path):
    """Different from never having looked. A scan that returns no candidates
    is a real fact about that moment, and a dataset that silently omits those
    moments overstates how often the strategy had something to act on."""
    recorded = persist_rows([], routine="scan", agent_slug="a", ts_ms=1, root=tmp_path)

    assert recorded is not None
    assert recorded.rows == []
    assert len(read("a__scan", tmp_path)) == 1


def test_a_prose_only_routine_records_nothing(tmp_path):
    """A stream built from text is one nothing can replay a decision against."""
    assert persist_rows(None, routine="r", agent_slug="a", ts_ms=1, root=tmp_path) is None
    assert read("a__r", tmp_path) == []


def test_streams_are_per_agent_and_routine():
    """Two agents scanning the same source with different params are watching
    two different things; merging them would mix populations silently."""
    assert stream_name_for("scan", "alpha") == "alpha__scan"
    assert stream_name_for("scan", "beta") != stream_name_for("scan", "alpha")
    assert stream_name_for("scan") == "scan"


@pytest.mark.parametrize("name", ["", "../../etc/passwd", ".hidden", "a/b"])
def test_a_stream_name_cannot_escape_its_directory(name):
    with pytest.raises(StreamError, match="invalid stream name"):
        read(name)


def test_appends_accumulate(tmp_path):
    for i in range(3):
        persist_rows([{"i": i}], routine="r", agent_slug="a", ts_ms=i, root=tmp_path)

    assert [e["rows"][0]["i"] for e in read("a__r", tmp_path)] == [0, 1, 2]


# -- coverage ---------------------------------------------------------------


def test_coverage_of_an_empty_stream_is_not_an_error(tmp_path):
    empty = coverage("nothing", cadence_s=60, root=tmp_path)

    assert empty.observations == 0
    assert empty.span_days == 0.0


def test_coverage_counts_observations_and_rows(tmp_path):
    minute = 60_000
    for i in range(4):
        persist_rows(
            [{"x": 1}, {"x": 2}],
            routine="r",
            agent_slug="a",
            ts_ms=i * minute,
            root=tmp_path,
        )

    held = coverage("a__r", cadence_s=60, root=tmp_path)

    assert held.observations == 4
    assert held.rows == 8
    assert held.gaps == ()


def test_a_stopped_collector_leaves_a_gap_that_is_reported(tmp_path):
    """A window spanning a hole is not the window it claims to be. Same rule
    candle gaps follow: report it, never smooth it over."""
    minute = 60_000
    for ts in (0, minute, 20 * minute, 21 * minute):
        persist_rows([{"x": 1}], routine="r", agent_slug="a", ts_ms=ts, root=tmp_path)

    held = coverage("a__r", cadence_s=60, root=tmp_path)

    assert held.gaps == ((minute, 20 * minute),)


def test_one_late_firing_is_jitter_not_a_gap(tmp_path):
    """Scheduler jitter is not a hole in the record, and reporting it as one
    would make every real stream look broken."""
    minute = 60_000
    for ts in (0, minute, 2 * minute + 30_000):
        persist_rows([{"x": 1}], routine="r", agent_slug="a", ts_ms=ts, root=tmp_path)

    assert coverage("a__r", cadence_s=60, root=tmp_path).gaps == ()


def test_without_a_declared_cadence_no_gap_can_be_claimed(tmp_path):
    """Gap detection is expected-versus-actual arithmetic. With no expectation
    there is no arithmetic, and inventing one would manufacture findings."""
    persist_rows([{"x": 1}], routine="r", agent_slug="a", ts_ms=0, root=tmp_path)
    persist_rows([{"x": 1}], routine="r", agent_slug="a", ts_ms=99_999_999, root=tmp_path)

    assert coverage("a__r", root=tmp_path).gaps == ()


# -- the scheduler seam -----------------------------------------------------


def test_the_scheduler_keeps_a_collectors_output(tmp_path, monkeypatch):
    """The one line that was missing."""
    import hagent.streams as streams
    from hagent.agents.scheduler import Scheduler

    monkeypatch.setattr(streams, "streams_root", lambda: tmp_path)

    Scheduler._keep(
        {"routine": "scan", "agent_slug": "memecoin", "collect": True},
        {"result": {"table_data": [{"mint": "ABC"}]}},
        "2026-07-26T00:00:00+00:00",
    )

    assert read("memecoin__scan", tmp_path)[0]["rows"] == [{"mint": "ABC"}]


def test_an_ordinary_schedule_is_not_a_collector(tmp_path, monkeypatch):
    """Streaming every scheduled report would fill the store with rows nothing
    reads. Collection is opt-in per schedule."""
    import hagent.streams as streams
    from hagent.agents.scheduler import Scheduler

    monkeypatch.setattr(streams, "streams_root", lambda: tmp_path)

    Scheduler._keep(
        {"routine": "scan", "agent_slug": "memecoin", "collect": False},
        {"result": {"table_data": [{"mint": "ABC"}]}},
        "2026-07-26T00:00:00+00:00",
    )

    assert read("memecoin__scan", tmp_path) == []


def test_a_failed_persist_never_fails_the_fire(tmp_path, monkeypatch):
    """The routine already ran and its side effects already happened. Losing
    the observation is bad; re-firing the routine to retry it is worse."""
    import hagent.streams as streams
    from hagent.agents.scheduler import Scheduler

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(streams, "persist_rows", _boom)

    Scheduler._keep(
        {"routine": "scan", "agent_slug": "a", "collect": True},
        {"result": {"table_data": [{"x": 1}]}},
        "2026-07-26T00:00:00+00:00",
    )


def test_an_in_process_runner_result_is_read_too(tmp_path, monkeypatch):
    """The worker returns a dict; an injected runner returns a RoutineResult.
    Reading rows at the call site is what keeps the store from guessing."""
    import hagent.streams as streams
    from hagent.agents.scheduler import Scheduler

    monkeypatch.setattr(streams, "streams_root", lambda: tmp_path)

    Scheduler._keep(
        {"routine": "scan", "agent_slug": "a", "collect": True},
        SimpleNamespace(table_data=[{"x": 7}]),
        "2026-07-26T00:00:00+00:00",
    )

    assert read("a__scan", tmp_path)[0]["rows"] == [{"x": 7}]


def test_the_poll_loop_actually_calls_keep(tmp_path, monkeypatch):
    """Wiring, not the helper.

    Testing _keep directly leaves the one line that was missing uncovered —
    removing the call from the poll loop passed the whole suite. This fires a
    real schedule through poll_once instead.
    """
    import asyncio
    from datetime import datetime, timezone

    import hagent.streams as streams
    from hagent.agents.scheduler import RoutineScheduleStore, Scheduler

    monkeypatch.setattr(streams, "streams_root", lambda: tmp_path)
    store = RoutineScheduleStore(tmp_path / "schedules.json")
    store.upsert(
        "sched-1",
        {
            # A routine that really exists: the poll loop disables a schedule
            # whose target is gone, and would skip the fire entirely.
            "routine": "mean_reversion_signal",
            "agent_slug": "",
            "config": {},
            "cron": "* * * * *",
            "tz": "UTC",
            "last_fired": "",
            "disabled": False,
            "collect": True,
        },
    )

    async def _runner(entry):
        return {"result": {"table_data": [{"seen": entry["routine"]}]}}

    scheduler = Scheduler(routine_store=store, routine_runner=_runner)
    scheduler._last_poll = datetime(2026, 7, 15, 10, 59, tzinfo=timezone.utc)
    asyncio.run(scheduler.poll_once(now=datetime(2026, 7, 15, 11, 2, tzinfo=timezone.utc)))

    entries = read("mean_reversion_signal", tmp_path)
    assert entries, "the poll loop fired the collector but kept nothing"
    assert entries[0]["rows"] == [{"seen": "mean_reversion_signal"}]


# -- schema epoch: what a row-shape change costs ---------------------------


def _obs(ts_ms: int, rows: list[dict]) -> dict:
    return {"ts_ms": ts_ms, "rows": rows}


def test_the_contract_is_what_the_collector_records_now():
    from hagent.streams import row_contract

    entries = [
        _obs(1_000, [{"mint": "A"}, {"mint": "B"}]),
        _obs(2_000, [{"mint": "A", "price": 1.0}, {"mint": "B", "price": 2.0}]),
    ]
    assert row_contract(entries) == frozenset({"mint", "price"})


def test_a_field_only_some_rows_carry_is_not_a_promise():
    from hagent.streams import row_contract

    entries = [_obs(1_000, [{"mint": "A", "spread": 0.01}, {"mint": "B"}])]
    assert row_contract(entries) == frozenset({"mint"})


def test_the_epoch_starts_where_the_current_shape_starts():
    from hagent.streams import row_contract, schema_epoch

    entries = [
        _obs(1_000, [{"mint": "A"}]),
        _obs(2_000, [{"mint": "A"}]),
        _obs(3_000, [{"mint": "A", "price": 1.0}]),
        _obs(4_000, [{"mint": "A", "price": 2.0}]),
    ]
    assert schema_epoch(entries, row_contract(entries)) == 3_000


def test_a_later_lapse_moves_the_epoch_forward():
    """The guarantee has to be unbroken, or a fold could still straddle one."""
    from hagent.streams import schema_epoch

    entries = [
        _obs(1_000, [{"mint": "A", "price": 1.0}]),
        _obs(2_000, [{"mint": "A"}]),  # the collector regressed for one firing
        _obs(3_000, [{"mint": "A", "price": 3.0}]),
    ]
    assert schema_epoch(entries, frozenset({"mint", "price"})) == 3_000


def test_an_empty_observation_breaks_nothing():
    """A scan that found nothing is a real observation, promising no fields."""
    from hagent.streams import schema_epoch

    entries = [
        _obs(1_000, [{"mint": "A", "price": 1.0}]),
        _obs(2_000, []),
        _obs(3_000, [{"mint": "A", "price": 3.0}]),
    ]
    assert schema_epoch(entries, frozenset({"mint", "price"})) == 1_000


def test_coverage_reports_held_and_usable_separately(tmp_path):
    from hagent.streams import Observation, append, coverage

    for ts, rows in (
        (1_000, [{"mint": "A"}]),
        (2_000, [{"mint": "A", "price": 1.0}]),
        (3_000, [{"mint": "A", "price": 2.0}]),
    ):
        append(Observation(ts_ms=ts, rows=rows, routine="scan"), name="s", root=tmp_path)
    held = coverage("s", root=tmp_path)
    assert held.observations == 3
    assert held.usable_observations == 2
    assert held.usable_since_ms == 2_000


# -- the declared cadence, which nothing used to read ----------------------


def test_a_fixed_interval_cron_has_a_cadence():
    from hagent.streams import _cron_cadence_s

    assert _cron_cadence_s("*/5 * * * *") == 300
    assert _cron_cadence_s("0 */2 * * *") == 7200
    assert _cron_cadence_s("17 * * * *") == 3600


def test_a_cron_with_no_constant_spacing_declares_no_cadence():
    """Inventing one would put a fabricated number under a gap verdict."""
    from hagent.streams import _cron_cadence_s

    assert _cron_cadence_s("0 3 * * 1") == 0  # weekly
    assert _cron_cadence_s("*/5 9-17 * * *") == 0  # only during the day
    assert _cron_cadence_s("nonsense") == 0


def test_an_unscheduled_stream_promises_no_cadence(monkeypatch):
    from hagent import streams

    class _Store:
        def load(self):
            return {}

    monkeypatch.setattr("hagent.agents.scheduler.RoutineScheduleStore", _Store)
    assert streams.declared_cadence_s("some__stream") == 0


def test_a_disabled_schedule_promises_no_cadence(monkeypatch):
    from hagent import streams

    class _Store:
        def load(self):
            return {
                "id": {
                    "routine": "scan",
                    "agent_slug": "an_agent",
                    "cron": "*/5 * * * *",
                    "disabled": True,
                }
            }

    monkeypatch.setattr("hagent.agents.scheduler.RoutineScheduleStore", _Store)
    assert streams.declared_cadence_s("an_agent__scan") == 0
