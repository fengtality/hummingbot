"""``hagent init`` — harness onboarding (idempotent, multi-select).

Product questions live here, in Python, re-runnable forever — the bash
installer (install.sh) only bootstraps and then hands off to ``init``.
"""

import shutil
import sys
from typing import Optional

import typer
from hagent.cli.commands._common import REPO_ROOT
from hagent.cli.output import ExitCode, echo, fail

ENV_FILE = REPO_ROOT / ".env"
ENV_EXAMPLE = REPO_ROOT / ".env.example"

HARNESSES = ("claude-code", "codex", "opencode", "openclaw", "hermes")

# Claude Code, Codex, and OpenCode wiring is repo-scoped. OpenClaw and Hermes do
# not have equivalent project scoping, so their managed skill links and MCP
# entries are global but point back to this checkout. Init only touches
# Hagent-owned entries.


def _interactive() -> bool:
    return sys.stdin.isatty()


# ── .env handling ──


def _read_env_file() -> dict[str, str]:
    values: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip()
    return values


def _write_env_var(key: str, value: str) -> None:
    """Idempotently set KEY=value in .env (created from .env.example)."""
    if not ENV_FILE.exists():
        if ENV_EXAMPLE.exists():
            shutil.copy(ENV_EXAMPLE, ENV_FILE)
        else:
            ENV_FILE.touch()
    lines = ENV_FILE.read_text().splitlines()
    prefix = f"{key}="
    for i, line in enumerate(lines):
        if line.startswith(prefix):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(lines) + "\n")


# ── harness detection ──


def detect_harnesses(home=None) -> dict[str, bool]:
    """Evidence that each external harness exists on this box."""
    from pathlib import Path

    home = home or Path.home()
    return {
        "claude-code": shutil.which("claude") is not None,
        "codex": shutil.which("codex") is not None or (home / ".codex").exists(),
        "opencode": shutil.which("opencode") is not None
        or (home / ".config" / "opencode").exists(),
        "openclaw": shutil.which("openclaw") is not None
        or (home / ".openclaw").exists(),
        "hermes": shutil.which("hermes") is not None or (home / ".hermes").exists(),
    }


def _select_harnesses(harness: Optional[str]) -> list[str]:
    detected = detect_harnesses()
    default = [h for h, found in detected.items() if found]

    if harness:
        selected = [h.strip() for h in harness.split(",") if h.strip()]
        unknown = [h for h in selected if h not in HARNESSES and h != "none"]
        if unknown:
            fail(
                f"unknown harness(es) {unknown}; choose from {list(HARNESSES)} or 'none'",
                ExitCode.CONFIG_ERROR,
            )
        return [] if selected == ["none"] else selected

    if not _interactive():
        return default

    import questionary

    selected = questionary.checkbox(
        "Harnesses to set up (space toggles, enter confirms; select none "
        "for CLI and the headless backend only)",
        choices=[
            questionary.Choice(
                f"{h} (detected)" if detected.get(h) else h,
                value=h,
                checked=h in default,
            )
            for h in HARNESSES
        ],
    ).ask()
    if selected is None:  # Ctrl-C / EOF inside the prompt
        fail("harness selection cancelled", ExitCode.CONFIG_ERROR)
    return selected


def _repair_wiring(host_dir, mcp_issues_fn) -> None:
    """Repair one harness's repo-scoped wiring (skills mirror + MCP config)."""
    from hagent.cli.commands import _wiring

    for line in mcp_issues_fn(apply_fix=True):
        echo(f"  mcp: {line}")
    for line in _wiring.mirror_skills(host_dir, apply_fix=True):
        echo(f"  skills: {line}")


def _emit_claude_code() -> None:
    from hagent.cli.commands import _wiring

    echo("\n── Claude Code ──")
    _repair_wiring(REPO_ROOT / ".claude" / "skills", _wiring.mcp_json_issues)
    echo(
        f"  Repo-scoped by design: run `claude` from {REPO_ROOT} —\n"
        "  .mcp.json (MCP servers) and .claude/skills (/hagent and friends)\n"
        "  load automatically there, and ONLY there. Try: '/hagent status'."
    )


