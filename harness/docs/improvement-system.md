# The improvement system

How a Hagent agent goes from a one-sentence thesis to a live agent that
provably pursues a measurable goal — and keeps improving without anyone
losing track of why it is the way it is.

This is the single reference for the improvement loop: the pipeline, the
evidence model behind it, what each module does, and what is and is not built.
It supersedes the five docs it was assembled from — the self-improvement plan,
the paper-gate scope decision, the loop walkthrough, the asks-and-lineage
design, and the observation-streams design (all in git history).

Companions that remain separate: [`benchmarking.md`](benchmarking.md)
(measuring the system),
[`goals.md`](goals.md) (product goals).

---

## 1. The shape of it

```
thesis (a sentence from the user)
  → intake ................... structured thesis + engine-enforced objective
  → observations ............. the streams decide() reads, backfilled or grown
  → candidate space .......... the declared PARAM_SPACE, or points you name
  → evaluate ................. walk-forward IS/OOS, scored against the agent's
                               own objective and risk limits, plus the delta
                               against the config running today
  → stage + smoke ............ immutable snapshot, zero-capital smoke
  → promotion ................ one approval, exact-hash apply
```

The two gates before the approval are **unattended and deterministic**. The
human is asked exactly once, at the end, when there is nothing left the
machine can settle on its own.

Every stage produces an auditable artifact and every verdict is deterministic
where it can be. **Honesty is the design center**: most "5% per day" goals are
not achievable, and *"this goal is not achievable, here is the evidence"* is a
first-class success outcome, not a failure.

### Two invariants

**1. Nothing mutates `AGENT.md` until the exact bytes have cleared both gates
and a human has answered the promotion ask.** Comparing, staging, and smoking
all run against an immutable snapshot in `data/spec-versions/`. Schedules and
live launches can never pick up an unvalidated config.

**2. The two gates answer different questions and neither substitutes for the
other.** The baseline comparison asks *"is this better than what is running?"*
— answerable from history, in seconds, but only ever as well as the fill model
the backtest declares. The smoke asks *"does the agent actually submit what the
strategy decided?"* — answerable with zero capital, by replay, in minutes,
because the verification compares recorded expectation to observed metrics.

Neither is an execution measurement, and the loop never claims otherwise: a
promoted config carries `execution_claim: execution_unmeasured` on its
`experiment_applied` event until a live run reconciles a real fill. Promotion
writes parameters; it does not spend anything. The launch that follows is where
capital enters, and that is where a capital decision belongs.

When such a run ends, `hagent measure` writes what it actually did back against
that config as `execution_measured` (§3.5) — the label the loop could not
produce for itself. It arrives *after* promotion and gates nothing, which is the
only shape a measurement can take without becoming a third approval.

---

## 2. The pipeline

The pipeline's **stages are MCP tools** sequenced from the operator's chat
session (§8, 2026-07-26 — the resumable state machine this section previously
described is deleted; the `improve-loop` skill is the playbook). The verdicts
are deterministic functions in `hagent/improve.py`; the order they run in is
the model's job; the evidence requirements are enforced at the mutation
surface, which no sequencing can skip:

```
manage_observations   coverage / resolve → fixture or awaiting_observations
run_optimize          sweep + selection → experiment_started, variant_evaluated×N,
                      baseline_compared — landed as ONE batch on success;
                      a crashed sweep writes nothing and fails in chat
manage_experiments    stage  → candidate_prepared + smoke launch + candidate_smoked
                      verify → candidate_verified | candidate_rejected
                      apply  → experiment_prepared + experiment_applied
                               (refused without candidate_verified for the exact
                               bytes AND baseline_compared for the experiment)
                      abandon / status / measure
```

### 2.0 Prerequisites

- **An agent** with a `thesis:` block (edge, market, assumptions, rationale)
  and a structured `objective:` block. `run_optimize` raises without both.
- **A strategy routine** — one of the agent's declared `routines:` that
  additionally exposes module-level `decide()` and `PARAMS` (plus `PARAM_SPACE`,
  the default candidate space). Its decisions are what the smoke replays. R0
  accepts only trusted operator-supplied code.

That is the whole list. There is no third prerequisite: the candidate space
defaults to the strategy's declared one, and the data is resolved and acquired
by the loop (§2.1.1). `run_optimize(agent_slug)` **requires** no other
argument. Optional overrides remain — `strategy` to disambiguate,
`params`/`why` to name a hypothesis, `fixture`/`capital`/`warmup` for a
what-if — but every one of them has a derived default, so nothing has to be
supplied for the loop to run.

#### What a strategy routine is

An agent has an `AGENT.md` and the routines it declares. A **strategy routine**
is just a routine with two halves in one file:

```python
# routines/perp_quote_signal.py
PARAMS      = {...}                    # every tunable, with defaults
PARAM_SPACE = {...}                    # what a sweep may vary

def decide(candles, ctx) -> list:      # the deterministic half: pure,
    ...                                # replayable, what the gate grades

class Config(BaseModel): ...           # the live half: same decide(),
async def run(config, context): ...    # latest candles, ctx.book, reported
```

`decide()` is **pure** — candles and `ctx` in, actions out. No network, no
clock, no file reads, no LLM. That is what makes replay possible: `replay.py`
re-runs `decide()` over recorded data, so anything
reached for outside its arguments makes the run diverge.

`run()` is what the agent actually calls through `manage_routines`. It fetches
live candles, calls the same `decide()`, renders prose for the model, and
returns the frozen decision record as a structured section — which the engine
lifts into the `paper_decision` event.

#### You do not pass it — the agent already declared it

`run_optimize(<slug>)` derives the strategy from the agent's own `routines:`
list: the one exposing `decide()`. No flag, no second place for it to drift.

That is not only convenience. **The smoke runs the agent**, which calls the
routines it declares. A `strategy` argument pointing anywhere else means no
recorded decision can ever carry that strategy's hash, so the gate would return
`no_decisions_recorded` or `strategy_hash_mismatch` — a confusing verdict, after
a whole smoke run, for a mistake detectable before anything launches. So an
undeclared path is refused up front.

Both failure modes are loud:

```
agent X declares no strategy routine — none of [...] exposes decide().
It is not an R0 improvement target until one does

agent X declares 2 strategy routines ([a, b]); name one to choose
```

`strategy` survives only as that disambiguator, and it must still name a
declared routine.

The hash identifying the code is derived from where `decide` is *defined* (via
`inspect.getsourcefile`) on both the freeze and the replay side, so a thin
wrapper re-exporting a `decide` names the same code either way.

The objective is three fields and engine-enforced, plus one that is optional
and shapes every percentage the loop reports:

```yaml
objective:
  metric: return_pct        # return_pct | pnl_quote | volume_quote
  target: 5.0
  horizon: 14d              # evaluation window; also the max run length
  capital_base_quote: 80.0  # optional; the denominator return_pct is against
```

