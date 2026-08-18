"""Routine discovery, execution, and CRUD operations."""

import logging
from pathlib import Path

from mcp_servers.hagent.settings import settings

log = logging.getLogger(__name__)


def _authoring_target(agent_slug: str | None) -> tuple[str | None, dict | None]:
    """Resolve the IMMUTABLE authoring target for routine mutations (§7.2).

    An agent-scoped session (``settings.agent_slug`` set at spawn by the main
    process — consult, tick) may author ONLY its own routines: the
    target is the session's agent, and a caller-supplied ``agent_slug`` naming
    a DIFFERENT agent is denied and recorded. The chat coordinator (no session
    agent) acts for the human and may target any existing agent explicitly.

    Returns ``(effective_agent_slug, error_dict_or_None)``.
    """
    session_agent = settings.agent_slug or ""
    if session_agent:
        if agent_slug and agent_slug != session_agent:
            log.warning(
                "routine authoring denied: session agent %r attempted to target %r",
                session_agent,
                agent_slug,
            )
            return None, {
                "error": (
                    f"routine authoring is scoped to your own agent "
                    f"('{session_agent}') — you cannot create or edit "
                    f"another agent's routines ('{agent_slug}')"
                )
            }
        return session_agent, None
    return agent_slug, None


def _get_agent_routines_dir(agent_slug: str | None) -> Path | None:
    """Resolve the routines directory to write to.

    Routines live at the **Agent** level (``agents/<slug>/routines``), shared
    across all of that agent's strategies. An explicit ``agent_slug`` targets
    that agent (chat-side authoring); otherwise the current assistant's own dir
    — the general library (root ``routines/``) for the chat, or the launched
    Agent's (``agents/<slug>/routines``, ``settings.agent_slug``).
    """
    from routines.base import assistant_routines_dir

    if agent_slug:
        from hagent.agents.agent import AgentStore

        if AgentStore().get(agent_slug):
            return assistant_routines_dir(agent_slug)
        return None

    return assistant_routines_dir(settings.agent_slug or None)


def _running_default_config(owner, run_id: str) -> dict:
    """The ``default_config`` of the spec THIS RUN is executing.

    Normally that is the agent on disk. A behavioral smoke is the exception:
    it runs an archived candidate spec that deliberately is NOT on disk, since
    promotion happens after the gate passes, not before. Reading the store
    here handed the routine the PARENT's params while the model was being
    graded on the candidate's — so a smoke either drifted (``params_drift``,
    no verdict) or passed only because the model copied the params out of its
    own prompt by hand. Which of the two happened depended on how the agent's
    instructions were worded, and neither is a property the gate should have.

    The run's ``source_spec_hash`` is the authority: it is what the engine
    froze at launch. A mismatch against disk means a candidate is running, and
    the archived spec is read for it. If that archive is missing the call
    raises — running a routine on params from a spec this run is not executing
    is exactly the failure this exists to prevent.
    """
    if not run_id:
        return owner.default_config

    from hagent.agents.agent import AgentStore, agent_from_source
    from hagent.agents.runstore import get_run_store
    from hagent.agents.spec import source_spec_hash

    meta = get_run_store().run_meta(owner.slug, run_id) or {}
    running = str(meta.get("source_spec_hash") or "")
    if not running or running == source_spec_hash(AgentStore().source_text(owner.slug)):
        return owner.default_config

    from hagent.experiments import get_experiment_store

    source = get_experiment_store().read_spec_version(owner.slug, running)
    return agent_from_source(owner.slug, source).default_config


def _resolve_routine(name: str, agent_slug: str | None = None):
    """Look up a routine in an assistant's scope.

    A domain expert/trading agent resolves its own routines FIRST
    (``agents/<slug>/routines`` — local shadows shared), then falls back to
    the shared base (root ``routines/``). The chat ``hagent`` resolves the
    base library. ``agent_slug`` overrides the ambient scope so a caller
    targeting another agent resolves the same routine the worker will.
    """
    from routines.base import assistant_routines_dir, discover_routines, discover_routines_from_path

    slug = agent_slug or settings.agent_slug
    if slug:
        own_dir = assistant_routines_dir(slug)
        if own_dir.exists():
            own = discover_routines_from_path(own_dir, agent_slug=slug)
            if name in own:
                return own[name]

    return discover_routines(force_reload=True).get(name)