def _emit_codex() -> None:
    from hagent.cli.commands import _wiring

    echo("\n── Codex ──")
    _repair_wiring(REPO_ROOT / ".agents" / "skills", _wiring.codex_toml_issues)
    echo(
        f"  Repo-scoped by design: run `codex` from {REPO_ROOT} —\n"
        "  .codex/config.toml (MCP servers) and .agents/skills load there,\n"
        "  and ONLY there. Codex asks you to trust the directory on first\n"
        "  run — project MCP config requires it. Try: '$hagent status'."
    )


def _emit_opencode() -> None:
    from hagent.cli.commands import _wiring

    echo("\n── OpenCode ──")
    _repair_wiring(REPO_ROOT / ".claude" / "skills", _wiring.opencode_json_issues)
    echo(
        f"  Repo-scoped by design: run `opencode` from {REPO_ROOT} —\n"
        "  opencode.json (MCP servers) loads there, and ONLY there; skills\n"
        "  are read natively from the .claude/skills mirror. OpenCode reads\n"
        "  MCP config at startup, so restart any running session.\n"
        "  Try: 'hagent status'."
    )


def _emit_openclaw() -> None:
    from hagent.cli.commands import _wiring

    echo("\n── OpenClaw ──")
    issues = _wiring.openclaw_issues(apply_fix=True)
    for line in issues:
        echo(f"  skills: {line}")
    if not issues:
        echo("  skills: /hagent linked in ~/.openclaw/skills.")
    echo(
        "  (OpenClaw runs from its own workspace, so the /hagent skill is\n"
        "  linked into ~/.openclaw/skills — hagent entry only. A workspace\n"
        f"  opened at {REPO_ROOT} additionally scans the full skills/ set.)\n"
        "  MCP has no per-workspace scope in OpenClaw — add the server to\n"
        "  its config if doctor warns it is missing:\n"
        f"    openclaw mcp add hagent -- uv run --directory {REPO_ROOT} python -m mcp_servers.hagent"
    )


def _emit_hermes() -> None:
    from hagent.cli.commands import _wiring

    echo("\n── Hermes ──")
    if not detect_harnesses()["hermes"]:
        echo(
            "  Hermes is not installed. Install it yourself (we never install\n"
            "  another project's software), then re-run init:\n"
            "    curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash"
        )
        return
    issues = _wiring.hermes_issues(apply_fix=True)
    for line in issues:
        echo(f"  {line}")
    if not issues:
        echo("  hagent MCP server registered + /hagent skill linked.")
    echo(
        "  Hermes has no repo-scoped loading, so both are global: the MCP\n"
        "  server via `hermes mcp add` (hagent entry only) and the skill as\n"
        f"  a ~/.hermes/skills/hagent symlink into {REPO_ROOT}.\n"
        "  Try: '/skill hagent status' (or just ask about your portfolio)."
    )


def init(
    harness: Optional[str] = typer.Option(
        None,
        "--harness",
        help=f"Comma-separated selection from {list(HARNESSES)}, or 'none'.",
    ),
) -> None:
    """Onboard a harness (idempotent — re-run any time to add one)."""
    echo(f"Hagent init — {REPO_ROOT}\n")
    selected = _select_harnesses(harness)

    emitters = {
        "claude-code": _emit_claude_code,
        "codex": _emit_codex,
        "opencode": _emit_opencode,
        "openclaw": _emit_openclaw,
        "hermes": _emit_hermes,
    }
    for h in selected:
        emitters[h]()
    if not selected:
        echo("\nNo harness selected: CLI and headless backend only.")

    echo("\nDone. `init` is idempotent — re-run it any time to add a harness.")
