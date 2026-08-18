---
name: routine-builder
description: "The single reference for writing Hagent routines — public-REST data fetching, parallel calls, reports/charts, and candlestick charts. Routes to a companion file per topic. Use before implementing or debugging ANY routine. Read this first, then pull the specific companion file(s) for what your routine actually does (async, reports, charts). Routines are read-only and one-shot; repetition comes from cron schedules."
compatibility: "Requires the Hagent MCP server (manage_routines, manage_skill) connected"
metadata: {"hagent-source": "shared", "hagent-created": "2026-07-18", "hagent-updated-by": "2026-07-26 chat", "hagent-changelog": "[2026-07-18 chat] Identity/endpoint rule: wallet from accounts store, RPC from HAGENT_SOLANA_RPC, worker env scrub documented \u2014 learned building wallet_rebalancer (address + public RPC had been hardcoded) | [2026-07-18 chat] Worker env is now full process env + repo .env (allowlist removed by operator decision) \u2014 update the identity/endpoint rule accordingly | [2026-07-25 chat] Strategy routines: decide() contract + backtest action (strategy_backtest.md companion, ma_cross_signal reference routine) | [2026-07-26 chat] strategy_backtest.md corrected against the tree: ctx.book replaces ctx.active/ctx.positions, book+memo now cross into a live tick, position_pred is simulated, and the quotes(rows) seam prices what a scan surfaces"}
---

# Routine Builder

Operating rule: author and run routines only through the connected MCP tools
(`manage_routines`, `manage_skill`) — never by editing Hagent's files directly.

**REUSE FIRST — two tiers, one merged view (skills precedent).** The shared
BASE (repo-root `routines/`) is visible to the chat and every agent;
an agent's own tier (`agents/<slug>/routines/`) holds what it creates.
Before writing anything: `manage_routines(action="list")`, then
`action="read_routine"` on the closest match. If a base routine nearly fits,
prefer asking the user to extend it (new *optional* config fields, defaults
preserving current behavior) over writing a near-duplicate. Create a new
routine only when the list shows nothing covering the need.

**Who may edit what.** Base routines are read/run-only for agents — changing
one happens from a chat (human) session; an agent needing a base change
should notify the user with the proposed edit, not work around it. An agent
creates and iterates freely in its OWN tier. On a name clash the local
routine shadows the base one for that agent only — legal but confusing, so
**pick names that don't clash with the base** (create returns a warning if
you shadow).

The patterns for building routines, split into **companion files** so you load
only what your task needs. Read this overview, then fetch the relevant file(s):

```
manage_skill(action="read_file", name="routine-builder", file="report_builder.md")
```

## Which companion file to read

| Your routine needs to…                                              | Read                    |
|---------------------------------------------------------------------|-------------------------|
| Make 4+ parallel API calls / bulk fetch many pairs / rate-limit     | `async_patterns.md`     |
| Produce a report — KPIs, tables, Plotly charts, rich inline output  | `report_builder.md`     |
| Render a candlestick chart, indicator overlay, or volume footprint  | `candles_chart.md`      |

Most routines need `report_builder.md` plus one or two others. Data comes
from public REST endpoints (see the shipped market_scanner/ta_chart/arb_check
routines for working fetch patterns); monitoring is a one-shot check plus a
cron schedule, never an internal loop.

## Non-negotiables (apply to every routine)

- **Never hardcode identity or endpoints.** A wallet address belongs to the
  accounts store — default it dynamically, never bake an address into source:
  `wallet: str = Field(default="")` and when empty resolve
  `from hagent.vault import account_store;
  account_store().resolve("<venue>", None).custody_address`.
  The Solana RPC endpoint is `os.environ["HAGENT_SOLANA_RPC"]` (the same
  variable `hagent accounts add solana` consumes) with the venue's public
  endpoint only when unset — and NEVER echo the URL (or any env value that
  may embed a key) in output/reports; report a source label instead. The
  routine worker's environment is the full operator environment (process env
  + repo `.env`), so anything the user configured is available via
  `os.environ` — read it, never copy its values into routine source.
- **Every routine MUST generate a ReportBuilder report** — see `report_builder.md`.
  Retention is capped per routine (newest N per `source_name`, plus a per-store
  total cap), so high-frequency callers can't churn unrelated reports out.
- All client calls are **async** — always `await`; never `time.sleep`, only `asyncio.sleep`.
- **Parse defensively**: handle `None`/missing keys, return error strings, never raise to the caller.
- Test after writing (`manage_routines(action="run", ...)`) and fix until the output is clean.

These are starting patterns, not a bypass — running a routine still goes through
the normal execution/confirmation controls.
