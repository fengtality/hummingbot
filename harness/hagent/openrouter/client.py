"""OpenRouter REST client + secret resolution.

Thin, synchronous wrapper over ``https://openrouter.ai/api/v1`` — the advisor is
a one-shot catalog fetch + rank, so there is no async parallelism to gain. Every
non-2xx raises :class:`OpenRouterError` (route + status + body) so failures are
loud, never silently degraded.

Endpoints used:
- ``GET  /models``            public catalog (pricing/context/modality/params)
- ``GET  /key``               the configured key's validity + spend
- ``POST /chat/completions``  a test/compare inference call (OpenAI shape)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

import httpx

API_BASE = "https://openrouter.ai/api/v1"


class OpenRouterError(RuntimeError):
    def __init__(self, route: str, status: int, body: str):
        self.route = route
        self.status = status
        self.body = body
        super().__init__(f"openrouter {route} -> HTTP {status}: {body[:400]}")


def openrouter_api_key() -> str:
    """The configured ``OPENROUTER_API_KEY`` (env, then repo ``.env``).

    Delegates to the provider registry — OpenRouter is just the ``openrouter``
    provider — so key resolution lives in one place. Raises a clear error when
    unset; never falls back to a placeholder or a different key.
    """
    from hagent.providers import ProviderError, get_provider

    try:
        return get_provider("openrouter").api_key()
    except ProviderError as e:
        raise OpenRouterError("config", 0, str(e)) from e


@dataclass(frozen=True)
class ModelCard:
    """A normalized view of one OpenRouter catalog entry.

    Prices are USD **per million tokens** (the catalog reports USD per token as
    strings; we scale so the numbers are human-legible). ``None`` price means the
    catalog did not quote that dimension.
    """

    slug: str  # e.g. "anthropic/claude-sonnet-5"
    name: str
    context_length: int
    prompt_usd_per_mtok: Optional[float]
    completion_usd_per_mtok: Optional[float]
    input_modalities: tuple[str, ...]
    supported_parameters: tuple[str, ...]
    created: Optional[int]

    @property
    def supports_tools(self) -> bool:
        return "tools" in self.supported_parameters

    @property
    def is_free(self) -> bool:
        # Both sides must be KNOWN zero. ``None`` means unpriced/variable (e.g.
        # the auto-router quotes -1) — that is not free, and must not rank as such.
        return self.prompt_usd_per_mtok == 0.0 and self.completion_usd_per_mtok == 0.0

    @property
    def blended_usd_per_mtok(self) -> Optional[float]:
        """A 3:1 input:output blended price — a single comparable cost number.

        Trading agents are prompt-heavy (skills, market context) with short
        decisions, so weight input 3x. ``None`` when either side is unpriced.
        """
        p, c = self.prompt_usd_per_mtok, self.completion_usd_per_mtok
        if p is None or c is None:
            return None
        return round((3 * p + c) / 4, 4)

    @classmethod
    def from_api(cls, m: dict[str, Any]) -> "ModelCard":
        pricing = m.get("pricing") or {}
        arch = m.get("architecture") or {}
        return cls(
            slug=m["id"],
            name=m.get("name") or m["id"],
            context_length=int(m.get("context_length") or 0),
            prompt_usd_per_mtok=_per_mtok(pricing.get("prompt")),
            completion_usd_per_mtok=_per_mtok(pricing.get("completion")),
            input_modalities=tuple(arch.get("input_modalities") or []),
            supported_parameters=tuple(m.get("supported_parameters") or []),
            created=m.get("created"),
        )


def _per_mtok(price_per_token: Any) -> Optional[float]:
    """Convert the catalog's USD-per-token string to USD per million tokens.

    Returns ``None`` for missing OR negative quotes: OpenRouter reports ``-1``
    for variable/auto-routed pricing, which is unknown, not cheap.
    """
    if price_per_token is None or price_per_token == "":
        return None
    # Use Decimal for the parse (prices like "0.000003" lose precision as float
    # mid-multiply), then hand back a float scaled to per-million.
    value = float(Decimal(str(price_per_token)) * 1_000_000)
    return None if value < 0 else value


class OpenRouterClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: str = API_BASE,
        client: Optional[httpx.Client] = None,
        timeout: float = 30.0,
    ):
        # Catalog is public, but we always authenticate so key_status/chat work
        # and per-key rate limits apply consistently.
        self._key = api_key or openrouter_api_key()
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {self._key}",
                # Attribution headers OpenRouter documents for API consumers.
                "HTTP-Referer": "https://github.com/hummingbot/hagent",
                "X-Title": "Hagent",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "OpenRouterClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _get(self, route: str, **params: Any) -> Any:
        r = self._client.get(f"{self.base_url}{route}", params=params or None)
        if r.status_code >= 400:
            raise OpenRouterError(route, r.status_code, r.text)
        return r.json()

    def list_models(self) -> list[ModelCard]:
        """The full live catalog as normalized :class:`ModelCard` rows."""
        data = self._get("/models").get("data") or []
        return [ModelCard.from_api(m) for m in data]

    def get_model(self, slug: str) -> ModelCard:
        """One model by ``author/slug``. Raises if the catalog has no such id."""
        for card in self.list_models():
            if card.slug == slug:
                return card
        raise OpenRouterError("/models", 404, f"no model with slug {slug!r}")

    def key_status(self) -> dict[str, Any]:
        """The configured key's validity, limit, and usage (``GET /key``)."""
        return self._get("/key").get("data") or {}

    def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int = 256,
    ) -> dict[str, Any]:
        """A test inference call (OpenAI chat shape). Returns the raw response
        (``choices``/``usage``/``cost``) so callers can show cost per model."""
        r = self._client.post(
            f"{self.base_url}/chat/completions",
            json={"model": model, "messages": messages, "max_tokens": max_tokens},
        )
        if r.status_code >= 400:
            raise OpenRouterError("/chat/completions", r.status_code, r.text)
        return r.json()
