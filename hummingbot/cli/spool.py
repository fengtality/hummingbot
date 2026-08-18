"""File-spool command channel between the hbot CLI and a running engine.

The CLI and the engine share no socket; the only live channels are signals and
files under ``data/bot/`` (see :mod:`hummingbot.cli.bot`). This module adds a
request/response spool at ``data/bot/commands/``:

- the CLI writes ``req-<id>.json`` (atomically) and polls for ``res-<id>.json``;
- the engine-side strategy (``scripts/session_engine.py`` — or any V2 script
  that opts in) drains ``req-*.json`` on its tick, executes, and writes the
  matching ``res-<id>.json``.

One file per request, atomic writes, reader deletes — no locks, no partial
reads. Stale files are pruned by the engine so a crashed CLI can't grow the
dir unboundedly.
"""
import json
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from hummingbot.cli import bot

STALE_S = 600.0


def commands_dir() -> Path:
    return bot.bot_dir() / "commands"


def _req_file(req_id: str) -> Path:
    return commands_dir() / f"req-{req_id}.json"


def _res_file(req_id: str) -> Path:
    return commands_dir() / f"res-{req_id}.json"


def submit(payload: Dict[str, Any], *, timeout: float = 15.0) -> Dict[str, Any]:
    """CLI side: write one request and wait for the engine's response.

    Returns the response object. Raises ``TimeoutError`` if the engine did not
    answer within ``timeout`` seconds (bot not running a spool-draining
    strategy, or the engine is wedged).
    """
    req_id = uuid.uuid4().hex
    request = dict(payload, id=req_id, ts=time.time())
    bot._atomic_write(_req_file(req_id), json.dumps(request, default=str))
    deadline = time.time() + timeout
    res = _res_file(req_id)
    try:
        while time.time() < deadline:
            if res.exists():
                try:
                    response = json.loads(res.read_text())
                except json.JSONDecodeError:
                    time.sleep(0.05)  # racing the atomic replace; retry
                    continue
                res.unlink(missing_ok=True)
                return response
            time.sleep(0.1)
    finally:
        # On timeout, withdraw the request so a late-starting engine doesn't
        # execute a command the caller has given up on.
        _req_file(req_id).unlink(missing_ok=True)
    raise TimeoutError(
        f"engine did not answer within {timeout:g}s — is a spool-draining "
        f"strategy (session engine) running?")


def drain_requests(limit: int = 32) -> List[Dict[str, Any]]:
    """Engine side: read + delete pending requests, oldest first."""
    d = commands_dir()
    if not d.exists():
        return []
    requests: List[Dict[str, Any]] = []
    for path in sorted(d.glob("req-*.json"), key=lambda p: p.stat().st_mtime)[:limit]:
        try:
            request = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue  # partial write racing the atomic replace; next tick
        path.unlink(missing_ok=True)
        if isinstance(request, dict) and request.get("id"):
            requests.append(request)
    return requests


def write_response(req_id: str, payload: Dict[str, Any]) -> None:
    """Engine side: answer one request."""
    bot._atomic_write(_res_file(req_id), json.dumps(payload, default=str))


def prune_stale(now: Optional[float] = None) -> None:
    """Engine side: drop responses nobody collected and requests nobody answered."""
    d = commands_dir()
    if not d.exists():
        return
    now = now or time.time()
    for path in list(d.glob("req-*.json")) + list(d.glob("res-*.json")):
        try:
            if now - path.stat().st_mtime > STALE_S:
                path.unlink(missing_ok=True)
        except OSError:
            continue
