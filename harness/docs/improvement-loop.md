# The improvement loop — the trading loop, closed

Coding agents work because their loop is closed: determine intent, read,
edit, **test** — every change is verified before it ships. Hagent closes
the same loop for trading:

```
1. Formulate strategy      thesis + a measurable objective, in AGENT.md
2. Collect data            scheduled collectors + backfill → frozen fixtures
3. Backtest                walk-forward sweep, overfit gate, baseline delta
4. Promote to live trading zero-capital smoke → one approval → apply → launch
```

This page explains the loop as a user drives it. The full design — the
evidence model, every event, every module — is
[`improvement-system.md`](improvement-system.md).

**Honesty is the design center.** Most "5% per day" goals are not
achievable, and *"this goal is not achievable, here is the evidence"* is a
first-class success outcome, not a failure. Every verdict is deterministic
where it can be, every stage appends an auditable artifact, and the loop
never claims evidence it doesn't have: a promoted config carries
`execution_claim: execution_unmeasured` until a real live run's reconciled
fills are measured back against it.

## 1. Formulate — thesis and objective

Every agent carries its design record in `AGENT.md`: a `thesis:` block
(edge, market, assumptions, rationale — the loop's input) and an
engine-enforced `objective:` (`metric` / `target` / `horizon`, evaluated
deterministically each tick beside the risk gate). The `agent-builder`
skill's intake step drafts both, asks the clarifying questions, and
negotiates fantasy targets down — or declines honestly.

## 2. Collect — observations and fixtures

Backtests run on **frozen fixtures**: candles + funding + external series
(`hagent backtest record`, or resolved automatically by the loop).
Two kinds of data feed them:

- **Backfillable** — a price path per traded instrument (exchange OHLCV,
  Polymarket price history). Fetched on demand.
- **Grown** — what a scan *surfaced* at the time (which legs existed,
  spreads, a ranking). No API serves "what was trending last Tuesday", so
  **collectors** — scheduled read-only routines whose output is kept as
  observation streams under `data/streams/` — record it forward, on a
  cadence `hagent doctor` watches for staleness.

External signal series (funding, open interest, volume, liquidations via
the loris provider) are recorded into fixtures and served to strategies
point-in-time as `ctx.series` — signals only, never the money path.

## 3. Backtest — sweep, gates, verdicts

`run_optimize` (MCP; `hagent backtest optimize` standalone) sweeps the
strategy's declared `PARAM_SPACE` over walk-forward IS/OOS folds:

- Candidates are **ranked by the agent's own objective** and disqualified
  by its own risk limits — there is no generic score.
- The **overfit gate** rejects on OOS degradation or thin trade counts
  (a minimum of real OOS round trips, a ceiling on horizon extrapolation).
- The **feasibility verdict** (`feasible` / `marginal` / `infeasible` /
  `undetermined`) grades the objective itself against the evidence — and
  when the folds can't answer the objective's horizon, the refusal names
  the horizon they *could* answer.
- The **baseline comparison** scores the winner against the config running
  today over *identical* folds. The delta is recorded and reported at the
  approval — never enforced, because the ranking rests on a declared fill
  model and refusing on a negative delta would substitute the model's
  judgment for the operator's.

## 4. Promote — smoke, approval, apply, measure

The loop is a sequence of MCP tools (the `improve-loop` skill is the
checklist; the stores enforce the gates, not the model):

```
manage_observations   coverage / resolve — is the data there? collect/assemble it
run_optimize          the sweep above; appends an evaluated iteration to lineage
manage_experiments    stage    — freeze the selected params as an IMMUTABLE
                                 candidate and smoke it: a zero-capital run of
                                 that exact hash on live ticks (paper mode)
                      verify   — the behavioral gate: every frozen decision is
                                 replayed and must agree EXACTLY (action, side,
                                 size, barriers, signal key), plus a minimum
                                 actionable sample and regime coverage
                      apply    — the ONE mutation surface: atomically rewrites
                                 AGENT.md and appends spec-hash lineage
                      measure  — after a promoted config's live run ends: the
                                 venue's reconciled fills, read back as
                                 execution_measured
hagent asks answer    the one human approval, durable and resolve-exactly-once
```

Both gates before the ask are unattended and deterministic. Nothing
mutates `AGENT.md` until the exact bytes have beaten the incumbent on the
same data, replayed to parity, and a human has answered one ask —
schedules and live launches can never pick up an unvalidated config.
Promotion writes parameters and spends nothing; the launch that follows is
where capital enters. Rollback restores the spec but never the log, and
**abandonment with evidence is a success outcome**.

Everything lands in append-only records: experiment lineage with a
spec-hash chain (`data/experiments/{slug}.jsonl`), durable asks
(`data/asks.jsonl`), immutable candidate snapshots. The loop never retries
what the log already refuted.

### What paper mode is, and is not

The smoke runs the real tick loop with **no execution capability** — a
*behavioral* gate: does the agent actually submit what its strategy
decided? A minimal virtual book projection exists so stateful strategies
see state, but it has no fee, slippage, or latency model **at all** —
deliberately. Synthetic fills are never execution evidence. Execution
facts come from one place only: `measure`, reading a finished live run's
venue-reconciled fills. It is a measurement, never a gate — it arrives
after promotion, which is the only shape a measurement can take without
becoming a third approval.

## Current state (2026-07-27)

Every stage is built, tested (1100+ tests), and has been traversed on
real data and real agents: sweeps rank against agent objectives, baseline
deltas are computed on identical folds, smokes replay to exact parity,
promotions have been applied through answered asks, and the experiment
logs carry real lineage — including refutations and honest
`undetermined` verdicts. No capital has ever been spent by the loop
itself, by construction.

The machinery is ahead of the evidence, which is the right way round:
what has *not* accumulated yet is the part only time supplies — live runs
measured back as `execution_measured`, and enough collected forward data
to answer most agents' horizons. `hagent doctor` watches the wait
(collector freshness, pending asks).

The current focus is **framework validation**: exercising agent creation
→ collection → backtest → promotion → live trading end to end so users
can drive the same loop for their own agents — not yet producing a
profitable strategy.

## Future work

In rough order of value:

- **Start collection at agent creation.** Today collectors are scheduled
  only when a backtest first asks for data (`manage_observations`), so
  the 30-day clock on backfillable history starts late. The trigger
  should be creation itself.
- **The backfill collector** (`resolve_scanned_entities`): fetch the
  price path for *every* entity a scan surfaced (no-skipped-entities —
  a 404 is an outcome, e.g. rugged), clamped to first-observation so
  lookahead stays impossible. This turns the stream agents backtestable
  on ~30 days of minute data instead of waiting weeks, and it is
  expiry-dated — the windows age out daily.
- **`execution_gap` attribution**: decompose live-vs-backtest divergence
  (slippage, adverse selection, timing) starting from the venue's own
  fill record (fee, `crossed`), touching the money path for a
  book-at-submission capture only if the residual demands it.
- **Wider recursion rings.** R0 (params, running today) is the only open
  ring. R1 (strategy code) requires a validated purity contract
  (AST-checkable — `decide()` is already required to be pure) plus
  subprocess containment, which must be built. R2 (playbook A/B) and R3
  (shared skills) gate on progressively stronger evidence. The money
  path — risk gate, executor state machines, run store, experiment log —
  is frozen at every ring.
- **Decision-replay for judgment agents**: structured decision records +
  calibration scoring (predicted edge vs realized), so research-driven
  agents join the loop without faking a mechanical core.
- **`wake_on` lifecycle wakes** replacing fixed-frequency WAIT ticks in
  long forward tests.
- **S4 bench instances** ([`benchmarking.md`](benchmarking.md)): goal
  instances that measure the improvement system itself — outcome
  correctness, calibration, lift, efficiency.

Dated evidence behind all of this — the live-run defect log, the audit
of the loop against its own data, postmortems — lives in
[`notes/`](notes/).
