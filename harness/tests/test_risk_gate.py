"""Unit tests for the risk-limit gate (CORR-046).

The per-tick RiskState snapshot must accumulate approved place_order/swap
intents so that multiple trading mutations within the same tick are gated
against the running totals (open-position count and exposure), not the
frozen pre-tick numbers.
"""

import asyncio

from hagent.agents.risk import RiskEngine, RiskLimits, RiskState, risk_gate


def _place_call(notional: float = 100.0) -> dict:
    # The engine's folded stream shape: the notional rides on the intent.
    return {
        "name": "mcp__hagent__place_order",
        "input": {
            "intent": {
                "instrument": "prediction",
                "venue": "polymarket",
                "pair": "world-cup-winner:YES",
                "side": "buy",
                "notional_quote": notional,
            }
        },
    }


def _cancel_call() -> dict:
    return {"name": "mcp__hagent__cancel_order", "input": {"id": "x"}}


_OPTIONS = [{"kind": "allow_once", "optionId": "allow"}]


# ---------------------------------------------------------------------------
# check_trading_action accumulates approvals into the shared state
# ---------------------------------------------------------------------------


def test_second_place_blocked_by_position_count():
    """With max_open_positions=N and N-1 open, only one place is approved."""
    engine = RiskEngine(RiskLimits(max_open_positions=5))
    state = RiskState(open_count=4)

    allowed, _ = engine.check_trading_action(_place_call(), state)
    assert allowed
    assert state.open_count == 5

    allowed, reason = engine.check_trading_action(_place_call(), state)
    assert not allowed
    assert "Max open positions" in reason


def test_cumulative_exposure_blocks_second_place():
    """Two places that individually fit but jointly exceed the limit: second blocked."""
    engine = RiskEngine(RiskLimits(max_position_size_quote=500.0))
    state = RiskState(total_exposure=300.0)

    allowed, _ = engine.check_trading_action(_place_call(150.0), state)
    assert allowed
    assert state.total_exposure == 450.0

    allowed, reason = engine.check_trading_action(_place_call(150.0), state)
    assert not allowed
    assert "position limit" in reason


def test_rejected_place_does_not_accumulate():
    engine = RiskEngine(RiskLimits(max_position_size_quote=500.0))
    state = RiskState(total_exposure=400.0)

    allowed, _ = engine.check_trading_action(_place_call(200.0), state)
    assert not allowed
    assert state.total_exposure == 400.0
    assert state.open_count == 0


def test_cancel_does_not_accumulate():
    engine = RiskEngine(RiskLimits())
    state = RiskState(open_count=2, total_exposure=100.0)

    allowed, _ = engine.check_trading_action(_cancel_call(), state)
    assert allowed
    assert state.open_count == 2
    assert state.total_exposure == 100.0


# ---------------------------------------------------------------------------
# risk_gate driven twice with the same RiskState instance
# ---------------------------------------------------------------------------


def test_callback_second_place_cancelled_same_tick():
    """Driving the permission callback twice with one RiskState: second place is cancelled."""
    engine = RiskEngine(RiskLimits(max_open_positions=5))
    state = RiskState(open_count=4)
    callback = risk_gate(engine, state)

    async def _drive():
        first = await callback(_place_call(), _OPTIONS)
        second = await callback(_place_call(), _OPTIONS)
        return first, second

    first, second = asyncio.run(_drive())
    assert first["outcome"]["outcome"] == "selected"
    assert second["outcome"]["outcome"] == "cancelled"


# ---------------------------------------------------------------------------
# get_state fails closed when the tracker raises (CORR-055)
# ---------------------------------------------------------------------------


class _BrokenTracker:
    """Tracker whose metrics raise (e.g. corrupted journal)."""

    def get_total_exposure(self) -> float:
        raise ValueError("could not convert string to float: 'garbage'")

    def get_open_position_count(self) -> int:
        return 0

    def get_drawdown_pct(self) -> float:
        return 0.0


def test_get_state_fails_closed_when_tracker_raises():
    """A tracker error must yield a blocked state, not a clean zeroed one."""
    state = RiskEngine(RiskLimits()).get_state(_BrokenTracker())

    assert state.is_blocked
    assert "risk state unavailable" in state.block_reason
    assert "garbage" in state.block_reason


def test_get_state_fresh_tracker_stays_unblocked():
    """A fresh RunMetricsTracker never raises: state stays clean."""
    from hagent.agents.projections import RunMetricsTracker

    state = RiskEngine(RiskLimits()).get_state(RunMetricsTracker())

    assert not state.is_blocked
    assert state.block_reason == ""
    assert state.total_exposure == 0.0
    assert state.open_count == 0


def test_callback_cumulative_exposure_cancelled_same_tick():
    engine = RiskEngine(RiskLimits(max_position_size_quote=500.0))
    state = RiskState(total_exposure=250.0)
    callback = risk_gate(engine, state)

    async def _drive():
        first = await callback(_place_call(150.0), _OPTIONS)
        second = await callback(_place_call(150.0), _OPTIONS)
        return first, second

    first, second = asyncio.run(_drive())
    assert first["outcome"]["outcome"] == "selected"
    assert second["outcome"]["outcome"] == "cancelled"


