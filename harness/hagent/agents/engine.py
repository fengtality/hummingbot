"""TickEngine -- scheduler for autonomous trading agents.

One TickEngine instance per running agent run. It no longer owns an
execution stack (refactor-02): each tick is pre-flight → ``run_agent`` →
RunStore write-back. What lives here is the loop/pause/max_ticks logic, the
``_engines`` registry entry, directive injection, the risk pre-flight, the
per-tick event emission, and the shutdown escalation hook.

All operational history is RunStore events (§7.1) — the engine emits
``run_started``/``tick_started``/``tool_call``/``tick_completed``/
``state_snapshot``/``context_changed``/``directive``/``error``/``run_ended``
on the run's append-only stream; markdown views are generated (``journal.md``
per tick by the engine + the run's ``prompt.md`` once by run_agent + on-demand
exports — never parsed back). ``tick_started`` carries the per-tick prompt
suffix + a sha256 of the full assembled prompt; the frozen prefix lives in
``prompt.md``.

Each tick:
1. Pre-compute the run's book (open positions from the ledger)
2. Fold run context from the event stream (state + recent decisions)
3. Risk pre-flight (soft block / hard kill-switch)
4. Build prompt with agent spec + data + risk state
5. run_agent under a risk_gate policy (fresh client, clean context window)
6. Emit tick_completed + state_snapshot
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .agent import Agent
from .learnings import read_learnings
from .projections import RunMetricsTracker
from .prompts import build_run_prompt_prefix, build_tick_prompt_suffix
from .risk import RiskEngine, RiskLimits, risk_gate
from .run import run_agent
from .runstore import get_run_store

log = logging.getLogger(__name__)

#: Back-to-back tick failures before a run gives up. Long enough to ride out a
#: transient (a busy ACP bridge missing one `session/new`, which is what
#: surfaced this), short enough that a genuinely broken run reports instead of
#: spinning. A failed tick does not increment the tick count, so without this
#: max_ticks is a budget of successes that a broken run never spends.
MAX_CONSECUTIVE_TICK_ERRORS = 5


def _tool_call_failed(tool_call: dict) -> bool:
    if tool_call.get("status") == "failed":
        return True
    output = tool_call.get("output")
    if isinstance(output, dict):
        return bool(output.get("error"))
    if not isinstance(output, str):
        return False
    try:
        parsed = json.loads(output)
    except (TypeError, ValueError):
        # ACP bridges may wrap tool output in text instead of returning the
        # decoded MCP object. Preserve the existing bounded fallback.
        return '"error"' in output[:200]
    return isinstance(parsed, dict) and bool(parsed.get("error"))


#: The mutating trading tools (§ phase 2): a strategy expresses intent as
#: direct orders through these — no framework between intent and venue.
TRADING_TOOLS = ("place_order", "cancel_order", "swap")


def trading_tool_name(tool_call: dict) -> str | None:
    """The short trading-tool name of a call, or None for non-trading calls."""
    name = str(tool_call.get("name") or tool_call.get("title") or "")
    for short in TRADING_TOOLS:
        if name.endswith(short):
            return short
    return None


def paper_intent_payload(tool_call: dict, tick: int) -> dict | None:
    """Return the machine-readable order intent represented by a tool call.

    Paper runs use the normal decision and risk path, but the MCP server
    routes place/cancel/swap to the durable zero-capital projection carrying
    no venue authority. This compact projection supplements the full ledger
    event and is what the behavioral gate's agent-fidelity check compares
    against.
    """
    short = trading_tool_name(tool_call)
    if short is None:
        return None
    data = tool_call.get("input")
    if not isinstance(data, dict):
        return None
    return {
        "tick": tick,
        "tool_call_id": str(tool_call.get("id") or "") or None,
        "action": short,
        "intent": data.get("intent") or {
            k: v for k, v in data.items() if k not in ("agent", "run_id")
        },
        "order_id": data.get("id"),
        "keep_position": bool(data.get("keep_position", False)),
        "status": "failed" if _tool_call_failed(tool_call) else "simulated",
    }


def _tool_call_output(tool_call: dict) -> dict | None:
    """The tool's structured result, in whichever shape the bridge returned.

    Three shapes reach here, and the third is the one that actually arrives
    from a live ACP MCP call: a LIST of content blocks,
    ``[{"type": "text", "text": "<json>"}]``. Handling only dict and str meant
    every live tool result read as unstructured — so no decision section was
    ever found, no ``paper_decision`` was ever written, and the behavioral gate
    replayed nothing for the entire life of this loop. The gate reported
    ``no_decisions_recorded``, which reads as "the strategy never fired" rather
    than "the plumbing dropped it".
    """
    output = tool_call.get("output")
    # Up to two unwraps, in either order: the ACP bridge coerces its result to
    # a STRING, and that string is itself the JSON of a content-block list
    # whose text block is the JSON we want. Parse, unwrap, parse again.
    for _ in range(2):
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except (TypeError, ValueError):
                return None
        if isinstance(output, list):
            # Non-text blocks (images, resources) carry no structured result.
            output = "".join(
                str(block.get("text") or "")
                for block in output
                if isinstance(block, dict) and block.get("type") == "text"
            )
        if isinstance(output, dict):
            return output
    return None


def paper_decision_payload(tool_call: dict, tick: int) -> dict | None:
    """Return the strategy decision a routine call produced, if any.

    A strategy routine's report may carry a structured ``decision`` section:
    the strategy, the params, and the
    proposed actions. Persisting it as its own fsynced event is what lets a
    smoke count actionable decisions and lets the improve loop see which
    strategy an agent actually runs — a tool_call event is neither fsynced
    nor guaranteed to survive truncation.
    """
    name = str(tool_call.get("name") or tool_call.get("title") or "")
    if not name.endswith("manage_routines"):
        return None
    output = _tool_call_output(tool_call)
    if output is None:
        return None
    sections = ((output.get("result") or {}) if isinstance(output.get("result"), dict) else {}).get(
        "sections"
    )
    if not isinstance(sections, list):
        return None
    decision = next(
        (
            section
            for section in sections
            if isinstance(section, dict) and section.get("kind") == "decision"
        ),
        None,
    )
    if decision is None:
        return None
    return {
        **decision,
        "tick": tick,
        "tool_call_id": str(tool_call.get("id") or "") or None,
        "routine": output.get("name"),
        "status": "failed" if _tool_call_failed(tool_call) else "recorded",
    }


# ACP-bridge session notices that can arrive as the whole "response" of a
# degenerate tick (observed: "Model switched to claude-sonnet-4-6." on a
# 12s, zero-tool tick).
_BRIDGE_NOTICE_RE = re.compile(r"^Model switched to \S+\.?$")

# Module-level registry of running engines, keyed by run_id.
_engines: dict[str, "TickEngine"] = {}


def _mutation_note(tool_calls: list[dict]) -> str:
    """Framework-authored mutation facts for the tick's decision line.

    The decision line is the model's own narrative and replays into the next
    ticks' [RECENT DECISIONS], so it must carry what the recorded tool calls
    actually did — "[no mutations]" next to a claimed deploy is the tell.
    """
    places = cancels = swaps = fails = 0
    for tc in tool_calls:
        short = trading_tool_name(tc)
        if short is None:
            continue
        if _tool_call_failed(tc):
            fails += 1
        elif short == "place_order":
            places += 1
        elif short == "swap":
            swaps += 1
        else:
            cancels += 1
    if not (places or cancels or swaps or fails):
        return "[no mutations]"
    parts = []
    if places:
        parts.append(f"{places} order{'s' if places > 1 else ''} placed")
    if swaps:
        parts.append(f"{swaps} swap{'s' if swaps > 1 else ''}")
    if cancels:
        parts.append(f"{cancels} cancel{'s' if cancels > 1 else ''}")
    if fails:
        parts.append(f"{fails} failed")
    return "[" + ", ".join(parts) + "]"


def get_engine(agent_id: str) -> TickEngine | None:
    return _engines.get(agent_id)


def get_all_engines() -> dict[str, "TickEngine"]:
    return dict(_engines)


@dataclass
class TickEngine:
    agent: Agent  # the spec: identity + strategy body + shared brain (§5.3)
    config: dict[str, Any]
    # "scheduled" marks a schedule-triggered launch (§5.4); the fire time is
    # persisted on run_started for fire-key dedup.
    kind_override: str = ""
    scheduled_for: str = ""
    # Authored bytes used to freeze immutable candidate-paper runs. Empty means
    # read the canonical agents/{slug}/AGENT.md at launch.
    source_text_override: str = ""

    # Derived identity (set in __post_init__)
    agent_id: str = field(init=False)  # the RunStore run_id (opaque ULID)
    session_num: int = field(init=False)  # display seq from run_started

    # Components (created in __post_init__)
    frozen_spec: Any = field(default=None, init=False)
    risk: RiskEngine = field(init=False)
    metrics: RunMetricsTracker = field(init=False)

    # Runtime state
    _task: asyncio.Task | None = field(default=None, init=False, repr=False)
    _running: bool = field(default=False, init=False)
    _paused: bool = field(default=False, init=False)
    _shutting_down: bool = field(default=False, init=False)
    _ended: bool = field(default=False, init=False)
    _tick_count: int = field(default=0, init=False)
    _last_tick_at: float = field(default=0.0, init=False)
    _last_error: str = field(default="", init=False)
    #: Ticks that raised back-to-back. A tick that fails does not increment
    #: _tick_count — correctly, since it did nothing — but that means max_ticks
    #: is a budget of SUCCESSES, and a run whose every tick fails can never
    #: exhaust it. It would spin, notifying, forever; a behavioral smoke
    #: launched by the improvement loop would sit at "smoke_running" with an
    #: operator waiting on a verdict that could not arrive.
    _consecutive_errors: int = field(default=0, init=False)
    # Set via declare_complete (the complete_run tool): the brain's own
    # "job finished" signal, honored AFTER the current tick completes.
    _complete_declared: bool = field(default=False, init=False)
    _complete_summary: str = field(default="", init=False)
    # Last tick's one-line decision — feeds the end-of-run report when the
    # agent didn't declare its own summary.
    _last_decision: str = field(default="", init=False)
    # In-memory working context (§4.2 — engines are memory-only; runs don't
    # survive the process, so the next tick's [CURRENT STATUS] / [RECENT
    # DECISIONS] fold lives here, never re-read from disk).
    _state_text: str = field(default="", init=False)
    _decisions: list[str] = field(default_factory=list, init=False)
    # Run-total token accounting, accumulated per tick from RunResult. Tokens
    # only — USD cost is not tracked (agents mostly run on a subscription bridge).
    _tokens_total: int = field(default=0, init=False)
    # The tick currently executing (set at _tick entry) — attributes an
    # error thrown mid-tick to the tick that actually failed.
    _tick_in_flight: int = field(default=0, init=False)
    # Paper only: decisions that proposed at least one order intent. The
    # behavioral smoke is budgeted by these, not by wall clock — see the
    # target_actionable_decisions stop condition in _loop.
    _actionable_decisions: int = field(default=0, init=False)
    _last_skill_data: dict[str, Any] = field(default_factory=dict, init=False)
    # Structured objective contract (docs/improvement-system.md S0): parsed once
    # at launch, evaluated deterministically after every tick. `_objective_outcome`
    # is set the moment the engine decides achieved/failed; any run that ends
    # with it still None records "incomplete" (stopped early, never judged).
    _objective: Any = field(default=None, init=False)
    _objective_capital_base: float | None = field(default=None, init=False)
    _objective_realized: float = field(default=0.0, init=False)
    #: Cumulative total_pnl sampled once per tick. Only a ``sharpe`` objective
    #: reads it — a ratio needs the SHAPE of the curve, not its endpoint.
    _objective_pnl_curve: list[float] = field(default_factory=list, init=False)
    _objective_outcome: str | None = field(default=None, init=False)
    _run_started_wall: float = field(default=0.0, init=False)
    _pending_directives: list[str] = field(default_factory=list, init=False)
    _prompt_prefix: str | None = field(default=None, init=False, repr=False)
    _last_context_hash: str = field(default="", init=False, repr=False)
    # The live per-tick client (set via run_agent's on_client hook), held so
    # stop() can reap it if the tick's own finally is skipped (e.g. cancelled
    # mid-await). None between ticks.
    _active_client: Any = field(default=None, init=False, repr=False)

    def __post_init__(self):
        # run_once is not a storage mode: it's an ordinary tick run capped
        # at one tick — frozen config, risk pre-flight, attribution.
        if self.config.get("execution_mode") == "run_once":
            self.config["execution_mode"] = "loop"
            self.config["max_ticks"] = 1

        mode = self.config.get("execution_mode", "loop")

        # Tick runs whose config declares no risk_limits fall back to the
        # agent-level baseline (AGENT.md `risk_limits:`).
        if not self.config.get("risk_limits") and self.agent.risk_limits:
            self.config["risk_limits"] = dict(self.agent.risk_limits)

        # Freeze the effective spec (§5.3) AFTER the config mutations above so
        # the frozen view is the config the run actually executes: validates
        # the agent spec (denomination/schedule rules) and computes both spec
        # hashes. Launch merging + stricter-only risk enforcement already
        # happened in lifecycle.start_session.
        from .spec import freeze_spec, resolve_agent_account

        try:
            from .agent import AgentStore

            source_text = self.source_text_override or AgentStore().source_text(
                self.agent.slug
            )
        except Exception:
            source_text = self.source_text_override
        account_ref = None
        # Saved runnable agents have a risk baseline. Resolve their custody
        # identity exactly once before the RunStore opener/capability exists.
        # Lightweight unsaved unit-test Agents without a baseline remain
        # usable as pure brain/engine fixtures.
        if self.agent.can_trade and self.agent.risk_limits:
            account_ref = resolve_agent_account(self.agent)
        self.frozen_spec = freeze_spec(
            self.agent,
            self.config,
            source_text=source_text,
            account_ref=account_ref,
        )

        # Structured objective: parsed against the FINAL effective config
        # (after the mutations above) so a bad block or a return_pct metric
        # with no capital base fails loudly at launch, not mid-run.
        if self.agent.objective:
            from .objective import parse_objective

            self._objective = parse_objective(self.agent.objective)
            self._objective_capital_base = self._objective.resolve_capital_base(
                self.config
            )
        self._run_started_wall = time.time()

        # Open the run stream: run_started carries the frozen spec, both
        # content hashes (§5.3), and the venue in play. The run id is an
        # opaque ULID — the legacy "{slug}_{N}" grammar is gone.
        store = get_run_store()
        kind = self.kind_override or "session"
        payload: dict[str, Any] = {
            "model": self._agent_key(),
            "frozen_spec": self.frozen_spec.to_public_dict(),
            "source_spec_hash": self.frozen_spec.source_hash,
            "resolved_spec_hash": self.frozen_spec.resolved_hash,
            "venue": self.config.get("venue", ""),
            "execution_mode": mode,
            "risk_limits": dict(self.config.get("risk_limits") or {}),
        }
        if self.scheduled_for:
            payload["scheduled_for"] = self.scheduled_for
        if self._objective is not None:
            payload["objective"] = self._objective.to_dict()
        self.agent_id = store.start_run(self.agent.slug, kind, payload=payload)
        self.session_num = store.run_meta(self.agent.slug, self.agent_id).get(
            "display_seq", 0
        )

        risk_limits = RiskLimits.from_dict(self.config.get("risk_limits", {}))
        self.risk = RiskEngine(risk_limits)
        self.metrics = RunMetricsTracker()

    # ------------------------------------------------------------------
    # RunStore emission
    # ------------------------------------------------------------------

    def _emit(self, type_: str, payload: dict | None = None, **corr) -> None:
        """Best-effort event append — persistence failures never take down
        the trading loop (the ledger stays the financial authority)."""
        try:
            get_run_store().emit(self.agent_id, type_, payload, **corr)
        except Exception:
            log.exception(
                "TickEngine %s: run event emit failed (%s)", self.agent_id, type_
            )

    def _end_run(self, status: str, reason: str = "") -> None:
        if self._ended:
            return
        self._ended = True
        extra = None
        if self._objective is not None:
            from .objective import INCOMPLETE

            extra = {
                "objective": self._objective.to_dict(),
                # None here means the engine never reached a verdict — the run
                # was cut short (manual stop, max_ticks, error). Recording
                # "incomplete" keeps achieved/failed honest.
                "objective_outcome": self._objective_outcome or INCOMPLETE,
                "objective_realized": self._objective_realized,
            }
        try:
            get_run_store().end_run(self.agent_id, status, reason, extra=extra)
        except Exception:
            log.exception("TickEngine %s: run_ended emit failed", self.agent_id)

    async def _terminate(self, status: str, reason: str, report: str = "") -> None:
        """The ONE self-stopping terminal path (objective, complete_run, budget).

        Every self-stopping ending routes through here so that a new ending
        cannot be added without inheriting run teardown. Externally driven
        endings (:meth:`stop`, :meth:`_run_shutdown`) reach the same
        inventory disposition through their own runtime calls.
        """
        self._running = False
        _engines.pop(self.agent_id, None)
        self._stop_trade_feed()
        await self._cancel_resting_orders()
        self._end_run(status, reason)
        await self._report_run_ended(report or reason)

    async def _cancel_resting_orders(self) -> None:
        """Stop the session engine's resting order executors; leave positions.

        A position surviving a run end is correct and load-bearing (its
        position executor keeps managing the barrier ladder); a resting quote
        surviving is not — nothing manages it, and a fill after the agent is
        gone opens a position no one owns. So every ending stops the active
        ``order_executor`` spawns in the session engine. (Single-operator
        semantics: the session engine serves this operator's one live agent.)
        """
        import asyncio as _asyncio

        def _sweep() -> int:
            from hagent.bots.session import session_hbot

            hbot = session_hbot(paper=self.config.get("execution_mode") == "paper")
            try:
                listing = hbot.executors()
            except Exception:
                return 0
            stopped = 0
            for ex in listing.get("executors", []):
                if ex.get("is_active") and ex.get("type") == "order_executor":
                    try:
                        hbot.stop_executor(ex["id"], keep_position=False)
                        stopped += 1
                    except Exception:
                        log.exception(
                            "TickEngine %s: error stopping executor %s",
                            self.agent_id, ex.get("id"))
            return stopped

        try:
            cancelled = await _asyncio.to_thread(_sweep)
        except Exception:
            log.exception(
                "TickEngine %s: error cancelling resting orders", self.agent_id
            )
            return
        if cancelled:
            log.info(
                "TickEngine %s: stopped %d resting order executor(s) at run end",
                self.agent_id,
                cancelled,
            )

    def record_decision(self, action: str, note: str = "") -> None:
        """Durable one-line decision entry (shutdown journal replacement)."""
        text = action if not note else f"{action} — {note}"
        self._decisions.append(text[:240])
        self._emit("state_snapshot", {"decision": text}, tick=self._tick_count or None)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the tick loop as an asyncio task."""
        if self._running:
            return
        self._running = True
        await self._start_trade_feed()
        self._task = asyncio.create_task(self._loop())
        _engines[self.agent_id] = self
        log.info(
            "TickEngine %s (%s #%d) started (freq=%ss)",
            self.agent_id,
            self.agent.slug,
            self.session_num,
            self.config.get("frequency_sec", 60),
        )

    async def _start_trade_feed(self) -> None:
        """No standing feed: hummingbot's records are the trade record and
        every economic read goes through the hbot CLI on demand."""
        self._trade_feed = None

    def _stop_trade_feed(self) -> None:
        self._trade_feed = None

    async def stop(self, close: bool = False) -> None:
        """Stop gracefully. ``close=True`` (control_run stop --close, §6.2)
        overrides the config's position-preserving default and closes this
        run's remaining owned inventory."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        # Backstop: if the tick was cancelled mid-await, run_agent's own finally
        # may not have reaped the client subprocess. stop() is idempotent, so a
        # double call after a clean tick is a harmless no-op.
        client = self._active_client
        if client is not None:
            try:
                await client.stop()
            except Exception:
                log.exception(
                    "TickEngine %s: error reaping active client", self.agent_id
                )
            self._active_client = None
        # Sweep the venue: resting orders always come down; positions follow
        # `keep_position_on_stop` (default True — stop is position-preserving;
        # /shutdown is the liquidating escalation). `close=True` (control_run
        # stop --close) overrides the config and closes remaining inventory.
        await self._cancel_resting_orders()
        keep_position = (
            False if close else bool(self.config.get("keep_position_on_stop", True))
        )
        if not keep_position:
            def _close_all() -> int:
                from hagent.bots.session import session_hbot

                hbot = session_hbot(
                    paper=self.config.get("execution_mode") == "paper")
                try:
                    listing = hbot.executors()
                except Exception:
                    return 0
                closed = 0
                for ex in listing.get("executors", []):
                    if ex.get("is_active"):
                        try:
                            hbot.stop_executor(ex["id"], keep_position=False)
                            closed += 1
                        except Exception:
                            log.exception(
                                "TickEngine %s: error closing executor %s",
                                self.agent_id, ex.get("id"))
                return closed

            try:
                closed = await asyncio.to_thread(_close_all)
                if closed:
                    log.info(
                        "TickEngine %s: closed %d executor(s) on stop",
                        self.agent_id,
                        closed,
                    )
            except Exception:
                log.exception(
                    "TickEngine %s: error closing positions on stop",
                    self.agent_id,
                )
        self._stop_trade_feed()
        if _engines.pop(self.agent_id, None) is not None:
            self._end_run("stopped", "manual stop")
            await self._report_run_ended("stopped by operator")
        log.info("TickEngine %s stopped", self.agent_id)

    async def _run_shutdown(self, reason: str) -> None:
        """Emergency winddown of this run's positions/orders, then self-stop.

        This is the escalation above the plain graceful :meth:`stop` (which keeps
        positions): it runs the deterministic + LLM winddown in
        :func:`hagent.agents.shutdown.run_shutdown` and always ends stopped.

        Idempotent and re-entrancy-safe via ``_shutting_down`` (a concurrent auto
        trigger + manual call runs the winddown at most once). Safe from inside the
        tick task (hard auto-trigger) or outside it (manual stop): it cancels the
        in-flight tick only when called from a *different* task — cancelling our own
        task would abort the winddown.
        """
        if self._shutting_down:
            return
        self._shutting_down = True
        # Halt the loop so no next/concurrent tick fights the winddown.
        self._running = False
        self._paused = True

        current = asyncio.current_task()
        if (
            self._task is not None
            and self._task is not current
            and not self._task.done()
        ):
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        # Reap any live per-tick client (mirrors stop()'s backstop).
        client = self._active_client
        if client is not None:
            try:
                await client.stop()
            except Exception:
                log.exception(
                    "TickEngine %s: error reaping active client during shutdown",
                    self.agent_id,
                )
            self._active_client = None

        from .shutdown import run_shutdown

        try:
            await run_shutdown(self, reason)
        except Exception:
            log.exception("TickEngine %s: shutdown sequence error", self.agent_id)
            await self._notify(
                f"🚨 Agent {self.agent_id}: shutdown sequence errored — "
                f"verify positions manually! ({reason})"
            )
        finally:
            _engines.pop(self.agent_id, None)
            self._end_run("stopped", f"shutdown: {reason}")
            await self._report_run_ended(f"emergency shutdown: {reason}")
            log.info("TickEngine %s shut down (%s)", self.agent_id, reason)

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def inject_directive(self, text: str) -> None:
        """Queue a user directive to be included in the next tick's prompt."""
        self._pending_directives.append(text)
        self._emit("directive", {"text": text, "acked": False})
        log.info("TickEngine %s: directive queued: %s", self.agent_id, text[:80])

    def declare_complete(self, summary: str = "") -> None:
        """The brain's "task finished" signal (the ``complete_run`` tool).

        Sets the flag the loop honors AFTER the in-flight tick completes —
        the third stop axis next to risk (something went wrong) and
        max_ticks (budget exhausted). An agent may only ever SHORTEN its
        run this way; nothing lets it extend one.
        """
        self._complete_summary = (summary or "").strip()
        self._complete_declared = True
        log.info(
            "TickEngine %s: task completion declared: %s",
            self.agent_id,
            self._complete_summary or "(no summary)",
        )

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def status(self) -> str:
        if not self._running:
            return "stopped"
        if self._paused:
            return "paused"
        return "running"

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def _loop(self) -> None:
        import random

        freq = self.config.get("frequency_sec", 60)
        mode = self.config.get("execution_mode", "loop")
        # Startup jitter: concurrently-started agents would otherwise tick in
        # lockstep, stacking model + venue load at the same instant.
        if mode in {"loop", "paper"}:
            try:
                await asyncio.sleep(random.uniform(0, min(freq, 10)))
            except asyncio.CancelledError:
                return
        while self._running:
            tick_started = time.monotonic()
            if not self._paused:
                try:
                    # _tick owns _last_error bookkeeping: it reads the
                    # previous value into the prompt ([LAST TICK ERROR]),
                    # then clears it or records a timeout at its end.
                    await self._tick()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self._last_error = str(e)
                    self._consecutive_errors += 1
                    log.exception("TickEngine %s tick error", self.agent_id)
                    self._emit(
                        "error",
                        {"message": str(e)},
                        tick=self._tick_in_flight or None,
                    )
                    await self._notify(f"Agent {self.agent_id} tick error: {e}")
                    if self._consecutive_errors >= MAX_CONSECUTIVE_TICK_ERRORS:
                        # Ending is the honest outcome: the run is not doing
                        # anything and cannot report why except by stopping.
                        # Its resting orders are swept by _terminate exactly
                        # as any other ending disposes of them.
                        reason = (
                            f"{self._consecutive_errors} consecutive tick errors; "
                            f"last: {e}"
                        )
                        log.error("TickEngine %s: %s", self.agent_id, reason)
                        await self._terminate("failed", reason, report=reason)
                        return

                # Objective contract first — the engine's own verdict outranks
                # the model's complete_run narrative. Achieved stops the run
                # the tick the target is met; an elapsed horizon below target
                # ends it as failed. Position-preserving, like every graceful
                # self-stop (stop() below detaches per keep_position_on_stop).
                # Paper has no realized venue PnL, so grading its live objective
                # would deterministically produce a false failure at the horizon.
                if (
                    self._objective is not None
                    and not self._ended
                    and self.config.get("execution_mode") != "paper"
                ):
                    verdict = self._objective.outcome_at(
                        self._objective_realized,
                        time.time() - self._run_started_wall,
                    )
                    if verdict is not None:
                        self._objective_outcome = verdict
                        obj = self._objective
                        reason = (
                            f"objective {verdict}: {obj.metric} "
                            f"{self._objective_realized:+g} vs target "
                            f"{obj.target:g} (horizon {obj.horizon_s}s)"
                        )
                        log.info(
                            "TickEngine %s: %s — self-stopping",
                            self.agent_id,
                            reason,
                        )
                        await self._terminate("completed", reason)
                        return

                # Agent declared its task complete (complete_run tool):
                # graceful position-preserving early exit — max_ticks below
                # remains the hard budget backstop.
                if self._complete_declared:
                    summary = self._complete_summary
                    log.info(
                        "TickEngine %s: task complete, self-stopping (%s)",
                        self.agent_id,
                        summary or "no summary",
                    )
                    reason = "agent declared task complete"
                    if summary:
                        reason += f": {summary}"
                    await self._terminate("completed", reason, report="task complete")
                    return

                # Behavioral smoke budget (paper, under `hagent improve`): the
                # run is sized by the evidence it needs, not by wall clock. It
                # ends the tick the target is met; max_ticks below is the
                # ceiling for a strategy whose signal never fires, and hitting
                # it with too few decisions is a rejection, not a pass.
                target = int(self.config.get("target_actionable_decisions", 0) or 0)
                if target > 0 and self._actionable_decisions >= target:
                    reason = f"actionable_decisions={self._actionable_decisions}/{target}"
                    log.info("TickEngine %s: smoke budget met (%s)", self.agent_id, reason)
                    await self._terminate(
                        "completed",
                        reason,
                        report=f"behavioral smoke budget met ({reason})",
                    )
                    return

                # max_ticks limit (covers run_once via max_ticks=1)
                max_ticks = self.config.get("max_ticks", 0)
                if max_ticks > 0 and self._tick_count >= max_ticks:
                    log.info(
                        "TickEngine %s: reached max_ticks=%d, self-stopping",
                        self.agent_id,
                        max_ticks,
                    )
                    await self._terminate(
                        "completed",
                        f"max_ticks={max_ticks}",
                        report=f"tick budget exhausted (max_ticks={max_ticks})",
                    )
                    return

            # Fixed-rate scheduling: frequency_sec is the interval between tick
            # STARTS, not a sleep appended after each tick — a 45s model run on
            # a 60s agent still ticks every 60s. An overrunning tick starts the
            # next one immediately and the lag is logged.
            elapsed = time.monotonic() - tick_started
            if not self._paused and elapsed > freq:
                log.warning(
                    "TickEngine %s: tick took %.1fs > frequency %ss (lag %.1fs)",
                    self.agent_id,
                    elapsed,
                    freq,
                    elapsed - freq,
                )
            try:
                await asyncio.sleep(max(0.0, freq - elapsed))
            except asyncio.CancelledError:
                break

    async def _tick(self) -> None:
        self._last_tick_at = time.time()
        self._tick_in_flight = self._tick_count + 1
        mode = self.config.get("execution_mode", "loop")

        # 1. Refresh the run's book from the ledger (paper: the projection).
        #    Market data stays MCP-side.
        core_data_summaries = await self._collect_provider_state()

        # 2. Working context (state + recent decisions) is in-engine memory —
        #    the tick markdown files are a write-only record.
        learnings = read_learnings(self.agent.agent_dir)
        summary = self._state_text
        recent_decisions = "\n".join(f"- {d}" for d in self._decisions[-3:])

        # 3. Get risk state — exposure/count are venue-record truth via the
        #    provider fold; the pnl series is this run's in-memory history.
        risk_state = self.risk.get_state(self.metrics)

        # Hard kill-switch: escalate to an emergency winddown before the soft
        # pause below. A risk stop is the objective's "failed" case (the
        # downside owner tripped); manual shutdowns stay "incomplete".
        if risk_state.should_shutdown:
            if self._objective is not None:
                from .objective import FAILED

                self._objective_outcome = FAILED
            await self._run_shutdown(reason=risk_state.shutdown_reason)
            return

        if risk_state.is_blocked:
            self._tick_count += 1
            self._emit(
                "tick_completed",
                {
                    "actions": 0,
                    "blocked": True,
                    "block_reason": risk_state.block_reason,
                },
                tick=self._tick_count,
            )
            await self._notify(
                f"Agent {self.agent_id} blocked: {risk_state.block_reason}"
            )
            return

        # 4. Build prompt: frozen prefix (built once per run) + per-tick suffix.
        # The prefix is persisted as the run's prompt.md by run_agent (the one
        # owner of that write) — passed below via prompt_companion so the
        # prefix/suffix reconstruction contract holds.
        if self._prompt_prefix is None:
            from .prompts import _build_routines_section

            try:
                routines_section = _build_routines_section(self.agent)
            except Exception:
                routines_section = ""
            self._prompt_prefix = build_run_prompt_prefix(
                self.agent, self.config, cached_routines_section=routines_section
            )

        # User-memory index (advisory, read-only) — the GLOBAL chat-curated
        # tier; agents consume it but never write memory (operational
        # knowledge goes to learnings). Read fresh each tick; a failure never
        # blocks a tick.
        user_memory = ""
        try:
            from hagent.memory import MemoryStore

            user_memory = MemoryStore(None).list_index()
        except Exception:
            pass

        next_tick = self._tick_count + 1

        # Mutable context inputs (learnings / memory) are external files with
        # out-of-band writers and no per-tick history of their own — record
        # them on the stream when (and only when) they change, so any tick's
        # injected context is reconstructible. (Skills are frozen into the
        # run's prompt.md prefix, not per-tick context.)
        context = {"learnings": learnings, "user_memory": user_memory}
        context_hash = hashlib.sha256(
            json.dumps(context, sort_keys=True).encode()
        ).hexdigest()
        if context_hash != self._last_context_hash:
            self._last_context_hash = context_hash
            self._emit("context_changed", context, tick=next_tick)

        suffix = build_tick_prompt_suffix(
            core_data=core_data_summaries,
            learnings=learnings,
            summary=summary,
            recent_decisions=recent_decisions,
            risk_state=risk_state.to_dict(),
            tick_number=next_tick,
            agent_id=self.agent_id,
            user_memory=user_memory,
            last_error=self._last_error,
        )
        prompt = f"{self._prompt_prefix}\n\n{suffix}"

        # Inject pending user directives. Acknowledged (dequeued) only AFTER the
        # tick's run completes — a timeout/crash mid-run must not lose them.
        directives = list(self._pending_directives)
        if directives:
            listing = "\n".join(f"- {d}" for d in directives)
            prompt += f"\n\nUSER DIRECTIVES (apply these on this tick):\n{listing}"

        # Slim, reconstructible prompt record: the exact prompt for this tick
        # is prompt.md + the last context_changed ≤ this tick + this suffix +
        # the acked directive events, verifiable against prompt_sha256 (the
        # hash of the full assembled prompt as sent).
        self._emit(
            "tick_started",
            {
                "prompt_suffix": suffix,
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                # Context-budget telemetry (bench Track C): the size of what
                # was actually sent, before any provider tokenization.
                "prompt_chars": len(prompt),
                "prompt_prefix_chars": len(self._prompt_prefix),
            },
            tick=next_tick,
        )

        # 5. One run_agent call per tick (fresh client, clean context window).
        # risk_state was computed once above and threads into the gate so the
        # per-call checks accumulate against this tick's running totals.
        def _hold_client(c):
            self._active_client = c

        from hagent.agents.gating import is_dangerous_tool_call

        def _persist_tool_call(tc: dict) -> None:
            self._emit(
                "tool_call",
                {
                    "name": tc.get("name") or tc.get("title", ""),
                    "status": tc.get("status", ""),
                    "input": tc.get("input"),
                    "output": tc.get("output"),
                    "mutating": is_dangerous_tool_call(tc),
                },
                tick=next_tick,
                tool_call_id=str(tc.get("id") or "") or None,
            )
            if mode == "paper":
                decision = paper_decision_payload(tc, next_tick)
                if decision is not None:
                    self._emit(
                        "paper_decision",
                        decision,
                        tool_call_id=str(tc.get("id") or "") or None,
                    )
                    # A decision that proposed nothing is a real observation
                    # but not evidence the wiring carries a signal through, so
                    # only actionable ones count against the smoke budget.
                    if decision.get("actions"):
                        self._actionable_decisions += 1
                intent = paper_intent_payload(tc, next_tick)
                if intent is not None:
                    # No tick correlation on the envelope: machine lifecycle
                    # events stay in events.jsonl; the payload still identifies
                    # the originating tick and tool call.
                    self._emit(
                        "paper_intent",
                        intent,
                        tool_call_id=str(tc.get("id") or "") or None,
                    )

        result = await run_agent(
            self.agent,
            prompt,
            permission_policy=risk_gate(
                self.risk,
                risk_state,
                paper=(mode == "paper"),
            ),
            execution_mode=mode,
            model=self._agent_key(),
            risk_limits=self.config.get("risk_limits") or None,
            account_ref=self.frozen_spec.account_ref,
            timeout_s=300,
            on_client=_hold_client,
            agent_id=self.agent_id,
            on_tool_call=_persist_tool_call,
            prompt_companion=self._prompt_prefix,
        )

        # The attempt completed — acknowledge the directives it carried.
        # (Directives queued DURING the run stay pending for the next tick.)
        for d in directives:
            try:
                self._pending_directives.remove(d)
            except ValueError:
                pass
            self._emit("directive", {"text": d, "acked": True}, tick=next_tick)

        response_text = result.text
        tool_calls = result.tool_calls
        tick_duration = time.time() - self._last_tick_at
        # A timeout doesn't raise — record it here so the NEXT tick's
        # [LAST TICK ERROR] carries it; a clean tick clears the slate.
        self._last_error = (
            f"model run timed out mid-response after {int(tick_duration)}s "
            f"({len(tool_calls)} tool calls completed before the cutoff)"
            if result.timed_out
            else ""
        )
        usage = result.usage or {}
        self._tokens_total += int(usage.get("total", 0))

        # Post-tick refresh: tool calls mutate the book, so the snapshot
        # must record the COMPLETED tick (an order created this tick shows
        # open=1, not the pre-action open=0). Failure keeps the pre-run view.
        if tool_calls:
            try:
                core_data_summaries = await self._collect_provider_state()
            except Exception:
                log.exception(
                    "TickEngine %s: post-tick provider refresh failed", self.agent_id
                )

        self._tick_count = next_tick
        self._consecutive_errors = 0
        metrics = {
            "total_pnl": self._last_skill_data.get("total_pnl", 0.0),
            "total_volume": self._last_skill_data.get("total_volume", 0.0),
            "total_exposure": self._last_skill_data.get("total_exposure", 0.0),
            "open_count": self._last_skill_data.get("open_count",
                                                    len(self._last_skill_data.get("orders", []))),
        }
        if mode != "paper":
            # Live economics come from hummingbot's records on demand — the
            # open bot run's window priced from `hbot trades` (§3.3). No
            # fallback on read failure: a tick that cannot read its accounting
            # is an errored tick, handled by the consecutive-error budget.
            from hagent.bots import performance as bot_performance

            metrics["total_pnl"], metrics["total_volume"] = await asyncio.to_thread(
                bot_performance.objective_inputs, self.agent.slug
            )
        self.metrics.update(
            total_exposure=metrics["total_exposure"],
            open_count=metrics["open_count"],
            total_pnl=metrics["total_pnl"],
        )
        if self._objective is not None:
            # Sampled every tick regardless of metric so switching an agent to
            # sharpe mid-life doesn't start from a truncated curve.
            self._objective_pnl_curve.append(float(metrics["total_pnl"]))
            self._objective_realized = self._objective.realized(
                total_pnl=metrics["total_pnl"],
                total_volume=metrics["total_volume"],
                capital_base=self._objective_capital_base,
                pnl_curve=self._objective_pnl_curve,
                # The curve is sampled once per tick, so the tick interval IS
                # the sampling period the annualization must undo.
                period_s=float(self.config.get("frequency_sec", 60) or 60),
            )
        # decision/state feed the in-memory working context → the next tick's
        # [RECENT DECISIONS] / [CURRENT STATUS] prompt sections; the tick
        # prompt asks the agent to open its response with a one-line decision.
        decision = next(
            (line.strip() for line in response_text.splitlines() if line.strip()),
            "",
        )
        if _BRIDGE_NOTICE_RE.match(decision):
            # Claude Code emits e.g. "Model switched to claude-sonnet-4-6."
            # as session text; it is not an agent decision and must not feed
            # the working-memory loop (it stays visible in `response`).
            decision = ""
        # Ground the line in recorded tool facts: the decision text is the
        # model's own narrative and replays into later ticks, so a fabricated
        # "deployed X" would otherwise self-reinforce unchecked. A tick with
        # no decision AND no mutations stays unrecorded (bridge notices etc.);
        # real mutations are never lost even when the model wrote nothing.
        facts = _mutation_note(tool_calls)
        if decision:
            decision = f"{decision[:200]} {facts}"
        elif facts != "[no mutations]":
            decision = facts
        self._last_decision = decision[:240]
        if decision:
            self._decisions.append(decision[:240])
        denom = f" {self.agent.denomination}" if self.agent.denomination else ""
        state_line = (
            f"pnl={metrics['total_pnl']:+g}{denom} | "
            f"open={metrics['open_count']} | "
            f"exposure={metrics['total_exposure']:g}{denom}"
        )
        self._state_text = f"Last tick: #{next_tick} | {state_line}"
        self._emit(
            "state_snapshot",
            {
                "response": response_text[:2000],
                "decision": decision[:240],
                "state": f"Last tick: #{next_tick} | {state_line}",
                "metrics": metrics,
                "duration": tick_duration,
            },
            tick=next_tick,
        )
        # journal.md: the run's story, one line per tick — a generated view of
        # the events just emitted (never parsed back; humans read it in place
        # of 30 near-identical prompt artifacts).
        try:
            now = datetime.now(timezone.utc).strftime("%H:%M:%S")
            entry = f"- {now}Z tick #{next_tick} | {state_line}"
            if usage.get("total"):
                entry += f" | tok={usage['total']}"
            if decision:
                entry += f" — {decision[:240]}"
            header = (
                f"# {self.agent.slug} — run {self.agent_id}\n\n"
                if next_tick == 1
                else ""
            )
            get_run_store().write_companion(
                self.agent_id, "journal.md", header + entry + "\n", append=True
            )
        except Exception:
            log.exception("TickEngine %s: journal.md append failed", self.agent_id)
        self._emit(
            "tick_completed",
            {
                "actions": len(tool_calls),
                "metrics": metrics,
                "duration": tick_duration,
                "timed_out": result.timed_out,
                "model": result.model,
                **({"usage": usage} if usage else {}),
            },
            tick=next_tick,
        )
        log.info(
            "TickEngine %s tick #%d complete (tools=%d, response=%d chars)",
            self.agent_id,
            next_tick,
            len(tool_calls),
            len(response_text),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _collect_provider_state(self) -> dict[str, str]:
        """Run core data providers and refresh ``_last_skill_data`` + the risk
        tracker inputs. Returns per-provider summary strings.

        Called once before the model runs (prompt data) and again after a tick
        that made tool calls — the persisted snapshot must record the COMPLETED
        tick's state, not the pre-action view.
        """
        # Financial state comes from hummingbot on demand — the session
        # engine's snapshot (executors + positions) plus the open bot run's
        # window priced from `hbot trades` (§3.3). Paper mode reads the SAME
        # surfaces from the paper session engine. No standing feeds, no
        # mirror store.
        paper = self.config.get("execution_mode") == "paper"

        def _read_state() -> tuple[dict, str]:
            from hagent.bots import performance as bot_performance
            from hagent.bots.session import session_hbot

            hbot = session_hbot(paper=paper)
            try:
                listing = hbot.executors()
                executors = listing.get("executors", [])
            except Exception:
                executors = []
            try:
                status = hbot.status()
            except Exception:
                status = {}
            positions = [
                {**pos, "controller_id": controller_id}
                for controller_id, bucket in (status.get("positions") or {}).items()
                for pos in bucket
            ]
            active = [e for e in executors if e.get("is_active")]
            closed = [e for e in executors if not e.get("is_active")]
            total_exposure = sum(
                abs(float(p.get("amount", 0)) * float(p.get("breakeven_price", 0)))
                for p in positions
            )
            # Session executors report their own pnl/volume; a supervised bot
            # run adds its window's metrics from `hbot trades`. Paper reads
            # only the paper session.
            total_pnl = sum(float(e.get("net_pnl_quote", 0) or 0) for e in executors)
            total_volume = sum(
                float(e.get("filled_amount_quote", 0) or 0) for e in executors
            )
            if not paper:
                bot_pnl, bot_volume = bot_performance.objective_inputs(self.agent.slug)
                total_pnl += bot_pnl
                total_volume += bot_volume
            state = {
                "positions": positions,
                "orders": active,  # open work: active executors
                "total_exposure": total_exposure,
                "total_pnl": total_pnl,
                "total_volume": total_volume,
                "open_count": len(active),
                "closed_count": len(closed),
                "failed_count": 0,
            }
            label = "PAPER BOOK (zero capital, simulated fills)" if paper else "BOOK"
            summary = (
                f"{label}: active_executors={len(active)} "
                f"positions={len(positions)} "
                f"exposure={total_exposure:.6g} "
                f"net_pnl={total_pnl:+.6g} "
                f"volume={total_volume:.6g}"
            )
            return state, summary

        state, summary = await asyncio.to_thread(_read_state)
        self._last_skill_data = state
        return {"paper_book" if paper else "book": summary}

    def _agent_key(self) -> str:
        """Resolve the model for this run: config override > Agent default."""
        return self.config.get("agent_key") or self.agent.agent_key

    async def _notify(self, message: str) -> None:
        """Notify the user: outbox (+ run stream mirror)."""
        from hagent.notifications import notify

        self._emit("notification", {"text": message})
        try:
            await notify(
                message,
                agent_id=self.agent_id,
                kind="session",
            )
        except Exception:
            log.exception("Failed to send notification for %s", self.agent_id)

    async def _report_run_ended(self, why: str) -> None:
        """Final report to the user — every run ends with a chat summary,
        the session sibling of a consult's answer / a dry run's report.

        The agent's own words lead (its complete_run summary, else its last
        tick decision), followed by the closing financial state. Emitted
        AFTER run_ended, so a notify failure never blocks run closure (and
        the report is not persisted on the already-closed stream).
        """
        sd = self._last_skill_data
        denom = f" {self.agent.denomination}" if self.agent.denomination else ""
        state_line = (
            f"pnl={sd.get('total_pnl', 0.0):+g}{denom} | "
            f"open={sd.get('open_count', len(sd.get('orders', [])))} | "
            f"exposure={sd.get('total_exposure', 0.0):g}{denom}"
        )
        lines = [
            f"🏁 {self.agent.slug} run {self.agent_id} ended after "
            f"{self._tick_count} tick(s) — {why}"
        ]
        summary = self._complete_summary or self._last_decision
        if summary:
            lines.append(summary)
        if self._tokens_total:
            state_line += f" | tokens={self._tokens_total}"
        lines.append(state_line)
        from hagent.notifications import notify

        try:
            await notify("\n".join(lines), agent_id=self.agent_id, kind="session")
        except Exception:
            log.exception("Failed to send end-of-run report for %s", self.agent_id)

    def get_info(self) -> dict[str, Any]:
        """Return a summary dict for display."""
        sd = self._last_skill_data
        risk_limits = self.config.get("risk_limits", {})

        return {
            "agent_id": self.agent_id,
            "run_id": self.agent_id,
            "agent_slug": self.agent.slug,
            "agent_name": self.agent.name,
            "session_num": self.session_num,
            "status": self.status,
            "tick_count": self._tick_count,
            **(
                {
                    "objective": self._objective.to_dict(),
                    "objective_realized": self._objective_realized,
                }
                if self._objective is not None
                else {}
            ),
            "daily_pnl": sd.get("total_pnl", 0.0),
            "total_volume": sd.get("total_volume", 0.0),
            "total_exposure": sd.get("total_exposure", 0.0),
            "open_positions": sd.get("open_count", len(sd.get("orders", []))),
            "frequency_sec": self.config.get("frequency_sec", 60),
            "total_amount_quote": self.config.get("total_amount_quote", 100),
            "trading_context": self.config.get("trading_context", ""),
            "risk_limits": (
                risk_limits
                if isinstance(risk_limits, dict)
                else (
                    risk_limits.model_dump()
                    if hasattr(risk_limits, "model_dump")
                    else {}
                )
            ),
            "agent_key": self._agent_key(),
            "execution_mode": self.config.get("execution_mode", "loop"),
            "max_ticks": self.config.get("max_ticks", 0),
            "last_tick_at": self._last_tick_at,
            "last_error": self._last_error,
        }