`capital_base_quote` is optional in the schema and not optional in practice for
a `return_pct` objective: without it the loop falls back to 10,000 quote, which
read a $59 gain on an $80 book as 0.6% and called a working config infeasible
(defect #4). It is a fourth field rather than a global setting because the
denominator is a property of the agent, not of the machine grading it.

Semantics are fixed, not configurable: reaching the target stops the run as
`achieved`; horizon end scores the realized metric; a risk stop is `failed`; a
run cut short before either verdict records `incomplete` — never a claimed
achieved/failed. Downside is `risk_limits`' job, not a second knob here.

### 2.1 The candidate space

> **Build status.** §2.1 and §2.1.1 are built for backfillable streams —
> `run_optimize` derives its requirement and acquires candles. Only
> forward collection (§5.3) is outstanding. §7 tracks the delta.

**A candidate source is always a parameter space.** One point is not a special
case; it is a space of cardinality one. That single idea removes the fork the
loop used to have:

```
params={"fast": 20}            one point       — you have a specific hypothesis
params={"fast": [10, 20, 30]}  a narrowed space — you want a search, but bounded
(nothing)                      the declared PARAM_SPACE
```

A named space **replaces** `PARAM_SPACE` rather than overlaying it — naming one
key means "test this", not "test this and sweep everything else too". What
overlays is each *point*, onto the agent's resolved config, exactly as a swept
point does. Everything downstream is then one path:

```
resolve the space
  → sample_grid                    index-decoded, so a 10-dimension space costs
                                   max_evals evaluations, not 10^10
  → evaluate every point + THE INCUMBENT on identical folds
  → score vs the declared objective, drop anything breaching the
    declared risk_limits or below the evidence floor
  → rank, skipping _refuted_params
  → assess_feasibility             the winner vs the objective's target
  → compare_to_baseline            the winner vs what is running today
  → stage + smoke
```

`why` is required when you supply the params, because that is your hypothesis
and the log is what stops the loop circling. The declared space needs no reason
beyond being declared.

#### Walk-forward is not the gate

Dropping the hard gate does **not** touch the in-sample / out-of-sample split.
That split is the foundation everything else stands on, and it is
non-negotiable: params are fitted on the IS window, and **only the OOS window
that follows it is ever reported as an expectation**. A number scored on the
data that selected it is not evidence about the future, it is a description of
the past.

What changed is narrower. The gate was a set of *derived checks* layered on top
of the split — ratios between IS and OOS, a profitability floor — and those
became reported signals. The split itself, the fold construction
(`walk_forward_folds`), and the rule that scoring reads OOS only are all
unchanged.

```
[ warmup ][ IS fold 0 ][ OOS fold 0 ][ OOS fold 1 ][ OOS fold 2 ]
                       └ fitted on IS, scored HERE ─┘
                          never scored on IS
```

#### Two axes, both declared by the agent itself

A candidate is evaluated against the two things `AGENT.md` already states —
nothing global, nothing a threshold table decides on the operator's behalf:

```yaml
objective:                       # what it is trying to achieve → RANKS
  metric: return_pct
  target: 5.0
  horizon: 14d

risk_limits:                     # what it may never do → DISQUALIFIES
  max_position_size_quote: 500
  max_open_executors: 5
  max_drawdown_pct: 15
```

**The objective ranks.** Candidates are ordered by the declared metric, not by
raw OOS pnl. That sounds like a detail and is not: an agent whose objective is
`volume_quote` used to be ranked by pnl, which answers a question nobody asked.
One metric, used for both the ranking and the feasibility read.

**Risk limits disqualify.** A candidate whose OOS folds breach
`max_drawdown_pct`, exceed `max_position_size_quote`, or hold more than
`max_open_executors` open at once is not a matter of taste — it violates a
constraint the agent's own spec declares, and promoting it would ship a config
the risk gate would then fight at runtime. All three are computable from the
simulated folds.

This is what replaces the old hard gate, and it is strictly better: the standard
is per-agent and authored, rather than a global `GateThresholds` table
(`min_oos_is_return_ratio`, `max_oos_is_drawdown_ratio`) that nobody chose for
this agent in particular.

#### What is reported instead

| signal | asks | blocks? |
| --- | --- | --- |
| objective score | how far toward the stated goal? | **ranks** |
| risk-limit breach | does it violate the agent's own declared limits? | **yes** — disqualifies |
| OOS round trips | is there enough here to conclude anything? | **yes** — evidence floor |
| baseline delta | better than the config running today? | no — reported |
| OOS/IS degradation | did it keep its in-sample edge out of sample? | no — reported |

Degradation stays reported rather than blocking. It rests on one data era, and a
config that scores well *out of sample* is worth considering however much better
it looked in sample — the OOS number is the one being acted on either way.

**The round-trip floor is the one filter not read off the spec**, and it is not
a quality judgment. It is where ranking is self-defeating without it: across
sixty candidates the highest-scoring is very often the thinnest-sampled, because
the maximum of sixty noisy estimates selects for noise. A candidate with three
round trips is not better than one with eighty — it is *unmeasured*, and no
score expresses that, because sample size is orthogonal to magnitude. Nor can
the operator repair it at the approval: by then the loop has discarded the
fifty-nine better-sampled candidates. It fires as `insufficient_evidence`, the
same vocabulary the behavioral gate uses for the same reason.

**All of this applies to one point exactly as to sixty.** For a single proposed
config, a risk breach means "this config would fight your own limits" and the
floor means "it barely trades on this data" — both worth stopping on. Nothing
else stops it: a proposal that degrades out of sample now reaches the approval
with that number attached, rather than being refused by the loop.

**Branch:** nothing eligible, or `infeasible` → a durable **question** ask opens
and the call returns `awaiting_input`. The loop stops until you answer with a
revised objective or `abandon`.

### 2.1.1 Where the data comes from

You do not pass a fixture. The loop derives what the strategy needs, asks the
observation store for it, and acquires what is missing (§5.3).

**What a backtest needs decomposes into exactly two parts**, and only the second
can ever be a blocker:

```
a price path per instrument traded (+ funding, for perps)      the executor half
+ whatever decide() reads beyond it                            the signal half
```

The executor simulators need nothing else. `simulate_position` takes entry at
the close, take-profit and trailing on the close, stop-loss on the adverse wick,
and funding from the recorded events. `_first_cross_ts` fills a resting limit
when a candle **close** crosses it. That is the declared fill model, and it is
candle-shaped. There is no L2 anywhere in the simulator, which is why a market
maker is backtestable on candles like anything else — the ranking simply
inherits that fill assumption, as §2.1's note on models says it may.

Two things about the *order*, as opposed to the price, are not assumptions and
are therefore modelled rather than declared: the minimum the venue refuses below
(so a config cannot rank on a fill that would have been rejected) and the spread
a taker crosses (so a venue that charges no fee is not modelled as free to trade
on). Both come from `backtest/venue.py` where the venue fixes them and from the
recorded observation where it publishes them per market — see the
`quotes(rows)` seam in §7.1.

**The executor half is a price path, not necessarily candles.** For a
single-instrument strategy the fixture's candles *are* that path, which made it
easy to write "candles" and mean "the price of whatever this trades" — and the
engine did exactly that, handing every executor the fixture's candles regardless
of what its config named. A scan-driven strategy trades a different entity every
tick, so for it the path comes from the stream that surfaced the entity, through
the `quotes(rows)` seam (§7.1). Same two parts either way; the executor half is
just not always backfillable.

So the per-agent question is never "can executors be simulated" — it is only
*what does this strategy read, and what prices what it trades?*

| agent | beyond candles | prices what it trades | acquisition |
| --- | --- | --- | --- |
| `perp_market_maker` | nothing | the fixture's candles | backfill |
| `ma_cross_signal` | nothing | the fixture's candles | backfill |
| `memecoin_trender_ta` | the trending scan defining its universe | the scan's `price_native` per mint | collect forward |
| `sports_contrarian` | the fixture board | the board's mid per outcome token | collect forward |
| `midterms_arbitrageur` | the boards of three correlated events | the board's **ask** per outcome token | collect forward |

The last two rows differ by one word, and it is the load-bearing one. A fader
holding one side for days is marked at the mid because that is the best estimate
of what the position is worth. An arbitrageur's whole edge is one spread wide, so
marking its entry at the mid books an edge no taker could have gotten: on the
first live board the cheapest cover cost 0.9900 at the asks and 0.9750 at the
mids — the difference is more than the entire apparent edge. `quotes()` is
per-strategy precisely because "the price" depends on what the rule does with it.

**`ctx.book` is not a data requirement.** It looks like one — a stateful
strategy reads its own inventory — but the simulator reconstructs it from the
executors `decide()` itself created. State is generated, not fetched. That is
the seam §4.3 closed.

#### Candles are not privileged — they are a backfillable stream

Every input is an **observation stream**. The only difference between them is
whether the source keeps history:

| | backfill | collect forward |
| --- | --- | --- |
| means | the provider serves the past | the provider serves only *now* |
| examples | venue candles and funding, loris series (30-day plan window) | a token scan, a prediction-market board, social attention |
| latency to usable | minutes | as long as it takes |

That difference disappears the moment rows are in the store. A stream is not a
class of agent, it is a **state an agent is in until its collector has run long
enough** — after which it is backfillable-equivalent forever.

```
resolve requirement  → the streams this strategy reads
  → covered?         → assemble the view, proceed
  → backfillable?    → fetch the missing span, proceed
  → neither?         → ensure the collector is scheduled, report the shortfall
```

**No readiness gate.** `improve` runs on as much or as little as exists;
coverage is reported *in the verdict*, not demanded as a precondition — the
evidence floor's `insufficient_evidence` already says when a span was too thin
to conclude from. The only hard stop is a stream with nothing in it at all, and
that is not a wait for a human, it is a wait for time.

**A fixture is a view, not an artifact.** It stops being a directory you record
once and pass by path, and becomes a query the loop makes against the store:
*candles for ETH 5m over the longest clean window available, plus these series*.
`Fixture` is already just candles + funding + meta + series frames, so this
swaps the loader and changes neither the engine nor the optimizer.

#### The rule that makes it all true: `decide()` consumes only recordable data

This is not a new constraint — it is the frozen-inputs requirement restated. A
decision is replayable only if everything `decide()` read can be frozen and
handed back to it. If an input cannot be recorded, the decision cannot be
replayed, so the candidate cannot pass the behavioral gate **at all** — long
before anyone asks whether it can be backtested.

The same property is what makes a stream possible. So *"there is no data to
backtest this agent"* describes a **misdesigned agent**, not a class of agent
the loop must accommodate. The fix is to redesign `decide()` to consume
recordable inputs — candles, `ctx.series`, `ctx.book`, a recorded scan or board
— not to add an escape hatch to the loop.

There is a second half to the rule, and it is the one that actually bit: an
input is recordable only if the *recording* carries it. A collector whose rows
are display text passes the frozen-inputs test — the strings replay fine — while
leaving the entity it surfaced unpriceable and, worse, unidentifiable. So
`decide()` must also consume only what its collector records **as data**: a
number as a number, and the identity it will name in an executor config as that
same identity (§7.1).

#### Models in a backtest are assumptions, not evidence

A backtest already models what it cannot observe — fees, slippage, and for
resting orders, whether a limit would have filled. That is legitimate **for
ranking**, as a versioned stress assumption. The ranking then rests on the
model: change the fill assumption and the ordering may change, which is a fact
about the data rather than a defect.

What such a model may never do is stand in for forward execution evidence.
That is the whole point of §3 — no model settles what a venue actually does.
The `experiment_applied` event says so by carrying `execution_claim:
execution_unmeasured` through promotion.

#### The flow, end to end

```
run_optimize(<slug>, [params={...}, why='...'])

  1. _load()               agent has thesis + objective?      else raise
  2. resolve_strategy()    the declared routine with decide() else raise
  3. resolve_data()        streams this strategy reads
                             |- backfillable + missing -----> fetch
                             |- collect-only + empty -------> schedule the collector
                                                              => awaiting_observations
  4. resolve_space()       params replaces PARAM_SPACE
                           (validated: changes something, states a reason,
                            and touches a key decide() actually reads)
  5. evaluate              every point + the incumbent, identical folds
                             -> walk-forward IS/OOS
                             -> score vs the declared objective
                             -> check vs the declared risk_limits
  6. select                highest-scoring novel, non-refuted
                           point that breaches no declared
                           limit and clears the evidence floor
  7. compare_to_baseline   winner - incumbent (when one was selected)
  8. append_batch          -> experiment_started
                           -> variant_evaluated xN
                           -> baseline_compared (selection only)
                              ONE batch, written only after 5-7 succeeded;
                              a crash anywhere writes NOTHING
                             |- no selection, or infeasible -> reported to the
                                chat; the operator revises the objective,
                                or abandons with evidence

manage_experiments(action="stage", ...)                       -> candidate_prepared
                                                              -> candidate_smoked
                                                              => smoke_running
```

Steps 5–6 are one code path whether the space held one point or sixty. The
experiment log differs only in how many `variant_evaluated` records it carries.

### 2.2 Stage and smoke — one step

`experiments.stage_candidate()` writes the candidate's full `AGENT.md` text to
`data/spec-versions/{slug}/{candidate_hash}.md` and appends
`candidate_prepared`. **The live `AGENT.md` is untouched.**

Then, in the same call, `stage_and_smoke` launches the smoke. Staging is not
finished until the candidate has proved itself — a candidate that has not
verified within tolerance is not a staged candidate, it is a rejected proposal.
(This is why the smoke is not launched through the generic `run_agent` tool:
the launch carries the candidate hash and decision target, and a stage
without its smoke would be a state the log cannot explain.)

`launch_smoke` → control socket → `service.run()` →
`lifecycle.start_session(candidate_spec_hash=…, smoke_decisions=3)`. Lifecycle
loads the **candidate snapshot** as the agent definition, sets
`execution_mode: paper`, and injects `target_actionable_decisions`
server-side — a caller cannot set it through launch overrides, and passing it
outside paper mode raises.

Appends `candidate_smoked`, returns `smoke_running`.

### 2.3 What happens during the smoke

**Zero execution authority.** `hagent/agents/run.py` sees `execution_mode ==
"paper"` and mints a `PaperCapability` — *instead of*, not alongside, a live run
capability. There is no `ExecutorRuntime`, connector, or wallet in this run.

**Every decision is frozen.** Each tick the model calls `manage_routines` → the
strategy routine → `signal_report(freeze=True)` → `decisions.freeze_inputs()`,
which writes the complete deterministic input — candles, params, `ctx.series`,
`ctx.book`, ts, price — to `data/decisions/<sha256>.json`. Content-addressed, so
an identical decision is a no-op and no record can be rewritten under a hash
something already cites.

> **A trap worth knowing about.** Blobs are written with plain deterministic
> `json.dumps`, deliberately **not** `canonical_json`. Canonical JSON normalizes
> numbers into decimal strings; a replay over string closes then compares them
> lexically (`"160" < "96"` is true) and silently reaches a different decision
> than the run did. `test_decisions.py` pins this.

The strategy file's hash is derived from `decide` itself via
`inspect.getsourcefile` — never declared — so it cannot describe code that did
not run.

**The engine lifts it into a durable event.** `paper_decision_payload()` pulls
the `kind: "decision"` section out of the tool-call output and emits a **fsynced
`paper_decision`**. A `tool_call` event is neither fsynced nor guaranteed to
survive truncation, which is why the record gets its own type.

**The model acts, and the intent is recorded.** `manage_executors create` passes
the normal risk gate, then the MCP layer routes it to `PaperExecutorLedger`,
never a venue. The engine emits `paper_intent` — what the agent *actually
submitted*, the other half of the comparison.

**It stops on evidence, not the clock.** `_loop` checks
`_actionable_decisions >= target` **before** `max_ticks`. Three decisions on a
fast-firing strategy is minutes. Empty decisions do not count, or a strategy
that never fires could satisfy the budget by doing nothing many times.
`max_ticks` (default 24) is the backstop; hitting it first is a rejection
(`no_signal_observed`), not a retry.

### 2.4 The tolerance verification

`verify_candidate()` applies ONE standard for every candidate in both lanes
(architecture §3.5): the smoke's observed metrics must land within the
declared `tolerance_pct` of the **recorded expectation** — the backtest
metrics the sweep wrote onto the `candidate_smoked` event (hbot backtest
for a `bot-config` candidate, the hagent backtester over frozen fixtures
for a `direct-policy` one, a short evaluation run when neither models the
venue; the `expectation.source` field says which, always).

Deviations are scaled against `max(|expected|, floor)` so an expectation
near zero does not read every observation as infinitely wrong. No
comparable metric at all is `insufficient_evidence` — an unmeasured
rejection, deliberately NOT a refutation: the params may be re-staged.

**Rejected** (`tolerance_exceeded`) → `candidate_rejected`, params join the
refuted set. You see it once; the next sweep skips those params and
selects the next-best config. No human touch.

**Verified** → `candidate_verified` with `execution_claim:
execution_unmeasured` (a paper smoke within tolerance of a backtest still
says nothing about fills), and `verify` returns an `approval_summary` for
the operator — because this was the last unattended gate. The verdict is
idempotent per smoke: asking again returns the recorded answer.

### 2.5 Promotion — the one approval

The `approval_summary` states three things: the delta against the running
config (from the `baseline_compared` event recorded before the smoke), that
the smoke landed within tolerance of the recorded expectation (worst
deviation named), and that execution is unmeasured until the config runs
live. The operator answers in chat — their yes IS the `apply_candidate`
call (architecture §3.8: the harness session is the confirmation surface);
until they call it, nothing mutates.

On promote, `apply` does not trust the sequencing that got it there:
`apply_experiment` itself **refuses** without a `candidate_verified` for the
exact rendered spec bytes and a `baseline_compared` for the experiment. A
`promote` answer with no behavioral verdict behind it raises rather than
applies — an approval cannot conjure evidence that was never collected, and
no caller can skip what the mutation surface refuses to do.

Then `experiments.apply_experiment()` — the only R0 mutation surface:
write-ahead `experiment_prepared` → atomic `AGENT.md` replace →
`experiment_applied`, outcome `promoted_within_tolerance`, both hashes
and `execution_claim: execution_unmeasured` recorded. A crash between the last
two is recovered from the prepare record.

**Promotion is not deployment.** It writes parameters into `AGENT.md`; the
agent still has to be launched, and that launch is where capital enters. A
config gate and a capital gate are different decisions, and collapsing them
would mean asking the operator about money at the moment they are being asked
about parameters.

### 2.6 The event stream

One agent's `data/experiments/{slug}.jsonl` reads, in order:

```
experiment_started               ┐
variant_evaluated                │ ← ONE batch, written only after the sweep
baseline_compared                ┘   succeeded (candidate vs incumbent,
                                     identical folds); a crashed sweep
                                     writes nothing
candidate_prepared                ← immutable snapshot; AGENT.md untouched
candidate_smoked                  ← zero-capital run launched (same call)
candidate_verified                ← smoke within tolerance of expectation
  │  (or candidate_rejected → params refuted, the next sweep
  │   excludes them)
experiment_prepared
experiment_applied                ← AGENT.md rewritten; refused without the
                                    candidate_verified + baseline_compared
                                    above (execution_claim:
                                    execution_unmeasured)

  … the agent is launched, trades, and the run ends …

execution_measured                ← measure: reconciled fills, read
                                    back against the spec that produced them.
                                    The only execution claim in the system,
                                    and post-promotion by construction
```

The other way an iteration ends, equally terminal: `experiment_abandoned`,
with the operator's reason (including "the objective itself needs revising" —
the revision happens on the agent spec, and the next `experiment_started`
records the new objective). Three further types exist only as history —
`experiment_suspended`, the `ask_resolved` mirror, and
`goal_revision_requested` lost their producers when the driver was deleted
(§8, 2026-07-26): suspension was a driver concept, and approval now lives
in the chat session. **Eleven types in production**,
each with exactly one producer.

