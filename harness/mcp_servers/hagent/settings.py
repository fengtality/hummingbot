"""CLI args + env vars singleton for the Hagent MCP server."""

import argparse
import os
from dataclasses import dataclass


@dataclass
class Settings:
    agent_slug: str
    # Session id of the owning run ("{agent_slug}_{N}") — the attribution
    # key for journal/ledger accounting. Empty for chat sessions.
    agent_id: str
    execution_mode: str


def _parse_settings() -> Settings:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--agent-slug", default=None)
    parser.add_argument("--agent-id", default=None)
    parser.add_argument("--execution-mode", default=None)
    args, _ = parser.parse_known_args()

    return Settings(
        agent_slug=args.agent_slug or os.environ.get("HAGENT_AGENT_SLUG", ""),
        agent_id=args.agent_id or os.environ.get("HAGENT_AGENT_ID", ""),
        execution_mode=args.execution_mode
        or os.environ.get("HAGENT_EXECUTION_MODE", "loop"),
    )


settings = _parse_settings()
