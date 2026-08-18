"""Control-server method handlers.

Maps JSON-RPC method names to the in-process backend: agent lifecycle /
consult verbs (``build_agent_handlers``) and the job substrate
(``build_job_handlers``). Trading verbs live in the MCP tools layer as hbot
CLI calls (harness-architecture §3.2) — the control socket carries no
execution surface.
"""

from __future__ import annotations

from typing import Optional

from hagent.control.server import Handler


class HandlerError(RuntimeError):
    """A control-handler rejection with an HTTP-ish status the transport
    surfaces verbatim."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ── handler tables ───────────────────────────────────────────────────────


def build_core_handlers() -> dict[str, Handler]:
    return {"ping": lambda: {"ok": True}}


def build_agent_handlers() -> dict[str, Handler]:
    """AgentService verbs over the socket — CRUD + lifecycle + consult — so
    the MCP subprocess runs entirely over the socket (no web app) and every
    surface goes through the ONE service (§5.2)."""
    from hagent.agents.lifecycle import LifecycleError
    from hagent.agents.service import AgentService

    svc = AgentService()

    async def _consult(agent, task, context=""):
        answer = await svc.consult(agent, task, context=context)
        return {"agent": agent, "answer": answer}

    async def _notify_emit(text, agent_id="", kind="agent", origin="mcp"):
        from hagent.notifications import notify

        entry = await notify(text, agent_id=agent_id, kind=kind, origin=origin)
        return {"entry": entry}

    def _run_emit(
        run_id, type, payload=None, tick=None, tool_call_id=None, order_id=None
    ):
        # The MCP subprocess emits run events via this socket method — it
        # never writes run files itself (§7.1 single-writer rule).
        from hagent.agents.runstore import UnknownRunError, get_run_store

        try:
            ev = get_run_store().emit(
                run_id,
                type,
                payload,
                tick=tick,
                tool_call_id=tool_call_id or None,
                order_id=order_id or None,
            )
        except UnknownRunError as e:
            raise LifecycleError(404, str(e))
        except ValueError as e:
            raise LifecycleError(422, str(e))
        return {"seq": ev["seq"]}

    return {
        # lifecycle
        "agent.list": lambda: {"agents": svc.list_runs(live_only=True)},
        # runs (RunStore history)
        "run.list": lambda slug=None, kind=None, limit=50: {
            "runs": svc.list_runs(slug, kind=kind, limit=limit)
        },
        "run.get": lambda run_id, include_events=False: svc.get_run(
            run_id, include_events=include_events
        ),
        "run.export": lambda run_id: {"markdown": svc.export_run(run_id)},
        "run.emit": _run_emit,
        # notifications (§4.1): the MCP subprocess enqueues through the one
        # serialized main-process outbox writer — never by writing the file.
        "notify.emit": _notify_emit,
        "agent.start": lambda **kw: svc.run(**kw),
        # dry-run: one simulated tick in memory, returns {"report": md} —
        # nothing recorded, so it is a verb here, never a run.
        "agent.dry-run": lambda **kw: svc.dry_run(**kw),
        "agent.verb": lambda slug, verb, agent_id=None, close=False: svc.control(
            slug, verb, agent_id=agent_id, close=close
        ),
        # The brain's own "job finished" signal — ends its run after the
        # current tick (may only shorten a run, never extend one).
        "run.complete": lambda run_id, summary="": svc.complete_run(
            run_id, summary=summary
        ),
        "agent.consult": lambda **kw: _consult(**kw),
        # CRUD (the service owns guards — tombstone semantics, spec validation)
        "agent.get": lambda slug: {"agent": svc.agent_summary(svc.get(slug))},
        "agent.definitions": lambda: {
            "agents": [svc.agent_summary(a) for a in svc.list()]
        },
        "agent.create": lambda **kw: {"agent": svc.agent_summary(svc.create(**kw))},
        "agent.update": lambda slug, patch: {
            "agent": svc.agent_summary(svc.update(slug, patch))
        },
        "agent.delete": lambda slug, reason="": svc.delete(slug, reason=reason),
        "agent.directive": lambda **kw: svc.inject_directive(**kw),
    }


def build_job_handlers() -> dict[str, Handler]:
    """The §3.8 task substrate over the socket — the compat door's server
    half. ``job.submit`` acks ``{job_id, status: "working"}`` immediately and
    the backend runs the registered kind; ``job.status`` serves the durable
    record (result/error survive until the TTL). The protocol door, when the
    SDK ships it, reads the SAME store — this surface must never grow
    features that door wouldn't have (plan risk #6)."""
    from hagent.improve import register_job_kinds
    from hagent.jobs import UnknownJobError, get_runner

    # The stages register here because their consumer is this surface: the
    # backend that serves job.submit is the process that must run the kinds.
    register_job_kinds()

    def _submit(kind: str, params: Optional[dict] = None) -> dict:
        try:
            return get_runner().submit(str(kind), dict(params or {}))
        except ValueError as e:
            raise HandlerError(404, str(e))

    def _status(job_id: str) -> dict:
        try:
            return get_runner().status(str(job_id))
        except UnknownJobError as e:
            raise HandlerError(404, str(e))

    return {"job.submit": _submit, "job.status": _status}


def build_all_handlers() -> dict[str, Handler]:
    """Every control method — agent lifecycle/consult + the job substrate.
    Used by the web-app host (`hagent serve`)."""
    return {
        **build_core_handlers(),
        **build_agent_handlers(),
        **build_job_handlers(),
    }
