"""OpenRouter integration — model catalog, recommendation, and cross-provider inference.

**Model selection** (:mod:`hagent.openrouter.recommend`) — rank the live catalog
(pricing, context, tool-calling, modality) so an operator can pick the right
model for an agent's job. Read-only, driven by ``hagent models``. This is the
supported capability.

**Execution** lives in :mod:`hagent.providers`: ``agent_key: openrouter:<slug>``
runs on the direct API-key runner (OpenRouter is just the ``openrouter``
provider). This package stays the *selection* front door.

The static ``OPENROUTER_API_KEY`` (repo ``.env``) authenticates the catalog/chat
API. The hosted OpenRouter MCP server is intentionally NOT used: it is OAuth-only
with 7-day keys, unfit for a persistent backend.
"""

from hagent.openrouter.client import ModelCard, OpenRouterClient, OpenRouterError, openrouter_api_key
from hagent.openrouter.recommend import ModelProfile, project_run_cost, recommend_models

__all__ = [
    "OpenRouterClient",
    "OpenRouterError",
    "ModelCard",
    "openrouter_api_key",
    "ModelProfile",
    "project_run_cost",
    "recommend_models",
]
