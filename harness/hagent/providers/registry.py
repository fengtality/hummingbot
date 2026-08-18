"""Registry of OpenAI-compatible model providers.

Ships sensible defaults for well-known providers and lets an operator add or
override them in ``<repo>/providers.toml`` (no secrets there — only names, URLs,
and the ENV VAR that holds each key). Keys are resolved at use time from the
environment or the repo ``.env`` — never stored here, in argv, or in chat.

Schema per provider (borrowed from Hermes ``custom_providers``):
    name       registry id used in ``agent_key: <name>:<model>``
    base_url   OpenAI-compatible base (…/v1)
    key_env    env var holding the API key ("" = keyless/local, e.g. Ollama)
    api_mode   "chat_completions" | "responses" (v1 runner implements the former)
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_REPO_ENV = _REPO_ROOT / ".env"
_PROVIDERS_TOML = _REPO_ROOT / "providers.toml"

VALID_API_MODES = ("chat_completions", "responses")

# Well-known OpenAI-compatible providers. Base URLs are stable infrastructure
# endpoints (like an in-tree venue), not runtime data; a provider whose URL
# changes — or a new one — is a one-line override in providers.toml.
_BUILTIN: dict[str, dict[str, str]] = {
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "key_env": "OPENROUTER_API_KEY",
        "api_mode": "chat_completions",
    },
    "kimi": {
        "base_url": "https://api.moonshot.ai/v1",
        "key_env": "KIMI_API_KEY",
        "api_mode": "chat_completions",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "key_env": "DEEPSEEK_API_KEY",
        "api_mode": "chat_completions",
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
        "api_mode": "chat_completions",
    },
    "ollama": {
        "base_url": "http://localhost:11434/v1",
        "key_env": "",  # local, keyless
        "api_mode": "chat_completions",
    },
    "lmstudio": {
        "base_url": "http://localhost:1234/v1",
        "key_env": "",  # local, keyless
        "api_mode": "chat_completions",
    },
}


class ProviderError(RuntimeError):
    """A provider is unknown, misconfigured, or missing its API key."""


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    key_env: str
    api_mode: str

    @property
    def keyless(self) -> bool:
        return not self.key_env

    def api_key(self) -> str:
        """Resolve the provider's API key (env wins, then repo ``.env``).

        Returns ``""`` for keyless/local providers. Raises when a key IS required
        (``key_env`` set) but absent — a clear error, never a silent fallback.
        """
        if self.keyless:
            return ""
        key = os.environ.get(self.key_env) or _repo_env_value(self.key_env)
        if not key:
            raise ProviderError(
                f"provider {self.name!r} needs {self.key_env} (env or repo .env), "
                f"but it is not set — add it to {_REPO_ENV}."
            )
        return key


def _repo_env_value(name: str) -> str:
    """One KEY's value from the repo ``.env`` ("" if absent). ``.env`` is not
    auto-loaded into ``os.environ`` — components read it explicitly."""
    try:
        for line in _REPO_ENV.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == name:
                return v.strip().strip("'\"")
    except FileNotFoundError:
        pass
    return ""


def _load_overrides() -> dict[str, dict[str, str]]:
    """``providers.toml`` overlay: ``[providers.<name>]`` tables add or override
    builtins. Absent file = no overrides. Malformed = a clear error."""
    if not _PROVIDERS_TOML.exists():
        return {}
    try:
        data = tomllib.loads(_PROVIDERS_TOML.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ProviderError(f"providers.toml is not valid TOML: {e}") from e
    return data.get("providers") or {}


def _all_specs() -> dict[str, dict[str, str]]:
    specs = {name: dict(cfg) for name, cfg in _BUILTIN.items()}
    for name, cfg in _load_overrides().items():
        specs.setdefault(name, {}).update(cfg)
    return specs


def _build(name: str, cfg: dict[str, str]) -> Provider:
    missing = [k for k in ("base_url",) if not cfg.get(k)]
    if missing:
        raise ProviderError(f"provider {name!r} is missing {', '.join(missing)}")
    api_mode = cfg.get("api_mode", "chat_completions")
    if api_mode not in VALID_API_MODES:
        raise ProviderError(
            f"provider {name!r} has api_mode {api_mode!r}; "
            f"must be one of {', '.join(VALID_API_MODES)}"
        )
    return Provider(
        name=name,
        base_url=str(cfg["base_url"]).rstrip("/"),
        key_env=cfg.get("key_env", ""),
        api_mode=api_mode,
    )


def get_provider(name: str) -> Provider:
    """The provider registered under ``name``. Raises if unknown."""
    specs = _all_specs()
    if name not in specs:
        raise ProviderError(
            f"unknown model provider {name!r}. Known: "
            f"{', '.join(sorted(specs))}. Add one in providers.toml."
        )
    return _build(name, specs[name])


def list_providers() -> list[Provider]:
    """Every registered provider (builtins + providers.toml), name-sorted."""
    specs = _all_specs()
    return [_build(name, specs[name]) for name in sorted(specs)]