---

## 3. The evidence model

This is the intellectual core; the pipeline is its consequence.

### 3.1 Why paper is not a venue simulator

The zero-capital paper book is useful for proving control-flow plumbing,
capability isolation, persistence, and state reconstruction. It is **not** a
credible source of venue execution truth. Synthetic fills are least reliable for
exactly the facts that matter: queue position, adverse selection, partial fills,
spread at submission, acknowledgement and cancellation races, venue latency, real
fee tiers, residual inventory after an interrupted run.

Building elaborate deterministic fee, slippage, and timing models would quietly
rebuild the backtest simulator against live ticks while leaving the most
important outputs assumption-driven. Only a real venue run observes that path.

So the loop does not try to manufacture execution evidence — it declines to
claim any. Every verdict it produces is labelled `execution_unmeasured`, and
that label survives promotion onto the `experiment_applied` event. The first
live run is where execution is measured, through the same reconciliation
accounting (`executors/performance.py`) every other Hagent surface uses.

### 3.2 Evidence classes

Every projected or observed record carries one:

| class | what it is |
| --- | --- |
| `manual_smoke` | an operator-supplied price, exercising control flow |
| `behavioral_state_projection` | a virtual position advanced from a recorded observation — no queue, no partials, no fees, no latency |
| `venue_reconciled` | a real venue fill, reconciled to zero open notional |

