"""``hagent models`` — pick the right model for an agent via OpenRouter.

Read-only advisor over the live OpenRouter catalog (pricing, context,
tool-calling, modality). Three subcommands:

- ``hagent models recommend`` — rank models for an agent's job
- ``hagent models list``      — browse/filter the catalog
- ``hagent models show``      — one model's full card

To actually run an agent on a pick, set its ``agent_key`` to ``openrouter:<slug>``
(``hagent agents`` / the agent's AGENT.md) — the slug is the first column here.
"""

from typing import Optional

import typer
from hagent.cli.output import ExitCode, emit, fail, json_option, render_table

models_app = typer.Typer(
    name="models",
    no_args_is_help=True,
    help="Pick the best OpenRouter model for an agent (catalog, recommend, show).",
)

_PREFER = ("cheap", "balanced", "quality")


def _client():
    from hagent.openrouter import OpenRouterClient, OpenRouterError

    try:
        return OpenRouterClient()
    except OpenRouterError as e:
        fail(str(e), ExitCode.CONFIG_ERROR)


def _price(v: Optional[float]) -> str:
    return "—" if v is None else (f"${v:g}" if v else "free")


@models_app.command("recommend")
def recommend(
    task: str = typer.Option(
        "trading", "--task", help="What the agent does (free text, for your notes)."
    ),
    prefer: str = typer.Option(
        "balanced", "--prefer", help=f"Optimize for: {', '.join(_PREFER)}."
    ),
    budget: Optional[float] = typer.Option(
        None, "--budget", help="Max blended USD per 1M tokens (hard ceiling)."
    ),
    min_context: int = typer.Option(
        0, "--min-context", help="Minimum context window in tokens."
    ),
    tools: bool = typer.Option(
        True, "--tools/--no-tools", help="Require tool-calling (agents need it)."
    ),
    family: Optional[str] = typer.Option(
        None, "--family", help="Restrict to an author, e.g. 'anthropic' (repeatable via comma)."
    ),
    modality: Optional[str] = typer.Option(
        None, "--modality", help="Required input modality, e.g. 'image'."
    ),
    top: int = typer.Option(5, "--top", help="How many candidates to return."),
    days: float = typer.Option(
        3.0, "--days", help="Run length for the cost projection (agents run for days)."
    ),
    cadence_sec: int = typer.Option(
        300, "--cadence-sec", help="Seconds between ticks (drives ticks/day)."
    ),
    tokens_per_tick: int = typer.Option(
        30000, "--tokens-per-tick", help="Assumed tokens per tick (schemas + board + reasoning)."
    ),
    include_free: bool = typer.Option(
        False,
        "--include-free",
        help="Include $0 models. Off by default: free tiers rate-limit and stall a persistent loop.",
    ),
    as_json: bool = json_option(),
) -> None:
    """Rank OpenRouter models for an agent's job and print the best candidates.

    Cost is the primary lens: agents tick every few minutes for DAYS, so the
    numbers that matter are estimated $/day and $/run — a premium model can cost
    more than the capital the agent manages. Free tiers are excluded by default
    (they rate-limit and stall a persistent loop); pass --include-free to see them.
    """
    if prefer not in _PREFER:
        fail(f"--prefer must be one of {', '.join(_PREFER)}", ExitCode.CONFIG_ERROR)

    from hagent.openrouter import ModelProfile, project_run_cost, recommend_models

    profile = ModelProfile(
        needs_tools=tools,
        min_context=min_context,
        max_usd_per_mtok=budget,
        input_modalities=(modality,) if modality else (),
        prefer=prefer,
        include_free=include_free,
        families=tuple(f.strip() for f in family.split(",")) if family else (),
    )
    client = _client()
    try:
        catalog = client.list_models()
    finally:
        client.close()

    recs = recommend_models(catalog, profile, top_n=top)
    if not recs:
        if as_json:
            emit([], "", as_json)
            return
        fail(
            "no model in the catalog meets those requirements — loosen the budget, "
            "context, or --family filter",
            ExitCode.CONFIG_ERROR,
        )

    rows = []
    for r in recs:
        per_day, per_run = project_run_cost(
            r.card.blended_usd_per_mtok, tokens_per_tick, cadence_sec, days
        )
        rows.append(
            {
                "slug": r.card.slug,
                "blended/Mtok": _price(r.card.blended_usd_per_mtok),
                "est $/day": "—" if per_day is None else f"${per_day:g}",
                f"est ${days:g}d run": "—" if per_run is None else f"${per_run:g}",
                "context": f"{r.card.context_length // 1000}k" if r.card.context_length else "—",
                "tools": "yes" if r.card.supports_tools else "no",
            }
        )
    md = render_table(
        rows,
        columns=["slug", "blended/Mtok", "est $/day", f"est ${days:g}d run", "context", "tools"],
        title=f"Recommended models — {task} (prefer: {prefer})",
    )
    md += (
        f"\n\n_Cost projection assumes ~{tokens_per_tick:,} tokens/tick every "
        f"{cadence_sec}s over {days:g} day(s). **Match the model tier to "
        "capital-at-risk × run length** — for a small long-running book, a cheap "
        "capable model beats a premium one; for correctness-critical or "
        "high-capital agents, pay for rigor. Validate a cheap pick with a "
        "`dry_run` before going live._"
        "\n\n_Set an agent's `agent_key` to `openrouter:<slug>` "
        "(`update_agent` / AGENT.md) to run it on that model._"
    )
    emit(rows, md, as_json)


