"""Emergency shutdown — declarative winddown policy for an agent session.

When a session hits a kill-switch (a hard risk breach or a manual emergency
stop) its open **bot run** must be wound down, not left stranded. The policy
is declared per agent in a ``shutdown.md`` file that reuses the exact
YAML-frontmatter + markdown-body format of ``AGENT.md``:

    agents/{slug}/shutdown.md      # this agent (all its sessions)
    agents/_defaults/shutdown.md   # shipped default

The front-matter is a machine-executable policy the deterministic winddown
reads; the body is free-form instructions handed to the bounded LLM cleanup
pass.

All execution goes through the hbot CLI (there are no venue clients): the
deterministic floor stops the agent's open bot run (``stop_bot`` — the
engine cancels its own orders on stop), and any position nuance beyond that
(closing per policy) is the LLM cleanup pass's job through the same bot
tools the agent normally trades with.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from hagent.memory.store import _parse_frontmatter

from .agent import Agent

log = logging.getLogger(__name__)

# on_kill_switch policy values. Default matches the user's framing of a kill
# switch: drop the dangerous leveraged risk (perp) without force-selling spot.
POLICY_FLATTEN_ALL = "flatten_all"
POLICY_KEEP_SPOT_CLOSE_PERP = "keep_spot_close_perp"
POLICY_KEEP_ALL = "keep_all"
VALID_POLICIES = (POLICY_FLATTEN_ALL, POLICY_KEEP_SPOT_CLOSE_PERP, POLICY_KEEP_ALL)
DEFAULT_POLICY = POLICY_KEEP_SPOT_CLOSE_PERP


class ShutdownPolicy:
    """Machine-executable winddown policy parsed from ``shutdown.md`` front-matter."""

    def __init__(
        self,
        on_kill_switch: str = DEFAULT_POLICY,
        cancel_open_orders: bool = True,
    ):
        self.on_kill_switch = on_kill_switch
        self.cancel_open_orders = cancel_open_orders

    @classmethod
    def from_dict(cls, d: dict) -> "ShutdownPolicy":
        policy = str((d or {}).get("on_kill_switch", DEFAULT_POLICY)).strip()
        if policy not in VALID_POLICIES:
            log.warning(
                "Unknown shutdown policy %r; falling back to %s", policy, DEFAULT_POLICY
            )
            policy = DEFAULT_POLICY
        return cls(
            on_kill_switch=policy,
            cancel_open_orders=bool((d or {}).get("cancel_open_orders", True)),
        )

    def to_dict(self) -> dict:
        return {
            "on_kill_switch": self.on_kill_switch,
            "cancel_open_orders": self.cancel_open_orders,
        }

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return (
            f"ShutdownPolicy(on_kill_switch={self.on_kill_switch!r}, "
            f"cancel_open_orders={self.cancel_open_orders})"
        )


def load_shutdown_policy(agent: Agent) -> tuple[ShutdownPolicy, str]:
    """Resolve the shutdown policy + LLM body for ``agent``.

    Walks agent → shipped default, returning the first ``shutdown.md`` found.
    Paths are derived from ``agent.agent_dir`` so the resolution follows the
    same (possibly test-patched) data root as the rest of the agent store. If
    nothing is on disk, returns the built-in default policy with an empty body.
    """
    agent_dir = agent.agent_dir  # {root}/{agent_slug}
    data_root = agent_dir.parent  # {root}
    candidates = [
        agent_dir / "shutdown.md",
        data_root / "_defaults" / "shutdown.md",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            meta, body = _parse_frontmatter(path.read_text())
            return ShutdownPolicy.from_dict(meta), body.strip()
        except Exception:
            log.exception("Failed to parse shutdown.md at %s", path)
    return ShutdownPolicy(), ""


def open_bot_run(slug: str) -> Optional[dict]:
    """The agent's open bot-lane run, or None — the shutdown gate's fact.

    An open run in the register means an engine somewhere is (or should be)
    running this agent's bot; shutdown is not done until it is closed.
    """
    from hagent.bots import runlog

    return runlog.current(slug)


# ---------------------------------------------------------------------------
# Deterministic winddown — the safety-critical floor
# ---------------------------------------------------------------------------
#
# Runs first and without any LLM, so a kill switch is guaranteed to act even
# when the model or market is misbehaving (the exact conditions that trigger
# it). The primitive is the bot lane's own stop (the engine cancels its
# orders on stop); the verify step re-reads the run register and loudly
# alerts on a run still open.


def _stop_bot_run(slug: str, reason: str) -> tuple[int, list[str]]:
    """Stop the agent's open bot run (graceful, then forced).

    Returns ``(runs_stopped, failures)``. No open run is a clean no-op.
    """
    from hagent.bots.supervisor import BotLaneError, stop_bot

    if open_bot_run(slug) is None:
        return 0, []
    try:
        stop_bot(slug, reason="shutdown", detail=reason)
        return 1, []
    except BotLaneError as e:
        first = str(e)
        try:
            stop_bot(slug, reason="shutdown", detail=f"{reason} (forced)", force=True)
            return 1, [f"graceful stop failed, forced: {first}"]
        except Exception as e2:
            return 0, [f"stop bot run: {first}; forced stop also failed: {e2}"]
    except Exception as e:
        return 0, [f"stop bot run: {e}"]


def _build_llm_context(
    policy: ShutdownPolicy,
    run: Optional[dict],
    failures: list[str],
) -> str:
    """Post-baseline state handed to the LLM cleanup pass."""
    lines = [
        "An emergency shutdown was triggered. The deterministic winddown has ALREADY run.",
        f"Policy: on_kill_switch={policy.on_kill_switch}, "
        f"cancel_open_orders={policy.cancel_open_orders}.",
        "",
    ]
    if run is not None:
        lines.append(
            f"A bot run is STILL OPEN: {run.get('run_id')} "
            f"(bot {run.get('bot_name')}, mode {run.get('mode')}). Stop it."
        )
    else:
        lines.append("No bot run remains open.")
    if policy.on_kill_switch != POLICY_KEEP_ALL:
        lines.append(
            "Close remaining positions per the policy through your bot tools "
            "(perp positions must not stay open under "
            f"'{policy.on_kill_switch}')."
        )
    if failures:
        lines += ["", f"Deterministic winddown errors ({len(failures)}):"]
        lines += [f"  - {f}" for f in failures]
    return "\n".join(lines)


async def _run_llm_cleanup(
    engine: Any,
    policy: ShutdownPolicy,
    body: str,
    failures: list[str],
) -> None:
    """Best-effort LLM nuance pass on top of the guaranteed deterministic floor.

    Bounded by a hard 300s timeout and fully fail-open: the safety-critical
    winddown already happened, so any hang or error here is logged and
    swallowed — it can never strand a run the way an LLM-only shutdown could.
    """
    agent = getattr(engine, "agent", None)
    if not body or agent is None:
        return
    try:
        from hagent.agents.context import build_agent_context

        from .policies import AUTO
        from .run import run_agent

        context = _build_llm_context(policy, open_bot_run(agent.slug), failures)
        prompt = build_agent_context(agent, body, context)
        async with asyncio.timeout(300):
            # Unattended auto-approve: the cleanup pass must be able to close
            # positions without a human in the loop (that is its whole point);
            # the deterministic floor already ran, so this can only reduce risk.
            await run_agent(
                agent,
                prompt,
                permission_policy=AUTO,
                timeout_s=300,
            )
    except asyncio.TimeoutError:
        log.warning(
            "TickEngine %s: shutdown LLM cleanup timed out (floor already secured)",
            engine.agent_id,
        )
    except Exception:
        log.exception(
            "TickEngine %s: shutdown LLM cleanup failed (floor already secured)",
            engine.agent_id,
        )


async def run_shutdown(engine: Any, reason: str) -> None:
    """Wind down this agent's bot run per its ``shutdown.md`` policy.

    Sequence (the LLM judgment pass is inserted between baseline and verify):

    1. Load the resolved policy + body; record ``shutdown_start``.
    2. Deterministic baseline: stop the agent's open bot run through the
       hbot CLI (the guaranteed floor — the engine cancels its orders).
    3. Verify: re-read the run register and loudly alert the user if a run
       is still open.
    4. Record ``shutdown_done``.

    The caller (:meth:`TickEngine._run_shutdown`) owns the idempotency guard
    and the self-stop; this function performs the winddown itself and never
    raises for an individual failure — failures are collected and surfaced.
    """
    policy, body = load_shutdown_policy(engine.agent)
    agent_id = engine.agent_id
    slug = engine.agent.slug
    log.warning(
        "TickEngine %s: SHUTDOWN starting -- %s (policy=%s)",
        agent_id,
        reason,
        policy.on_kill_switch,
    )
    engine.record_decision(
        "shutdown_start", f"{reason} (policy={policy.on_kill_switch})"
    )

    if engine.config.get("execution_mode") == "paper":
        engine.record_decision("shutdown_done", "no financial scope (paper)")
        return

    stopped, failures = _stop_bot_run(slug, reason)

    # LLM nuance pass on top of the guaranteed floor (best-effort, bounded).
    await _run_llm_cleanup(engine, policy, body, failures)

    stranded = open_bot_run(slug)

    if stranded is not None:
        msg = (
            f"🚨 Agent {agent_id}: emergency shutdown left bot run "
            f"{stranded.get('run_id')} OPEN (bot {stranded.get('bot_name')}) — "
            f"stop it manually (`hbot stop`)!"
        )
        log.error(msg)
    else:
        msg = (
            f"✅ Agent {agent_id}: emergency shutdown complete — stopped "
            f"{stopped} bot run(s) per '{policy.on_kill_switch}'. ({reason})"
        )
    if failures:
        msg += f"\n⚠️ {len(failures)} winddown error(s): " + "; ".join(failures[:5])
    await engine._notify(msg)

    verified = "closed" if stranded is None else f"run {stranded.get('run_id')} open"
    engine.record_decision(
        "shutdown_done",
        f"stopped={stopped}, failures={len(failures)}, verify={verified}",
    )


async def winddown_slug(slug: str) -> dict:
    """Engine-less deterministic winddown: the shutdown verb's floor when the
    slug has NO live run.

    A dead run's financial scope must still stop on an emergency shutdown:
    the same stop-the-bot-run baseline as :func:`run_shutdown`, minus the
    engine-bound LLM pass, notifying through the outbox directly.
    """
    from hagent.agents.agent import AgentStore
    from hagent.notifications import notify

    agent = AgentStore().get(slug)
    if agent is None:
        raise ValueError(f"unknown agent '{slug}' — cannot resolve shutdown policy")
    policy, _ = load_shutdown_policy(agent)

    log.warning(
        "winddown_slug %s: engine-less shutdown (policy=%s)",
        slug,
        policy.on_kill_switch,
    )
    stopped, failures = _stop_bot_run(slug, "manual emergency stop")
    stranded = open_bot_run(slug)

    if stranded is not None:
        msg = (
            f"🚨 Agent {slug}: emergency shutdown left bot run "
            f"{stranded.get('run_id')} OPEN (bot {stranded.get('bot_name')}) — "
            f"stop it manually (`hbot stop`)!"
        )
        log.error(msg)
    else:
        msg = (
            f"✅ Agent {slug}: emergency shutdown complete — stopped {stopped} "
            f"bot run(s) per '{policy.on_kill_switch}'."
        )
    if failures:
        msg += f"\n⚠️ {len(failures)} winddown error(s): " + "; ".join(failures[:5])
    await notify(msg, agent_id=slug, kind="shutdown", origin="shutdown")
    return {
        "stopped": stopped,
        "failures": failures,
        "stranded": 0 if stranded is None else 1,
    }