```python
EXECUTION_EVIDENCE_CLASSES = frozenset({VENUE_RECONCILED})

def is_execution_evidence(evidence_class: str) -> bool:
    return str(evidence_class) in EXECUTION_EVIDENCE_CLASSES
```

One entry. "Is this execution evidence?" is a set membership test, not a
judgment call at each call site — and adding a fourth class forces someone to
decide whether it belongs.

### 3.3 What each stage may claim

- **The evaluation**: `over these OOS folds, this config scored X against the
  declared objective, breached none of the declared risk limits, and beat the
  incumbent by Y — under this fill model, on this data era`. Not "this config
  is better": every clause in that sentence is load-bearing.
- **The smoke**: `within_tolerance`, or retryable
  `insufficient_evidence`, or `data_incomparable`, or `failed`. It carries
  `execution_claim: execution_unmeasured` on **every** path out, and that label
  rides through promotion onto `experiment_applied`.

Neither may claim: queue priority, partial-fill realism, venue latency,
measured slippage, real fees or funding, barrier execution quality, execution
profitability, or safe production scale.

### 3.4 Diagnoses

Recorded on the experiment so the next iteration starts smarter:

| diagnosis | means | fills needed |
| --- | --- | --- |
| `signal_drift` | replay ≠ what was submitted — the mechanical layer under test is not what traded | no |
| `no_signal_observed` | the tick ceiling expired before the strategy proposed anything | no |

`execution_gap` (the venue path ate the edge) and `infrastructure_gap`
(rejections, lost acks, stale state) are named in this doc as the diagnoses a
future venue reconciler will reach, and are deliberately **not** in the code:
nothing produces them today, and a constant with no producer is a forward
declaration pretending to be a mechanism. Measuring a live run (§3.5) says what
it realized; it does not say *why* that differs from the backtest, which is what
these two would claim.

### 3.5 Where execution evidence comes from

Not from this loop — which is the point of labelling every verdict
`execution_unmeasured`. It comes from the agent running, and the first live run
of a newly promoted config is the measurement.

`hagent measure <slug> <run>` is the step that reads that run's reconciled fills
back into the experiment log, as `execution_measured` against the spec hash that
produced them. It runs after promotion and gates nothing:

```
experiment_applied  (execution_claim: execution_unmeasured)
  → the agent runs, live, on the promoted config
  → hagent measure <slug> <run>
    → execution_measured  (execution_claim: execution_measured)
```

Three refusals keep a measurement from being manufactured: only
`venue_reconciled` records count (a set-membership test, so a paper run measures
nothing), a run with no fills writes no event at all, and fills whose spec no
`experiment_applied` wrote are left unattributed rather than filed against a
neighbouring experiment. This is the only producer of an execution claim in the
system, and the only place entitled to make one.

---

## 4. The substrate

### 4.1 Durable jobs — the task substrate

The long stages (a sweep over a wide space, a backtest batch, a smoke)
never block a tool call and never depend on the chat session surviving:
the MCP layer submits them over the control socket and the **backend**
runs them (`hagent/jobs.py`), returning `{job_id, status}` immediately.
`job_status(job_id)` polls the durable on-disk record — results survive
the session and backend restarts (default TTL 48h); a job that was
running when the backend died is marked `interrupted` and re-submitted.

One substrate, two doors (architecture §3.8): the `job_status` compat door
serves capability-less harnesses today; the `io.modelcontextprotocol/tasks`
protocol door plugs in over the SAME store when the mcp python-sdk ships
it. The compat door must never grow features the protocol door wouldn't
have.

**Approval is the chat session.** The operator's yes IS the
`apply_candidate` call — there is no separate durable-question store. The
experiment log is the cross-session resume point: reconnect → poll jobs →
read the log → continue. An unattended loop gets zero extra permissions —
without the operator's call, nothing mutates.

### 4.2 Lineage

```
data/experiments/{slug}.jsonl                    # append-only typed events
data/spec-versions/{slug}/{source_spec_hash}.md  # immutable rollback material
```

Each record carries `{iteration, parent_spec_hash, new_spec_hash, what_changed,
why, evidence, outcome, ask_id?}`. The DAG *exists* in the parent pointers;
nobody needs to materialize it. Anti-circling is "read the log before
proposing", receipts are "print the log", rollback is "take the parent hash,
restore that version".

**The log is only complete if no mutation can bypass it.** `apply_experiment` is
the single mutation surface; raw `AGENT.md` edits by the loop are prohibited. A
mutation path that bypasses the tool also bypasses the record.

Graph tooling (clone trees, visualization, cross-agent version mining) is
deliberately deferred: today every agent's history is a list with occasional
forks.

### 4.3 The state seam — `ctx.book`

`decide()` used to run against a flat live context — no executors, no positions —
while backtests supplied both. Any stateful strategy therefore behaved
differently live, and a post-hoc replay of one would have diverged and reported
false `signal_drift`.

One `Book` now reaches `decide()` identically in all three modes:

```python
@dataclass(frozen=True)
class Position:   instrument, side, notional_quote, entry_price
@dataclass(frozen=True)
class Executor:   id, type, instrument, side, notional_quote, limit_px, is_filled
@dataclass(frozen=True)
class Closed:     id, type, instrument, side, notional_quote, entry_price,
                  net_pnl_quote, close_type, close_ts
@dataclass(frozen=True)
class Book:
    net_pnl_quote, volume_quote
    positions: tuple[Position, ...]
    executors: tuple[Executor, ...]
    closed: tuple[Closed, ...]      # the most recent CLOSED_HISTORY round trips
    pnl_evidence_class: str
```

`closed` is what a stop-loss cooldown or a round-trip cap reads, and it carries
the two rules that let it mean one thing in three places. It is **bounded
identically everywhere** — a live agent has months of history and a fold has
what closed inside it, so an unbounded field would let a strategy read a past
that exists in only one mode. And it holds **round trips only**: a resting order
that expired, a paper cancel, a fill handed to the netting ledger, and a
detached position are all terminated without ever having traded. Counting them
would fire a cooldown on a position that never existed — and since requoting is
cancel-then-replace, a market maker would cool itself down on every tick it
worked correctly.

Three projections feed it: the **simulator** in a backtest, the **paper ledger**
in a smoke, the **executor runtime** live. Its fields are deliberately only those
that mean the same thing in all three — a strategy cannot accidentally depend on
a number that will not survive the trip.

`net_pnl_quote` is the exception that proves the rule: it is a simulator
computation, a projection, and a venue fact in the three modes, so
`pnl_evidence_class` labels which one is being read.

**It crosses to the routine as data, not a handle.** The MCP server holds the
capability, reads the book, and passes a serialized snapshot into the
capability-free worker. `RunContext` therefore keeps the rule it has always
had — structured inputs in, data out, never a handle: the routine is *handed*
state; it still cannot reach out for any.

**The book is frozen with the candles.** A replay that reconstructed an empty
book would reach a different decision and accuse a correct strategy of drift.
`test_perp_market_maker_strategy.py` pins this, and the guard is verified by
sabotage: breaking the freeze makes it fail.

#### The other half of the state seam — `ctx.memo`

`book` is state the engine owns. `memo` is the state it does not: a cached
indicator, a cooldown clock, a counter — whatever the strategy decides it needs
to remember. It survived for free in a backtest, where a run is one process and
one dict, and did not survive at all live, where every tick spawns a disposable
routine worker. A strategy tuned where its memo persisted therefore did
something different in production, and the gap grew with how much it leaned on
the memo.

It now crosses the same way `book` does — in as data before the call, back out
as data after — with the server that owns the run carrying it between ticks. Two
rules keep it from creating a worse problem than it solves:

- **Run-scoped.** A new run starts empty, exactly as a fold does. Carrying
  scratch across runs would make a live decision depend on a history no
  backtest can reproduce, which is the asymmetry this closes rather than one to
  add.
- **Frozen as it was READ.** Persisting the memo without freezing it would make
  every replay start empty, so the gate would report `signal_drift` against a
  strategy behaving perfectly — a worse failure than the one being fixed. And
  the copy frozen is taken *before* `decide()` runs, since `decide()` mutates it
  in place and freezing the result would record a decision's own consequence as
  its input.

The memo has to be JSON, and a value that is not raises at the freeze, naming
the key and its type. The alternative is a memo that silently stops persisting —
which is precisely the bug this replaces.

### 4.4 Recursion rings — what the loop may modify

Each ring needs stronger evidence than the last:

- **R0 — params** (built): optimizer output, gated walk-forward.
- **R1 — strategy code**: the loop revises `decide()` itself. **Hard
  precondition: hardened code execution.** See gaps.
- **R2 — playbook/prompt**: revise `AGENT.md` instructions — evidence: paired
  A/B paper runs.
- **R3 — shared skills**: changes affect every agent — evidence: a hagent-bench
  regression pass before merge.

The loop **may never modify**: the risk gate, executor state machines, the run
store, the experiment log, or bench goldens. Capital safety is not an evolvable
behavior. This is the substrate/evolvable boundary stated as a rule.

---

## 5. Beyond TA — making any agent improvable

