"""Transport-agnostic agent-session lifecycle.

Shared by the web routes (dashboard) and the control socket (headless MCP):
start a session, list running instances, pause / resume / stop / shutdown.
Raises :class:`LifecycleError` (HTTP-ish status) which each transport maps to
its own error shape.
"""

from __future__ import annotations

from typing import Optional


class LifecycleError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def engines_for_slug(slug: str) -> list:
    from hagent.agents.engine import get_all_engines

    return [e for e in get_all_engines().values() if e.agent.slug == slug]


def select_engines(
    slug: str, agent_id: Optional[str] = None, running_only: bool = False
) -> list:
    from hagent.agents.engine import get_engine

    if agent_id:
        engine = get_engine(agent_id)
        if not engine or (running_only and not engine.is_running):
            raise LifecycleError(404, f"Agent '{agent_id}' not found")
        return [engine]
    engines = engines_for_slug(slug)
    if running_only:
        engines = [e for e in engines if e.is_running]
    if not engines:
        raise LifecycleError(404, "No running session found")
    return engines


def list_instances() -> list[dict]:
    from hagent.agents.engine import get_all_engines

    return [e.get_info() for e in get_all_engines().values()]


# The only launch-config keys a caller may override on top of the AGENT.md
# default_config (§5.3). Dry-runs are a separate verb, not a launch mode —
# see hagent.agents.dry_run.
_LAUNCH_OVERRIDES = {"trading_context", "max_ticks", "risk_limits"}


def resolve_launch_config(
    agent, config: Optional[dict] = None, trading_context: str = ""
) -> dict:
    """AGENT.md launch defaults + the limited caller overrides.

    The AGENT.md is the one spec (§5.3): defaults come from its
    ``default_config`` with the agent risk baseline seeded BEFORE
    ``normalize_config`` fills schema defaults. Overrides may only set
    ``trading_context``, ``max_ticks`` and STRICTER-ONLY ``risk_limits``.
    Shared by session launch and the in-memory dry-run verb.
    """
    from hagent.agents.config import merge_launch_config, normalize_config
    from hagent.agents.spec import SpecValidationError, merge_risk_stricter

    defaults = dict(agent.default_config or {})
    if not defaults.get("risk_limits") and agent.risk_limits:
        defaults["risk_limits"] = dict(agent.risk_limits)
    config_dict = normalize_config(defaults)
    if config:
        forbidden = set(config) - _LAUNCH_OVERRIDES
        if forbidden:
            raise LifecycleError(
                422,
                "launch overrides may only set trading_context, max_ticks, "
                f"and stricter risk_limits; forbidden: {sorted(forbidden)}",
            )
        # Launch risk overrides are STRICTER-ONLY (§5.3): widening any
        # baseline cap is rejected before the deep merge + validation.
        try:
            if config.get("risk_limits"):
                config = dict(config)
                config["risk_limits"] = merge_risk_stricter(
                    config_dict.get("risk_limits", {}), config["risk_limits"]
                )
            config_dict = merge_launch_config(config_dict, config)
        except SpecValidationError as e:
            raise LifecycleError(422, str(e))
        except Exception as e:
            raise LifecycleError(422, f"invalid launch config: {e}")
    if trading_context:
        config_dict["trading_context"] = trading_context
    return config_dict


