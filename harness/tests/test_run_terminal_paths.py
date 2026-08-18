"""Every run ending passes through one terminal routine.

A run that ends without disposing of its inventory leaves positions attributed
to a run nobody is watching. Keeping every self-stopping ending on one path is
what makes that a property of the loop rather than of each ending's author.
"""

from __future__ import annotations

import inspect

import pytest
from hagent.agents.engine import TickEngine


def test_every_self_stopping_ending_goes_through_the_terminal_routine():
    """Guards the structural property, not one code path.

    A future ending that calls ``_end_run`` inline would silently bypass run
    teardown; this fails the moment that reappears in the loop.
    """
    source = inspect.getsource(TickEngine._loop)

    assert "_end_run(" not in source
    # objective verdict, complete_run, smoke budget met, max_ticks, and the
    # consecutive-error breaker — which needs the routine most: a run that
    # cannot tick has no other way to dispose of its executors or say why.
    assert source.count("await self._terminate(") == 5


@pytest.mark.parametrize("verb", ["stop", "_run_shutdown"])
def test_externally_driven_endings_still_dispose_of_inventory(verb):
    """stop() and the emergency winddown reach the venue through their own
    sweep calls — they must not be silently reduced to _end_run."""
    source = inspect.getsource(getattr(TickEngine, verb))

    if verb == "stop":
        # The graceful stop sweeps resting orders off the session engine and
        # (on --close) stops remaining executors, positions included.
        assert "_cancel_resting_orders" in source
        assert "stop_executor" in source
        assert "keep_position" in source
    else:
        assert "run_shutdown" in source


def test_a_run_whose_ticks_all_fail_can_still_end():
    """max_ticks is a budget of SUCCESSES; a broken run never spends it.

    A failed tick does not increment the tick count — correctly, since it did
    nothing — so a run whose every tick raises would notify and spin forever.
    A behavioral smoke launched by the improvement loop would sit at
    "smoke_running" with an operator waiting on a verdict that cannot arrive.
    """
    from hagent.agents.engine import MAX_CONSECUTIVE_TICK_ERRORS

    source = inspect.getsource(TickEngine._loop)

    assert "self._consecutive_errors += 1" in source
    assert "MAX_CONSECUTIVE_TICK_ERRORS" in source
    assert MAX_CONSECUTIVE_TICK_ERRORS >= 2, "one transient must not end a run"


def test_a_successful_tick_clears_the_error_streak():
    """The breaker counts CONSECUTIVE failures, not failures.

    A busy ACP bridge missing one `session/new` — which is what surfaced this —
    must not accumulate toward ending a run that is otherwise working.
    """
    source = inspect.getsource(TickEngine._tick)

    assert "self._consecutive_errors = 0" in source