Optimization is not limited to mechanical TA strategies. Every Hagent agent has
two layers: an upstream **judgment** producing signals (researched edge
estimates, a regime read) and a downstream **mechanical layer** turning signals
into money (thresholds, sizing, slot counts, spread multipliers, skew, requote
drift). R0 optimizes the mechanical layer for every class; the judgment layer is
R2 territory, not parameter search.

### 5.1 The contract

Two clauses, neither of which says "candles":

1. **Judgment terminates in structured decisions.** Each tick's signal-relevant
   output lands as a typed decision record, never a prose journal.
2. **Everything between decision and order is a named config param.** Mechanical
   constants hardcoded in routine bodies move into `PARAMS` so
   `apply_experiment` can reach them.

**Worked example.** `perp_market_maker` was converted this way: its quoting rule
moved from `AGENT.md` prose into `routines/perp_quote_signal.py:decide()`, with
every constant that was hardcoded in
`routines/market_analyzer.py` (fee floor, ATR fraction, regime → multiplier
table) now a named param in `default_config`.

The regime read had to be *re-expressed*, not ported: `market_analyzer`
classifies from multi-timeframe ADX/RSI plus the live L2 book, and `decide()` can
call no routine and touch no network. It recomputes regime from ATR and EMA
separation instead. That is a real modelling choice and the thing to argue about
when tuning that agent.

### 5.2 Which evidence engine judges a variant

Chosen by what is *reproducible*, not by signal type:

| what the history supports | engine | example |
| --- | --- | --- |
| signal recomputable from recorded series | S1 walk-forward — **built** | RSI / mean-reversion |
| judgment not recomputable, but its decisions and their outcomes are logged | **decision replay** — not built | `sports_contrarian`: which edge threshold and slot count maximized return over logged, resolved candidates |
| effect depends on whether a resting order filled | the sweep ranks on the simulator's declared fill rule (a limit fills when a candle **close** crosses it); **clone-and-compare A/B trials** settle it for real — not built | market-maker spread and skew |

The third row is a statement about *evidence strength*, not about inability to
rank, and it needs no data a candle window does not already carry. A market
maker sweeps like anything else; the ordering inherits the fill rule, which is
why the same params ultimately get settled by A/B trials rather than by the
sweep. What it must never do is read as an execution measurement — hence
`execution_unmeasured` all the way through promotion, and hence a separate
command (§3.5) for the one number that *is* one.

Decision replay gets a second signal free wherever positions resolve 0/1:
**calibration of the judgment itself** (predicted edge vs realized outcome).
Honest limit: replay answers only *downstream* counterfactuals — a different scan
config would have researched different candidates, and the log cannot answer
that.

### 5.3 Observation streams

**Observations are stored, and turned into backtestable data.** That is the
whole model, and it covers candles too — a candle window is a stream whose
provider happens to keep history. The store, the dedup, the coverage
accounting, and the reader are the same for every stream; only acquisition
differs (§2.1.1).

| observation | history served by the source? |
| --- | --- |
| candle window + funding | **yes** — backfill from the venue |
| loris funding / OI / volume / liquidations | **yes**, within the plan window (30d on Dev) |
| **the price of an entity you already named** | **yes** — Polymarket `/prices-history` (30d, minute); GeckoTerminal pool OHLCV |
| trending-token scan | **no** — GeckoTerminal serves *now* |
| prediction-market board | **no** — nothing serves last week's spread or liquidity |
| social attention for a ticker | **no** — search APIs are windowed |
| research judgment | **no** — it never existed outside the agent's reasoning |

For the bottom four the only way to get history is to start watching — and once
watching has run long enough, they are indistinguishable from the top two.

**The row in the middle is the one that was missed**, and it cuts through the
middle of two agents rather than between them. What no source serves is the
*board*: which markets existed, what they were quoted at, how deep they were —
the signal half. What every source serves is the *price of a named entity*: once
a recorded scan has told you the token id, its path is a fetch. Both
prediction-market agents and the memecoin agent therefore need to grow only half
of what this doc previously said they had to grow, which is what the next-steps
section acts on.

An observation is not yet a dataset, though: it needs **what happened next, for
every entity in it, not just the one the agent acted on**. Record only the token
you bought and you have a trade log — it can never say whether a *different*
selection rule would have done better.

> **The rule that makes it honest.** A resolver never skips an entity it cannot
> price. No pool, no route, no liquidity **is** the outcome (`rugged`), recorded
> as such. A memecoin fixture assembled today from tokens that still have
> fetchable history has silently excluded every token that went to zero — exactly
> the population that decides whether the strategy works. Such a backtest looks
> excellent and means nothing.

**Most of the mechanism already exists.** Durable routine schedules
(`store/schedules.json`, atomic writes, skip-no-backfill, disable-on-tombstone),
independent start/stop, disposable workers, and content-addressed snapshot
storage were all built. `Scheduler._run_routine` fired a routine and **discarded
the result** — that was the entire gap. *A collector is a scheduled routine whose
output is kept.*

Which makes the row shape the thing that matters, and the one thing that was
wrong: a collector's output stopped being a report the moment it became a
stream. Rows have to carry every number a consumer needs as a *number*, and the
identity the strategy will name as an *identity* — see §7.1, where a scan
recording `"Liquidity": "$1,234"` and dropping its token ids cost the agent both
its price path and its routability.

That makes it general for free: a GeckoTerminal scan, a Polymarket board, a
Twitter search for ticker mentions, commit counts on a repo — anything
expressible as a routine becomes a stream.

**Two layers, kept separate.** *Collection* runs a routine on a schedule and
appends its output to a stream, knowing nothing about entities or outcomes.
*Consumption* joins streams into a dataset. Outcome resolution is usually just
another collector ("price these mints", "resolve these markets"), so the second
layer is a join, not a subsystem.

**Decided:** cadence is the user's, set per schedule; collection starts and stops
independently of the agent; history accumulates for as long as it is left
running; the one-minute cron floor is accepted rather than adding interval
schedules.

**What this unlocks.** Once a stream exists, the agent it belongs to sweeps like
any other: the recorded snapshots and their resolved outcomes are what
`optimize.py` ranks over, exactly as candles are today. This is what makes
§2.1.1's rule — that every agent should have data to backtest against —
reachable rather than aspirational for the agents whose observations no API
keeps.

It also removes the last *required* argument the improve command takes. With
streams as the one input model, a fixture is a *view* the loop assembles from
the store, so `--fixture` joins `--strategy` in being derived rather than
passed; both survive as overrides, neither has to be supplied.

**`improve` labels thin data rather than refusing it** — with one arithmetic
exception. Above the fold-constructibility floor, coverage is reported *in the
verdict* and nothing is required as a precondition:

```json
{"outcome": "insufficient_evidence",
 "diagnosis": "thin_observation_history",
 "coverage": {"snapshots": 412, "span_days": 3.2, "resolved_frac": 0.81}}
```

Same move as `execution_unmeasured`: do not prevent the situation, label it so
nobody can read the result as more than it is.

Below that floor there is nothing to label. `walk_forward_folds` cannot split
three observations into blocks at all, so the honest answer is
`awaiting_observations` — a *status with the coverage attached*, not an error and
not a verdict, carrying the reason and the count still needed. Which is why the
count has to be the count of **usable** observations: reporting depth alone said
"ready" on 85 firings that priced nothing, and the sweep then returned zero round
trips, reading as a verdict about the strategy (§7.1).

**What is persisted** was an open question and is now answered: a
`RoutineResult`'s `table_data`, and nothing else. Rows are the structured half;
a stream reconstructed from prose is a stream nobody can replay a decision
against, so a routine that returns only text is refused rather than stored
lossily. **Still open**: resolution API cost against rate limits; retention vs
the immutability a cited stream needs; and fixture provenance (a stream-built
fixture is honest by construction, a hand-assembled one is not — provenance
should ride on `experiment_started`, and today that event carries the fixture
path but no coverage record).

Two risks this model introduces, both of the same family as the fill rule —
tolerable while declared, corrosive while silent. Both are now mechanized rather
than merely stated:

- **Backfilled is not observed.** A provider's history endpoint may serve
  revised or aggregated values that nobody could have seen live. Every appended
  observation carries `provenance: "observed"`, so a later backfilled source
  cannot be mistaken for something a strategy could have acted on.
- **A gap is not a span.** A collector stopped for two days leaves a hole. A
  walk-forward fold covering that hole is not the fold it claims to be, so a
  view spanning a gap must fail loud or report it — never interpolate. Cadence
  is declared per schedule, so `streams.coverage()` derives gaps from
  expected-versus-actual spacing and reports them on `StreamCoverage`.

---

## 6. Module map