def list_routines(agent_slug: str | None = None) -> dict:
    from routines.base import discover_routines, discover_routines_from_path

    result = []

    # Agent/expert MCP: its OWN routines plus the shared base — one merged
    # view, local shadowing shared on a name clash (skills-tier precedent).
    # Own routines are writable; shared ones are read/run-only for agents.
    if settings.agent_slug:
        own_names: set[str] = set()
        own_dir = _get_agent_routines_dir(None)
        if own_dir and own_dir.exists():
            for name, routine in sorted(discover_routines_from_path(own_dir).items()):
                own_names.add(name)
                result.append(
                    {
                        "name": name,
                        "description": routine.description,
                        "type": "continuous" if routine.is_continuous else "one-shot",
                        "scope": "agent",
                        "agent": settings.agent_slug,
                    }
                )
        for name, routine in sorted(discover_routines(force_reload=True).items()):
            if name in own_names:
                continue
            result.append(
                {
                    "name": name,
                    "description": routine.description,
                    "type": "continuous" if routine.is_continuous else "one-shot",
                    "scope": "shared",
                }
            )
        return {"routines": result}

    # Chat hagent: the general library (root routines/).
    for name, routine in sorted(discover_routines(force_reload=True).items()):
        result.append(
            {
                "name": name,
                "description": routine.description,
                "type": "continuous" if routine.is_continuous else "one-shot",
                "scope": "global",
            }
        )

    if agent_slug:
        agent_routines_dir = _get_agent_routines_dir(agent_slug)
        if agent_routines_dir and agent_routines_dir.exists():
            for name, routine in sorted(
                discover_routines_from_path(agent_routines_dir).items()
            ):
                result.append(
                    {
                        "name": name,
                        "description": routine.description,
                        "type": "continuous" if routine.is_continuous else "one-shot",
                        "scope": "agent",
                        "agent": agent_slug,
                    }
                )
    else:
        # Overview of every agent's routines.
        from hagent.agents.agent import AgentStore

        for a in AgentStore().list_all():
            if not a.routines_dir.exists():
                continue
            for name, routine in sorted(
                discover_routines_from_path(a.routines_dir).items()
            ):
                result.append(
                    {
                        "name": name,
                        "description": routine.description,
                        "type": "continuous" if routine.is_continuous else "one-shot",
                        "scope": "agent",
                        "agent": a.slug,
                    }
                )

    return {"routines": result}


def describe_routine(name: str) -> dict:
    routine = _resolve_routine(name)
    if not routine:
        return {"error": f"Routine '{name}' not found"}
    fields = routine.get_fields()
    return {
        "name": name,
        "description": routine.description,
        "type": "continuous" if routine.is_continuous else "one-shot",
        "fields": fields,
    }


async def _run_book() -> dict:
    """This run's holdings, serialized for the capability-free worker.

    The book is the session engine's snapshot — positions and active
    executors read via the hbot CLI (paper runs read the paper session).
    A run with no session engine running gets an empty book, which is the
    truth rather than a placeholder.
    """
    run_id = settings.agent_id
    if not run_id:
        return {}
    import asyncio

    def _read() -> dict:
        from hagent.bots.session import session_hbot

        hbot = session_hbot(paper=settings.execution_mode == "paper")
        try:
            status = hbot.status()
            listing = hbot.executors()
        except Exception:
            return {}
        positions = [
            pos for bucket in (status.get("positions") or {}).values() for pos in bucket
        ]
        executors = listing.get("executors", [])
        return {
            "net_pnl_quote": sum(float(e.get("net_pnl_quote", 0) or 0) for e in executors),
            "volume_quote": sum(
                float(e.get("filled_amount_quote", 0) or 0) for e in executors
            ),
            "pnl_evidence_class": "hummingbot",
            "positions": [
                {
                    "instrument": p.get("trading_pair"),
                    "side": p.get("side"),
                    "notional_quote": abs(
                        float(p.get("amount", 0)) * float(p.get("breakeven_price", 0))
                    ),
                    "entry_price": float(p.get("breakeven_price", 0)),
                }
                for p in positions
            ],
            "orders": [
                {"id": e.get("id"), "type": e.get("type")}
                for e in executors
                if e.get("is_active")
            ],
            "closed": [
                {"id": e.get("id"), "type": e.get("type"),
                 "close_type": e.get("close_type"),
                 "net_pnl_quote": e.get("net_pnl_quote")}
                for e in executors
                if not e.get("is_active")
            ],
        }

    return await asyncio.to_thread(_read)


