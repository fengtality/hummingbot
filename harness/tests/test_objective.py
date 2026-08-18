"""Structured objectives (S0): parsing, evaluation semantics, spec validation."""

import statistics

import pytest
from hagent.agents.objective import (
    ACHIEVED,
    FAILED,
    MIN_SHARPE_HORIZON_FRAC,
    SECONDS_PER_YEAR,
    ObjectiveError,
    annualized_sharpe,
    parse_horizon,
    parse_objective,
)
from hagent.agents.spec import SpecValidationError, validate_agent_spec


def obj(**over):
    raw = {"metric": "return_pct", "target": 5.0, "horizon": "14d"}
    raw.update(over)
    return parse_objective(raw)


# -- parsing ----------------------------------------------------------------


def test_parse_minimal_block():
    o = obj()
    assert o.metric == "return_pct"
    assert o.target == 5.0
    assert o.horizon_s == 14 * 86_400
    assert o.capital_base_quote is None


@pytest.mark.parametrize(
    "raw,expected",
    [("14d", 14 * 86_400), ("36h", 36 * 3_600), ("90m", 5_400), ("45s", 45)],
)
def test_parse_horizon_units(raw, expected):
    assert parse_horizon(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        {"metric": "calmar", "target": 1, "horizon": "1d"},  # unknown metric
        {"metric": "pnl_quote", "target": 0, "horizon": "1d"},  # non-positive
        {"metric": "pnl_quote", "target": "soon", "horizon": "1d"},  # NaN target
        {"metric": "pnl_quote", "target": 5},  # no horizon
        {"metric": "pnl_quote", "target": 5, "horizon": "fortnight"},
        {"metric": "pnl_quote", "target": 5, "horizon": "1d", "stop_on_target": True},
        {"metric": "return_pct", "target": 5, "horizon": "1d", "capital_base_quote": 0},
        "make me rich",  # not a mapping
    ],
)
def test_parse_rejects_invalid_blocks(bad):
    with pytest.raises(ObjectiveError):
        parse_objective(bad)


# -- realized metric --------------------------------------------------------


def test_realized_return_pct_uses_capital_base():
    o = obj()
    assert o.realized(total_pnl=1.25, total_volume=0, capital_base=25) == 5.0


def test_realized_return_pct_without_base_is_loud():
    with pytest.raises(ObjectiveError):
        obj().realized(total_pnl=1.0, total_volume=0, capital_base=None)


def test_realized_pnl_and_volume_metrics():
    assert (
        obj(metric="pnl_quote", target=10).realized(
            total_pnl=7.5, total_volume=999, capital_base=None
        )
        == 7.5
    )
    assert (
        obj(metric="volume_quote", target=10_000).realized(
            total_pnl=-2, total_volume=4_000, capital_base=None
        )
        == 4_000
    )


# -- sharpe -----------------------------------------------------------------


def _curve(steps):
    """Cumulative curve from a list of per-period PnL steps."""
    out, run = [0.0], 0.0
    for s in steps:
        run += s
        out.append(run)
    return out


def test_annualized_sharpe_is_mean_over_sd_times_sqrt_periods():
    # 40 alternating +2/+1 steps: mean 1.5, population-sample sd 0.5.
    steps = [2.0, 1.0] * 20
    period_s = SECONDS_PER_YEAR / 4.0  # 4 periods a year → sqrt(4) = 2
    got = annualized_sharpe(_curve(steps), period_s)
    assert got == pytest.approx(1.5 / statistics.stdev(steps) * 2.0)


def test_annualized_sharpe_scales_with_sampling_frequency():
    """The SAME curve sampled 4x more often annualizes 2x higher — which is
    exactly why both halves of the system must annualize on one basis."""
    steps = [2.0, 1.0] * 20
    slow = annualized_sharpe(_curve(steps), SECONDS_PER_YEAR / 4.0)
    fast = annualized_sharpe(_curve(steps), SECONDS_PER_YEAR / 16.0)
    assert fast == pytest.approx(slow * 2.0)


