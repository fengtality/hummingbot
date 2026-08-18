"""The bot-run register — harness state in the agent's folder, nothing more.

One append-only JSONL per agent at ``agents/{slug}/bot_runs.jsonl`` holding
``run_start`` / ``run_stop`` records. This is run METADATA only (artifact
hash, bot name, mode, reasons) — trades, positions, and performance live in
hummingbot's own records and are read on demand through the hbot CLI
(§3.3 of docs/harness-architecture.md: hagent keeps no trade store).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from hagent.agents.agent import agents_data_root


class RunlogError(RuntimeError):
    pass


def _path(agent: str) -> Path:
    return agents_data_root() / agent / "bot_runs.jsonl"


def append(agent: str, record: dict) -> dict:
    record = dict(record)
    record.setdefault("ts", time.time())
    record.setdefault("agent", agent)
    if record.get("type") not in ("run_start", "run_stop"):
        raise RunlogError(f"bot_runs records are run_start|run_stop, not {record.get('type')!r}")
    if not record.get("run_id"):
        raise RunlogError("record needs a run_id")
    path = _path(agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())
    return record


def read(agent: str) -> list[dict]:
    path = _path(agent)
    if not path.exists():
        return []
    records = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # torn tail line; the record it held never happened
    return records


def current(agent: str) -> Optional[dict]:
    """The agent's open bot run (its ``run_start`` record), or None."""
    open_runs: dict[str, dict] = {}
    for record in read(agent):
        if record.get("type") == "run_start":
            open_runs[record["run_id"]] = record
        elif record.get("type") == "run_stop":
            open_runs.pop(record.get("run_id"), None)
    if not open_runs:
        return None
    return list(open_runs.values())[-1]


def agents_with_runs() -> list[str]:
    root = agents_data_root()
    if not root.exists():
        return []
    return sorted(p.parent.name for p in root.glob("*/bot_runs.jsonl"))
