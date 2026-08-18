"""Bot-lane supervision: runs and the ONE config surface.

A bot run pins one artifact (the config hash). The register is
``agents/{slug}/bot_runs.jsonl`` (:mod:`hagent.bots.runlog`) — run METADATA
in the agent's folder, nothing else. Trades and performance are hummingbot's
records, read on demand via ``hbot trades``/``hbot history``
(:mod:`hagent.bots.performance`); there is no ingestion poller and no ledger.

- :func:`deploy_bot` starts the engine and appends ``run_start``.
- :func:`update_bot_config` is the ONLY config-change surface: it accepts a
  change only when hbot reports it applies **live**, then rolls the run —
  ``run_stop{reason:"tuned"}`` + ``run_start`` with the rehashed artifact.
  No engine restart, no order cancellation. A field that would apply "on
  next start" is refused: the agent stops the bot and deploys fresh.
- :func:`stop_bot` stops the engine and closes the run.

One live bot, colocated with the hbot install (by design, permanent). A
second prefix exists only as the improve loop's paper-smoke instance, and a
``session`` prefix hosts the resident session engine for one-off executors.
"""

from __future__ import annotations

import time
from typing import Any, Optional

from hagent.bots import runlog
from hagent.bots.configs import artifact_hash
from hagent.bots.hbot import Hbot, HbotError


class BotLaneError(RuntimeError):
    pass


def current_bot_run(agent: str) -> Optional[dict]:
    """The agent's open bot-lane run (its ``run_start`` record), or None."""
    return runlog.current(agent)


def _strategy_fields(hbot: Hbot) -> dict:
    """The loaded strategy's current on-disk fields, via ``hbot config``."""
    listing = hbot.config_listing()
    strategy = listing.get("strategy") or {}
    fields = strategy.get("fields")
    if not isinstance(fields, dict) or not fields:
        raise BotLaneError(
            "hbot reports no loaded strategy config — cannot hash the artifact"
        )
    return fields


def deploy_bot(
    agent: str,
    config: str,
    sets: Optional[dict[str, Any]] = None,
    *,
    hbot: Optional[Hbot] = None,
    mode: str = "live",
) -> dict:
    """Deploy + start the bot; open the bot run in the agent's register."""
    hbot = hbot or Hbot()
    if current_bot_run(agent) is not None:
        raise BotLaneError(
            f"agent {agent!r} already has an open bot run — stop it first "
            "(one agent manages one bot)"
        )
    record = hbot.deploy(config, sets)
    bot_name = record.get("name") or config
    digest = artifact_hash(_strategy_fields(hbot))
    run_id = f"bot-{bot_name}-{int(time.time())}"
    runlog.append(agent, {
        "type": "run_start",
        "run_id": run_id,
        "artifact_hash": digest,
        "artifact_ref": config,
        "bot_name": bot_name,
        "mode": mode,
        "meta": {"sets": sets or {}},
    })
    return {"run_id": run_id, "bot_name": bot_name, "artifact_hash": digest, **record}


def update_bot_config(
    agent: str, key: str, value: Any, *, hbot: Optional[Hbot] = None
) -> dict:
    """The ONE config-change surface.

    Accepts only fields hbot reports as applying **live** (the engine
    re-reads controller configs every ~10s); anything else is refused —
    it would silently diverge the on-disk config from running behavior.
    On acceptance the run rolls: ``run_stop{"tuned"}`` + ``run_start``
    with the rehashed artifact. Subsequent trades belong to the new run
    by its start timestamp.
    """
    hbot = hbot or Hbot()
    run = current_bot_run(agent)
    if run is None:
        raise BotLaneError(f"agent {agent!r} has no open bot run to tune")
    record = hbot.config(key, value)
    applies = str(record.get("applies") or "")
    if not applies.startswith("live"):
        raise BotLaneError(
            f"field {key!r} applies {applies or 'on next start'!r}, not live — "
            "refused: stop the bot and deploy fresh instead"
        )
    digest = artifact_hash(_strategy_fields(hbot))
    now = time.time()
    runlog.append(agent, {
        "ts": now,
        "type": "run_stop",
        "run_id": run["run_id"],
        "reason": "tuned",
        "detail": f"{key}={value}",
    })
    new_run_id = f"{run['run_id'].rsplit('@', 1)[0]}@{int(now)}"
    runlog.append(agent, {
        "ts": now,
        "type": "run_start",
        "run_id": new_run_id,
        "artifact_hash": digest,
        "artifact_ref": run.get("artifact_ref"),
        "bot_name": run["bot_name"],
        "mode": run.get("mode", "live"),
        "meta": {"tuned_from": run["run_id"], "change": {key: str(value)}},
    })
    return {
        "run_id": new_run_id,
        "previous_run_id": run["run_id"],
        "artifact_hash": digest,
        "applies": applies,
        **{k: v for k, v in record.items() if k in ("key", "value", "scope")},
    }


def stop_bot(
    agent: str,
    *,
    reason: str = "stopped",
    detail: str = "",
    force: bool = False,
    hbot: Optional[Hbot] = None,
) -> dict:
    """Stop the engine (graceful, then ``--force`` on request) and close
    the run. The supervisory guards pass ``reason="objective_breach"``."""
    hbot = hbot or Hbot()
    run = current_bot_run(agent)
    if run is None:
        raise BotLaneError(f"agent {agent!r} has no open bot run to stop")
    try:
        record = hbot.stop(force=force)
    except HbotError as e:
        # A stop that failed must still be visible; the run stays open so
        # the operator retries with force.
        raise BotLaneError(f"hbot stop failed ({e}); run stays open") from e
    runlog.append(agent, {
        "type": "run_stop",
        "run_id": run["run_id"],
        "reason": reason,
        "detail": detail,
    })
    return {"run_id": run["run_id"], "reason": reason, **record}