@models_app.command("list")
def list_models(
    family: Optional[str] = typer.Option(
        None, "--family", help="Filter to an author prefix, e.g. 'anthropic'."
    ),
    tools_only: bool = typer.Option(
        False, "--tools-only", help="Only models that support tool-calling."
    ),
    free_only: bool = typer.Option(False, "--free-only", help="Only $0 models."),
    limit: int = typer.Option(40, "--limit", help="Max rows to print."),
    as_json: bool = json_option(),
) -> None:
    """Browse the live OpenRouter catalog with simple filters."""
    client = _client()
    try:
        catalog = client.list_models()
    finally:
        client.close()

    cards = catalog
    if family:
        cards = [c for c in cards if c.slug.startswith(f"{family}/")]
    if tools_only:
        cards = [c for c in cards if c.supports_tools]
    if free_only:
        cards = [c for c in cards if c.is_free]
    cards = sorted(cards, key=lambda c: (c.blended_usd_per_mtok or 1e9, c.slug))[:limit]

    rows = [
        {
            "slug": c.slug,
            "blended/Mtok": _price(c.blended_usd_per_mtok),
            "context": f"{c.context_length // 1000}k" if c.context_length else "—",
            "tools": "yes" if c.supports_tools else "no",
            "inputs": ",".join(c.input_modalities) or "—",
        }
        for c in cards
    ]
    emit(
        rows,
        render_table(
            rows,
            columns=["slug", "blended/Mtok", "context", "tools", "inputs"],
            title=f"OpenRouter catalog ({len(rows)} shown)",
        ),
        as_json,
    )


@models_app.command("show")
def show(
    slug: str = typer.Argument(..., help="Model id, e.g. 'anthropic/claude-sonnet-5'."),
    as_json: bool = json_option(),
) -> None:
    """Print one model's full card (pricing, context, capabilities)."""
    from hagent.openrouter import OpenRouterError

    client = _client()
    try:
        card = client.get_model(slug)
    except OpenRouterError as e:
        fail(str(e), ExitCode.NOT_FOUND if e.status == 404 else ExitCode.ERROR)
    finally:
        client.close()

    payload = {
        "slug": card.slug,
        "name": card.name,
        "context_length": card.context_length,
        "prompt_usd_per_mtok": card.prompt_usd_per_mtok,
        "completion_usd_per_mtok": card.completion_usd_per_mtok,
        "blended_usd_per_mtok": card.blended_usd_per_mtok,
        "supports_tools": card.supports_tools,
        "input_modalities": list(card.input_modalities),
        "supported_parameters": list(card.supported_parameters),
    }
    md = "\n".join(
        [
            f"## {card.name}",
            "",
            f"- **slug**: `{card.slug}`",
            f"- **context**: {card.context_length:,} tokens",
            f"- **prompt**: {_price(card.prompt_usd_per_mtok)}/Mtok · "
            f"**completion**: {_price(card.completion_usd_per_mtok)}/Mtok · "
            f"**blended**: {_price(card.blended_usd_per_mtok)}/Mtok",
            f"- **tool-calling**: {'yes' if card.supports_tools else 'no'}",
            f"- **inputs**: {', '.join(card.input_modalities) or '—'}",
        ]
    )
    emit(payload, md, as_json)
