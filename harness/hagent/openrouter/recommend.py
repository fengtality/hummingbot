"""Rank the OpenRouter catalog for a Hagent agent's job.

Pure functions over a list of :class:`ModelCard` — no I/O — so the ranking is
unit-testable and the CLI/skill just supplies a fetched catalog and a
:class:`ModelProfile`. The profile encodes what a trading agent actually needs:
tool-calling (agents place orders via MCP tools), enough context for the
skill brain + market data, a modality, and a cost ceiling.

Hard requirements FILTER (a model that can't call tools is useless to an agent,
at any price); soft preferences SCORE and order the survivors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from hagent.openrouter.client import ModelCard


@dataclass
class ModelProfile:
    """What an agent needs from its model. All fields optional; unset = don't care."""

    needs_tools: bool = True  # agents act through MCP tools — on by default
    min_context: int = 0  # minimum context_length tokens
    max_usd_per_mtok: Optional[float] = None  # blended-price ceiling (hard)
    input_modalities: tuple[str, ...] = ()  # required inputs, e.g. ("image",)
    prefer: str = "balanced"  # "cheap" | "quality" | "balanced"
    include_free: bool = True  # include $0 models (often rate-limited/limited)
    families: tuple[str, ...] = ()  # restrict to author prefixes, e.g. ("anthropic",)


@dataclass
class Recommendation:
    card: ModelCard
    score: float
    rationale: str
    reasons: list[str] = field(default_factory=list)


def _passes(card: ModelCard, profile: ModelProfile) -> Optional[str]:
    """Return a rejection reason, or ``None`` if the card meets every hard req."""
    if profile.needs_tools and not card.supports_tools:
        return "no tool-calling"
    if card.context_length < profile.min_context:
        return f"context {card.context_length} < {profile.min_context}"
    for mod in profile.input_modalities:
        if mod not in card.input_modalities:
            return f"no {mod} input"
    if profile.families and not any(
        card.slug.startswith(f"{fam}/") for fam in profile.families
    ):
        return "family excluded"
    if not profile.include_free and card.is_free:
        return "free tier excluded"
    blended = card.blended_usd_per_mtok
    if profile.max_usd_per_mtok is not None:
        if blended is None:
            return "price unknown"
        if blended > profile.max_usd_per_mtok:
            return f"${blended}/Mtok > ${profile.max_usd_per_mtok} ceiling"
    return None


def _score(card: ModelCard, profile: ModelProfile, price_ref: float) -> tuple[float, list[str]]:
    """Score a surviving card in [0, 1]-ish, with human reasons.

    Two axes: cheapness (blended price vs the cheapest survivor) and headroom
    (context length, log-scaled). ``prefer`` tilts the weighting; free models get
    a small nudge for ``cheap`` but not a runaway win (they're usually capped).
    """
    reasons: list[str] = []
    blended = card.blended_usd_per_mtok

    # Cheapness: 1.0 at the cheapest priced survivor, decaying as price rises.
    if blended is None:
        cheap = 0.5  # unknown price — neutral, not disqualifying
    elif blended <= 0:
        cheap = 1.0
        reasons.append("free")
    else:
        cheap = price_ref / blended if price_ref > 0 else 1.0
        cheap = max(0.0, min(1.0, cheap))
        reasons.append(f"${blended}/Mtok blended")

    # Headroom: context length, log-scaled so 1M isn't 8x a 128k model.
    from math import log10

    ctx = card.context_length
    headroom = min(1.0, (log10(ctx) - 4) / 2.2) if ctx > 10_000 else 0.0
    if ctx:
        reasons.append(f"{ctx // 1000}k ctx")

    weights = {
        "cheap": {"cheap": 0.75, "headroom": 0.25},
        "quality": {"cheap": 0.20, "headroom": 0.80},
        "balanced": {"cheap": 0.50, "headroom": 0.50},
    }.get(profile.prefer, {"cheap": 0.50, "headroom": 0.50})

    score = weights["cheap"] * cheap + weights["headroom"] * headroom
    if card.supports_tools:
        reasons.append("tools")
    return round(score, 4), reasons


def project_run_cost(
    blended_usd_per_mtok: Optional[float],
    tokens_per_tick: int,
    cadence_sec: int,
    days: float,
) -> tuple[Optional[float], Optional[float]]:
    """Estimate a model's inference cost for a persistent agent run.

    Returns ``(usd_per_day, usd_for_run)`` from the blended price, an assumed
    tokens-per-tick, the tick cadence, and the run length. ``(None, None)`` when
    the model is unpriced. This is the multi-day lens: for an agent that ticks
    every few minutes for days, run cost — not $/Mtok — is the number that
    matters, and it can rival or exceed the capital the agent manages.
    """
    if blended_usd_per_mtok is None:
        return None, None
    ticks_per_day = 86_400 / cadence_sec if cadence_sec > 0 else 0
    per_tick = blended_usd_per_mtok * tokens_per_tick / 1_000_000
    per_day = per_tick * ticks_per_day
    return round(per_day, 4), round(per_day * days, 2)


def recommend_models(
    catalog: list[ModelCard], profile: ModelProfile, top_n: int = 5
) -> list[Recommendation]:
    """Filter ``catalog`` by the profile's hard requirements, score the rest,
    and return the top ``top_n`` best-first. Empty list when nothing qualifies
    (the caller should say so plainly, not silently widen the search)."""
    survivors = [c for c in catalog if _passes(c, profile) is None]
    if not survivors:
        return []

    priced = [c.blended_usd_per_mtok for c in survivors if c.blended_usd_per_mtok]
    price_ref = min(priced) if priced else 0.0

    ranked: list[Recommendation] = []
    for card in survivors:
        score, reasons = _score(card, profile, price_ref)
        ranked.append(
            Recommendation(
                card=card,
                score=score,
                rationale=", ".join(reasons),
                reasons=reasons,
            )
        )
    ranked.sort(key=lambda r: r.score, reverse=True)
    return ranked[:top_n]
