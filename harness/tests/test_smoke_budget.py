"""The behavioral smoke is budgeted by decisions, with ticks as the ceiling.

Replay parity needs a signal, not a duration — so the run ends the tick it has
enough actionable decisions. The tick ceiling is the backstop for a candidate
whose signal is too rare to verify, and hitting it is a rejection.
"""

from __future__ import annotations

import inspect

import pytest
from hagent.agents.engine import TickEngine, paper_decision_payload
from hagent.agents.lifecycle import LifecycleError, start_session


def _decision_call(actions: list[dict]) -> dict:
    return {
        "name": "mcp__hagent__manage_routines",
        "id": "tc-1",
        "output": {
            "name": "ma_cross_signal",
            "result": {
                "sections": [
                    {"kind": "decision", "strategy": "s.py", "actions": actions}
                ]
            },
        },
    }


def test_only_actionable_decisions_count_against_the_budget():
    """A decision that proposed nothing is an observation, not evidence.

    Counting empty decisions would let a strategy that never fires satisfy the
    gate by doing nothing many times.
    """
    empty = paper_decision_payload(_decision_call([]), tick=1)
    acted = paper_decision_payload(
        _decision_call([{"action": "create", "config": {"type": "position_perp"}}]),
        tick=2,
    )

    assert empty is not None and not empty["actions"]
    assert acted is not None and acted["actions"]


def test_the_loop_stops_on_the_decision_target_before_the_tick_ceiling():
    source = inspect.getsource(TickEngine._loop)

    target_at = source.index("target_actionable_decisions")
    ceiling_at = source.index('self.config.get("max_ticks", 0)')
    # Ordering is the whole point: a fast-firing candidate must never be made
    # to wait out the ceiling.
    assert target_at < ceiling_at


@pytest.mark.asyncio
async def test_a_smoke_budget_outside_paper_mode_is_refused():
    """The budget counts paper decisions, so it is meaningless on a live run.

    Silently ignoring it would let a caller believe a live run was bounded.
    """
    with pytest.raises(LifecycleError) as exc:
        await start_session("whatever", config={}, smoke_decisions=3)

    assert "paper run" in str(exc.value)
