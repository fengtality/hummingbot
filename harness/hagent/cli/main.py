"""``hagent`` CLI entrypoint — set up, run & control, observe & maintain Hagent.

Modeled on ``hbot``: designed to be driven
non-interactively by agentic harnesses. Every command emits compact Markdown
and returns a stable exit code (``hagent.cli.output.ExitCode``); run/observe
commands also take ``--json`` for machine-readable output. The CLI is thin
views over the append-only files and the control socket — it owns no
configuration, no cache, no daemon of its own. File-backed commands work with
the server down; socket-backed ones exit 3 (NOT_RUNNING).
"""

import os
import subprocess
from importlib import metadata
from typing import List, Optional

import typer
from dotenv import load_dotenv
from hagent.cli.commands import (
    agents as agents_cmd,
    doctor as doctor_cmd,
    hbot as hbot_cmd,
    init as init_cmd,
    logs as logs_cmd,
    memory as memory_cmd,
    performance as performance_cmd,
    reports as reports_cmd,
    routines as routines_cmd,
    runs as runs_cmd,
    serve as serve_cmd,
    start as start_cmd,
    status as status_cmd,
    stop as stop_cmd,
    uninstall as uninstall_cmd,
    update as update_cmd,
)
from hagent.cli.commands._common import REPO_ROOT
from hagent.cli.commands.models import models_app
from hagent.cli.output import SortedCommandsGroup

app = typer.Typer(
    name="hagent",
    cls=SortedCommandsGroup,
    no_args_is_help=True,
    add_completion=False,
    help="Run, control, and observe Hagent (one operator, one process, loopback-only).",
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _version() -> str:
    try:
        version = metadata.version("hagent")
    except metadata.PackageNotFoundError:
        version = "unknown"
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except Exception:
        rev = ""
    return f"{version} (git {rev})" if rev else version


@app.callback(invoke_without_command=True)
def _root(
    version: Optional[bool] = typer.Option(
        None, "--version", help="Show the Hagent version and exit.", is_eager=True
    ),
) -> None:
    if version:
        typer.echo(f"hagent {_version()}")
        raise typer.Exit()
    # The whole app resolves .env and store/ relative to the repo root —
    # anchor there no matter where the CLI is invoked from.
    os.chdir(REPO_ROOT)
    # Then read that .env, on the same terms the MCP server does: a real shell
    # export still wins. Without this, every command that consults a HAGENT_*
    # variable disagreed with the server about what was configured. At
    # callback time rather than import time: this mutates the process
    # environment, and a module import should not.
    load_dotenv(REPO_ROOT / ".env", override=False)


SET_UP = "set up"
RUN_CONTROL = "run & control"
OBSERVE = "observe & maintain"

# Flat surface, alphabetical in --help (SortedCommandsGroup); grouped into
# hbot's ontology via help panels. Detail lives in `hagent <command> -h`.
app.command("init", rich_help_panel=SET_UP)(init_cmd.init)
app.command("uninstall", rich_help_panel=SET_UP)(uninstall_cmd.uninstall)
app.command("update", rich_help_panel=SET_UP)(update_cmd.update)
app.command("hbot", rich_help_panel=SET_UP)(hbot_cmd.hbot)

app.command("serve", rich_help_panel=RUN_CONTROL)(serve_cmd.serve)
app.command("start", rich_help_panel=RUN_CONTROL)(start_cmd.start)
app.command("stop", rich_help_panel=RUN_CONTROL)(stop_cmd.stop)

app.command("status", rich_help_panel=OBSERVE)(status_cmd.status)
app.command("doctor", rich_help_panel=OBSERVE)(doctor_cmd.doctor)
app.command("runs", rich_help_panel=OBSERVE)(runs_cmd.runs)
app.command("logs", rich_help_panel=OBSERVE)(logs_cmd.logs)
app.command("agents", rich_help_panel=OBSERVE)(agents_cmd.agents)
app.command("performance", rich_help_panel=OBSERVE)(performance_cmd.performance)
app.command("reports", rich_help_panel=OBSERVE)(reports_cmd.reports)
app.command("routines", rich_help_panel=OBSERVE)(routines_cmd.routines)
app.command("memory", rich_help_panel=OBSERVE)(memory_cmd.memory)
app.add_typer(models_app, rich_help_panel=OBSERVE)


def main(argv: Optional[List[str]] = None) -> None:
    """Console-script entrypoint (``hagent``); tests call ``main([...])``.

    Success returns normally (the process exits 0); failures propagate their
    stable-exit-code SystemExit.
    """
    try:
        app(args=argv)
    except SystemExit as e:
        if e.code not in (0, None):
            raise


if __name__ == "__main__":
    main()
