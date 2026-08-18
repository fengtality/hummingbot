"""Operator lifecycle dashboard API: experiment lineage.

Approvals live in the chat session (§3.8) — the operator approving IS the
apply call — so there is no durable-ask surface here anymore; the
experiment log is the record the dashboard reads.
"""

from __future__ import annotations

from fastapi import APIRouter
from hagent.experiments import ExperimentStore

router = APIRouter(prefix="/lifecycle", tags=["lifecycle"])


@router.get("/agents/{agent_slug}")
def agent_lifecycle(agent_slug: str):
    events = ExperimentStore().events(agent_slug)
    visible = [
        event
        for event in events
        if event.get("type")
        in {
            "experiment_started",
            "baseline_compared",
            "candidate_prepared",
            "candidate_smoked",
            "candidate_verified",
            "candidate_rejected",
            "experiment_applied",
            "experiment_abandoned",
            "execution_measured",
        }
    ]
    return {"agent_slug": agent_slug, "events": visible}
