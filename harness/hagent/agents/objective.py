"""Structured run objectives — THE goal contract the engine enforces.

The ``objective:`` block is an agent's one goal mechanism: the engine
evaluates it deterministically beside the risk gate each tick, and prompt
assembly auto-renders the ``[OBJECTIVE]`` section from it — one source, no
narrative/contract drift (docs/improvement-system.md S0). Qualitative stop
conditions the metrics can't express live in the instructions body, wired
to ``complete_run``. The shape:

    objective:
      metric: return_pct        # return_pct | pnl_quote | volume_quote | sharpe
      target: 5.0
      horizon: 14d              # evaluation window; also the max run length

Three fields; everything heavier already has an owner — downside is
``risk_limits``' job, currency is the agent's ``denomination``, and the
capital base for ``return_pct`` defaults to the launch config's
``notional_quote`` (an explicit ``capital_base_quote`` override exists for
the rare agent whose notional isn't its capital).

Semantics are fixed, not configurable:
- realized >= target at any tick  → the run stops as ``achieved``;
- the horizon elapses below target → ``failed``;
- a risk shutdown ends the run     → ``failed``;
- any earlier termination (manual stop, max_ticks, crash) → ``incomplete``
  — the objective was neither met nor given its full window, and an honest
  record must not claim either.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass

METRICS = ("return_pct", "pnl_quote", "volume_quote", "sharpe")

#: Seconds in a Julian year — the annualization basis for ``sharpe``.
SECONDS_PER_YEAR = 31_557_600.0

#: A Sharpe read from fewer step-returns than this is noise, not a ratio.
MIN_SHARPE_STEPS = 20

#: Fraction of its horizon a ``sharpe`` objective must survive before
#: ``achieved`` counts — see ``Objective.outcome_at``.
MIN_SHARPE_HORIZON_FRAC = 0.25


def annualized_sharpe(pnl_curve: Sequence[float], period_s: float) -> float:
    """Annualized Sharpe from a CUMULATIVE-PnL curve sampled every ``period_s``.

    One implementation for both halves of the system, deliberately: the run
    engine samples the curve per tick and the backtest per candle, so a
    per-sample ratio would mean different things in each and a target set
    against one would be meaningless against the other. Annualizing to a
    common basis is what makes ``sharpe: 1.5`` a single portable statement.

    Excess return is over a zero risk-free rate — the strategies this scores
    are quote-denominated and market-neutral of any funding benchmark, so
    subtracting one would be inventing a number.
    """
    if period_s <= 0:
        return 0.0
    steps = [b - a for a, b in zip(pnl_curve, tuple(pnl_curve)[1:])]
    if len(steps) < MIN_SHARPE_STEPS:
        return 0.0
    sd = statistics.stdev(steps)
    if sd <= 0:
        # A flat or perfectly linear curve has no measurable risk. Reporting
        # infinity (or a huge number) would let a strategy that never traded
        # dominate every ranking, so it scores zero.
        return 0.0
    return statistics.fmean(steps) / sd * math.sqrt(SECONDS_PER_YEAR / period_s)


ACHIEVED = "achieved"
FAILED = "failed"
INCOMPLETE = "incomplete"

_HORIZON_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([dhms])$")
_HORIZON_UNIT_S = {"d": 86_400, "h": 3_600, "m": 60, "s": 1}


class ObjectiveError(ValueError):
    """An ``objective:`` block failed validation."""


def parse_horizon(raw: object) -> int:
    """``"14d"`` / ``"36h"`` / ``"90m"`` / ``"3600s"`` → seconds."""
    m = _HORIZON_RE.match(str(raw).strip().lower())
    if not m:
        raise ObjectiveError(
            f"objective.horizon must be a duration like '14d', '36h', '90m' "
            f"or '3600s', got {raw!r}"
        )
    seconds = float(m.group(1)) * _HORIZON_UNIT_S[m.group(2)]
    if seconds <= 0:
        raise ObjectiveError(f"objective.horizon must be positive, got {raw!r}")
    return int(seconds)


@dataclass(frozen=True)
class Objective:
    metric: str
    target: float
    horizon_s: int
    capital_base_quote: float | None = None

    def to_dict(self) -> dict:
        d: dict = {
            "metric": self.metric,
            "target": self.target,
            "horizon_s": self.horizon_s,
        }
        if self.capital_base_quote is not None:
            d["capital_base_quote"] = self.capital_base_quote
        return d

    def resolve_capital_base(self, config: dict) -> float | None:
        """The denominator for ``return_pct`` — explicit override first, else
        the launch config's ``notional_quote``. Loud error when the metric
        needs one and neither exists (no silent fallback)."""
        if self.metric != "return_pct":
            return None
        base = self.capital_base_quote
        if base is None:
            raw = (config or {}).get("notional_quote")
            base = float(raw) if raw is not None else None
        if base is None or base <= 0:
            raise ObjectiveError(
                "objective.metric=return_pct needs a capital base: set "
                "capital_base_quote in the objective or notional_quote in the "
                "config"
            )
        return base

    def realized(
        self,
        *,
        total_pnl: float,
        total_volume: float,
        capital_base: float | None,
        pnl_curve: Sequence[float] | None = None,
        period_s: float | None = None,
    ) -> float:
        """The realized metric value from a run's cumulative totals.

        ``sharpe`` is the one metric that cannot be read off a total: it needs
        the shape of the curve, not its endpoint. Callers pass the sampled
        cumulative-PnL curve and the sampling period; until enough samples
        exist it reads 0.0, which cannot accidentally satisfy a positive
        target.
        """
        if self.metric == "return_pct":
            if capital_base is None or capital_base <= 0:
                raise ObjectiveError("return_pct realized needs a capital base")
            return total_pnl / capital_base * 100.0
        if self.metric == "pnl_quote":
            return total_pnl
        if self.metric == "sharpe":
            if not pnl_curve or not period_s:
                return 0.0
            return annualized_sharpe(pnl_curve, float(period_s))
        return total_volume

    def outcome_at(self, realized: float, elapsed_s: float) -> str | None:
        """Deterministic per-tick verdict: ``achieved`` the moment the target
        is met, ``failed`` when the horizon elapses below it, else None
        (keep running).

        ``sharpe`` carries one extra condition. The accumulating metrics are
        monotone in the thing they measure — hitting +5% return IS the goal,
        whenever it happens. A ratio is not: annualizing a handful of early
        steps multiplies them by sqrt(year/period), so a few quiet ticks can
        print a Sharpe of 50 and stop the run as ``achieved`` on noise. It
        must therefore survive a meaningful slice of its own horizon before
        the verdict counts.
        """
        if realized >= self.target and (
            self.metric != "sharpe"
            or elapsed_s >= self.horizon_s * MIN_SHARPE_HORIZON_FRAC
        ):
            return ACHIEVED
        if elapsed_s >= self.horizon_s:
            return FAILED if realized < self.target else ACHIEVED
        return None


def parse_objective(raw: dict) -> Objective:
    """Validate and freeze an authored ``objective:`` block."""
    if not isinstance(raw, dict):
        raise ObjectiveError(
            f"objective must be a mapping {{metric, target, horizon}}, "
            f"got {type(raw).__name__}"
        )
    unknown = set(raw) - {"metric", "target", "horizon", "capital_base_quote"}
    if unknown:
        raise ObjectiveError(f"unknown objective fields: {sorted(unknown)}")
    metric = str(raw.get("metric", "")).strip()
    if metric not in METRICS:
        raise ObjectiveError(
            f"objective.metric must be one of {METRICS}, got {metric!r}"
        )
    try:
        target = float(raw["target"])
    except (KeyError, TypeError, ValueError):
        raise ObjectiveError(
            f"objective.target must be a number, got {raw.get('target')!r}"
        )
    if target <= 0:
        raise ObjectiveError(f"objective.target must be positive, got {target}")
    if "horizon" not in raw:
        raise ObjectiveError("objective requires a 'horizon' (e.g. '14d')")
    horizon_s = parse_horizon(raw["horizon"])
    capital_base = raw.get("capital_base_quote")
    if capital_base is not None:
        capital_base = float(capital_base)
        if capital_base <= 0:
            raise ObjectiveError(
                f"objective.capital_base_quote must be positive, got {capital_base}"
            )
    return Objective(
        metric=metric,
        target=target,
        horizon_s=horizon_s,
        capital_base_quote=capital_base,
    )
