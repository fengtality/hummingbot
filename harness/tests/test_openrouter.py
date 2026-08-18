"""Unit tests for the OpenRouter model advisor — pure functions, no network."""

from hagent.openrouter.client import ModelCard, _per_mtok
from hagent.openrouter.recommend import ModelProfile, project_run_cost, recommend_models


def _card(slug, prompt, completion, ctx=200_000, params=("tools",), inputs=("text",)):
    """Build a ModelCard from raw catalog-shaped values (USD per token strings)."""
    return ModelCard.from_api(
        {
            "id": slug,
            "name": slug,
            "context_length": ctx,
            "pricing": {"prompt": prompt, "completion": completion},
            "architecture": {"input_modalities": list(inputs)},
            "supported_parameters": list(params),
        }
    )


def test_per_mtok_scales_and_rejects_negative():
    assert _per_mtok("0.000003") == 3.0  # 3e-6 $/tok -> $3 /Mtok
    assert _per_mtok("0") == 0.0
    assert _per_mtok(None) is None
    assert _per_mtok("") is None
    # OpenRouter quotes -1 for variable/auto-routed pricing: unknown, not cheap.
    assert _per_mtok("-1") is None


def test_free_vs_unpriced_distinction():
    free = _card("x/free", "0", "0")
    assert free.is_free and free.blended_usd_per_mtok == 0.0
    # auto-router: both sides unknown -> NOT free, blended unknown
    auto = _card("openrouter/auto", "-1", "-1")
    assert not auto.is_free and auto.blended_usd_per_mtok is None


def test_blended_price_weights_input_3x():
    c = _card("x/y", "0.000001", "0.000005")  # $1 prompt, $5 completion /Mtok
    assert c.blended_usd_per_mtok == 2.0  # (3*1 + 5)/4


def test_hard_requirements_filter():
    catalog = [
        _card("a/no-tools", "0.000001", "0.000001", params=()),  # no tool-calling
        _card("a/small-ctx", "0.000001", "0.000001", ctx=8_000),  # tiny context
        _card("a/good", "0.000001", "0.000001", ctx=200_000),
    ]
    recs = recommend_models(catalog, ModelProfile(needs_tools=True, min_context=32_000))
    slugs = [r.card.slug for r in recs]
    assert slugs == ["a/good"]  # only the tool-capable, big-context model survives


def test_budget_ceiling_excludes_pricey_and_unpriced():
    catalog = [
        _card("a/cheap", "0.0000005", "0.0000005"),  # $0.5 blended
        _card("a/pricey", "0.00001", "0.00001"),  # $10 blended
        _card("a/auto", "-1", "-1"),  # unpriced
    ]
    recs = recommend_models(catalog, ModelProfile(max_usd_per_mtok=1.0))
    assert [r.card.slug for r in recs] == ["a/cheap"]


def test_prefer_cheap_orders_by_price():
    catalog = [
        _card("a/mid", "0.000002", "0.000002"),
        _card("a/cheapest", "0.0000005", "0.0000005"),
        _card("a/dear", "0.000009", "0.000009"),
    ]
    recs = recommend_models(catalog, ModelProfile(prefer="cheap"))
    assert recs[0].card.slug == "a/cheapest"


def test_empty_when_nothing_qualifies():
    catalog = [_card("a/no-tools", "0.000001", "0.000001", params=())]
    assert recommend_models(catalog, ModelProfile(needs_tools=True)) == []


def test_project_run_cost_multi_day():
    # $0.12/Mtok blended, 30k tokens/tick, every 300s (288 ticks/day), 7 days.
    per_day, per_run = project_run_cost(0.12, 30_000, 300, 7)
    # per_tick = 0.12 * 30000/1e6 = 0.0036; per_day = *288 = 1.0368; run = *7
    assert per_day == 1.0368
    assert per_run == 7.26
    # unpriced model -> no projection, never a fabricated zero
    assert project_run_cost(None, 30_000, 300, 7) == (None, None)