| module | job |
| --- | --- |
| `cli/commands/measure.py` | `hagent measure` — the CLI half of execution evidence; the loop itself has no CLI |
| `improve.py` | the stages as plain functions — `run_sweep`, `stage_and_smoke`, `verify_candidate`, `apply_candidate` — one path over a candidate space of any cardinality; no driver |
| `mcp_servers/hagent/tools/improve.py` + `server.py` | the tool surface: `manage_observations`, `run_optimize`, `manage_experiments` — operator-only, sequenced by the chat session per the `improve-loop` skill |
| `backtest/optimize.py` (via `improve._default_optimize`) | walk-forward IS/OOS evaluation of a candidate space (one point or sixty), scored against the agent's objective and risk limits. In-process since 2026-07-27 — `optimizer_worker.py` is deleted |
| `backtest/data.py` + `series/` + `streams/` | the observation store: backfill, forward collection, coverage, and the fixture view assembled from them. Two directories, deliberately: a `series/` name round-trips through `slug_to_name`, which rewrites `agent__routine` as `agent:routine` and would hand `decide()` a key it never declared |
| `streams.py` + `observations.py` | what a collector kept, and what a strategy needs of it: derived requirements, coverage, and the assembly into a fixture path a worker can open alone |
| `backtest/quotes.py` | what one observation says about a traded entity when the fixture does not price it — the single declared `quotes(rows)` seam carrying price, spread and minimum |
| `backtest/venue.py` | everything a venue does to an order: the fee it charges, the minimum it refuses below, and the spread a taker crosses |
| `backtest/engine.py` + `simulate.py` | the candle loop and per-executor simulators |
| `backtest/signal.py` | the live half of the `decide()` seam — freezes each signal |
| `decisions.py` | frozen decision inputs, content-addressed; the evidence vocabulary |
| `memo.py` | strategy scratch that survives a tick — run-scoped, JSON or it raises |
| `execution_evidence.py` | the only producer of an execution claim: a finished live run's reconciled fills, read back against the config that produced them |
| `replay.py` | the gate: re-run `decide()`, compare exactly, return a verdict |
| `paper.py` | the zero-capital ledger the paper capability writes to — no venue authority |
| `executors/ops.py` | the executor-create boundary; the live `Book` projection |
| `experiments.py` | append-only lineage; `apply_experiment` is the *only* mutation surface |
| `asks.py` + `confirmation_bridge.py` | durable approvals that outlive the process |
| `agents/lifecycle.py` | candidate → run config; a candidate is paper-only, never live |
| `agents/engine.py` | ticks; emits `paper_decision`/`paper_intent`; `_terminate` is the one ending |
| `agents/scheduler.py` | agent + routine schedules (the future collector substrate) |

---

## 7. Status

| phase | contents | status |
| --- | --- | --- |
| S0 | `objective:` schema, engine evaluator, `objective_outcome` in runs | **DONE** |
| S1 | sweep + walk-forward + overfit gate + feasibility verdict | **DONE**, then re-scoped — the global gate becomes the agent's own objective + risk limits |
| S2a | intake: thesis block, objective negotiation, clarify | **DONE** |
| S2b-lite | loris adapter + registry + recorder cron; fixture `series/` | **DONE** |
| S3a | `hagent improve` v1: experiment log, `apply_experiment`, ask queue, paper mode | **DONE** |
| S3b | zero-capital executor: run-scoped capability, durable virtual ledger | **DONE**, then re-scoped — the virtual book is a *projection*, never execution evidence |
| S3c | behavioral gate | **DONE** |
| — | the `ctx.book` state seam | **DONE** |
| — | operator-proposed candidates, so a sweep is not required to enter the loop | **DONE** (as `propose()`; folds into the one path, §2.1) |
| — | baseline comparison in both flows; micro-capital removed, one approval | **DONE** |
| — | one candidate space replacing Flow A/B; objective+risk-limit scoring | **DONE** |
| — | engine-forwarding: `default_config` reaches the routine at call time | **DONE** |
| — | a closed iteration no longer latches, so an agent can be improved more than once | **DONE** |
| — | data resolution: the requirement is derived and candles are acquired; `--fixture` is an override | **DONE** |
| S2b (rest) | further providers (coingecko, databento, …) | on demand |
| — | observation streams: a collector is a scheduled routine whose output is kept | **DONE** (collection) |
| — | stream → fixture assembly; per-entity price paths; `position_pred` simulated | **DONE** (§7.1) |
| — | venue minimums and the spread, through the same `quotes(rows)` seam | **DONE** |
| — | closed round trips in the `Book`; `ctx.memo` persisted and frozen | **DONE** |
| — | execution evidence read back: `hagent measure` writes `execution_measured` | **DONE** — a measurement, never a gate |
| — | simplification pass: ranking cache reverted, one seam, one venue module | **DONE** (§8) |
| — | backfill collector: one price-path fetcher closing gaps 3 and 4 | **not built** — the next step, and now known to be fetchable |
| — | `execution_gap` attribution: needs the book AT SUBMISSION, which nothing captures | **not built** (gap 1) |
| — | subprocess containment for `replay.load_decide` AND the sweep; the R1 precondition | **not built** (gap 2) — and the sweep's containment was **deleted** 2026-07-27, so R1 reinstates both rather than one |
| — | decision replay engine | **not built** (§5.2) |
| S4 | auto-generated goal instances; grading the improvement system itself | after a loop exists to measure |

**1100+ tests pass. No capital has ever been spent** — nothing in the loop
touches a venue, by construction. `hagent measure` reads a venue's own record of
what a *separately launched* live run did; it still spends nothing itself.

**Where the loop actually stands.** Every stage is built and every stage has run:
a sweep ranks candidates against the agent's own objective and risk limits, a
baseline comparison scores the winner against the incumbent over identical folds,
a zero-capital smoke verifies within tolerance, one approval promotes, and
`hagent measure` reads a live run's reconciled fills back against the config that
produced them. What has *not* happened is the part only time supplies:
live runs measured back as `execution_measured`, and enough collected
forward depth to answer most agents' horizons. Live standings — lineage,
promotions, collector freshness, pending asks — are read from
`data/experiments/` and `hagent doctor`, never from this doc.

> **Read `data/streams/`, not `data/observations/<slug>__<routine>/streams/`.**
> The first is where a collector writes. The second is the *materialized fixture
> view* — a snapshot `materialize_streams` assembles on demand and does not keep
> current — so it lags the live record by however long it has been since the last
> assembly, and an agent whose fixture has never been assembled has no directory
> there at all while collecting normally. Counting the view rather than the
> record understates every stream and reports a working collector as a dead one.

The machinery is ahead of the evidence, which is the right way round, and worth
stating plainly rather than implying by omission. It is also why the ranking
cache was removed: optimizing a branch with zero recorded traversals is
optimizing a guess.

### The live-run record

The loop's first end-to-end run against live data found **twelve defects**
that 921 tests had not — almost every one in the seam between components
rather than inside one, and several lying about themselves (the symptom
pointed at a different subsystem than the cause). The full record, with
the reusable "why tests missed it" analysis per defect, is
[notes/first-live-run-defects.md](notes/first-live-run-defects.md); the
subsequent audit of the loop against its own live evidence, and the laps
that followed, are
[notes/improvement-system-review.md](notes/improvement-system-review.md).
The standing lesson from both: a fix that has never been observed working
is a hypothesis, and a component that consumes an external format needs at
least one test built from a captured real payload.

### 7.1 Extending the loop past one instrument

The other three agents could not be swept at all, and the reason was one missing
idea rather than three missing features. A **scan-driven** strategy picks a
different entity every tick — a memecoin, a fixture, a leg — so the fixture's
candles are not its price data. The stream that surfaced the entity is.

Until that was true, the engine handed **every** executor the fixture's candles
regardless of what its config named. That is worse than the `NotImplementedError`
`position_pred` got: a Solana memecoin position took ETH's returns, silently, in
the same shape a right answer has.

- **`quotes.py`** — a strategy declares
  `quotes(rows) -> {instrument: {price, spread, min_notional_quote}}`, whose
  keys are the same strings its configs name. Matching on the raw config
  field rather than a normalized `instrument_id()` is deliberate: the strategy
  writes both sides, so raw matching is exact, whereas normalizing one side and
  not the other fails by mispricing instead of raising.
- **Forward-fill, never interpolate, never back-fill.** An observed price holds
  until the next observation replaces it; ticks before an entity's first
  observation stay NaN. A window that starts on a NaN is refused, so an executor
  cannot enter at a price recorded later.
- **`position_pred` is long in the token it holds**, matching the live adapter's
  `_pred_net_pnl`: betting No means holding the No token, not short-selling Yes.
  Flipping the sign against a Yes price would be wrong twice over, since
  `(1-p₁)/(1-p₀)` is not `-(p₁/p₀)`. `resolve_win_price`/`resolve_loss_price`
  settle ahead of the SL/TP ladder, as `_resolve_barrier` is checked ahead of it
  live, and a settled outcome counts as a round trip — the most completed a round
  trip gets, since the question it was about was answered.
- **Streams load as `Fixture.series` under their exact names**, in `streams/`
  and pointedly not `series/`, whose slug round-trip rewrites `agent__routine`
  as `agent:routine` and would hand `decide()` a key it never declared. A
  stream-only strategy gets an **observed clock**: the firing times, with NaN
  OHLC, because there is no global price and NaN in a report reads like one.

Three things this exposed, the first two of the session's recurring kind — a
count that says "you have data" when you do not:

- **A collector recording display strings.** `scan_idiosyncratic_sports_24h`
  wrote `"Outcomes": "Yes: 43.0%"` and `"Liquidity": "$1,234"`, so the entry
  signal carried regexes to un-format numbers it had just formatted — and the
  token ids, the only routable identity Polymarket has, were dropped entirely.
  It therefore named the *condition id* as its instrument: the market, which has
  two prices, so a position tagged with one is a position nothing can follow.
