# hagent — harness-only architecture

**Status:** implemented · 2026-08-18 (successor to the two-lane system;
`~/hagent` is the untouched legacy repo)
**Repo:** ONE — `~/hummingbot`. The harness lives at `<hummingbot>/harness/`
(its own uv project; the engine keeps its conda env), so the hbot install the
engines run from is simply the repo root.
**Principle:** hagent is an **agentic harness built on top of the hummingbot
repo, not in addition to it**. It decides what to run and judges how it went;
everything between intent and venue is hummingbot. The hbot CLI is the only
execution transport. No hummingbot-api, no Postgres, no Docker, no MQTT.

Two constraints sharpened during implementation:

- **No hagent state beyond the agent folders.** Harness state is
  `agents/{slug}/` (specs, RunStore runs, `bot_runs.jsonl`, learnings,
  experiments pointers) plus the service-secrets vault; everything
  trade-shaped is hummingbot's records, read via the CLI.
- **No credentials in hagent.** Connector keys live in hummingbot's own
  ``conf/`` keystore (``hbot connect``); the keystore password reaches the
  CLI as ``HBOT_PASSWORD`` from the operator's environment. Session/scratch
  prefixes symlink the repo's ``conf/connectors`` + password verification —
  hagent injects nothing and stores nothing.

---

## 1. Summary

The two-lane design made hummingbot the engine for everything strategy-shaped
and kept a "direct lane" of native venue clients (Hyperliquid SDK,
py-clob-client, Jupiter + Solana RPC) for one-off orders and for venues
hummingbot didn't cover. This design deletes that exception:

- **Every trade is a hummingbot executor, controller, or script.** A one-off
  chat order is an `order_executor` spawn; a bracket entry is a
  `position_executor`; a strategy is a controller/script config. The executor
  catalog hummingbot already ships (`order`, `position`, `grid`, `twap`,
  `dca`, `xemm`, `arbitrage`, `lp`) replaces both hagent's retired executor
  framework and the direct lane that replaced it.
- **hagent trades what hummingbot's connectors trade.** Hyperliquid
  spot/perp today, plus every CEX/perp-DEX connector in the repo. Polymarket
  and Solana/Jupiter swaps leave scope with the direct lane — no phase here
  depends on them; if they ever return it is as hummingbot connectors, as a
  separate effort. hagent never grows a venue client again.
- **One backtester.** With no arbitrary `decide()` policies left, hummingbot's
  own backtester behind `hbot backtest --json` covers every candidate.
  `hagent/backtest/` (the ported engine) is deleted.

- **No accounting store in hagent.** The engine's own records — read via
  `hbot trades --json --since` and `hbot history --json`, never by opening
  its SQLite — are the trade record. The JSONL ledger and its ingestion
  poller are deleted. Funding is not tracked; if it is ever really needed it
  gets added to hbot's own db, not to hagent. Cross-agent accounting is a
  non-goal.

What hagent keeps is the product: agent specs (thesis, objective, risk
limits), consult, skills/routines/memory/learning, notifications, pre-trade
guards, run attribution, reports, the improve loop, and the vault with
ephemeral key injection at engine spawn. None of that exists in hummingbot.

---

## 2. Target architecture

```
        MCP harnesses (Claude Code, Codex, OpenCode, OpenClaw, Hermes)
                                   |
                              hagent (MCP + CLI)
              agents · skills · routines · memory · guards
                   runs · improve · reports
                                   |
                         hbot CLI  (subprocess, --json + exit codes)
                                   |
              +--------------------+--------------------+
              |                                         |
       session engine (per account,             strategy engines
       always-on, lightweight; hosts            (controllers / scripts,
       one-off executor spawns)                 one live + paper-smoke)
              |                                         |
              +---------- hummingbot connectors --------+
                                   |
                               venue APIs
```

Truth is two-level and hagent owns neither: the venue is ground truth; the
engine's own records are the trade record, read exclusively through
`hbot trades --json --since` and `hbot history --json` (hagent never opens
the SQLite file). hagent stores only harness state — agent specs, run
metadata, experiments, memory — as plain files. There is no ledger.

---

## 3. Design decisions

### 3.1 One lane

