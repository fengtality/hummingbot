"""Author bot configs from agent specs; hash them as run artifacts (§3.6).

A bot-lane run pins exactly one artifact: the sha256 of the canonicalized
YAML the engine actually runs. ``update_bot_config`` re-hashes after every
accepted live edit, so the run rollover's new ``artifact_hash`` is always
the hash of the config as it now stands on disk.
"""

from __future__ import annotations

import hashlib
from typing import Any

import yaml


def canonical_yaml(config: dict[str, Any]) -> str:
    """Deterministic YAML for hashing: sorted keys, stable formatting."""
    return yaml.safe_dump(config, default_flow_style=False, sort_keys=True)


def artifact_hash(config: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_yaml(config).encode("utf-8")).hexdigest()


def artifact_hash_of_text(yaml_text: str) -> str:
    """Hash an on-disk config file's content (re-parsed so formatting and
    key order never change the identity of the same config)."""
    data = yaml.safe_load(yaml_text)
    if not isinstance(data, dict):
        raise ValueError("bot config must be a YAML mapping")
    return artifact_hash(data)


def controller_config(
    *,
    controller_name: str,
    controller_type: str,
    connector_name: str,
    trading_pair: str,
    total_amount_quote: float,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A controller config dict from an agent spec's strategy block.

    ``params`` carries the controller-specific fields verbatim — hagent
    validates nothing here; ``hbot deploy``/``import`` runs the config
    through the controller's own pydantic class, which is the venue of
    truth for field names and types (clear errors surface via exit 4).
    """
    config: dict[str, Any] = {
        "controller_name": controller_name,
        "controller_type": controller_type,
        "connector_name": connector_name,
        "trading_pair": trading_pair,
        "total_amount_quote": str(total_amount_quote),
    }
    config.update(params or {})
    return config
