"""External data-provider series (docs/improvement-system.md S2b-lite).

Timestamped signal series from external providers, named
``provider:series:symbol`` (e.g. ``loris:funding:BTC``). One adapter per
provider behind one registry, so every consumer reads identical data.

Placement rule (hard): these are signal/research inputs — never in the
money path.
"""

from hagent.series.registry import (
    SeriesError,
    SeriesFetch,
    SeriesProvider,
    fetch_series,
    get_provider,
    parse_series_name,
    series_slug,
    slug_to_name,
)

__all__ = [
    "SeriesError",
    "SeriesFetch",
    "SeriesProvider",
    "fetch_series",
    "get_provider",
    "parse_series_name",
    "series_slug",
    "slug_to_name",
]
