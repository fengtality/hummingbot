"""Subprocess wrapper over the hbot CLI — the bot lane's entire transport.

Every call shells out to ``hbot <command> --json`` and branches on the CLI's
stable exit codes (0 ok / 1 error / 2 not-found / 3 not-running / 4 config
error / 5 timeout) — never on prose. Credentials are hummingbot's own:
connector keys live in the repo's ``conf/`` keystore (``hbot connect``), and
the keystore password reaches the CLI as ``HBOT_PASSWORD`` from the
operator's environment (this wrapper passes the environment through and adds
nothing).

The hummingbot install is THIS repo — the harness lives at
``<hummingbot>/harness``, so the install root is simply the repo root
(overridable via ``HAGENT_HUMMINGBOT_REPO``). The interpreter comes from
``HAGENT_HBOT_PYTHON`` or the ``hbot`` console script on PATH — hummingbot
runs in its own environment, not hagent's.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

# hbot's stable exit codes (hummingbot/cli/output.py ExitCode).
OK = 0
ERROR = 1
NOT_FOUND = 2
NOT_RUNNING = 3
CONFIG_ERROR = 4
TIMEOUT = 5


class HbotError(RuntimeError):
    """A CLI call failed. Carries the exit code and the CLI's own message."""

    def __init__(self, command: list[str], code: int, message: str):
        self.command = command
        self.code = code
        self.message = message
        super().__init__(f"hbot {' '.join(command)} -> exit {code}: {message[:400]}")


def resolve_install() -> Path:
    """The hummingbot checkout the engines run from: this repo's root
    (the harness lives at ``<hummingbot>/harness``). Loud when the tree
    doesn't look like hummingbot."""
    override = os.environ.get("HAGENT_HUMMINGBOT_REPO")
    repo = Path(override).expanduser() if override else Path(__file__).resolve().parents[3]
    if not (repo / "hummingbot" / "cli" / "main.py").exists():
        raise HbotError(
            [], NOT_FOUND,
            f"{repo} does not contain hummingbot/cli/main.py — the harness "
            "must live inside the hummingbot repo (or set HAGENT_HUMMINGBOT_REPO)",
        )
    return repo


def _hbot_argv() -> list[str]:
    """How to invoke hbot: explicit interpreter override, else the console
    script. Never hagent's own interpreter — hummingbot has its own env."""
    override = os.environ.get("HAGENT_HBOT_PYTHON")
    if override:
        return [override, "-m", "hummingbot.cli.main"]
    hbot = shutil.which("hbot")
    if hbot:
        return [hbot]
    raise HbotError(
        [], NOT_FOUND,
        "cannot invoke hbot — set HAGENT_HBOT_PYTHON to the hummingbot "
        "env's python, or put the `hbot` console script on PATH",
    )


