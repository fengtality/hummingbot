---
name: agent-builder
description: "Create, consult, test, launch, monitor, update, and safely delete Hagent agents using the current typed MCP tools."
compatibility: "Requires the Hagent MCP server (mcp__hagent__* tools)"
metadata: {"hagent-source": "builtin", "hagent-created": "2026-06-18", "hagent-updated-by": "2026-07-25 chat", "hagent-changelog": "[2026-07-25 chat] Task agents retired: every agent is a trading agent with a thesis (zero-judgment work goes to routine + skill — see rebalance); intake is never skipped | [2026-07-25 chat] S2a intake step (thesis + objective negotiation + clarify-before-guess); goal field replaced by engine-enforced objective | [2026-07-20 chat] Add 'Pick the model (agent_key)' step wiring the create flow to `hagent models recommend`; the create example's claude-code is now flagged a choice, not a default | [2026-07-18 chat] Point at routine-builder's identity/endpoint rule so agent-authored routines never hardcode wallets or RPC URLs"}
---

# Agent builder

Use this skill when the user wants to create or operate a Hagent agent. An agent has
one durable specification at `agents/{slug}/AGENT.md`. The same agent can be consulted
for an answer and run on a tick loop; there is no separate strategy or bot object.

## Operating rule

Operate Hagent only through the connected Hagent MCP tools. Do not import Hagent's
Python modules, edit runtime stores, or invoke private HTTP/control endpoints from the
host assistant. Repository file paths in this guide explain ownership and persistence;
they are not an alternate control surface.

## Intake — thesis first (trading agents)

A trading agent starts from the user's thesis, not from config. Before
creating anything:

1. **Draft the thesis** from what the user said, as the four `thesis:`
   fields (one line each): `edge` (why this makes money), `market` (what
   it trades), `assumptions` (what must hold), `rationale` (why this
   objective/sizing). Show it to the user — it is the design record the
   improvement loop will read on every later iteration, so getting it
   right is part of the build.
2. **Propose the `objective:`** ({metric, target, horizon}) that matches
   the thesis. **Negotiate honestly**: if the user's target is far beyond
   what the strategy class supports (e.g. "5% a day" from an MA cross),
   say so and propose a supportable target — backtest evidence beats
   opinion, so run `manage_routines(action="backtest", ...)` on the
   nearest strategy when the claim needs numbers. Never silently accept
   a fantasy goal.
3. **Clarify before guessing.** If the thesis leaves open anything that
   changes what gets traded — market, thresholds, timeframe, sizing,
   exits — ask those specific questions now instead of inventing values.
4. **Decline honestly.** If the thesis needs capabilities Hagent lacks
   (order-book feeds, multi-venue legs, unsupported order mechanics),
   say exactly what is missing and offer the nearest honest
   approximation; never approximate silently.

Then build progressively (below), passing `thesis=` and `objective=` to
`create_agent`. Every Hagent agent is a trading agent with a thesis —
intake is never skipped. If the request has zero per-tick judgment (a
rebalance, a scheduled report), it is not an agent: put the deterministic
work in a routine and the attended procedure in a skill (see the
`rebalance` skill for the pattern), and say so instead of creating one.

## Build progressively