async def run_routine(
    name: str, config: dict | None, agent_slug: str | None = None
) -> dict:
    """Execute a one-shot routine in a disposable worker subprocess (§7.2).

    The worker resolves the routine (agent-local dir first, then the global
    library), enforces the hard 120s timeout via SIGKILL, and returns the
    normalized result. A crash or hang takes down only the worker.
    """
    # Attribute the report to its producer: the explicitly-targeted agent,
    # else the run context (Agent consult → its slug; chat hagent → "hagent").
    from hagent.agents.agent import AgentStore

    agent = settings.agent_slug or "hagent"
    owner = None
    if agent_slug:
        owner = AgentStore().get(agent_slug)
        if owner:
            agent = agent_slug
    elif settings.agent_slug:
        owner = AgentStore().get(settings.agent_slug)

    # Engine-forwarding: the agent's promoted params become the routine's
    # defaults, so a config the improvement loop approved is the config that
    # actually runs. Without this, promotion writes AGENT.md and changes
    # nothing the agent does.
    resolved = dict(config or {})
    ignored_note = ""
    if owner is not None:
        from hagent.agents.routine_config import resolve_routine_config

        info = _resolve_routine(name, owner.slug)
        if info is not None:
            merged = resolve_routine_config(
                info.config_class,
                default_config=_running_default_config(owner, settings.agent_id or ""),
                explicit=config,
            )
            resolved, ignored_note = merged.config, merged.note()

    from hagent.routines_worker import run_routine_in_worker

    out = await run_routine_in_worker(
        name,
        resolved,
        agent_slug=agent_slug or settings.agent_slug or "",
        attribute=agent,
        book=await _run_book(),
    )
    if "result" in out:
        result = out["result"]
        if result.pop("chart_image_b64", None):
            result["chart_image"] = "(PNG bytes, view via dashboard)"
        if ignored_note:
            # Surfaced, not silent: the caller asked for something this routine
            # cannot do, and should know. Not fatal — see resolve_routine_config.
            result["notes"] = ignored_note
    return out


async def start_routine(name: str, config: dict | None) -> dict:
    """Removed: routines are strictly one-shot (§7.2)."""
    return {
        "error": "Continuous routines were removed — routines are one-shot "
        "with a hard timeout. Schedule the routine instead "
        "(action='schedule_routine' with a cron expression); the scheduler "
        "provides the repetition."
    }


def schedule_routine(
    name: str,
    config: dict | None,
    cron: str,
    tz: str = "UTC",
    agent_slug: str | None = None,
) -> dict:
    """Create a durable schedule (store/schedules.json) for a read-only
    routine — survives restarts; missed fires are skipped, never backfilled."""
    if not cron:
        return {"error": "cron is required (5-field cron expression)"}
    from hagent.agents.scheduler import create_routine_schedule

    try:
        return create_routine_schedule(
            routine=name,
            agent_slug=agent_slug or settings.agent_slug or "",
            config=config or {},
            cron=cron,
            tz=tz,
        )
    except Exception as e:
        return {"error": f"could not schedule: {e}"}


def unschedule_routine(schedule_id: str) -> dict:
    from hagent.agents.scheduler import RoutineScheduleStore

    if RoutineScheduleStore().remove(schedule_id):
        return {"removed": True, "schedule_id": schedule_id}
    return {"error": f"schedule '{schedule_id}' not found"}


def list_schedules() -> dict:
    from hagent.agents.scheduler import RoutineScheduleStore

    data = RoutineScheduleStore().load()
    return {
        "schedules": [
            {"schedule_id": sid, **entry} for sid, entry in sorted(data.items())
        ]
    }


async def create_routine(name: str, code: str, agent_slug: str | None) -> dict:
    """Create a new agent-local routine file."""
    import re

    if not name or not re.match(r"^[a-z][a-z0-9_]*$", name):
        return {
            "error": "name must be lowercase alphanumeric with underscores (e.g. 'my_scanner')"
        }
    if not code:
        return {"error": "code is required"}

    agent_slug, denied = _authoring_target(agent_slug)
    if denied:
        return denied
    routines_dir = _get_agent_routines_dir(agent_slug)
    if not routines_dir:
        return {
            "error": "Pass agent_slug (or HAGENT_AGENT_SLUG must be set), and it "
            "must resolve to an existing agent."
        }

    file_path = routines_dir / f"{name}.py"
    if file_path.exists():
        return {
            "error": f"Routine '{name}' already exists. Use action='edit_routine' to update it."
        }

    if "class Config" not in code:
        return {"error": "Routine code must define a 'class Config(BaseModel)' class"}
    if "async def run" not in code and "def run" not in code:
        return {"error": "Routine code must define a 'run(config, context)' function"}

    routines_dir.mkdir(parents=True, exist_ok=True)
    file_path.write_text(code)

    # Validate in a disposable worker (§7.2): a blocking top-level import in
    # the new module can no longer hang this process, and a syntax error is
    # caught before the routine is discoverable.
    from hagent.routines_worker import validate_routine_in_worker

    check = await validate_routine_in_worker(str(file_path))
    if check.get("error"):
        file_path.unlink()
        return {"error": f"Routine failed validation: {check['error']}"}
    if check.get("continuous"):
        file_path.unlink()
        return {
            "error": "Continuous routines were removed (§7.2) — write a "
            "one-shot run() and schedule it (action='schedule_routine')."
        }
    out = {"created": True, "name": name, "path": str(file_path)}
    # Local shadows shared on a name clash — legal but confusing (your runs
    # now resolve to the local file while everyone else's keep the base one).
    # Surface it so the author can pick a distinct name instead.
    if agent_slug:
        from routines.base import discover_routines

        if name in discover_routines():
            out["warning"] = (
                f"'{name}' also exists in the shared base library; your local "
                "copy now SHADOWS it for this agent only. Prefer a distinct "
                "name unless shadowing is intentional."
            )
    return out


