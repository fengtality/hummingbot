"""OpenAI-compatible model providers — the API-key path for agent brains.

A provider is an OpenAI-compatible endpoint reached with an API key (OpenRouter,
Kimi/Moonshot, DeepSeek, Groq, local Ollama/LM Studio). An agent addressed as
``agent_key: <provider>:<model>`` runs on it via the direct runner (see
docs/models.md). This package owns the registry; the runner plugs in at
the ``resolve_acp`` seam in :mod:`hagent.acp.client`.

Distinct from the ACP *bridge* path (``claude-acp``/``codex``), which uses the
operator's subscription auth, not an API key.
"""

from hagent.providers.registry import Provider, ProviderError, get_provider, list_providers

__all__ = ["Provider", "ProviderError", "get_provider", "list_providers"]
