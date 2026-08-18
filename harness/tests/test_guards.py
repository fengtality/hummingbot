"""Pre-trade guards: pure functions, loud rejections, nothing silent."""

from decimal import Decimal

import pytest
from hagent.guards import GuardRejection, check_order, check_swap


def test_clean_order_passes():
    check_order(
        limits={"max_order_notional": 200, "max_open_orders": 5},
        notional_quote=Decimal("100"),
        price=Decimal("3000"),
        reference_price=Decimal("3010"),
        open_orders=2,
    )


def test_order_notional_cap():
    with pytest.raises(GuardRejection, match="order cap"):
        check_order(limits={"max_order_notional": 50}, notional_quote=Decimal("51"))


def test_position_notional_includes_the_new_order():
    with pytest.raises(GuardRejection, match="position cap"):
        check_order(
            limits={"max_position_notional": 100},
            notional_quote=Decimal("40"),
            position_notional_quote=Decimal("70"),
        )


def test_open_order_cap():
    with pytest.raises(GuardRejection, match="max_open_orders"):
        check_order(
            limits={"max_open_orders": 3}, notional_quote=Decimal("1"), open_orders=3
        )


def test_price_band():
    with pytest.raises(GuardRejection, match="deviates"):
        check_order(
            limits={"price_band_pct": 5},
            notional_quote=Decimal("10"),
            price=Decimal("100"),
            reference_price=Decimal("120"),
        )
    # No reference price → no band check (market orders carry slippage bounds).
    check_order(limits={"price_band_pct": 5}, notional_quote=Decimal("10"),
                price=Decimal("100"))


def test_prediction_price_must_be_a_probability():
    for bad in (Decimal("0"), Decimal("1"), Decimal("1.2"), Decimal("-0.1")):
        with pytest.raises(GuardRejection, match="inside \\(0, 1\\)"):
            check_order(
                limits={},
                notional_quote=Decimal("10"),
                price=bad,
                instrument="prediction",
            )
    check_order(limits={}, notional_quote=Decimal("10"), price=Decimal("0.55"),
                instrument="prediction")


def test_prediction_share_cap():
    with pytest.raises(GuardRejection, match="max_shares"):
        check_order(
            limits={"max_shares": 100},
            notional_quote=Decimal("60"),
            price=Decimal("0.5"),
            shares=Decimal("120"),
            instrument="prediction",
        )


def test_nonpositive_notional_always_rejected():
    with pytest.raises(GuardRejection, match="positive"):
        check_order(limits={}, notional_quote=Decimal("0"))
    with pytest.raises(GuardRejection, match="positive"):
        check_swap(limits={}, notional_quote=Decimal("-5"))


def test_swap_guards():
    check_swap(limits={"max_order_notional": 100, "max_slippage_pct": 2},
               notional_quote=Decimal("50"), slippage_pct=Decimal("1"))
    with pytest.raises(GuardRejection, match="order cap"):
        check_swap(limits={"max_order_notional": 100}, notional_quote=Decimal("101"))
    with pytest.raises(GuardRejection, match="max_slippage_pct"):
        check_swap(limits={"max_slippage_pct": 2}, notional_quote=Decimal("10"),
                   slippage_pct=Decimal("3"))


def test_spec_baseline_bounds_orders_when_finer_keys_absent():
    """The agent spec's max_position_size_quote alone is a complete ceiling."""
    limits = {"max_position_size_quote": 100}
    check_order(limits=limits, notional_quote=Decimal("60"))
    with pytest.raises(GuardRejection, match="order cap"):
        check_order(limits=limits, notional_quote=Decimal("101"))
    with pytest.raises(GuardRejection, match="position cap"):
        check_order(limits=limits, notional_quote=Decimal("60"),
                    position_notional_quote=Decimal("50"))
    with pytest.raises(GuardRejection, match="order cap"):
        check_swap(limits=limits, notional_quote=Decimal("101"))