class Hbot:
    """One hbot instance (install + optional prefix), driven over the CLI."""

    def __init__(self, prefix: Optional[str] = None):
        self.install = resolve_install()
        self.prefix = prefix

    # -- plumbing --------------------------------------------------------

    def _run(
        self,
        args: list[str],
        *,
        env_extra: Optional[dict[str, str]] = None,
        timeout_s: float = 180.0,
        ok_codes: tuple[int, ...] = (OK,),
    ) -> dict[str, Any]:
        argv = _hbot_argv() + args + ["--json"]
        env = dict(os.environ)
        if self.prefix:
            env["HBOT_PREFIX"] = str(self.prefix)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            argv,
            cwd=str(self.install),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if proc.returncode not in ok_codes:
            raise HbotError(args, proc.returncode, proc.stderr.strip() or proc.stdout.strip())
        out = proc.stdout.strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            # `--json` output is the contract; anything else is a CLI bug.
            raise HbotError(args, proc.returncode, f"non-JSON output: {out[:400]}")

    # -- the supervisor surface ------------------------------------------

    def deploy(
        self,
        config: str,
        sets: Optional[dict[str, Any]] = None,
        *,
        controller: bool = True,
        timeout_s: float = 180.0,
    ) -> dict:
        """``hbot deploy`` — create/import the config and start the bot."""
        args = ["deploy", config]
        if controller:
            args.append("--controller")
        for key, value in (sets or {}).items():
            args += ["--set", f"{key}={value}"]
        return self._run(args, timeout_s=timeout_s)

    def start(self, config: Optional[str] = None, *, paper: bool = False,
              timeout_s: float = 180.0) -> dict:
        args = ["start"] + ([config] if config else [])
        if paper:
            args.append("--paper")
        return self._run(args, timeout_s=timeout_s)

    def stop(self, *, force: bool = False, timeout_s: float = 120.0) -> dict:
        args = ["stop"] + (["--force"] if force else [])
        # NOT_RUNNING is a valid answer to "stop": the desired state holds.
        return self._run(args, timeout_s=timeout_s, ok_codes=(OK, NOT_RUNNING))

    def status(self) -> dict:
        return self._run(["status"], ok_codes=(OK, NOT_RUNNING, NOT_FOUND))

    def config_listing(self) -> dict:
        """``hbot config`` with no key: global settings + the loaded
        strategy's fields (the artifact-hash source for run rollovers)."""
        return self._run(["config"])

    def config(self, key: str, value: Optional[str] = None) -> dict:
        """Read (value None) or set one config key. A set on a running
        controller reports ``applies: "live (~10s)"`` or ``"on next start"``
        — the caller (update_bot_config) branches on that."""
        args = ["config", key] + ([str(value)] if value is not None else [])
        return self._run(args)

    def trades(self, since: Optional[float] = None) -> list[dict]:
        """The ingestion feed: recorded trades, newest last, ``since`` in
        unix seconds (inclusive — dedup handles the boundary row)."""
        args = ["trades"] + (["--since", str(since)] if since is not None else [])
        payload = self._run(args, ok_codes=(OK, NOT_FOUND))
        return payload.get("trades", [])

    def logs(self, n: int = 50) -> dict:
        return self._run(["logs", "--lines", str(n)], ok_codes=(OK, NOT_FOUND))

    # -- the executor surface (harness-architecture §3.2) ----------------

    def session(self, markets: str, *, paper: bool = False, replace: bool = False,
                timeout_s: float = 180.0) -> dict:
        """``hbot executor session`` — start the resident session engine
        (connectors + orchestrator, no strategy) for one-off executor spawns."""
        args = ["executor", "session", "--markets", markets]
        if paper:
            args.append("--paper")
        if replace:
            args.append("--replace")
        return self._run(args, timeout_s=timeout_s)

    def spawn_executor(self, config: dict, *, timeout_s: float = 30.0) -> dict:
        """``hbot executor spawn`` — one executor from a typed config dict
        (``type`` picks the class; ``amount_quote`` sizes at price/mid)."""
        return self._run(["executor", "spawn", "--config", json.dumps(config, default=str)],
                         timeout_s=timeout_s)

    def stop_executor(self, executor_id: str, *, keep_position: bool = False,
                      timeout_s: float = 30.0) -> dict:
        args = ["executor", "stop", executor_id]
        if keep_position:
            args.append("--keep-position")
        return self._run(args, timeout_s=timeout_s)

    def executors(self) -> dict:
        """``hbot executor list`` — active + recently-closed executors from a
        fresh engine snapshot ({"running", "count", "executors"})."""
        return self._run(["executor", "list"])

    def executor_status(self, executor_id: str) -> dict:
        return self._run(["executor", "status", executor_id])

    def price(self, connector: str, pair: str, *, timeout_s: float = 30.0) -> dict:
        """Mid price from the running engine ({"connector","pair","mid"})."""
        return self._run(["executor", "price", connector, pair], timeout_s=timeout_s)

    def backtest(self, config: str, *, start: str, end: str,
                 resolution: str = "1m", timeout_s: float = 600.0) -> dict:
        """``hbot backtest`` (4b) — canonical metrics or a CONFIG_ERROR
        HbotError when the engine can't model the config (the improve
        loop's fall-back signal)."""
        return self._run(
            ["backtest", config, "--start", start, "--end", end,
             "--resolution", resolution],
            timeout_s=timeout_s,
        )