async def start_session(
    agent_slug: str,
    config: Optional[dict] = None,
    trading_context: str = "",
    kind: str = "",
    scheduled_for: str = "",
    candidate_spec_hash: str = "",
    smoke_decisions: int = 0,
) -> dict:
    from hagent.agents.agent import AgentStore
    from hagent.agents.engine import TickEngine
    from hagent.agents.spec import SpecValidationError

    # Dry-runs are not sessions: they simulate one tick in memory and
    # return a report, recording nothing. Point the caller at the right verb.
    if config and (config.get("dry_run") or config.get("execution_mode") == "dry-run"):
        raise LifecycleError(
            422,
            "dry-runs don't start sessions — use run_agent(dry_run=true) "
            "(MCP) or `hagent start --dry-run`, which simulates one tick in "
            "memory and returns a report",
        )

    requested = dict(config or {})
    paper_mode = requested.pop("execution_mode", "") == "paper"
    if config and config.get("execution_mode") not in (None, "", "paper"):
        raise LifecycleError(
            422, "execution_mode launch override may only select paper"
        )
    # A live run reads canonical AGENT.md, always. A candidate is a thing to
    # rehearse, never a thing to trade: it is authorized for the zero-capital
    # smoke and nothing else, and it becomes tradeable only by being promoted.
    if candidate_spec_hash and not paper_mode:
        raise LifecycleError(
            422,
            "candidate_spec_hash is only valid for a paper run; promote the "
            "candidate before a live run may execute it",
        )
    if smoke_decisions and not paper_mode:
        raise LifecycleError(
            422, "a behavioral smoke budget only applies to a paper run"
        )

    store = AgentStore()
    agent = store.get(agent_slug)
    if agent is None:
        raise LifecycleError(404, f"Agent '{agent_slug}' not found")

    source_text_override = ""
    if candidate_spec_hash:
        from hagent.agents.agent import agent_from_source
        from hagent.agents.spec import source_spec_hash
        from hagent.experiments import ExperimentError, get_experiment_store

        experiments = get_experiment_store()
        current_hash = source_spec_hash(store.source_text(agent_slug))
        authorized = next(
            (
                event
                for event in reversed(experiments.events(agent_slug))
                if event.get("type") == "candidate_prepared"
                and event.get("candidate_spec_hash") == candidate_spec_hash
                and event.get("parent_spec_hash") == current_hash
            ),
            None,
        )
        if authorized is None:
            raise LifecycleError(
                409,
                "candidate snapshot is not authorized for the current parent spec",
            )
        try:
            source_text_override = experiments.read_spec_version(
                agent_slug, candidate_spec_hash
            )
            agent = agent_from_source(agent_slug, source_text_override)
        except ExperimentError as exc:
            raise LifecycleError(422, str(exc)) from exc

    config_dict = resolve_launch_config(agent, requested, trading_context)
    if paper_mode:
        config_dict["execution_mode"] = "paper"
        if smoke_decisions:
            # Server-derived, never caller input: the engine stops the tick
            # it has this many actionable decisions, so a fast-firing strategy
            # is graded in minutes instead of waiting out the tick ceiling.
            config_dict["target_actionable_decisions"] = int(smoke_decisions)
    try:
        engine_kwargs = {
            "agent": agent,
            "config": config_dict,
            "kind_override": kind,
            "scheduled_for": scheduled_for,
        }
        if source_text_override:
            engine_kwargs["source_text_override"] = source_text_override
        engine = TickEngine(**engine_kwargs)
    except SpecValidationError as e:
        raise LifecycleError(422, str(e))
    await engine.start()
    return {
        "started": True,
        "agent_id": engine.agent_id,
        "session_num": engine.session_num,
    }


async def apply_verb(
    slug: str, agent_id: Optional[str], verb: str, close: bool = False
) -> dict:
    """stop (position-preserving; ``close=True`` liquidates the run scope) |
    shutdown (agent-scoped emergency winddown) | pause | resume."""
    if verb == "stop":
        engines = []
        if agent_id:
            from hagent.agents.engine import get_engine

            engine = get_engine(agent_id)
            if engine is not None:
                engines = [engine]
        else:
            engines = engines_for_slug(slug)
        for engine in engines:
            await engine.stop(close=close)
        stopped_durable: list[str] = []
        if not engines:
            raise LifecycleError(404, "No live run found for that scope")
        return {
            "stopped": True,
            "closed": close,
            "stopped_orders": stopped_durable,
        }
    if verb == "shutdown":
        # Agent-SCOPED (§6.2): every live run winds down, and orders
        # surviving from prior runs of the slug stop too — a dead run's
        # financial scope must not escape the emergency stop. Both paths are
        # POLICY-scoped: run_shutdown's winddown is already slug-wide, and
        # the engine-less floor resolves the same shutdown.md policy — never
        # a blanket keep_position=False sweep, which resurrected detached
        # (kept) positions and sold them against the policy (§9.5.3).
        engines = select_engines(slug, agent_id) if agent_id else engines_for_slug(slug)
        for engine in engines:
            await engine._run_shutdown(reason="manual emergency stop")
        stopped_leftovers: list[str] = []
        if slug and not engines:
            from hagent.agents.shutdown import winddown_slug

            try:
                result = await winddown_slug(slug)
            except ValueError as e:
                raise LifecycleError(404, str(e))
            stopped_leftovers = result["stopped"]
        if not engines and not stopped_leftovers and not agent_id:
            raise LifecycleError(404, f"nothing to shut down for '{slug}'")
        return {"shutdown": True, "stopped_orders": stopped_leftovers}
    if verb == "pause":
        select_engines(slug, agent_id, running_only=True)[0].pause()
        return {"paused": True}
    if verb == "resume":
        select_engines(slug, agent_id)[0].resume()
        return {"resumed": True}
    raise LifecycleError(400, f"unknown lifecycle verb: {verb}")