- **Depth is not usability.** All three streams were past the fold floor at 85+
  firings and every sweep returned zero round trips, which reads as "the
  strategy does not trade". `_priced_shortfall` counts the observations that
  price something the strategy trades, and separates rows with no price field
  (re-grow; that history cannot be repaired) from a stream of nothing but
  empties — a *configuration* answer, and the distinction paid for itself
  immediately: the agent then called `prop_bet_arbitrageur` had recorded 85
  empty boards because it was pointed at a football match that finished a week
  earlier, and would have gone on doing so forever. No amount of waiting fixes
  that, and only the second reading says so. It is now
  `midterms_arbitrageur`, pointed at an election that resolves 2026-11-03.
- **A sibling import that only fails live.** An agent-local routine is loaded
  under a synthetic module name (`agent_routine_<slug>_<stem>`), so it is never
  importable as `routines.<stem>` — and both prediction-market entry signals
  imported their own scan that way. `decide()` is pure and never touches it, so
  every test passed while the live half raised `ModuleNotFoundError` on the
  first real call. `sports_contrarian` had been broken this way since it was
  written and nothing had noticed. `routines/base.py:load_sibling` resolves by
  path instead, and a static test walks every agent-local routine so the whole
  class stays visible rather than this one instance being patched. Same shape as
  the ACP output defect above: the only untested path was the one production
  uses.

**Where the four agents stand.** Four of the five agents declare a strategy
routine and so are improvement targets at all (`hb_perp_market_maker` declares
none, and is not one). All four enter the loop and are handled correctly.
`perp_market_maker` sweeps on 2050 real candles to 592 OOS round trips with the
gate passing. The other three report exactly why they are waiting, and the wait
is data time, not a missing subsystem: the row-shape fixes mean their usable
history starts now.

The two prediction-market agents wait on different clocks, and the difference is
worth stating because only one of them is short. A sweep needs a *price path*,
which accrues in hours — so both become rankable within a day of collecting.
A settled round trip needs the market to resolve, which for a sports fixture is
days and for the midterms is 2026-11-03. Until then `midterms_arbitrageur` can
be ranked on mark-to-market movement and never on a realized outcome, which is
the honest reading of a 4%/100d objective on a basket that pays $1 in November.

### Known gaps that remain

**1 — `execution_gap` is still not attributable.** `execution_measured` now says
what a live run realized; it cannot say *why* it differs from the backtest.
Splitting that into slippage, adverse selection, and timing needs the
contemporaneous bid/ask **at submission**, and nothing persists it. Note what
is and is not available: for a stream-driven agent the board at *decision*
time is already frozen into the decision inputs, so decision-time quote versus
realized fill is computable — but that number conflates the drift between
deciding and submitting with execution quality itself, which is the one thing
the diagnosis is supposed to separate. Capturing the book at submission means
a venue call on the money path, so it is a decision about latency, not a
missing function.

**2 — Strategy code executes unsandboxed in two places** — the optimizer worker (a
subprocess with crash/timeout containment) and `replay.py:load_decide`, which
`exec_module`s the strategy in the *main* process with no isolation at all.
Containment is not isolation, and moving replay into a subprocess would buy
the former while leaving the latter exactly where it is. Both are the R1
precondition; R0 accepts only trusted operator code, and that is the reason
R1 is not open rather than a promise about a future sandbox.

**3 — An observed price path has no intrabar information.** A stream records one
price per firing, so high = low = close and a stop-loss triggers on the
observed price rather than on a wick nobody recorded. Barriers also trip at
the first tick at-or-after the observation that moved the price — a real lag,
and the honest one, since interpolating would invent a path that reaches a
stop before the evidence says it did. This one is not code: it is what the
data is, and the only fix is to record more often.

**4 — Outcome resolution is a collector nobody has written** (§5.3). For a
probability venue the price path *is* the outcome — a token settling at ~1 or
~0 is the answer, which is why `resolve_win_price`/`resolve_loss_price`
terminate a simulated pred position, and why the spread is not charged there.
For anything that is not self-pricing, what happened *next to every entity in
a scan* still needs its own collector, with the no-skipped-entity rule
enforced.

**5 — Gas is still not modelled.** Excluded by operator decision; recorded so
it is not rediscovered as news. A few cents per fill, not proportional to
notional, and on a $10 minimum order it is a real fraction of the trade. The
spread was worth modelling because it is recorded per market and scales with
size; a gas estimate would be a constant nobody measured, which is the kind of
model §3 exists to refuse.

### Next steps — what to do about the gaps that remain

> **A correction that reorders all of this.** Two of the five gaps above rested
> on a claim that is false — *"Polymarket books are not archived, so this stream
> is the only way this agent ever gets a backtest — it has to be grown, not
> fetched"* — which this doc and both prediction-market agents' docstrings
> repeated. **Corrected in all three, 2026-07-26.**
>
> `clob.polymarket.com/prices-history` serves **30 days at minute fidelity**:
> 4,307 points spanning exactly 30.0 days for a live midterms leg, checked
> 2026-07-26. GeckoTerminal serves per-pool OHLCV with real highs and lows
> (`/networks/solana/pools/{pool}/ohlcv/minute`).
>
> Which is §2.1.1's own decomposition, sharper than it was written:
>
> | half | what it is | acquisition |
> | --- | --- | --- |
> | **signal** — what `decide()` reads | which legs exist, spread, liquidity, a scan's ranking | must be **grown**: no API serves "what was trending last Tuesday" |
> | **executor** — a price path per instrument traded | that token's price over the hold | **backfillable**, once you know which entity to ask about |
>
> The signal half is what is perishable. The executor half — which is all that
> gaps 3 and 4 are about — is fetchable for both venues today.
>
> **Two confirmed caveats and one unresolved.** The window is 30 days rolling.
> Three long-closed markets returned zero points while gamma still reported
> their `outcomePrices`. A recently-closed test could not be constructed, so
> *"resolution deletes the path"* and *"it aged out of the window"* remain
> indistinguishable — but the operational rule is the same under either:
> **the path is perishable, the outcome is durable.** Harvest within 30 days of
> the trading you care about; never count on it after a market closes.

**1 — One backfill collector, closing gaps 3 and 4 together.** They are the same
work. A resolver answering *"what happened next to every entity this scan
surfaced"* is a price-path fetcher, and a price-path fetcher that refuses to skip
is a resolver.

```
resolve_scanned_entities     reads: the entity set from the stream
  → per entity, fetch a path  Polymarket /prices-history · GeckoTerminal OHLCV
  → no path? that IS the      no pool -> rugged; closed -> gamma outcomePrices
    outcome
  → never skip an entity      the §5.3 rule, enforced in code rather than stated
```

The lookahead rule is the whole design, and it is already enforceable: a
backfilled path is legitimate only from the tick its entity was first
*recorded*. `quote_frames` leaves NaN before an entity's first observation and the
engine refuses a window that starts on one — so clamping each backfilled path to
its first recorded observation makes this correct by construction rather than by
discipline. The universe stays grown; only the prices are fetched.

What it buys: real wicks, so gap 3 dissolves — a stop checks a low that actually
traded. The three stream agents become backtestable *now*, on ~30 days of minute
data, instead of accumulating firings one interval at a time. And survivorship is
handled properly, since a 404 is `rugged` recorded as an outcome — exactly the
population that decides whether a memecoin thesis works.

It is the largest of the three and the only one with an expiry date: every day
it is not running is a day of resolved fixtures whose paths have aged out. Its
first commit should correct the "grown, not fetched" claim in
`contrarian_entry_signal.py` and `basket_entry_signal.py`, which currently
instruct every future prediction-market agent to wait for data it could fetch.

**2 — `execution_gap`: harvest the fill first, touch the money path only if that
is not enough.** Not the book snapshot first. Hyperliquid's own fill record
already carries most of the decomposition at zero marginal cost, because the
reconciler fetches it anyway: fill price, size, fee, and `crossed` (the taker
flag).

- *Step one, free.* Intended price versus realized fill is `slippage_quote`;
  `crossed=true` on an order intended as maker is adverse selection with a name.
  Two of the three causes, from data already in hand.
- *Step two, only if the residual is still unexplained.* Capture the book at
  submission. The latency question is narrower than §7 states: `mark_price()`
  already calls `hl.mid_price()` on the create path, so a **mid** at submission
  is nearly free and only the **width** needs a separate `l2Book` call.

Stop after step one and look at the residual. Naming a diagnosis that cannot yet
be defended is the failure §3 exists to prevent.

**3 — Sandboxing: do not build one. Make purity statically checkable instead.**
The threat model in §7 is mis-set. R1's risk is not malicious code — nobody
adversarial writes it — it is a model emitting something that breaks
determinism: a network call, a file read, a clock, an unbounded loop. A general
sandbox answers untrusted code; this is unpredictable-but-not-hostile code, and
the proportionate control is different.

And `decide()` is **already required to be pure**, which is exactly the property
an AST walk can check. The sandbox and the existing contract are the same
problem:

```
hagent/strategy_guard.py    reject: imports outside an allowlist, open/eval/exec,
                            dunder attribute access, any I/O symbol
                            -> the R1 admission test, and a real check for R0 today
```

It has value before R1 ever opens: nothing currently stops a strategy routine
reaching for the network, which would silently make replay non-deterministic and
surface as a false `signal_drift`. ~~Pair it with moving `replay.load_decide`
into the existing worker subprocess~~ — **there is no longer a worker subprocess
to move it into.** The optimizer's was deleted on 2026-07-27 (review doc §10):
at R0 it scrubbed credentials the operator already holds and contained crashes
in code they wrote themselves, while its serialization seam produced four
defects. Containment now has to be *built* for R1, not extended to a second
caller.

