---
name: improve-loop
description: "Drive one auditable R0 improvement iteration of a trading agent — evaluate a candidate space walk-forward, stage and smoke the winner, verify behavioral parity, and promote on the operator's approval. Use when the user asks to improve, tune, sweep, or optimize an agent's strategy parameters, or to check where an improvement experiment stands."
compatibility: "Requires the Hagent MCP server (run_optimize, manage_experiments, job_status) and `hagent serve` running for the durable jobs"
metadata: {"hagent-source": "builtin", "hagent-created": "2026-07-26"}
---

# The improvement loop, sequenced from chat

## Operating rule

Operate Hagent only through the connected MCP tools — never by editing
files under `agents/` or `data/` directly. The experiment log is
append-only and AGENT.md is rewritten only by `manage_experiments`'s
`apply`; a hand edit breaks the spec-hash lineage the whole loop exists to
keep honest.

You are the orchestrator. The verdicts are deterministic — fold construction,
replay parity, exact-hash apply — and the two gates are enforced at the
mutation surface (`apply` refuses without a `candidate_verified` for the exact
spec bytes and a `baseline_compared` for the experiment). You cannot skip a
gate; you can only fail to reach the end. So sequence freely, report honestly,
and let the tools refuse.

Ground rules:

- **Never edit AGENT.md directly.** `manage_experiments(action="apply")` is
  the only mutation, and only after the operator approves in so many words.
- **A crashed stage writes nothing.** `run_optimize` lands its whole outcome
  on the experiment log as one batch after the sweep succeeds; an error
  surfaces to you instead of dangling on the log. Report it and retry or
  investigate — never paper over it.
- **Refuted params stay refuted.** A rejected candidate's params are excluded
  from later selection automatically; do not re-propose them.
- **Backtest scores say nothing about live fills.** Expectations come from
  `hbot backtest` and the smoke is a paper run — say so when reporting.

## The lap

1. **Where does the loop stand?**
   `manage_experiments(action="status", agent_slug=...)` — experiments
   newest-first, each with its event trail and phase, plus pending asks.
   An experiment whose last event is `candidate_smoked` wants a `verify`;
   one with `candidate_verified` wants the operator's promote/abandon answer;
   `baseline_compared` with no `candidate_prepared` wants a `stage`.

2. **Evaluate.**
   Every candidate is a controller config for the agent's RUNNING bot.
   `run_optimize(agent_slug=..., params={...}, why=..., windows=[{"start":
   ..., "end": ...}, ...])` evaluates the space via `hbot backtest --json`
   over the walk-forward windows (returns {job_id} — poll `job_status`).
   Read the result:
   - `selected_params` + `baseline_delta` → a novel eligible candidate beat
     (or measurably didn't beat) the incumbent on identical windows. Report
     the delta, then step 3.
   - `feasibility: "infeasible"` with no selection → no config in the space
     supports the agent's own objective. Tell the operator plainly; the
     honest moves are revising the objective (`update_agent`) or
     `manage_experiments(action="abandon", why=...)`. If they're not around,
     park it: `manage_asks(action="create", kind="question",
     request_key="{experiment_id}:feasibility", ...)`.

3. **Stage and smoke — one step.**
   `manage_experiments(action="stage", experiment_id=..., params=<selected_params>,
   why=...)` archives the immutable candidate and runs its zero-capital
   smoke — `hbot start --paper` in a scratch prefix (a durable job; poll
   `job_status`).

4. **Verify.**
   `manage_experiments(action="verify", experiment_id=...)` once the smoke
   job finishes.
   - `candidate_verified` → both gates are now behind you; step 5.
   - `candidate_rejected` → the params are refuted with a diagnosis on the
     log. Re-run step 2; selection will pick the next-best config.

5. **The one approval.**
   Put the `approval_summary` to the operator: the delta vs the running
   config and the smoke evidence. If they are
   not present, park a durable ask (`manage_asks`, kind="approval",
   options=["promote","abandon"], request_key="{experiment_id}:promotion")
   and stop — fail closed, never proceed on silence.

6. **Apply.**
   On an explicit promote: `manage_experiments(action="apply",
   experiment_id=..., ask_id=<if one exists>)`. AGENT.md is rewritten, both
   versions archived, and the change rolls onto the RUNNING bot
   (update_bot_config for live-applying fields, else stop + fresh deploy).
   On abandon: `action="abandon"` with the reason. Live performance is read
   on demand afterwards (`hagent performance`, `bot_status`).

## What can go wrong, and what it means

- `run_optimize` CONFIG_ERROR from `hbot backtest` — the engine cannot model
  this controller config; the expectation falls back to a short evaluation
  run, recorded as such.
- `stage` error "no baseline comparison" — you skipped step 2, or the sweep
  selected nothing; there is no delta to justify a smoke.
- `apply` error "requires a candidate_verified / baseline_compared" — the
  gates working as designed. Walk the missing stage; do not look for another
  way to write the spec.
- "direct-policy candidates are retired" — every candidate is a controller
  config; re-shape the request as bot-config params.
