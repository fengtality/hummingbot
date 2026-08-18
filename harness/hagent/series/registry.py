"""Registry of external data providers and the series-name grammar.

A series is named ``provider:series:symbol`` (``loris:funding:BTC``). The
registry maps the provider token to a :class:`SeriesProvider` (base URL, key
resolution, catalog) and dispatches :func:`fetch_series` to the provider's
adapter module. Adding a provider = one adapter module + one entry here.

Keys are never stored in this file or passed on argv: each adapter resolves
its key from the structured account store's ``_services`` block first, then
the provider's env var — and fails loudly when neither is set.
"""

from __future__ import annotations

from dataclasses import dataclass, field


class SeriesError(RuntimeError):
    """A series name, provider, key, or fetch failed. Never silenced."""


@dataclass(frozen=True)
class SeriesProvider:
    name: str
    base_url: str
    key_env: str  # env-var fallback; the _services block is primary
    service_name: str  # entry in the account store's "_services" block
    series_catalog: tuple[str, ...]


@dataclass(frozen=True)
class SeriesFetch:
    """One fetched series window: normalized rows + provider notices.

    ``rows`` are dicts sorted by (timestamp, exchange), each carrying an
    epoch-ms ``timestamp`` plus the series' value fields. ``notices`` are
    provider warnings (tier clamping etc.) — surfaced, never swallowed:
    a clamped range recorded silently would claim coverage it lacks.
    """

    name: str
    rows: list[dict] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


_BUILTIN: dict[str, SeriesProvider] = {
    "loris": SeriesProvider(
        name="loris",
        base_url="https://api.loris.tools",
        key_env="HAGENT_LORIS_API_KEY",
        service_name="loris",
        series_catalog=("funding", "oi", "volume", "liquidations"),
    ),
}


def get_provider(name: str) -> SeriesProvider:
    try:
        return _BUILTIN[name]
    except KeyError:
        raise SeriesError(
            f"unknown data provider {name!r} (known: {sorted(_BUILTIN)})"
        ) from None


def parse_series_name(name: str) -> tuple[SeriesProvider, str, str]:
    """``provider:series:symbol`` → (provider, series, symbol), validated."""
    parts = name.split(":")
    if len(parts) != 3 or not all(parts):
        raise SeriesError(
            f"bad series name {name!r} — want provider:series:symbol, "
            "e.g. loris:funding:BTC"
        )
    provider_name, series, symbol = parts
    provider = get_provider(provider_name)
    if series not in provider.series_catalog:
        raise SeriesError(
            f"provider {provider.name!r} has no series {series!r} "
            f"(catalog: {provider.series_catalog})"
        )
    return provider, series, symbol


def series_slug(name: str) -> str:
    """Filename-safe slug for a series name; reversible via slug_to_name."""
    return name.replace(":", "__")


def slug_to_name(slug: str) -> str:
    return slug.replace("__", ":")


def fetch_series(
    name: str,
    start_ms: int,
    end_ms: int,
    exchanges: str = "",
) -> SeriesFetch:
    """Fetch one series over [start_ms, end_ms] via its provider adapter.

    ``exchanges``: comma-separated venue slugs for exchange-scoped series
    (funding); adapters apply their own default when empty.
    """
    provider, series, symbol = parse_series_name(name)
    if provider.name == "loris":
        from hagent.series import loris

        return loris.fetch(provider, series, symbol, start_ms, end_ms, exchanges)
    raise SeriesError(f"no adapter wired for provider {provider.name!r}")