def test_annualized_sharpe_needs_enough_steps():
    assert annualized_sharpe(_curve([1.0, 2.0]), 3600) == 0.0


def test_annualized_sharpe_of_riskless_curve_is_zero_not_infinite():
    """A perfectly linear (or flat) curve has zero measured risk. Scoring it
    as infinite would let a strategy that never traded win every ranking."""
    assert annualized_sharpe(_curve([1.0] * 40), 3600) == 0.0
    assert annualized_sharpe(_curve([0.0] * 40), 3600) == 0.0


def test_realized_sharpe_needs_a_curve():
    o = obj(metric="sharpe", target=1.0)
    assert o.realized(total_pnl=100, total_volume=0, capital_base=None) == 0.0


def test_sharpe_achieved_requires_surviving_part_of_its_horizon():
    """A ratio from a handful of early ticks is noise, and annualizing it
    multiplies that noise. It must not stop a run as `achieved`."""
    o = obj(metric="sharpe", target=1.0, horizon="100d")
    early = 100 * 86_400 * (MIN_SHARPE_HORIZON_FRAC / 2)
    late = 100 * 86_400 * (MIN_SHARPE_HORIZON_FRAC + 0.01)
    assert o.outcome_at(50.0, early) is None
    assert o.outcome_at(50.0, late) == ACHIEVED


def test_sharpe_below_target_at_horizon_fails():
    o = obj(metric="sharpe", target=2.0, horizon="10d")
    assert o.outcome_at(0.5, 10 * 86_400) == FAILED


def test_accumulating_metrics_keep_immediate_achievement():
    """The horizon guard is sharpe-only — hitting +5% return IS the goal,
    whenever it lands."""
    assert obj(metric="return_pct", target=5.0).outcome_at(5.0, 1.0) == ACHIEVED


def test_resolve_capital_base_prefers_override_then_notional():
    assert obj(capital_base_quote=50).resolve_capital_base({"notional_quote": 25}) == 50
    assert obj().resolve_capital_base({"notional_quote": 25}) == 25
    with pytest.raises(ObjectiveError):
        obj().resolve_capital_base({})
    # Non-return metrics need no base at all.
    assert obj(metric="pnl_quote", target=1).resolve_capital_base({}) is None


# -- outcome semantics ------------------------------------------------------


def test_outcome_achieved_the_moment_target_met():
    o = obj()
    assert o.outcome_at(4.99, elapsed_s=10) is None
    assert o.outcome_at(5.0, elapsed_s=10) == ACHIEVED


def test_outcome_failed_only_when_horizon_elapses_below_target():
    o = obj()
    assert o.outcome_at(1.0, elapsed_s=o.horizon_s - 1) is None
    assert o.outcome_at(1.0, elapsed_s=o.horizon_s) == FAILED
    # Target met exactly at horizon end still counts as achieved.
    assert o.outcome_at(5.0, elapsed_s=o.horizon_s) == ACHIEVED


# -- spec validation --------------------------------------------------------


class _StubAgent:
    slug = "stub"
    risk_limits = {"max_position_size_quote": 25}
    denomination = "USDC"
    schedule = None
    default_config = {}
    objective = {"metric": "return_pct", "target": 5, "horizon": "14d"}


def test_validate_agent_spec_accepts_valid_objective():
    validate_agent_spec(_StubAgent())


def test_validate_agent_spec_rejects_bad_objective():
    agent = _StubAgent()
    agent.objective = {"metric": "vibes", "target": 5, "horizon": "14d"}
    with pytest.raises(SpecValidationError, match="metric"):
        validate_agent_spec(agent)


def test_validate_agent_spec_objective_requires_denomination():
    agent = _StubAgent()
    agent.risk_limits = {}
    agent.denomination = ""
    with pytest.raises(SpecValidationError, match="denomination"):
        validate_agent_spec(agent)
