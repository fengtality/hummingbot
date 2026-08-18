"""Risk engine -- pre-tick validation and guardrails.

Enforces position limits, daily loss caps, drawdown limits, open-position
counts, and LLM cost caps.  Also provides a permission callback that
auto-approves safe tool calls and risk-checks the mutating trading tools
(place_order / cancel_order / swap — the direct-order vocabulary).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class RiskLimits:
    max_position_size_quote: float = 500.0
    max_open_positions: int = 5
    max_drawdown_pct: float = -1.0
    # Hard kill-switch: a deeper drawdown than the soft ``max_drawdown_pct`` pause;
    # breaching it winds down positions (see hagent.agents.shutdown). -1 = disabled.
    shutdown_drawdown_pct: float = -1.0

    @classmethod
    def from_dict(cls, d: dict) -> RiskLimits:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class RiskState:
    total_exposure: float = 0.0
    open_count: int = 0
    drawdown_pct: float = 0.0
    is_blocked: bool = False
    block_reason: str = ""
    # Hard escalation: set when the shutdown drawdown threshold is breached. The
    # soft ``is_blocked`` only pauses the tick; this triggers an emergency winddown.
    should_shutdown: bool = False
    shutdown_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_exposure": self.total_exposure,
            "open_count": self.open_count,
            "drawdown_pct": self.drawdown_pct,
            "is_blocked": self.is_blocked,
            "block_reason": self.block_reason,
            "should_shutdown": self.should_shutdown,
            "shutdown_reason": self.shutdown_reason,
            # Include limits for prompt display
            "max_position_size": (
                self._limits.max_position_size_quote
                if hasattr(self, "_limits")
                else 500
            ),
            "max_open_positions": (
                self._limits.max_open_positions if hasattr(self, "_limits") else 5
            ),
            "max_drawdown_pct": (
                self._limits.max_drawdown_pct if hasattr(self, "_limits") else -1
            ),
            "shutdown_drawdown_pct": (
                self._limits.shutdown_drawdown_pct if hasattr(self, "_limits") else -1
            ),
        }


class RiskEngine:
    """Evaluates risk state and can block snapshots or individual tool calls."""

    def __init__(self, limits: RiskLimits | None = None):
        self.limits = limits or RiskLimits()

    def _drawdown_pct(self, tracker: Any) -> float:
        """Peak-to-current PnL drawdown as a percent of ALLOCATED CAPITAL.

        The tracker's own get_drawdown_pct measures the drop against peak *PnL*,
        which is meaningless for a strategy whose PnL oscillates near zero — a
        $0.04 dip from a $0.01 peak reads as 400% and permanently pauses a market
        maker. Bounding by max_position_size_quote makes it an actual fraction of
        capital at risk. Falls back to the tracker's metric when no capital base
        is declared or the series is unavailable (e.g. dry-run NullTracker)."""
        capital = float(self.limits.max_position_size_quote or 0)
        if capital <= 0:
            return tracker.get_drawdown_pct()
        try:
            series = [float(s.get("pnl", 0)) for s in tracker.get_pnl_series()]
        except Exception:
            return tracker.get_drawdown_pct()
        if not series:
            return 0.0
        peak = max(series + [0.0])  # high-water mark, from break-even up
        return max(0.0, (peak - series[-1]) / capital * 100)

    def get_state(self, tracker: Any) -> RiskState:
        """Compute current risk metrics from tracker data."""
        state = RiskState()
        state._limits = self.limits

        try:
            state.total_exposure = tracker.get_total_exposure()
            state.open_count = tracker.get_open_position_count()
            state.drawdown_pct = self._drawdown_pct(tracker)
        except Exception as exc:
            log.exception("Failed to compute risk state from tracker")
            # Fail closed: without real metrics we must not approve places
            # against zeroed exposure/count. A blocked state makes the engine
            # pause the tick and notify instead of trading blind.
            state.is_blocked = True
            state.block_reason = f"risk state unavailable: {exc}"
            return state

        # Check blocking conditions
        reasons = []

        if (
            self.limits.max_drawdown_pct >= 0
            and state.drawdown_pct > self.limits.max_drawdown_pct
        ):
            reasons.append(
                f"Drawdown {state.drawdown_pct:.1f}% exceeds limit {self.limits.max_drawdown_pct:.1f}%"
            )

        if reasons:
            state.is_blocked = True
            state.block_reason = "; ".join(reasons)

        # Hard kill-switch: a deeper drawdown than the soft pause. Evaluated
        # independently so a breach escalates to a winddown even though it also
        # trips the soft block (the engine checks should_shutdown first).
        if (
            self.limits.shutdown_drawdown_pct >= 0
            and state.drawdown_pct > self.limits.shutdown_drawdown_pct
        ):
            state.should_shutdown = True
            state.shutdown_reason = (
                f"Drawdown {state.drawdown_pct:.1f}% exceeds shutdown limit "
                f"{self.limits.shutdown_drawdown_pct:.1f}%"
            )

        return state

    def check_trading_action(
        self, tool_call: dict, current_state: RiskState
    ) -> tuple[bool, str]:
        """Check whether a place_order/swap intent is within risk limits.

        On approval, accumulates the intent into ``current_state`` (open
        count and exposure) so subsequent checks within the same tick see
        the running totals instead of the frozen per-tick snapshot. The
        state is recomputed at the start of each tick. Cancels always pass.

        Returns (allowed, reason).
        """
        from hagent.agents.engine import trading_tool_name
        from hagent.agents.gating import tool_call_input

        short = trading_tool_name(tool_call)
        if short == "cancel_order":
            return True, ""

        input_data = tool_call_input(tool_call)
        if input_data is None:
            # Arguments unavailable: cannot compute risk — fail CLOSED.
            return False, f"{short or 'trading tool'} arguments unavailable — failing closed"

        if current_state.open_count >= self.limits.max_open_positions:
            return (
                False,
                f"Max open positions ({self.limits.max_open_positions}) reached",
            )

        # Notional comes from the intent itself; if it can't be read, fail CLOSED.
        intent = input_data.get("intent") or input_data
        try:
            amount = float(intent.get("notional_quote") or intent.get("amount") or 0)
        except (TypeError, ValueError):
            return False, "cannot read the intent's notional — failing closed"
        if amount <= 0:
            return False, "intent has no positive notional_quote — failing closed"

        if current_state.total_exposure + amount > self.limits.max_position_size_quote:
            return False, (
                f"Would exceed position limit: ${current_state.total_exposure + amount:.2f} > "
                f"${self.limits.max_position_size_quote:.2f}"
            )

        # Approved: accumulate into the snapshot so the next place in this
        # tick is gated against the running totals, not the pre-tick numbers.
        current_state.open_count += 1
        current_state.total_exposure += amount

        return True, ""


def risk_gate(
    risk_engine: RiskEngine,
    risk_state: RiskState,
    dry_run: bool = False,
    paper: bool = False,
):
    """Build a permission callback that auto-approves safe tools and risk-checks dangerous ones.

    The ONE shared risk policy — the caller chooses the state seed:
    journal-derived for tick sessions (real exposure/count carried over),
    ``RiskState()`` at zero when the caps act as a fresh per-run budget.
    ``dry_run=True`` cancels trading mutations. ``paper=True`` risk-checks
    and approves them so the MCP wrapper can route them to the zero-capital
    paper control methods; paper runs carry no live execution path.
    """
    from hagent.agents.engine import trading_tool_name
    from hagent.agents.gating import is_dangerous_tool_call, tool_call_input

    async def callback(tool_call: dict, options: list[dict]) -> dict:
        if is_dangerous_tool_call(tool_call):
            short = trading_tool_name(tool_call)
            if short is not None:
                input_data = tool_call_input(tool_call)

                # Dry-run blocks mutations. Paper mode permits only decodable
                # requests through the normal risk check; the MCP process
                # routes them to the zero-capital projection.
                if dry_run:
                    log.info("Dry-run mode: blocked %s", short)
                    return {"outcome": {"outcome": "cancelled"}}
                if paper and input_data is None:
                    log.info("Paper mode: blocked undecodable %s call", short)
                    return {"outcome": {"outcome": "cancelled"}}

                allowed, reason = risk_engine.check_trading_action(
                    tool_call, risk_state
                )
                if not allowed:
                    log.warning("Risk engine blocked tool call: %s", reason)
                    return {"outcome": {"outcome": "cancelled"}}

        # Auto-approve everything else
        for opt in options:
            if opt.get("kind") in ("allow_once", "allow_always"):
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
        if options:
            return {
                "outcome": {"outcome": "selected", "optionId": options[0]["optionId"]}
            }
        return {"outcome": {"outcome": "cancelled"}}

    return callback
