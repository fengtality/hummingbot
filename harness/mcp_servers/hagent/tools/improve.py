"""Improvement-loop adapters: the model sequences, the stores enforce.

Thin wrappers over ``hagent.improve``. The LONG stages (sweep, smoke,
verify) go through the §3.8 task substrate: this layer submits them over the
control socket (``job.submit``) and returns ``{job_id, status: "working"}``
immediately — the BACKEND runs the stage, the durable job store keeps the
result, and :func:`job_status` polls it. Quick actions (status, apply,
abandon) stay synchronous. Every candidate is a bot-config (a controller
config for the agent's RUNNING bot); the direct-policy lane is retired. No
orchestration lives here: each call is one stage, and the order they must
run in is the ``improve-loop`` skill's checklist. The gates are not here
either — ``ExperimentStore.apply_experiment`` refuses without a
``candidate_verified`` (a smoke within tolerance of its expectation, §3.5)
for the exact bytes and a recorded baseline delta.
"""

from __future__ import annotations

import asyncio

from mcp_servers.hagent.settings import settings


def _operator_only() -> None:
    # R0 is trusted-operator territory: an agent must not sweep, stage, or
    # promote its own spec. Same seam manage_asks uses for resolve.
    if settings.agent_slug:
        raise PermissionError(
            "the improvement loop is operator-only; an agent session cannot "
            "improve its own spec"
        )


async def _submit(kind: str, params: dict) -> dict:
    """Submit one long stage to the backend's job runner (compat door)."""
    from mcp_servers.hagent.hagent_client import call_control

    ack = await call_control("job.submit", {"kind": kind, "params": params})
    return {
        "job_id": ack["job_id"],
        "status": ack["status"],
        "kind": ack["kind"],
        "next": "poll job_status(job_id) — the result survives this session",
    }


async def job_status(job_id: str) -> dict:
    """The durable record of a submitted job — same store either door."""
    from mcp_servers.hagent.hagent_client import call_control

    return await call_control("job.status", {"job_id": job_id})


async def run_optimize(
    agent_slug: str,
    *,
    candidate_type: str = "bot-config",
    params: dict | None = None,
    why: str = "",
    strategy: str = "",
    fixture: str = "",
    warmup: int = 50,
    folds: int = 3,
    capital: float = 0.0,
    max_evals: int = 60,
    seed: int = 0,
    windows: list[dict] | None = None,
    resolution: str = "1m",
) -> dict:
    """Submit the sweep stage as a durable job; ack immediately.

    ``candidate_type`` stays in the schema for compatibility, but the only
    accepted value is "bot-config" — direct-policy candidates are retired.
    The direct-lane knobs (strategy, fixture, warmup, folds, capital,
    max_evals, seed) are likewise schema-compat only and ignored.
    """
    _operator_only()
    if candidate_type != "bot-config":
        raise ValueError(
            "direct-policy candidates are retired — every candidate is a "
            'controller config (candidate_type "bot-config")'
        )
    return await _submit(
        "improve.sweep",
        {
            "agent_slug": agent_slug,
            "candidate_type": candidate_type,
            "params": params,
            "why": why,
            "windows": windows,
            "resolution": resolution,
        },
    )


def _quick_experiments(
    action: str,
    agent_slug: str,
    *,
    experiment_id: str = "",
    why: str = "",
    ask_id: str = "",
) -> dict:
    from hagent import improve

    if action == "status":
        return improve.improvement_status(agent_slug)

    if not experiment_id:
        raise ValueError(f"{action} requires experiment_id")
    if action == "apply":
        return improve.apply_candidate(
            agent_slug, experiment_id, why=why, ask_id=ask_id or None
        )
    if action == "abandon":
        return improve.abandon_experiment(agent_slug, experiment_id, why=why)

    raise ValueError("action must be status, stage, verify, apply, or abandon")


async def manage_experiments(
    action: str,
    agent_slug: str,
    *,
    experiment_id: str = "",
    params: dict | None = None,
    why: str = "",
    run_id: str = "",
    ask_id: str = "",
    tolerance_pct: float | None = None,
    smoke_decisions: int | None = None,
    smoke_tick_ceiling: int | None = None,
) -> dict:
    """stage/verify submit durable jobs; status/apply/abandon are synchronous.

    ``run_id``, ``smoke_decisions``, and ``smoke_tick_ceiling`` stay in the
    schema for compatibility but are ignored — the retired "measure" action
    needed the first, the retired direct-policy smoke the other two.
    """
    _operator_only()
    from hagent import improve

    if action == "measure":
        raise ValueError(
            "the measure action is retired with the direct lane — a bot run's "
            "performance is read on demand from hummingbot's own records "
            "(hagent.bots.performance)"
        )
    if action == "stage":
        if not experiment_id:
            raise ValueError("stage requires experiment_id")
        if not params:
            raise ValueError("stage requires params — the selected config")
        return await _submit(
            "improve.smoke",
            {
                "agent_slug": agent_slug,
                "experiment_id": experiment_id,
                "params": dict(params),
                "why": why,
                "tolerance_pct": float(
                    tolerance_pct
                    if tolerance_pct is not None
                    else improve.DEFAULT_TOLERANCE_PCT
                ),
            },
        )
    if action == "verify":
        if not experiment_id:
            raise ValueError("verify requires experiment_id")
        return await _submit(
            "improve.verify",
            {"agent_slug": agent_slug, "experiment_id": experiment_id},
        )
    return await asyncio.to_thread(
        _quick_experiments,
        action,
        agent_slug,
        experiment_id=experiment_id,
        why=why,
        ask_id=ask_id,
    )