Delete `hagent/venues/` and the direct-lane halves of the MCP trading
tools. The bot lane's existing machinery (`hagent/bots/hbot.py` subprocess
wrapper, `supervisor.py` runs + the single `update_bot_config` surface)
generalizes to carry everything. Venue naming collapses too: connector names (`hyperliquid`,
`hyperliquid_perpetual`, and the rest of hummingbot's connector registry)
are the only venue vocabulary; the `hb:` prefix that distinguished bot-lane
venues from native twins is retired along with the twins.

### 3.2 Executor surface: `hbot executor` + a session engine

The hbot CLI today is bot-granular (`deploy`, `start`, `stop`, `status`,
`config`, `history`, `logs`, `backtest`). One-off attended orders — "swap
500 USDC to SOL", the rebalance skill, a single perp entry with barriers —
need executor granularity. Two additive pieces, both in `~/hummingbot`:

1. **Session engine mode** — a headless engine per account that runs no
   strategy, just connectors + the executor orchestrator, started lazily on
   first spawn and left running. This is the direct lane's replacement: a
   resident process instead of a per-call SDK client.
2. **`hbot executor` command group** — `spawn`, `stop [--keep-position]`,
   `list`, `status <id>`, all `--json`, targeting the session engine. `spawn`
   takes an executor type + its pydantic config (the same validation path
   `hbot config` uses) and returns the executor id.

hagent's user-facing MCP verbs keep their names — `place_order`, `swap`,
`cancel_order`, `open_orders`, `positions`, `trades` — but their
implementation becomes `hbot executor` calls (an `order_executor` spawn for
place/swap; `position_executor` when barriers are declared). A new
`manage_executors` tool exposes the rest of the catalog (grid, twap, dca,
xemm, arbitrage, lp) for agents that want framework primitives without a
controller. Skills and agent specs that already say `order_spot` /
`manage_executors` need vocabulary updates, not redesign.

Pre-trade guards stay in hagent, applied before the hbot call — hagent is
where risk limits live, and a guard rejection means nothing reaches the CLI.

### 3.3 No ledger: hbot's records are the trade record

With one lane there is nothing left for a hagent-side accounting store to
do. Reports, objectives, and the improve loop's observed-run metrics are
computed **on read** from `hbot trades --json --since <run_start>` and
`hbot history --json`; nothing is ingested, mirrored, or deduplicated into
hagent. `hagent/ledger.py` and the supervisor's trade-ingestion poller are
deleted.

Two deliberate scope cuts, stated once:

- **Funding is not tracked.** Perp funding payments do not appear in
  performance numbers. If that ever really matters, the fix is upstream —
  record funding in hbot's own db — not a hagent-side collector.
- **No cross-agent accounting.** Each agent's numbers come from its own
  engine's records; there is no portfolio-level aggregation store. An
  attended question ("how am I doing overall?") is answered by querying each
  agent's `hbot history` live, not by a materialized view.

### 3.4 One backtester: hummingbot's

Delete `hagent/backtest/` (engine, optimize, simulate, strategy — the whole
port). Every candidate is a controller/script/executor config, so
`hbot backtest --json` covers the space by construction. The improve loop's
evidence contract (canonical metrics schema, walk-forward windows, tolerance
verification) is unchanged — expectation from `hbot backtest`, observed
metrics from the run's `hbot trades`/`hbot history` window, one engine behind
both. Fidelity improvements the port had (fee schedules, frozen candle
fixtures) are optional upstream work, not blockers.

### 3.5 Keys, attribution, config changes: unchanged

- **Vault:** all keys live in hagent; engines (session and strategy) receive
  ephemeral in-memory copies at spawn; nothing is written to a prefix
  keystore.
- **Runs:** a run pins one artifact hash. Run metadata (start/stop
  timestamps, artifact hash, reason) is harness state in the agent's files;
  a run's trades are whatever `hbot trades --since <start> --until <stop>`
  returns for its engine, with executor spawns tagged with the run id for
  attribution within a shared session engine.
- **`update_bot_config`** remains the only config-change surface and still
  rolls the run; live-applied fields only.

### 3.6 Non-goals

- No hummingbot-api, Postgres, or Docker anywhere.
- No MQTT in the core path.
- No hagent venue clients, ever again — a venue hagent can't reach through a
  hummingbot connector is a venue hagent can't reach.
- No fleet management: one strategy engine per agent plus the shared session
  engine and the improve loop's paper-smoke instance.
- No trade store in hagent of any kind — no ledger, no mirror, no derived
  index. Harness state (specs, run metadata, experiments, memory) is the
  only thing hagent persists.

---

## 4. Upstream work in ~/hummingbot

| Item | What | Status |
|---|---|---|
| Session engine mode | `scripts/session_engine.py` — a V2 script: connectors + orchestrator, zero controllers, drains the command spool | built |
| `hbot executor` group | session / spawn / stop / list / status / price, `--json`, over a file spool (`hummingbot/cli/spool.py`) + the status snapshot | built |
| `hbot trades` | recorded fills as data rows (`--since`, `--json`) | built |
| `hbot backtest` | controller-config backtests over `strategy_v2.backtesting` | built |
| `hbot start --paper` | engine-wide paper mode: every connector wraps its paper-trade market under its own name | built |
| `HBOT_PREFIX` | instance isolation: conf/data/logs under an alternate prefix (scratch smokes, session engines) | built |

The executor catalog, the connectors, and the supervisor commands
(deploy/start/stop/status/config/history/logs) already existed. Live
executors are surfaced through the engine's status snapshot (they are not in
sqlite until stored); `hbot executor list` reads a fresh snapshot.

---

## 5. What gets deleted in hagent

- `hagent/venues/` in its entirety. Polymarket and Solana/Jupiter leave
  scope with it (the rebalance skill's Solana half retires; its Hyperliquid
  spot half re-targets executor spawns).
- `hagent/ledger.py` and the supervisor's trade-ingestion poller (§3.3).
- `hagent/backtest/` in its entirety; `run_optimize` re-targets
  `hbot backtest`.
- Direct-lane transport inside the MCP trading tools (verbs stay, transport
  changes — §3.2).
- Stale artifacts from the two prior generations: `docs/executor-storage.md`,
  `executor-mechanics` skill content, `manage_executors`/`order_spot`
  vocabulary in agent specs and skills (rewritten to the hummingbot executor
  vocabulary), the `hb:` venue prefix and venue-parity twin agents.

---

## 6. Phases (sequenced to avoid coverage gaps)

| # | Phase | Repo | Est. |
|---|---|---|---|
| A | Session engine + `hbot executor` group; one-off orders move over; delete `hagent/venues/` (Polymarket and Solana leave scope with it) | hummingbot then hagent | 4–6 d |
| B | Delete `hagent/ledger.py` + the supervisor's ingestion poller; reports, objectives, and observed-run metrics read `hbot trades`/`hbot history` on demand | hagent | 1–2 d |
| C | Delete `hagent/backtest/`; improve loop on `hbot backtest` only | hagent | 2–3 d |
| D | Sweep: docs, skills, agent specs, `hb:` prefix, parity twins | hagent | 1 d |

Exit check: `grep -rn "executor" hagent/ --include="*.py"` returns only
hbot-CLI-shaped references; `hagent/venues/`, `hagent/backtest/`, and
`hagent/ledger.py` do not exist.