Then say plainly what the bar is: **R1's precondition is a validated purity
contract plus subprocess containment, not a sandbox.** That is honest and
reachable. "Waiting for a sandbox" is a promise that never comes due — and it
is now a thing to build rather than a thing to reuse, which is the price paid
for R0 simplicity and should be counted as such when R1 is costed.

**Not worth doing:** raising collection cadence to fight gap 3. It is the
expensive way to get what a backfill gives properly, and it still would not
produce a wick.

## 8. Decisions of record

Things that were built and then removed, kept here so they are not rebuilt.

**The driver (2026-07-26).** `ImprovementDriver` — `_resume` + `advance`, a
resumable state machine reconstructing phase from the event log, polling a
smoke across CLI invocations, and re-deriving where to go next — deleted,
along with the `hagent improve` command and `wake_on.py` (a resume queue for
a worker that never existed). The stages became plain functions in
`improve.py` exposed as three operator-only MCP tools (`manage_observations`,
`run_optimize`, `manage_experiments`); the sequencing moved to the chat
session with the `improve-loop` skill as the playbook. Rationale, from the
live review ([notes/improvement-system-review.md](notes/improvement-system-review.md) §4): of the 13 known defects,
four were pure orchestration and zero were in fold construction or replay
comparison; the state machine's justifying capability — unattended multi-day
resumability — had zero traversals; and `_resume` re-implemented what every
other Hagent subsystem does natively (the harness model reads state through
typed tools and decides the next call). Two things were strengthened in the
same change, because deleting the sequencer meant the sequencer could no
longer be trusted to enforce anything: `run_sweep` writes
`experiment_started` + `variant_evaluated` + `baseline_compared` as **one
batch after the sweep succeeds** (a crashed sweep writes nothing — the
dangling-iteration defect became unrepresentable), and
`apply_experiment` itself now refuses without a `candidate_verified` for the
exact rendered bytes **and** a `baseline_compared` for the experiment (both
gates live at the mutation surface; previously the verified-check lived in
the driver). Three event types lost their producers — `experiment_suspended`,
`ask_resolved` (the experiment-log mirror), and `goal_revision_requested` —
because suspension was a driver concept; existing logs keep them as history.
What was given up, deliberately: the one-command UX and unattended cron
improvement (zero usage; approval lives in the chat session — the operator's
approvals/questions when the operator steps away).

**The optimizer worker subprocess (2026-07-27).** `optimizer_worker.py` — a
child process wrapping `optimize()` with a heartbeat, resource limits, and a
dict-serialization boundary — deleted; `improve._default_optimize` calls
`optimize()` in-process, verified numerically against the old path on
identical inputs. At R0 the worker scrubbed credentials the operator already
holds and contained crashes in code they wrote themselves, while its
serialization seam produced four defects of its own (two field-drop bugs, a
fixed misfit timeout, a caller/child version-skew crash). What was given up,
deliberately: crash containment and the watchdog (a hung sweep now hangs the
tool call; SIGALRM cannot arm off the main thread), and R1 must now *build*
containment rather than extend it (§7 next steps). Record:
[notes/improvement-system-review.md](notes/improvement-system-review.md) §10.3.

**The ranking cache.** Reverted whole. It was correct — a sweep is a
deterministic function of code, data, space, limits and seed — but it cost 261
lines, a new event type, and a fixture content-hash defending against a
staleness risk *it introduced*, to skip one re-sweep on a branch
(`candidate_rejected`) that had fired zero times in every experiment log.
Re-running a deterministic function is not a defect, and being on a gaps list
is not the same as being a problem.

**Paper's cost model.** `PaperExecutionModel` — fee, slippage, and latency
terms — deleted. A more persuasive synthetic fill only makes an unmeasured
execution path *look* measured. The one behavior worth keeping became a rule
rather than a model: a pending entry fills only on an observation **strictly
later** than the one that created it (filling on the decision's own observation
would let a strategy trade on the bar it is reading).

**`calibration.py` and `regimes.py`.** A duration floor, a sample floor, regime
coverage against a preregistered classifier, and fixed-horizon mark-outs. All
graded whether an edge *holds across conditions* — a performance question, and
the baseline comparison is where performance is answered. Tolerance verification is a
property of
comparison against a recorded expectation and gains nothing from three days of data or a
volatile-regime sample; the 3-day floor put a 72-hour minimum on every iteration
for a check that resolves in minutes. The mark-out reference was never produced
automatically, so `strategy_degradation` was unreachable for its whole life.

**`evidence.py` as a module.** Twelve constants aliasing strings to their own
uppercased names. Nine were used in exactly *one* production module — a constant
read in one file prevents no drift between files, which was the module's entire
justification. Three were worse than the literal because the name did not match
the value (`INVALID = "data_incomparable"`), and `FAILED` collided with the
executor status of that name in fifteen other modules. What survived is a
*policy* rather than an alias: the evidence-class ladder, the set that partitions
it, and the one verdict three modules must spell the same way — now in
`decisions.py`, because what a decision was and what may be claimed about it are
always read together.

**Paper as a stage.** It became an acceptance condition on staging. The
`paper_started`/`paper_completed`/`paper_calibrated` trio collapsed to
`candidate_smoked` → `candidate_verified` | `candidate_rejected`;
`record_paper_started` and the CLI's `--launch-paper` toggle are gone. The state
machine had been split across the driver and the CLI, which is why it needed the
toggle at all.

**The optimizer as a mandatory stage.** Demoted to one candidate source among
two. The gate chain has no opinion about where a candidate came from, so
requiring a search meant an operator with a specific hypothesis had to launder
it through a sweep — and an agent whose recorded history had not accumulated
yet could not enter the loop at all.

**A free-form `Other` field on the `Book`.** Declined. Everything `decide()`
reads must be frozen and rehydrated; a free-form dict can hold
non-JSON-serializable or non-deterministic content and would silently break
replay. It is also, by definition, the place where meaning differs per agent —
which defeats the point of one shape for every agent.

**The micro-capital trial.** Propose → approve → arm (one-use nonce) → launch →
reconcile, with a server-derived envelope enforced at the executor-create
boundary. Deleted whole, along with `Capability.micro_envelope`,
`close_on_any_end`, and the `hagent micro` command group.

It was doing two jobs. As a **capital gate** it duplicated the launch approval:
promotion writes parameters into `AGENT.md` and spends nothing, so gating it on
a real-money run put the money decision at the wrong moment. As **evidence
collection** it was real and valuable — it was the only producer of
`venue_reconciled` — but that is a measurement, not a gate, and blocking every
promotion on it meant no config could improve without an attended trading
session first.

What replaced it as the *unattended* discriminator is the baseline comparison,
which is what the loop was missing: the sweep's own checks and the feasibility
verdict are both absolute, so a candidate could be swept, deemed feasible,
smoked and promoted while being **worse than the config it replaced**.

What is not replaced is the execution evidence. The honest consequence is stated
rather than papered over: everything this loop promotes carries
`execution_claim: execution_unmeasured`, and closing that is post-promotion work
(§7), not a gate. For an agent whose edge *is* execution — a market maker's
queue position and adverse selection — the promoted config's ranking inherits
the fill model's assumptions and nothing here checks them against a venue.

**Flow A and Flow B as separate flows.** A sweep path and an operator-proposal
path, sharing a tail but not a head. Collapsed once the observation held: **a
candidate source is always a parameter space**, and one point is a space of
cardinality one. `--params` scalars, `--params` lists, and the declared
`PARAM_SPACE` are the same input at different cardinalities.

The fork was not merely redundant, it was dishonest: `propose()` never checked
`gate_passed`, so an operator-proposed config skipped a check a swept one faced
— while the doc claimed "everything the candidate has to survive is unchanged."
Collapsing made the claim true. It also deleted `evaluate_fn`, the worker's
two-param-set `evaluate` mode, and `propose()` itself.

**The global overfit gate.** `GateThresholds` — a 30-round-trip floor, a 50%
OOS/IS return ratio, a 2× OOS/IS drawdown ratio — applied identically to every
agent. Replaced by the two things `AGENT.md` already declares: the `objective`
ranks candidates, and `risk_limits` disqualifies them. A per-agent authored
standard beats a global table nobody chose for this agent.

Kept from it: the round-trip floor, renamed to an evidence floor because that is
what it is. It survives for a structural reason, not a quality one — ranking by
score across many candidates systematically selects for thin samples, since the
maximum of N noisy estimates is usually the noisiest. That failure cannot be
repaired at the approval, because by then the better-sampled candidates are
gone. Sample size is orthogonal to magnitude, so no score can express it.

Explicitly NOT dropped: **the walk-forward IS/OOS split**. The gate was derived
checks layered on the split; the split itself is the foundation and stays. Only
OOS is ever reported as an expectation.

**Fixtures as recorded artifacts.** A directory you `record` once and pass by
`--fixture`. Becoming a *view* the loop assembles from the observation store,
because the split between "candles, which you fetch" and "streams, which you
collect" was never a real distinction — a candle window is a stream whose
provider happens to keep history. One store, two acquisition modes, and the
difference vanishes once rows are in. This removes the last argument `hagent
improve` *requires*; `--fixture` survives as a what-if override.
