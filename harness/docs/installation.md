# Installation

The harness lives inside the hummingbot repo and installs with it — there is
no standalone hagent install anymore. See [`harness/README.md`](../README.md)
for the quickstart:

1. Set up the hummingbot conda env (engine + `hbot` CLI) at the repo root.
2. `hbot connect <connector>` — exchange keys live in hummingbot's own
   `conf/` keystore.
3. `cd harness && cp .env.example .env` (set `HBOT_PASSWORD` + model keys),
   then `uv sync && uv run hagent doctor --fix`.
4. `uv run hagent serve`, and connect your AI harness to the MCP server
   (`uv run --directory <repo>/harness python -m mcp_servers.hagent`).
