"""Keeping what a scheduled routine saw.

The gap this closes was one line: ``Scheduler._run_routine`` fired a routine
and discarded the result. Everything else a collector needs already existed —
durable schedules, independent start/stop, disposable workers, atomic writes.
*A collector is a scheduled routine whose output is kept.*

That makes it general for free. A token scan, a prediction-market board, a
Twitter search for ticker mentions, commit counts on a repo — anything
expressible as a routine becomes a stream, and a stream is what
``improvement-system.md`` §2.1.1 calls an observation source whose provider
serves no history.

**Two layers, kept separate.** *Collection* appends what a routine returned,
knowing nothing about entities or outcomes. *Consumption* joins streams into a
dataset. Outcome resolution is usually just another collector ("price these
mints", "resolve these markets"), so the second layer is a join rather than a
subsystem.

**What is persisted.** A ``RoutineResult``'s ``table_data`` is the structured
observation — rows a strategy can read back. Prose is not: a fixture assembled
from text is a fixture nobody can replay a decision against. A routine that
returns no rows records an *empty observation*, which is a real fact about that
moment and not the same as never having looked.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path


class StreamError(RuntimeError):
    pass


def streams_root() -> Path:
    override = os.environ.get("HAGENT_DATA_ROOT")
    root = Path(override) if override else Path(__file__).resolve().parent.parent / "data"
    return root / "streams"


@dataclass(frozen=True)
class Observation:
    """One firing of a collector: when it looked, and what it saw."""

    ts_ms: int
    rows: list[dict]
    routine: str
    agent_slug: str = ""

    def to_dict(self) -> dict:
        return {
            "ts_ms": self.ts_ms,
            "routine": self.routine,
            "agent_slug": self.agent_slug,
            "rows": self.rows,
            # Every row of every stream is something we WATCHED happen, never
            # something a provider told us about the past. Recorded per
            # observation so a later backfilled source cannot be mistaken for
            # one, and lookahead cannot enter through the back door.
            "provenance": "observed",
        }


_lock = threading.Lock()


def stream_path(name: str, root: Path | None = None) -> Path:
    if not name or "/" in name or name.startswith("."):
        raise StreamError(f"invalid stream name: {name!r}")
    return (root or streams_root()) / f"{name}.jsonl"


def append(observation: Observation, *, name: str, root: Path | None = None) -> Path:
    """Append one observation. Append-only and atomic per line."""
    path = stream_path(name, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(observation.to_dict(), sort_keys=True, separators=(",", ":"))
    with _lock:
        with path.open("a") as handle:
            handle.write(line + "\n")
    return path


def read(name: str, root: Path | None = None) -> list[dict]:
    path = stream_path(name, root)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _rows_of(entry: dict) -> list[dict]:
    return [row for row in (entry.get("rows") or ()) if isinstance(row, dict)]


def row_contract(entries: list[dict]) -> frozenset[str]:
    """The fields this collector currently puts on EVERY row it records.

    Derived from the newest observation, never declared: a contract written
    down somewhere else can describe a shape the collector stopped producing,
    and the point of this is to know what it produces now. The intersection
    across the observation's rows, not the union, so a field that only some
    rows happen to carry does not become a promise.
    """
    for entry in reversed(entries):
        rows = _rows_of(entry)
        if rows:
            return frozenset.intersection(*(frozenset(row) for row in rows))
    return frozenset()


def schema_epoch(entries: list[dict], contract: frozenset[str]) -> int:
    """``ts_ms`` of the oldest observation from which the contract holds unbroken.

    A stream is append-only and a fixture takes the whole file, so rows written
    before a collector learned to capture a field sit in every fold forever —
    politely emptying a strategy's candidate set in one agent, and raising
    inside ``decide()`` in another. Neither says which rows are the problem.

    The epoch is where the CURRENT row shape starts and never lapses again.
    Anything older is history the collector cannot honour, and a row-shape
    change costs a defined amount of it rather than all of it. An observation
    with no rows breaks nothing — a scan that found nothing is a real
    observation, and it makes no promise about fields.
    """
    if not contract:
        return int(min((e["ts_ms"] for e in entries), default=0))
    epoch = 0
    for entry in sorted(entries, key=lambda e: int(e["ts_ms"])):
        rows = _rows_of(entry)
        if any(not contract <= frozenset(row) for row in rows):
            # A later violation moves the epoch forward: the guarantee has to
            # be unbroken from the epoch on, or a fold could still straddle one.
            epoch = 0
        elif not epoch:
            epoch = int(entry["ts_ms"])
    return epoch


@dataclass(frozen=True)
class StreamCoverage:
    """What a stream holds, and where it stopped looking.

    ``gaps`` are spans where the collector did not fire on its declared
    cadence. A window spanning one is not the window it claims to be, so it is
    reported rather than smoothed over — the same rule candle gaps follow.

    ``usable_since_ms`` is the schema epoch: held observations older than it
    carry a row shape this collector no longer produces, so they are counted
    but not offered.
    """

    name: str
    observations: int = 0
    rows: int = 0
    start_ms: int = 0
    end_ms: int = 0
    cadence_s: int = 0
    gaps: tuple[tuple[int, int], ...] = ()
    usable_since_ms: int = 0
    usable_observations: int = 0
    contract: tuple[str, ...] = ()

    @property
    def span_days(self) -> float:
        return (self.end_ms - self.start_ms) / 86_400_000.0 if self.observations else 0.0

    @property
    def usable_span_days(self) -> float:
        if not self.usable_observations:
            return 0.0
        return (self.end_ms - self.usable_since_ms) / 86_400_000.0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "observations": self.observations,
            "rows": self.rows,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "span_days": round(self.span_days, 3),
            "cadence_s": self.cadence_s,
            "gaps": [list(g) for g in self.gaps],
            "usable_since_ms": self.usable_since_ms,
            "usable_observations": self.usable_observations,
            "usable_span_days": round(self.usable_span_days, 3),
            "contract": list(self.contract),
        }


def coverage(name: str, *, cadence_s: int = 0, root: Path | None = None) -> StreamCoverage:
    """Read a stream's coverage without loading it into a dataset.

    A declared cadence makes gaps detectable: expected-versus-actual spacing is
    arithmetic, so a collector that was stopped for two days cannot pass as one
    that ran continuously.
    """
    entries = read(name, root)
    if not entries:
        return StreamCoverage(name=name, cadence_s=cadence_s)
    stamps = sorted(int(e["ts_ms"]) for e in entries)
    gaps: list[tuple[int, int]] = []
    if cadence_s:
        # Two missed firings, not one: a single late tick is scheduler jitter,
        # not a hole in the record.
        tolerance = cadence_s * 1000 * 2
        gaps = [
            (prev, nxt) for prev, nxt in zip(stamps, stamps[1:]) if nxt - prev > tolerance
        ]
    contract = row_contract(entries)
    epoch = schema_epoch(entries, contract)
    return StreamCoverage(
        name=name,
        observations=len(entries),
        rows=sum(len(e.get("rows") or ()) for e in entries),
        start_ms=stamps[0],
        end_ms=stamps[-1],
        cadence_s=cadence_s,
        gaps=tuple(gaps),
        usable_since_ms=epoch,
        usable_observations=sum(1 for ts in stamps if epoch and ts >= epoch),
        contract=tuple(sorted(contract)),
    )


def declared_cadence_s(name: str) -> int:
    """The cadence ``name``'s collector is scheduled at, from the schedule store.

    Gap detection has been built and unwired since it was written: ``coverage``
    computes gaps only when handed a cadence, and no production caller handed
    it one — so the declared cadence sat in ``store/schedules.json`` and the
    arithmetic that would have used it never ran. Derived from the schedule
    rather than passed down by every caller, because the schedule is the thing
    that decides when the collector actually fires.

    Returns 0 for a stream with no schedule, which is honest: nothing declared
    a cadence, so nothing was promised, and no spacing counts as a hole.
    """
    from hagent.agents.scheduler import RoutineScheduleStore

    for entry in RoutineScheduleStore().load().values():
        if entry.get("disabled"):
            continue
        if stream_name_for(str(entry.get("routine") or ""), str(entry.get("agent_slug") or "")) != name:
            continue
        return _cron_cadence_s(str(entry.get("cron") or ""))
    return 0


def _cron_cadence_s(cron: str) -> int:
    """Seconds between firings of a fixed-interval 5-field cron, else 0.

    Only the ``*/N`` forms this system actually schedules collectors with. A
    cron whose spacing is not constant has no single cadence, and inventing one
    would put a fabricated number underneath a gap verdict.
    """
    fields = cron.split()
    if len(fields) != 5:
        return 0
    minute, hour, dom, month, dow = fields
    if (dom, month, dow) != ("*", "*", "*"):
        return 0
    if hour == "*" and minute.startswith("*/"):
        try:
            return max(0, int(minute[2:])) * 60
        except ValueError:
            return 0
    if minute.isdigit() and hour.startswith("*/"):
        try:
            return max(0, int(hour[2:])) * 3600
        except ValueError:
            return 0
    if minute.isdigit() and hour == "*":
        return 3600
    return 0


def stream_name_for(routine: str, agent_slug: str = "") -> str:
    """One stream per (agent, routine). An agent's collector is its own: two
    agents scanning the same source with different params are watching two
    different things, and merging them would silently mix populations."""
    return f"{agent_slug}__{routine}" if agent_slug else routine


def persist_rows(rows, *, routine: str, agent_slug: str, ts_ms: int,
                 root: Path | None = None) -> Observation | None:
    """Keep one firing's structured rows.

    Takes rows rather than a result object because the two producers disagree
    on shape — a routine run in-process returns a ``RoutineResult``, one run in
    the worker returns its dict form. Extracting at the call site keeps this
    from having to know, or from guessing wrong and silently recording nothing.

    ``None`` for a routine with no structured output at all: a prose-only
    report is not an observation, and storing its text would build a stream
    nothing can replay against. An EMPTY row list is different — it records
    that the collector looked and saw nothing, which is a real fact about that
    moment and not the same as never having looked.
    """
    if rows is None:
        return None
    observation = Observation(
        ts_ms=int(ts_ms),
        rows=[dict(row) for row in rows],
        routine=routine,
        agent_slug=agent_slug,
    )
    append(observation, name=stream_name_for(routine, agent_slug), root=root)
    return observation