def read_routine(name: str, agent_slug: str | None) -> dict:
    """Read the source code of a routine."""
    routines_dir = _get_agent_routines_dir(agent_slug)
    if routines_dir:
        file_path = routines_dir / f"{name}.py"
        if file_path.exists():
            return {"name": name, "code": file_path.read_text(), "scope": "agent"}

    global_path = Path("routines") / f"{name}.py"
    if global_path.exists():
        return {"name": name, "code": global_path.read_text(), "scope": "global"}

    return {"error": f"Routine '{name}' not found"}


async def edit_routine(name: str, code: str, agent_slug: str | None) -> dict:
    """Update the source code of an agent-local routine."""
    agent_slug, denied = _authoring_target(agent_slug)
    if denied:
        return denied
    routines_dir = _get_agent_routines_dir(agent_slug)
    if not routines_dir:
        return {
            "error": "Pass agent_slug (or HAGENT_AGENT_SLUG must be set), and it "
            "must resolve to an existing agent."
        }

    file_path = routines_dir / f"{name}.py"
    if not file_path.exists():
        return {
            "error": f"Agent routine '{name}' not found. Use action='create_routine' first."
        }

    if not code:
        return {"error": "code is required"}

    old_code = file_path.read_text()
    file_path.write_text(code)

    from hagent.routines_worker import validate_routine_in_worker

    check = await validate_routine_in_worker(str(file_path))
    if check.get("error"):
        file_path.write_text(old_code)
        return {
            "error": f"Updated code failed validation ({check['error']}). "
            "Reverted to previous version."
        }
    return {"updated": True, "name": name}


def delete_routine(name: str, agent_slug: str | None) -> dict:
    """Delete an agent-local routine."""
    agent_slug, denied = _authoring_target(agent_slug)
    if denied:
        return denied
    routines_dir = _get_agent_routines_dir(agent_slug)
    if not routines_dir:
        return {
            "error": "Pass agent_slug (or HAGENT_AGENT_SLUG must be set), and it "
            "must resolve to an existing agent."
        }

    file_path = routines_dir / f"{name}.py"
    if not file_path.exists():
        return {"error": f"Agent routine '{name}' not found"}

    file_path.unlink()
    return {"deleted": True, "name": name}


async def manage_routines(
    action: str,
    name: str | None = None,
    config: dict | None = None,
    agent_slug: str | None = None,
    code: str | None = None,
) -> dict:
    if action == "list":
        return list_routines(agent_slug)
    if action == "describe":
        if not name:
            return {"error": "name is required"}
        return describe_routine(name)
    if action == "run":
        if not name:
            return {"error": "name is required"}
        return await run_routine(name, config, agent_slug)
    if action == "backtest":
        return {"error": "routine backtests are retired — candidates are "
                         "controller configs; use run_optimize (hbot backtest)"}
    if action == "create_routine":
        if not name:
            return {"error": "name is required"}
        return await create_routine(name, code or "", agent_slug)
    if action == "read_routine":
        if not name:
            return {"error": "name is required"}
        return read_routine(name, agent_slug)
    if action == "edit_routine":
        if not name:
            return {"error": "name is required"}
        return await edit_routine(name, code or "", agent_slug)
    if action == "delete_routine":
        if not name:
            return {"error": "name is required"}
        return delete_routine(name, agent_slug)
    if action == "start":
        if not name:
            return {"error": "name is required"}
        return await start_routine(name, config)
    if action == "schedule_routine":
        if not name:
            return {"error": "name is required"}
        cfg = dict(config or {})
        cron = cfg.pop("cron", "")
        tz = cfg.pop("tz", "UTC")
        return schedule_routine(name, cfg, cron=cron, tz=tz, agent_slug=agent_slug)
    if action == "unschedule_routine":
        if not name:
            return {"error": "schedule_id is required (pass as name)"}
        return unschedule_routine(name)
    if action in ("list_schedules", "list_instances"):
        return list_schedules()
    if action == "stop":
        return {
            "error": "Continuous routines were removed — use "
            "action='unschedule_routine' with the schedule_id to stop a "
            "scheduled routine."
        }
    return {"error": f"Unknown action: {action}"}
