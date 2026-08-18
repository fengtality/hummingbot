# hagent — the agentic trading harness

hagent is an agentic harness **on top of this hummingbot repo**: LLM trading
agents (specs, runs, skills, routines, memory, an auditable improve loop)
that execute exclusively through hummingbot — executors, controllers, and
scripts, driven over the `hbot` CLI. hagent holds no venue clients, no trade
store, and no credentials: hummingbot's records are the trade record and
hummingbot's `conf/` keystore is the credential store.

See `docs/harness-architecture.md` for the design.

## Layout

- `hagent/` — the harness package (agents runtime, bots supervisor, guards,
  improve loop, memory, web app, CLI)
- `mcp_servers/hagent/` — the MCP server AI harnesses connect to
- `agents/` — agent folders: `AGENT.md` spec + runs + `bot_runs.jsonl` +
  learnings (the ONLY hagent state, beside `data/`'s runtime scratch)
- `routines/`, `skills/` — the shared analysis library and playbooks
- `../hummingbot/cli/` — the `hbot` CLI (this repo); the session engine is
  `../scripts/session_engine.py`

## Quickstart

```bash
# 1. hummingbot env (engine + hbot CLI) — the repo's normal setup
conda activate hummingbot && ./install && hbot doctor

# 2. exchange keys — hummingbot's keystore is the one credential store
hbot connect hyperliquid_perpetual

# 3. harness env (this dir is its own uv project)
cd harness && cp .env.example .env   # set HBOT_PASSWORD + model keys
uv sync && uv run hagent doctor

# 4. serve (MCP + web) — then connect your AI harness to the MCP server
uv run hagent serve
```

One-off orders spawn hummingbot executors on a resident **session engine**
(`hbot executor session`, managed automatically by the MCP tools); strategy
agents supervise one controller/script bot each (`deploy_bot` /
`update_bot_config` / `stop_bot`); the improve loop evaluates controller
configs with `hbot backtest` and paper smokes in scratch prefixes
(`HBOT_PREFIX`).
