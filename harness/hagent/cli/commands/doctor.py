"""``hagent doctor`` — the checks whose failures otherwise surface one at a
time as confusing runtime errors (hbot's charter, adopted verbatim).

Every check is a row: ``ok`` / ``warn`` / ``fail`` / ``skip`` plus a one-line
detail with the remedy. Any ``fail`` exits 1; warns and skips are advisories
and exit 0. Checks never crash the command: an unexpected exception becomes
that check's ``fail`` row.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, List, Optional

import typer
from hagent.cli.commands._common import REPO_ROOT, try_control
from hagent.cli.output import ExitCode, emit, fail, json_option, render_table

SOCKET_PATH = REPO_ROOT / "store" / "hagent-control.sock"

NETWORK_TIMEOUT = 5.0
# Signed venue APIs (Hyperliquid signatures, Solana blockhashes) reject
# drifted clocks; thresholds are forgiving of our ~1s time-source granularity.
CLOCK_WARN_S = 2.0
CLOCK_FAIL_S = 10.0
DISK_WARN_BYTES = 1 << 30  # 1 GiB free
DISK_FAIL_BYTES = 100 << 20  # 100 MiB free
RUNS_WARN_BYTES = (
    1 << 30
)  # 1 GiB of run streams/artifacts (§9.4.4 retention still open)
LEARNINGS_NEAR_CAP = 35
# A collector is late once it has missed two firings: the same tolerance
# stream gap detection uses, so "stale" here and "gap" in a fixture cannot
# disagree about the same silence.
COLLECTOR_STALE_CADENCES = 2


def _row(check: str, status: str, detail: str) -> dict:
    return {"check": check, "status": status, "detail": detail}


def _server_up() -> bool:
    ping = try_control("ping", timeout=NETWORK_TIMEOUT)
    return bool(ping and ping.get("ok"))


# ── individual checks ────────────────────────────────────────────────────────


def _install_row() -> dict:
    import platform

    rev = "unknown"
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except Exception:
        pass
    return _row(
        "install", "ok", f"{REPO_ROOT} @ {rev}, python {platform.python_version()}"
    )


def _path_row(apply_fix: bool) -> dict:
    """The ~/.local/bin/hagent symlink points at THIS install's venv script
    (install.sh creates it; --fix re-creates it). `shutil.which` is useless
    here — under `uv run` the venv bin is prepended to PATH, masking a
    missing user-shell link."""
    script = REPO_ROOT / ".venv" / "bin" / "hagent"
    if not script.exists():
        return _row(
            "path",
            "warn",
            f"{script} missing — run `uv sync` to install the entry point",
        )
    link = Path.home() / ".local" / "bin" / "hagent"
    on_path = str(link.parent) in os.environ.get("PATH", "").split(":")
    if link.is_symlink() or link.exists():
        if link.exists() and link.resolve() == script.resolve():
            detail = f"{link} -> {script}"
            if not on_path:
                detail += " — but ~/.local/bin is not on PATH"
            return _row("path", "ok" if on_path else "warn", detail)
        if not apply_fix:
            target = link.resolve() if link.exists() else "a missing target"
            return _row(
                "path",
                "warn",
                f"{link} points at {target}, not this install — relink with "
                f"`uv run --directory {REPO_ROOT} hagent doctor --fix`",
            )
    elif not apply_fix:
        # `hagent` itself is unrunnable in this state — the remedy must be an
        # invocation that works without the link.
        return _row(
            "path",
            "warn",
            f"`hagent` is not linked onto PATH — fix with "
            f"`uv run --directory {REPO_ROOT} hagent doctor --fix` "
            f"(links {link})",
        )
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(script)
    detail = f"linked {link} -> {script}"
    if not on_path:
        detail += " — add ~/.local/bin to your PATH"
    return _row("path", "ok" if on_path else "warn", detail)


def _socket_row() -> dict:
    from hagent.cli.commands._common import probe_control

    if not SOCKET_PATH.exists():
        return _row(
            "control socket", "warn", "server not running — start with `hagent serve`"
        )
    t0 = time.monotonic()
    state = probe_control(timeout=NETWORK_TIMEOUT)
    ms = round((time.monotonic() - t0) * 1000)
    if state == "up":
        return _row("control socket", "ok", f"answers in {ms}ms")
    if state == "blocked":
        return _row(
            "control socket",
            "warn",
            "connect DENIED by this shell's sandbox (e.g. Codex) — server "
            "state unknown, may well be up; re-run unsandboxed or check via "
            "the MCP tools",
        )
    return _row(
        "control socket",
        "fail",
        "socket exists but does not answer — server wedged? restart `hagent serve`",
    )


def _server_process_row() -> dict:
    """Flag a stale or duplicate server holding the control socket.

    The control server refuses to STEAL a live socket, so a leftover/zombie
    process (e.g. an old ``python main.py``) keeps serving while every fresh
    ``hagent serve`` silently exits — stale code answers for hours with nothing
    surfacing it (the failure mode that hid a whole session's code changes).
    ``lsof`` on the socket lists the LISTENERS: >1, or one that isn't a
    ``hagent serve``, means a stale/duplicate server is in play.
    """
    import shutil
    import subprocess

    if not SOCKET_PATH.exists():
        return _row("server process", "skip", "server not running")
    if not shutil.which("lsof"):
        return _row("server process", "skip", "lsof unavailable — cannot verify")
    try:
        out = subprocess.run(
            ["lsof", "-t", str(SOCKET_PATH)], capture_output=True, text=True, timeout=5
        ).stdout
    except Exception as e:  # never crash doctor
        return _row("server process", "skip", f"lsof failed: {e}")
    pids = [p for p in out.split() if p.isdigit()]
    if not pids:
        return _row("server process", "ok", "socket has no extra holders")

    def _cmd(pid: str) -> str:
        try:
            return subprocess.run(
                ["ps", "-o", "command=", "-p", pid],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
        except Exception:
            return ""

    holders = {pid: _cmd(pid) for pid in pids}
    foreign = {p: c for p, c in holders.items() if "hagent serve" not in c}
    if len(holders) > 1:
        desc = "; ".join(f"pid {p} ({c[:40]})" for p, c in holders.items())
        return _row(
            "server process",
            "warn",
            f"{len(holders)} processes hold the control socket — a duplicate/stale "
            f"server is serving, restarts won't take: {desc}. Kill extras, restart.",
        )
    if foreign:
        p, c = next(iter(foreign.items()))
        return _row(
            "server process",
            "warn",
            f"control socket held by a non-`hagent serve` process (pid {p}: "
            f"{c[:60]}) — likely stale/zombie serving old code. Kill it and restart.",
        )
    return _row("server process", "ok", f"single hagent serve (pid {pids[0]})")


def _serving_pid() -> int:
    """The pid actually holding the control socket, or 0 if unknowable.

    Deliberately re-derived rather than trusted from ``.server-info``: the
    question this answers is whether that file describes the live process, and
    a file cannot be its own witness.
    """
    if not shutil.which("lsof"):
        return 0
    try:
        out = subprocess.run(
            ["lsof", "-t", str(SOCKET_PATH)], capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:
        return 0
    pids = [int(p) for p in out.split() if p.isdigit()]
    # Exactly one holder is the only case with an unambiguous answer; the
    # duplicate-holder situation has its own row and its own remedy.
    return pids[0] if len(pids) == 1 else 0


def _stale_clients_row() -> dict:
    """MCP client processes older than the server survive server restarts
    holding dead sockets (incident 3's openclaw-gateway wedge)."""
    if not SOCKET_PATH.exists():
        return _row("stale clients", "skip", "server not running")
    server_start = SOCKET_PATH.stat().st_mtime
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,lstart=,command="],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except Exception as e:
        return _row("stale clients", "warn", f"could not scan processes: {e}")
    stale = []
    for line in out.splitlines():
        if "mcp_servers.hagent" not in line or "grep" in line:
            continue
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        pid, lstart = parts[0], " ".join(parts[1:6])
        try:
            started = time.mktime(time.strptime(lstart, "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        if started < server_start - 5:
            stale.append(pid)
    if stale:
        return _row(
            "stale clients",
            "warn",
            f"{len(stale)} hagent MCP client(s) predate the server "
            f"(pids {', '.join(stale)}) — restart your harness/gateway",
        )
    return _row("stale clients", "ok", "no MCP clients older than the server")


def _remote_unix_time() -> Optional[float]:
    """Best-effort current UTC time from a public source, RTT-compensated;
    None if offline."""
    import urllib.request

    try:
        t0 = time.time()
        with urllib.request.urlopen(
            "https://api.kraken.com/0/public/Time", timeout=NETWORK_TIMEOUT
        ) as resp:
            data = json.loads(resp.read())
        return float(data["result"]["unixtime"]) + (time.time() - t0) / 2
    except Exception:
        pass
    try:
        from email.utils import parsedate_to_datetime

        req = urllib.request.Request("https://www.cloudflare.com", method="HEAD")
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=NETWORK_TIMEOUT) as resp:
            date_header = resp.headers.get("Date")
        if date_header:
            return (
                parsedate_to_datetime(date_header).timestamp() + (time.time() - t0) / 2
            )
    except Exception:
        pass
    return None


def _clock_row() -> dict:
    remote = _remote_unix_time()
    if remote is None:
        return _row(
            "clock",
            "warn",
            "could not reach a time source — offline? (trading needs network access)",
        )
    skew = abs(time.time() - remote)
    detail = f"skew vs internet time ~{skew:.1f}s"
    if skew <= CLOCK_WARN_S:
        return _row("clock", "ok", detail)
    if skew <= CLOCK_FAIL_S:
        return _row(
            "clock",
            "warn",
            f"{detail} — signed venue requests may start failing; sync NTP",
        )
    return _row(
        "clock",
        "fail",
        f"{detail} — signed venue requests WILL fail; sync your clock (NTP)",
    )


def _tail_event(path: Path) -> Optional[dict]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 65536))
            lines = f.read().splitlines()
    except OSError:
        return None
    for raw in reversed(lines):
        try:
            return json.loads(raw)
        except Exception:
            continue
    return None


def _unswept_runs(live_ids: set[str]) -> list[Path]:
    from hagent.agents.runstore import get_run_store

    store = get_run_store()
    pending = []
    for slug in store.agent_slugs_with_runs():
        for path in store.all_run_paths(slug):
            if path.parent.name in live_ids:
                continue
            tail = _tail_event(path)
            if tail is not None and tail.get("type") != "run_ended":
                pending.append(path)
    return pending


def _interrupted_runs_row(apply_fix: bool) -> dict:
    server_up = _server_up()
    live = (try_control("agent.list") or {}).get("agents", []) if server_up else []
    live_ids = {i.get("agent_id", "") for i in live}
    pending = _unswept_runs(live_ids)
    if not pending:
        return _row("run streams", "ok", "every ended stream has run_ended")
    names = ", ".join(p.parent.name for p in pending[:3]) + (
        "…" if len(pending) > 3 else ""
    )
    if apply_fix:
        if server_up:
            return _row(
                "run streams",
                "warn",
                f"{len(pending)} interrupted stream(s) ({names}) — the server sweeps "
                "at startup; not sweeping under a live server (restart `hagent serve`)",
            )
        from hagent.agents.runstore import get_run_store

        get_run_store().sweep_interrupted()
        return _row(
            "run streams",
            "ok",
            f"swept {len(pending)} interrupted stream(s)",
        )
    remedy = (
        "restart `hagent serve` to sweep"
        if server_up
        else "run `hagent doctor --fix` to sweep"
    )
    return _row(
        "run streams",
        "warn",
        f"{len(pending)} stream(s) awaiting sweep ({names}) — {remedy}",
    )


def _collectors_row() -> dict:
    """Is every scheduled collector actually still firing?

    Collection is the binding constraint on the improvement loop, and it is
    the one process nothing watched: a collector stops when ``hagent serve``
    stops, the scheduler does not backfill, and the silence is permanent. The
    loop's own data check reads ``ready`` off history it already holds, so an
    agent with enough past observations reports healthy forever while its
    stream stops growing.

    A cron with no constant spacing yields no cadence, so nothing is promised
    and nothing is judged — the row says so rather than inventing a deadline.
    """
    from hagent.agents.scheduler import RoutineScheduleStore
    from hagent.streams import _cron_cadence_s

    entries = [
        e
        for e in RoutineScheduleStore().load().values()
        if e.get("collect") and not e.get("disabled")
    ]
    if not entries:
        return _row("collectors", "ok", "none scheduled")

    now = time.time()
    stale: list[str] = []
    unjudged: list[str] = []
    for entry in entries:
        name = f"{entry.get('agent_slug', '?')}/{entry.get('routine', '?')}"
        cadence = _cron_cadence_s(str(entry.get("cron") or ""))
        if not cadence:
            unjudged.append(name)
            continue
        fired = str(entry.get("last_fired") or "")
        if not fired:
            stale.append(f"{name} (never fired)")
            continue
        try:
            from datetime import datetime

            late = now - datetime.fromisoformat(fired).timestamp()
        except ValueError:
            unjudged.append(name)
            continue
        if late > cadence * COLLECTOR_STALE_CADENCES:
            stale.append(f"{name} ({int(late // 60)}m late)")

    judged = len(entries) - len(unjudged)
    if stale:
        remedy = (
            "start `hagent serve`"
            if not _server_up()
            else "check the scheduler in `hagent logs`"
        )
        return _row(
            "collectors",
            "warn",
            f"{len(stale)} of {judged} behind cadence: {', '.join(stale[:3])}"
            + ("…" if len(stale) > 3 else "")
            + f" — observations missed here are permanent (no backfill); {remedy}"
            + (f"; {len(unjudged)} with no fixed cadence, not judged" if unjudged else ""),
        )
    detail = f"{judged} firing on cadence"
    if unjudged:
        detail += f"; {len(unjudged)} with no fixed cadence, not judged"
    return _row("collectors", "ok", detail)


def _hbot_row() -> dict:
    """The bot lane's engine: is the hummingbot install resolvable? Exchange
    credentials live in hummingbot's own keystore (`hbot connect`), so the
    install is the whole check — deeper probes are `hbot doctor`'s job."""
    from hagent.bots.hbot import resolve_install

    try:
        repo = resolve_install()
    except Exception as e:
        return _row("hbot install", "fail", str(e)[:240])
    return _row("hbot install", "ok", f"{repo} (`hbot doctor` for engine health)")


def _dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _disk_row() -> dict:
    from hagent.agents.agent import agents_data_root
    from hagent.agents.runstore import _RUN_DIRS

    usage = shutil.disk_usage(REPO_ROOT)
    free_gb = usage.free / (1 << 30)
    root = agents_data_root()
    runs_bytes = sum(
        _dir_size(d)
        for name in _RUN_DIRS
        for d in root.glob(f"*/{name}")
        if d.is_dir()
    )
    from hagent.reports import _store_dirs

    reports_bytes = sum(_dir_size(d) for d in _store_dirs() if d.is_dir())
    detail = (
        f"{free_gb:.1f} GiB free; runs/artifacts "
        f"{runs_bytes / (1 << 20):.0f} MiB, reports {reports_bytes / (1 << 20):.0f} MiB"
    )
    if usage.free < DISK_FAIL_BYTES:
        return _row("disk", "fail", f"{detail} — run streams will fail to write")
    if usage.free < DISK_WARN_BYTES:
        return _row("disk", "warn", f"{detail} — running low")
    if runs_bytes + reports_bytes > RUNS_WARN_BYTES:
        return _row(
            "disk",
            "warn",
            f"{detail} — no retention policy yet (§9.4.4); prune manually",
        )
    return _row("disk", "ok", detail)


def _learnings_row() -> dict:
    from hagent.agents.agent import AgentStore, agents_data_root
    from hagent.agents.learnings import MAX_LEARNINGS, read_learnings

    hot = []
    for agent in AgentStore().list_all():
        text = read_learnings(agents_data_root() / agent.slug)
        n = sum(1 for line in text.splitlines() if line.startswith("- "))
        if n >= LEARNINGS_NEAR_CAP:
            hot.append(f"{agent.slug} {n}/{MAX_LEARNINGS}")
    if hot:
        return _row(
            "learnings",
            "warn",
            f"at/near the {MAX_LEARNINGS} cap: {', '.join(hot)} — "
            "consolidation pressure (curate agents/<slug>/learnings.md)",
        )
    return _row("learnings", "ok", f"all agents under the {MAX_LEARNINGS} cap")


def _harness_wiring_rows(apply_fix: bool) -> list[dict]:
    """Repo-scoped harness wiring must match the repo canon (skills mirrors
    for Claude Code/Codex/OpenCode/OpenClaw, .mcp.json, .codex/config.toml,
    opencode.json) — drift here means a harness silently runs stale skills
    or no MCP server.
    Global harness configs (OpenClaw/Hermes) are checked read-only."""
    from hagent.cli.commands import _wiring

    rows = []
    targets = [
        (f"skills {d.relative_to(REPO_ROOT)}", lambda fix, d=d: _wiring.mirror_skills(d, fix))
        for d in _wiring.SKILL_MIRROR_DIRS
    ] + [
        ("mcp .mcp.json", _wiring.mcp_json_issues),
        ("mcp .codex/config.toml", _wiring.codex_toml_issues),
        ("mcp opencode.json", _wiring.opencode_json_issues),
        ("skills openclaw", _wiring.openclaw_issues),
        ("mcp+skills hermes", _wiring.hermes_issues),
    ]
    for name, fn in targets:
        issues = fn(apply_fix)
        if not issues:
            rows.append(_row(name, "ok", "matches repo canon"))
            continue
        detail = "; ".join(issues)
        unfixed = not apply_fix or any("manually" in i for i in issues)
        if not apply_fix:
            detail += " — run `hagent doctor --fix`"
        rows.append(_row(name, "warn" if unfixed else "ok", detail))

    for harness, note in _wiring.external_harness_notes():
        rows.append(_row(f"mcp {harness}", "warn", note))
    return rows


def _charts_row() -> dict:
    """kaleido needs a real browser; without one chart routines die mid-run."""
    from hagent.charts import CHROME_REMEDY, find_chrome

    chrome = find_chrome()
    if chrome:
        return _row("charts", "ok", f"kaleido browser: {chrome}")
    return _row(
        "charts",
        "warn",
        "no Chromium-family browser — chart routines (ta_chart, pool_report) "
        f"will fail at render time; run `{CHROME_REMEDY}` or `make setup-chrome`",
    )


def _frontend_row() -> dict:
    """The dashboard is experimental and unsupported — never a warning."""
    dist = REPO_ROOT / "frontend" / "dist" / "index.html"
    if dist.exists():
        return _row("frontend", "ok", "dashboard assets built")
    return _row(
        "frontend",
        "skip",
        "dashboard not built — experimental, unsupported surface "
        "(`make build-frontend` to try it)",
    )


def _bridge_state(base: str) -> tuple[str, str]:
    """``(state, executable)`` for an ACP bridge base.

    ``state`` is "ready" (binary on PATH), "on-demand" (fetched by npx at spawn
    time, so its presence can't be proven here), or "missing".
    """
    from hagent.acp import ACP_COMMANDS

    executable = ACP_COMMANDS[base].split()[0]
    if not shutil.which(executable):
        return "missing", executable
    return ("on-demand" if executable == "npx" else "ready"), executable


def _provider_state(name: str) -> tuple[str, str]:
    """``(state, hint)`` for an API-key provider.

    "ready" = key resolved (or keyless/local), "missing" = its key_env is unset.
    A keyless local endpoint (Ollama, LM Studio) is reported as ready without a
    network probe — doctor stays offline-cheap and says so in the detail.
    """
    from hagent.providers import ProviderError, get_provider

    try:
        provider = get_provider(name)
        provider.api_key()
    except ProviderError as e:
        return "missing", str(e).rstrip(".")
    return (
        "ready",
        "local endpoint, not probed" if provider.keyless else provider.key_env,
    )


def _default_agent_row() -> dict:
    """Can the CONFIGURED default agent actually start?

    An agent_key runs on one of two families — an ACP bridge (a local binary)
    or an API-key provider — so the only backend that matters is the one this
    install is pointed at. Whichever it is, its failure is otherwise invisible
    until a session is started: bridges spawn through a shell (a missing binary
    is a 127 on stderr, nothing more), and providers fail at first call.
    """
    from hagent.acp import ACP_COMMANDS
    from hagent.agents.context import DEFAULT_AGENT

    base, _, model = DEFAULT_AGENT.partition(":")
    switch = "set HAGENT_DEFAULT_AGENT to an agent you have configured"

    if base in ACP_COMMANDS:
        state, executable = _bridge_state(base)
        if state == "missing":
            return _row(
                "default agent",
                "fail",
                f"{DEFAULT_AGENT!r} needs `{executable}` on PATH — install it, or "
                f"{switch} (see `agent backends` below)",
            )
        note = "" if state == "ready" else " (fetched by npx on first run)"
        return _row("default agent", "ok", f"{DEFAULT_AGENT} via ACP bridge{note}")

    state, hint = _provider_state(base)
    if state == "missing":
        return _row("default agent", "fail", f"{DEFAULT_AGENT!r}: {hint} — or {switch}")
    if not model:
        # build_agent_client refuses a provider without a model slug.
        return _row(
            "default agent",
            "fail",
            f"{DEFAULT_AGENT!r} needs a model slug, e.g. '{base}:<model>' "
            f"(`hagent models recommend` suggests one)",
        )
    return _row("default agent", "ok", f"{DEFAULT_AGENT} via {base} ({hint})")


def _agent_backends_row() -> dict:
    """Every agent backend that could run here, across BOTH families.

    Informational: no backend is required, and none is privileged — an install
    driven entirely by an API-key provider never needs a bridge binary, and one
    on a local bridge never needs a key. Only a total absence is a warning.
    """
    from hagent.acp import ACP_COMMANDS
    from hagent.providers import list_providers

    ready, on_demand, missing = [], [], []
    for base in sorted(ACP_COMMANDS):
        state, _ = _bridge_state(base)
        {"ready": ready, "on-demand": on_demand, "missing": missing}[state].append(base)
    for provider in list_providers():
        state, _ = _provider_state(provider.name)
        (ready if state == "ready" else missing).append(provider.name)

    parts = []
    if ready:
        parts.append(f"ready: {', '.join(ready)}")
    if on_demand:
        parts.append(f"on demand: {', '.join(on_demand)}")
    if missing:
        parts.append(f"not configured: {', '.join(missing)}")
    if not ready and not on_demand:
        return _row(
            "agent backends",
            "warn",
            "no agent backend is runnable — install an ACP bridge or set a "
            f"provider API key | {' | '.join(parts)}",
        )
    return _row("agent backends", "ok", " | ".join(parts))


def _spec_rows() -> list[dict]:
    """AGENT.md validation — caught HERE instead of at trade time."""
    from hagent.agents.agent import AgentStore
    from hagent.agents.spec import validate_agent_spec

    problems = []
    agents = AgentStore().list_all()
    for agent in agents:
        try:
            validate_agent_spec(agent)
        except Exception as e:
            problems.append(f"{agent.slug}: {e}")
            continue
    if problems:
        return [_row("agent specs", "fail", p) for p in problems]
    return [_row("agent specs", "ok", f"{len(agents)} spec(s) valid")]


def doctor(
    apply_fix: bool = typer.Option(
        False,
        "--fix",
        help="Apply safe remedies (sweep interrupted run streams while the server is down).",
    ),
    as_json: bool = json_option(),
) -> None:
    """Check the install's health; exit 0 = healthy, 1 = something needs fixing."""
    checks: List[Callable[[], object]] = [
        _install_row,
        lambda: _path_row(apply_fix),
        _socket_row,
        _server_process_row,

        _stale_clients_row,
        _clock_row,
        lambda: _interrupted_runs_row(apply_fix),
        _collectors_row,
        lambda: _harness_wiring_rows(apply_fix),
        _hbot_row,
        _disk_row,
        _learnings_row,
        _charts_row,
        _frontend_row,
        _default_agent_row,
        _agent_backends_row,
        _spec_rows,
    ]
    rows: list[dict] = []
    for check in checks:
        try:
            result = check()
            rows.extend(result if isinstance(result, list) else [result])
        except Exception as e:  # a check may never crash the command
            name = getattr(check, "__name__", "check").strip("_").removesuffix("_row")
            rows.append(_row(name, "fail", f"check crashed: {e!r}"))
    healthy = all(r["status"] != "fail" for r in rows)
    payload = {"healthy": healthy, "checks": rows}
    emit(
        payload,
        render_table(
            rows,
            columns=["check", "status", "detail"],
            title="doctor",
            max_widths={"detail": 120},
        ),
        as_json,
    )
    if not healthy:
        fail("doctor found problems (see failed checks above)", ExitCode.ERROR)
