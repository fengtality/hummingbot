"""Unit tests for the human-readable confirmation-prompt formatter."""

from hagent.agents.confirmation import _format_tool_summary


def test_format_place_order_shows_side_pair_and_notional():
    summary = _format_tool_summary(
        {
            "tool": "place_order",
            "input": {
                "intent": {
                    "instrument": "spot",
                    "venue": "solana",
                    "pair": "BONK-SOL",
                    "side": "buy",
                    "notional_quote": 12.5,
                }
            },
        }
    )
    assert "place_order" in summary
    assert "BONK-SOL" in summary
    assert "buy" in summary
    assert "12.5" in summary


def test_format_swap_falls_back_to_token_fields():
    summary = _format_tool_summary(
        {
            "tool": "swap",
            "input": {
                "base_token": "WIF",
                "quote_token": "USDC",
                "side": "sell",
                "amount": 3,
            },
        }
    )
    assert "swap" in summary
    assert "WIF-USDC" in summary
    assert "sell" in summary


def test_format_cancel_shows_order_id():
    summary = _format_tool_summary(
        {"tool": "cancel_order", "input": {"id": "ord_abcdef1234567890"}}
    )
    assert "Cancel order" in summary
    assert "ord_abcdef12" in summary


def test_format_unknown_tool_falls_back_to_name():
    assert _format_tool_summary({"tool": "weird_tool", "input": {}}) == "weird_tool"
