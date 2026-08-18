"""Run-end order disposition: resting orders come down, positions survive.

A position surviving a run end is correct and load-bearing (its position
executor keeps managing the barrier ladder); a resting quote surviving is
not — nothing manages it, and a fill after the agent is gone opens a
position no one owns. Every ending sweeps the session engine's active
``order_executor`` spawns via the hbot CLI; ``stop(close=True)`` escalates
to stopping ALL active executors, positions included.
"""

from __future__ import annotations

import asyncio

import hagent.bots.session as session_mod
from hagent.agents.engine import TickEngine


class _FakeSessionHbot:
    def __init__(self, executors):
        self._executors = list(executors)
        self.stopped: list[tuple[str, bool]] = []
        self.executors_error: Exception | None = None

    def executors(self):
        if self.executors_error is not None:
            raise self.executors_error
        return {"running": True, "count": len(self._executors),
                "executors": list(self._executors)}

    def stop_executor(self, executor_id, keep_position=False, **kw):
        self.stopped.append((executor_id, keep_position))
        return {"stopped": executor_id}


def _engine(config=None):
    engine = TickEngine.__new__(TickEngine)
    engine.agent_id = "run-1"
    engine.config = config or {"execution_mode": "loop"}
    engine._running = False
    engine._task = None
    engine._active_client = None
    engine._trade_feed = None
    return engine


_EXECUTORS = [
    {"id": "ord-1", "type": "order_executor", "is_active": True},
    {"id": "ord-2", "type": "order_executor", "is_active": True},
    {"id": "ord-old", "type": "order_executor", "is_active": False},
    {"id": "pos-1", "type": "position_executor", "is_active": True},
]


def test_sweep_stops_every_active_order_executor_and_leaves_positions(monkeypatch):
    fake = _FakeSessionHbot(_EXECUTORS)
    seen_paper = []

    def fake_session_hbot(*, paper=False):
        seen_paper.append(paper)
        return fake

    monkeypatch.setattr(session_mod, "session_hbot", fake_session_hbot)
    asyncio.run(_engine()._cancel_resting_orders())
    # Both active resting orders stopped without keeping (they hold no
    # position); the position executor and the finished one untouched.
    assert fake.stopped == [("ord-1", False), ("ord-2", False)]
    assert seen_paper == [False]


def test_paper_runs_sweep_the_paper_session(monkeypatch):
    fake = _FakeSessionHbot(_EXECUTORS)
    seen_paper = []

    def fake_session_hbot(*, paper=False):
        seen_paper.append(paper)
        return fake

    monkeypatch.setattr(session_mod, "session_hbot", fake_session_hbot)
    asyncio.run(_engine({"execution_mode": "paper"})._cancel_resting_orders())
    assert seen_paper == [True]
    assert fake.stopped == [("ord-1", False), ("ord-2", False)]


def test_stop_default_keeps_positions(monkeypatch):
    """Graceful stop is position-preserving: the resting-order sweep runs,
    the position executor survives."""
    fake = _FakeSessionHbot(_EXECUTORS)
    monkeypatch.setattr(session_mod, "session_hbot", lambda *, paper=False: fake)
    asyncio.run(_engine().stop())
    assert ("pos-1", False) not in fake.stopped
    assert [s for s in fake.stopped if s[0].startswith("ord-")] == [
        ("ord-1", False), ("ord-2", False)]


def test_stop_close_stops_all_active_executors(monkeypatch):
    """control_run stop --close: EVERY active executor comes down, position
    executors included — remaining owned inventory is closed."""
    fake = _FakeSessionHbot(_EXECUTORS)
    monkeypatch.setattr(session_mod, "session_hbot", lambda *, paper=False: fake)
    asyncio.run(_engine().stop(close=True))
    assert ("pos-1", False) in fake.stopped
    assert {s[0] for s in fake.stopped} == {"ord-1", "ord-2", "pos-1"}
    # Never with keep_position — close means close.
    assert all(keep is False for _, keep in fake.stopped)


def test_keep_position_on_stop_false_closes_like_close(monkeypatch):
    fake = _FakeSessionHbot(_EXECUTORS)
    monkeypatch.setattr(session_mod, "session_hbot", lambda *, paper=False: fake)
    asyncio.run(_engine({"execution_mode": "loop",
                         "keep_position_on_stop": False}).stop())
    assert ("pos-1", False) in fake.stopped


def test_sweep_failure_never_raises(monkeypatch):
    """The sweep is best-effort-loud: an engine error must not mask teardown."""
    fake = _FakeSessionHbot(_EXECUTORS)
    fake.executors_error = RuntimeError("session engine down")
    monkeypatch.setattr(session_mod, "session_hbot", lambda *, paper=False: fake)
    asyncio.run(_engine()._cancel_resting_orders())  # must not raise
    assert fake.stopped == []


def test_one_bad_executor_does_not_stop_the_sweep(monkeypatch):
    class _Flaky(_FakeSessionHbot):
        def stop_executor(self, executor_id, keep_position=False, **kw):
            if executor_id == "ord-1":
                raise RuntimeError("already closing")
            return super().stop_executor(executor_id, keep_position=keep_position)

    fake = _Flaky(_EXECUTORS)
    monkeypatch.setattr(session_mod, "session_hbot", lambda *, paper=False: fake)
    asyncio.run(_engine()._cancel_resting_orders())
    assert fake.stopped == [("ord-2", False)]
