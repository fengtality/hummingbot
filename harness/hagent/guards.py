"""Pre-trade guards — pure functions called before every place (§ phase 2).

Replaces the retired framework's guard module + per-intent risk
declarations with one plain module: every direct-lane order intent passes
through :func:`check_order` (and swaps through :func:`check_swap`) before
the venue client is called. A guard rejection **raises** — nothing is
queued, retried, or silently resized.

Limits come from the agent's ``risk_limits`` block (the same vocabulary
the supervisory bot-lane guards read from the ledger):

    risk_limits:
      max_order_notional: 200      # quote units per order
      max_position_notional: 1000  # quote units of open exposure per pair
      max_open_orders: 10          # resting orders per venue
      price_band_pct: 20           # limit price within ±20% of reference

Prediction markets add fixed sanity rules: prices live in (0, 1) and
``max_shares`` caps share size.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Optional


class GuardRejection(RuntimeError):
    """An order intent violated a pre-trade guard. Nothing was sent."""


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def check_order(
    *,
    limits: Mapping[str, Any],
    notional_quote: Decimal,
    price: Optional[Decimal] = None,
    reference_price: Optional[Decimal] = None,
    open_orders: int = 0,
    position_notional_quote: Decimal = Decimal(0),
    instrument: str = "perp",
    shares: Optional[Decimal] = None,
) -> None:
    """Raise :class:`GuardRejection` unless the intent passes every guard.

    ``notional_quote`` is the order's quote value; ``position_notional_quote``
    the pair's CURRENT open exposure (the order adds to it);
    ``reference_price`` a venue mark for the band check (skipped when the
    caller has none — market orders carry their own slippage bound).
    """
    if notional_quote <= 0:
        raise GuardRejection(f"order notional must be positive, got {notional_quote}")

    # The agent spec's ``max_position_size_quote`` (the risk baseline every
    # trading agent must declare) bounds BOTH checks when the finer-grained
    # keys aren't declared: a single order can never exceed the total
    # position cap, so the spec's one number is a complete ceiling.
    position_cap = limits.get("max_position_notional", limits.get("max_position_size_quote"))
    max_order = limits.get("max_order_notional", position_cap)
    if max_order is not None and notional_quote > _dec(max_order):
        raise GuardRejection(
            f"order notional {notional_quote} exceeds the order cap {max_order}"
        )

    if position_cap is not None and (
        position_notional_quote + notional_quote > _dec(position_cap)
    ):
        raise GuardRejection(
            f"position notional {position_notional_quote} + order {notional_quote} "
            f"exceeds the position cap {position_cap}"
        )

    max_open = limits.get("max_open_orders")
    if max_open is not None and open_orders >= int(max_open):
        raise GuardRejection(
            f"{open_orders} orders already resting >= max_open_orders {max_open}"
        )

    if instrument == "prediction":
        if price is not None and not (Decimal(0) < price < Decimal(1)):
            raise GuardRejection(
                f"prediction price must be inside (0, 1), got {price}"
            )
        max_shares = limits.get("max_shares")
        if max_shares is not None and shares is not None and shares > _dec(max_shares):
            raise GuardRejection(
                f"share size {shares} exceeds max_shares {max_shares}"
            )
    elif price is not None and reference_price is not None and reference_price > 0:
        band_pct = _dec(limits.get("price_band_pct", 20))
        deviation = abs(price - reference_price) / reference_price * 100
        if deviation > band_pct:
            raise GuardRejection(
                f"limit price {price} deviates {deviation:.1f}% from reference "
                f"{reference_price} (band {band_pct}%)"
            )


def check_swap(
    *,
    limits: Mapping[str, Any],
    notional_quote: Decimal,
    slippage_pct: Optional[Decimal] = None,
) -> None:
    """Swap-lane guards: notional cap plus a slippage sanity ceiling."""
    if notional_quote <= 0:
        raise GuardRejection(f"swap notional must be positive, got {notional_quote}")
    max_order = limits.get(
        "max_order_notional", limits.get("max_position_size_quote")
    )
    if max_order is not None and notional_quote > _dec(max_order):
        raise GuardRejection(
            f"swap notional {notional_quote} exceeds the order cap {max_order}"
        )
    max_slippage = limits.get("max_slippage_pct")
    if (
        max_slippage is not None
        and slippage_pct is not None
        and slippage_pct > _dec(max_slippage)
    ):
        raise GuardRejection(
            f"slippage {slippage_pct}% exceeds max_slippage_pct {max_slippage}"
        )