1. Establish the agent's role and the situations in which it should be consulted.
2. Create the smallest useful read-only agent and consult it once.
3. Add agent-scoped routines when the agent needs structured data.
4. If the agent trades on rule-based entries/exits, write its logic as a
   STRATEGY routine (a `decide()` the backtest engine can replay — read the
   routine-builder skill's `strategy_backtest.md`) and **backtest it against
   real history before anything live**:
   `manage_routines(action="backtest", name="<routine>", config={"coin": ..., "days": 60})`.
   Iterate until the summary matches what the user described; show them the
   numbers. Backtest → dry-run → launch, in that order.
5. Add a bounded dry-run before any live autonomous run.

Do not begin with a long questionnaire. Ask only for decisions that materially change
the safety or usefulness of the agent.

## Create

Call `create_agent` with the role in `name`, a concise `description`, a precise
`when_to_consult`, and a short system prompt in `instructions`.

Give goal-oriented agents an `objective` ({metric, target, horizon} — metric one of
`sharpe` | `return_pct` | `pnl_quote` | `volume_quote`): the run ENGINE evaluates it
every tick and stops the run itself as `achieved`/`failed`; the `[OBJECTIVE]` prompt
section auto-renders from the same block, so there is nothing to phrase. Qualitative
stop conditions the metrics can't express ("stop when the match resolves") go in the
`instructions` body, telling the agent to call `complete_run(summary=...)` the tick the
condition is met — `max_ticks` remains the hard budget backstop either way.

### Prefer `sharpe` for any agent that trades a strategy

**`sharpe` is the default choice for a strategy agent.** A return target is
indifferent to how the return was earned, so the improvement loop's sweep will happily
select the config that levered into the same PnL through a far deeper drawdown — the
return column looks identical and the risk column is not scored at all. Sharpe prices
that difference, so a config that earns the same return more smoothly wins and one that
bought its return with volatility loses.

- It is **annualized** (`SECONDS_PER_YEAR`, zero risk-free rate), so one target means
  the same thing in a walk-forward fold as in a live run even though the backtest
  samples per candle and the engine samples per tick. Quote a target the ordinary way:
  ~1.0 is a decent strategy, ~2.0 is strong, above ~3.0 on a thin sample is usually a
  fitting artifact rather than an edge.
- It is a **rate, not an accumulation** — the feasibility check does not scale it to
  the objective horizon the way it scales PnL, and the extrapolation ceiling does not
  apply to it.
- `achieved` additionally requires surviving **25% of its horizon**. Annualizing a
  handful of early steps can print an enormous ratio, and without that guard a quiet
  first hour would stop the run as a success.
- A flat or perfectly linear equity curve scores **0.0, not infinity** — an agent that
  never trades cannot win a ranking.

Reach for the others deliberately: `return_pct` when the mandate really is a return
number and drawdown is already pinned by `risk_limits`; `pnl_quote` for a fixed-size
book; `volume_quote` for a rebate/flow mandate (note it has no backtest volume model,
so feasibility is a loud error, not a silent proxy).

A **trading** agent created without any objective is scaffolded **+10% of its capital
base (`max_open_positions × max_position_size_quote`) over 30d** — override it with the
intake-negotiated objective rather than shipping the scaffold.

Tool scope is enforced by the platform. An empty `tools` list is unrestricted and can
therefore reach execution. A trading-capable agent must have `risk_limits` and a
`denomination`. To make an agent explicitly read-only, omit the trading tools
(`place_order`, `cancel_order`, `swap`) from a
nonempty tool allowlist. If it can trade, bind `account` to a configured display name or
custody address; Hagent resolves and persists the canonical custody address.

Example:

```text
create_agent(
  name="Market Regime Analyst",
  description="Classifies the current market regime from structured observations",
  when_to_consult="When the user asks whether conditions are trending or ranging",
  agent_key="claude-code",   # a real choice, not a default — see "Pick the model" below
  tools=["manage_routines", "manage_memory"],
  instructions="You are a market-regime specialist. Lead with the classification..."
)
```

After creation, call `consult(agent="<slug>", task="...")` with a realistic question.
If the answer exposes a prompt problem, update only the necessary fields with
`update_agent` and consult again.

## Pick the model (`agent_key`)

`agent_key` decides which model actually runs the agent — a real choice at create time, not a
default. Don't silently leave every agent on `claude-code`. Two families:

- **Subscription-backed** — `claude-code` (the host harness's own model), `claude-acp:<tier>`
  (e.g. `claude-acp:sonnet`, via your Claude subscription), or `codex` (ChatGPT). No per-token
  bill. Good for **read-only or consulted** agents (a regime analyst, a research agent) and for
  high-stakes agents where you want maximum rigor regardless of cost.
- **API-key providers** — `openrouter:<slug>` (e.g. `openrouter:deepseek/deepseek-v4-flash`), or
  a direct provider `deepseek:…` / `kimi:…` / `groq:…`. Billed per token against
  `<PROVIDER>_API_KEY` in `.env`; keyless local providers (`ollama:…`, `lmstudio:…`) run whatever
  model is loaded on that server.

For an agent that **ticks autonomously for days**, *run cost* — not $/Mtok — dominates and can
exceed the capital the agent manages, so pick deliberately: run
`hagent models recommend --prefer cheap|balanced|quality [--budget N] [--min-context N]` to rank
the OpenRouter catalog by estimated $/day and $/run **for that job** (tool-calling is a hard
requirement; full cost rationale lives in the `hagent` guide's model section and
`docs/models.md` — don't restate it here). A cheap capable model often beats a premium
one for a small long-running book; pay for rigor on correctness-critical or high-capital agents.

Set `agent_key` to the pick (here, or later with `update_agent(agent_key=...)`), then **validate
it with a bounded `dry_run` before going live** — a cheaper model must still decide well on the
agent's real board. Default when unstated: subscription-backed for read-only/consult agents,
`hagent models recommend` for anything that trades on a loop.

## Pick routines and skills — then DECLARE them in AGENT.md

Routines live in ONE global library shared by the chat and every agent, and shared
skills likewise — but an agent's tick prompt lists ONLY what its AGENT.md declares
(`routines:` and `skills:` frontmatter lists). Declaring is part of creating the agent,
not an afterthought: an undeclared routine/skill is invisible to the agent's ticks.

**Reuse before you write:** list the library and read the closest match first; most
data-fetching needs (candles, positions, order books, scans) are already covered, and a
near-miss is extended with optional config fields, not duplicated:

```text
manage_routines(action="list")
manage_routines(action="read_routine", name="<closest_match>")
manage_routines(action="run", agent_slug="<slug>", name="<name>", config={...})
# only when nothing in the list covers the need (read routine-builder first):
manage_routines(action="create_routine", name="regime_inputs", code="...")
```

Then declare the dependencies on the agent (validated to exist on save):

```text
create_agent(..., routines=["regime_inputs"], skills=[])
# or later:
update_agent(agent_slug="<slug>", routines=[...], skills=[...])
```

Declare the SMALLEST set that covers the strategy — e.g.
`hyperliquid-tokenized-perps` only for agents touching
HIP-3 builder-dex pairs. The agent's own local skills (`agents/<slug>/skills/`) are
always in its index and need no declaration.

`agent_slug` on "run" is attribution only — it books the report to that agent's history.

Routines must pull identity and endpoints from the platform, never hardcode them: the
wallet defaults to the venue's account in the accounts store, and endpoints/data keys
come from the environment (see the routine-builder skill's "never hardcode identity or
endpoints" rule; the routine worker's environment is the full operator environment plus
the repo `.env`).

Inspect the result, refine the routine, then update the agent instructions so they name
the routine and explain how to interpret its output. Keep exchange access and secrets in
the platform interfaces, not in agent markdown or routine source.

## Configure autonomous runs

Autonomous behavior belongs in the same AGENT.md body and `default_config`. Define the
tick objective, inputs, decision rules, risk boundaries, and error handling. If the agent
can place orders, check the intent fields (place_order's docstring) before writing order
examples and include the exact required fields.

Risk limits are an authored baseline. Launch-time risk overrides may only tighten that
baseline. Launch overrides are limited to trading context, maximum tick count,
dry-run mode, and stricter risk limits; change model (`agent_key` — see "Pick the model"),
frequency, account, or strategy behavior with `update_agent`, where it becomes part of the
durable specification.

Always test trading behavior with a bounded dry-run:

```text
run_agent(
  agent_slug="<slug>",
  dry_run=true,
  trading_context="Observe SOL/USDC on the configured venue",
  config={"max_ticks": 1}
)
```

Use `get_run(run_id="...", include_events=true)` to verify the decision, tool attempts,
and risk state. A dry run must not place or cancel venue orders.

For a live run, call `run_agent` without `dry_run`, preferably with a small authored or
launch-time `max_ticks` for the first session. Never widen risk at launch.

## How agents learn (the promotion ladder)

Agent knowledge climbs three rungs, each an explicit judgment:

1. **Run stream** (`agents/{slug}/runs/*.jsonl`) — everything, recorded
   automatically every tick. Nothing to manage.
2. **`learnings.md`** — the agent itself promotes a durable operational fact at the
   moment of insight via `record_learning`; capped at 40, and when full the tool
   errors so the agent consolidates (`replaces=`) instead of losing old knowledge.
3. **AGENT.md** — when a learning proves out across runs, fold it into the spec
   body with `update_agent`, validated FIRST by a `dry_run=true` dry-run. The
   spec is hashed on every save, so this evolution is auditable. A learning in the
   spec *is* the agent; a learning in the list must be re-read and re-believed
   every tick.

Agents never write user memory — `[USER MEMORY]` is read-only advisory context from
the global chat-curated store; user facts are saved from chat with `manage_memory`.

## Monitor and control

- `list_agents()` lists definitions and live summaries.
- `get_agent(agent_slug="...")` returns the current durable specification.
- `list_runs(agent_slug="...")` lists sessions, dry-runs, consults, and delegations.
- `get_run(run_id="...", include_events=true)` returns one durable event stream.
- `positions`/`open_orders` (per venue) show attributed orders and
  inventory for a run.
- `control_run(run_id="...", verb="pause|resume|stop", close=false)` controls one run.
- `shutdown_agent(agent_slug="...")` performs an agent-scoped emergency winddown.

Stopping with `close=false` preserves attributed inventory; `close=true` requests closure
of Hagent-owned inventory only. Confirm durable state with `get_run` and a trades
snapshot rather than relying on an in-memory status indicator.

## Delete safely

Call `delete_agent` only after stopping its runs and resolving its attributed financial
scope. Deletion is a tombstone: history remains readable and the slug is not reusable.
The service rejects deletion when live orders or nonzero attributed
inventory remain.

## Writing guidance

Keep `when_to_consult` action-oriented: name the verbs and nouns a user will say and
state boundaries where adjacent agents overlap. Keep instructions compact and explicit:
role, exclusions, required evidence, response shape, and safety rules. Do not put mutable
launch details in the prompt when they belong in `default_config` or `trading_context`.