# ---------------------------------------------------------------------------
# dry-run mode blocks the mutating trading tools and nothing else
# ---------------------------------------------------------------------------


def test_dry_run_blocks_place_and_cancel():
    engine = RiskEngine(RiskLimits())
    state = RiskState()
    callback = risk_gate(engine, state, dry_run=True)

    async def _drive():
        place = await callback(_place_call(), _OPTIONS)
        cancel = await callback(_cancel_call(), _OPTIONS)
        return place, cancel

    place, cancel = asyncio.run(_drive())
    assert place["outcome"]["outcome"] == "cancelled"
    assert cancel["outcome"]["outcome"] == "cancelled"


def test_gate_risk_checks_acp_permission_shape():
    """§9.5.4 regression: ACP permission payloads use `title`/`rawInput` —
    the gate must risk-check those, not only the `name`/`input` shape."""
    engine = RiskEngine(RiskLimits(max_open_positions=1))
    state = RiskState(open_count=1)  # at cap → place must be cancelled
    callback = risk_gate(engine, state)
    call = {
        "title": "mcp__hagent__place_order",
        "rawInput": {
            "intent": {
                "instrument": "prediction",
                "venue": "polymarket",
                "pair": "world-cup-winner:YES",
                "side": "buy",
                "notional_quote": 10.0,
            }
        },
    }
    result = asyncio.run(callback(call, _OPTIONS))
    assert result["outcome"]["outcome"] == "cancelled"


def test_gate_fails_closed_without_arguments():
    """Arguments unavailable → risk cannot be computed → cancelled."""
    engine = RiskEngine(RiskLimits())
    callback = risk_gate(engine, RiskState())
    result = asyncio.run(
        callback({"title": "mcp__hagent__place_order"}, _OPTIONS)
    )
    assert result["outcome"]["outcome"] == "cancelled"


def test_dry_run_blocks_acp_shape_place():
    callback = risk_gate(RiskEngine(RiskLimits()), RiskState(), dry_run=True)
    call = {
        "title": "mcp__hagent__place_order",
        "rawInput": {
            "intent": {"pair": "m:YES", "side": "buy", "notional_quote": 1.0}
        },
    }
    result = asyncio.run(callback(call, _OPTIONS))
    assert result["outcome"]["outcome"] == "cancelled"


def test_dry_run_allows_read_only_trading_views():
    """Read-only trading views (open_orders/positions) must not be blocked in
    a dry run — only the mutating tools are."""
    engine = RiskEngine(RiskLimits())
    state = RiskState()
    callback = risk_gate(engine, state, dry_run=True)

    result = asyncio.run(
        callback({"name": "mcp__hagent__open_orders", "input": {}}, _OPTIONS)
    )
    assert result["outcome"]["outcome"] == "selected"


# ---------------------------------------------------------------------------
# places fail CLOSED when the risk can't be computed
# ---------------------------------------------------------------------------


def test_place_without_notional_fails_closed():
    engine = RiskEngine(RiskLimits())
    state = RiskState()
    callback = risk_gate(engine, state)

    result = asyncio.run(
        callback(
            {
                "name": "mcp__hagent__place_order",
                "input": {"intent": {"pair": "m:YES", "side": "buy"}},
            },
            _OPTIONS,
        )
    )
    assert result["outcome"]["outcome"] == "cancelled"


def test_loop_mode_still_approves_cancel():
    """Cancels are risk-reducing — never blocked by the gate."""
    engine = RiskEngine(RiskLimits())
    state = RiskState()
    callback = risk_gate(engine, state)

    result = asyncio.run(callback(_cancel_call(), _OPTIONS))
    assert result["outcome"]["outcome"] == "selected"


def test_drawdown_measured_against_capital_not_peak_pnl():
    """A maker whose PnL oscillates near zero (peak +0.01, current -0.03) must
    read a tiny drawdown vs its capital, not 400% vs peak PnL (which permanently
    paused the perp MM)."""
    from hagent.agents.risk import RiskEngine, RiskLimits

    class _T:
        def get_total_exposure(self): return 0.0
        def get_open_position_count(self): return 0
        def get_pnl_series(self): return [{"pnl": 0.0}, {"pnl": 0.01}, {"pnl": -0.03}]
        def get_drawdown_pct(self): return 400.0  # the old (wrong) metric — must be ignored

    eng = RiskEngine(RiskLimits(max_position_size_quote=200, max_drawdown_pct=15))
    st = eng.get_state(_T())
    assert st.drawdown_pct < 1.0          # (0.01 - -0.03)/200*100 = 0.02%
    assert not st.is_blocked


def test_drawdown_falls_back_without_capital_base():
    from hagent.agents.risk import RiskEngine, RiskLimits

    class _T:
        def get_total_exposure(self): return 0.0
        def get_open_position_count(self): return 0
        def get_drawdown_pct(self): return 12.5

    eng = RiskEngine(RiskLimits(max_drawdown_pct=15))  # no position-size base
    assert eng.get_state(_T()).drawdown_pct == 12.5
