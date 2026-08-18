"""Durable long-running jobs — the §3.8 task substrate.

One substrate, two presentations: long tools (sweep, backtest batch, smoke,
eval run) never block a tool call. The MCP layer submits work here over the
control socket; the BACKEND (``hagent serve``) runs it — a harness
disconnecting mid-sweep changes nothing — and the result is durable on
disk (default TTL 48h: it must survive until an operator's next session).

Doors:

- **Compat door (live today):** the long tools return ``{job_id, status}``
  immediately and a ``job_status`` tool serves status/result. This is what
  capability-less harnesses (Claude Code today) use.
- **Protocol door (when the SDK ships it):** the mcp python-sdk v2 in this
  venv exposes the generic ``Extension`` mechanism but does NOT yet ship
  the ``io.modelcontextprotocol/tasks`` extension the plan targets. When it
  lands, it plugs in as a thin adapter over THIS store — same IDs, same
  records — and the migration stays a client-side event. The compat door
  must never grow features the protocol door wouldn't have (plan risk #6).

Restart semantics, stated honestly: results are durable; running work is
not resumable mid-computation. A job that was ``working`` when the backend
died is marked ``interrupted`` by the startup sweep — the caller re-submits
the stage (the experiment log is the cross-stage resume point).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

DEFAULT_TTL_S = 48 * 3600.0

STATUSES = ("working", "completed", "failed", "cancelled", "interrupted")


def _jobs_dir() -> Path:
    override = os.environ.get("HAGENT_DATA_ROOT")
    root = Path(override) if override else Path(__file__).resolve().parent.parent / "data"
    return root / "jobs"


class UnknownJobError(KeyError):
    pass


class JobStore:
    """Durable on-disk job records: one JSON file per job id."""

    def __init__(self, root: Path | None = None):
        self.root = root or _jobs_dir()

    def _path(self, job_id: str) -> Path:
        return self.root / f"{job_id}.json"

    def create(self, kind: str, params: dict) -> dict:
        self.root.mkdir(parents=True, exist_ok=True)
        record = {
            "job_id": f"job-{int(time.time())}-{secrets.token_hex(4)}",
            "kind": kind,
            "params": params,
            "status": "working",
            "created_at": time.time(),
            "updated_at": time.time(),
            "ttl_s": DEFAULT_TTL_S,
            "result": None,
            "error": None,
        }
        self._write(record)
        return record

    def _write(self, record: dict) -> None:
        record["updated_at"] = time.time()
        path = self._path(record["job_id"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=2, default=str))
        tmp.replace(path)

    def get(self, job_id: str) -> dict:
        path = self._path(job_id)
        if not path.exists():
            raise UnknownJobError(
                f"unknown job {job_id!r} (expired past its TTL, or never existed)"
            )
        return json.loads(path.read_text())

    def finish(self, job_id: str, *, result: Any = None, error: str | None = None) -> dict:
        record = self.get(job_id)
        record["status"] = "failed" if error else "completed"
        record["result"] = result
        record["error"] = error
        self._write(record)
        return record

    def list(self) -> list[dict]:
        if not self.root.exists():
            return []
        out = []
        for path in sorted(self.root.glob("job-*.json")):
            try:
                out.append(json.loads(path.read_text()))
            except json.JSONDecodeError:
                log.warning("unreadable job record %s", path)
        return out

    def sweep(self) -> dict:
        """Startup housekeeping: expire past-TTL records, mark orphaned
        ``working`` jobs interrupted (the process that ran them is gone)."""
        expired = interrupted = 0
        now = time.time()
        for record in self.list():
            if now - record["created_at"] > record.get("ttl_s", DEFAULT_TTL_S):
                self._path(record["job_id"]).unlink(missing_ok=True)
                expired += 1
            elif record["status"] == "working":
                record["status"] = "interrupted"
                record["error"] = "backend restarted while the job was running — re-submit"
                self._write(record)
                interrupted += 1
        return {"expired": expired, "interrupted": interrupted}


#: kind -> async callable(params) -> result. Registered by the modules that
#: own the work (improve stages, backtest batch); the runner never imports
#: them — a job kind nobody registered fails loudly at submit.
_KINDS: dict[str, Callable[[dict], Awaitable[Any]]] = {}


def register_kind(kind: str, fn: Callable[[dict], Awaitable[Any]]) -> None:
    _KINDS[kind] = fn


class JobRunner:
    """Runs registered job kinds as asyncio tasks in the backend process."""

    def __init__(self, store: JobStore | None = None):
        self.store = store or JobStore()
        self._tasks: dict[str, asyncio.Task] = {}

    def submit(self, kind: str, params: dict) -> dict:
        fn = _KINDS.get(kind)
        if fn is None:
            raise ValueError(
                f"unknown job kind {kind!r} (registered: {sorted(_KINDS)})"
            )
        record = self.store.create(kind, params)
        job_id = record["job_id"]

        async def _run() -> None:
            try:
                result = await fn(params)
                self.store.finish(job_id, result=result)
            except Exception as e:
                log.exception("job %s (%s) failed", job_id, kind)
                self.store.finish(job_id, error=f"{type(e).__name__}: {e}")
            finally:
                self._tasks.pop(job_id, None)

        self._tasks[job_id] = asyncio.get_event_loop().create_task(_run())
        return {"job_id": job_id, "status": "working", "kind": kind}

    def status(self, job_id: str) -> dict:
        return self.store.get(job_id)

    def cancel(self, job_id: str) -> dict:
        task = self._tasks.pop(job_id, None)
        if task is not None:
            task.cancel()
        record = self.store.get(job_id)
        if record["status"] == "working":
            record["status"] = "cancelled"
            self.store._write(record)
        return record


_runner: JobRunner | None = None


def get_runner() -> JobRunner:
    global _runner
    if _runner is None or _runner.store.root != _jobs_dir():
        _runner = JobRunner()
    return _runner
