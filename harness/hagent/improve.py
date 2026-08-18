"""Improvement-loop stages (plan phase 5) — one backtester: hummingbot's.

The loop's sequencing lives in the operator's chat session (the
``improve-loop`` skill is the playbook); this module holds the stages it
calls, each a plain function over the same stores. Every candidate is a
controller config for the agent's RUNNING bot — the direct-policy lane
(hagent's own backtester over frozen fixtures) is retired, and the one
expectation engine is hummingbot's, behind ``hbot backtest --json``:

    run_bot_sweep    evaluate a bot-config candidate space: expectations
                     from ``hbot backtest --json`` over explicit walk-forward
                     windows, with the DESIGNED short-eval-run fallback when
                     the engine cannot model the config (exit 4), landing the
                     whole outcome on the experiment log as ONE batch
    stage_and_smoke  archive the immutable candidate and run its
                     zero-capital smoke — ``hbot start --paper`` in a
                     scratch prefix
    verify_candidate ONE definition for every candidate (§3.5): the smoke's
                     observed metrics within declared tolerance of the
                     recorded expectation, verdict recorded either way
    apply_candidate  the one promotion call; the two gates are enforced
                     inside ``ExperimentStore.apply_experiment``, not here.
                     Promotion additionally rolls the running bot —
                     ``update_bot_config`` while every field applies live,
                     else stop + fresh deploy (§3.6)
    abandon_experiment / improvement_status

The stage shapes on the log are unchanged (``experiment_started`` →
``variant_evaluated``* → ``baseline_compared`` → ``candidate_prepared`` →
``candidate_smoked`` → ``candidate_verified`` | ``candidate_rejected``);
the recorded ``expectation.source`` says which engine produced each
expectation (``hbot-backtest``, or ``eval-run`` for the designed fallback).

Nothing here asks for approval or waits for anything: a human is in the
loop by construction, and the only mutation of an authored spec still goes
through ``ExperimentStore.apply_experiment``, which refuses without a
``candidate_verified`` for the exact bytes and a ``baseline_compared`` for
the experiment. A crash in any stage writes nothing and surfaces to the
caller — the log records outcomes, not attempts.

The long stages also register on the §3.8 task substrate
(:func:`register_job_kinds`): submitted as durable jobs from the MCP layer,
run by the backend, results surviving the session.
"""

from __future__ import annotations

import json
from pathlib import Path

from hagent.agents.runstore import new_ulid
from hagent.agents.spec import source_spec_hash

#: Verification tolerance when the experiment declares none: each canonical
#: metric the expectation carries must land within this percentage of it.
DEFAULT_TOLERANCE_PCT = 20.0
#: Deviations are scaled against max(|expected|, this floor) so an
#: expectation near zero does not turn every observation into infinity.
TOLERANCE_FLOOR_QUOTE = 1.0

#: The one answer to a direct-policy candidate anywhere in the loop.
RETIRED_DIRECT_POLICY = (
    "direct-policy candidates are retired — every candidate is a controller "
    'config (candidate_type "bot-config")'
)


class ImprovementError(RuntimeError):
    pass


# -- stores -----------------------------------------------------------------


def _agents(agent_store):
    if agent_store is not None:
        return agent_store
    from hagent.agents.agent import AgentStore

    return AgentStore()


def _experiments(experiment_store):
    if experiment_store is not None:
        return experiment_store
    from hagent.experiments import get_experiment_store

    return get_experiment_store()


def _load(agent_slug: str, agents, experiments):
    """The agent and its experiment log, or a loud error about the contract."""
    agent = agents.get(agent_slug)
    if agent is None:
        raise ImprovementError(f"unknown agent: {agent_slug}")
    if not agent.thesis:
        raise ImprovementError(
            f"agent {agent_slug} has no thesis block; complete S2a intake first"
        )
    if not agent.objective:
        raise ImprovementError(
            f"agent {agent_slug} has no structured objective; complete S2a intake first"
        )
    return agent, experiments.events(agent_slug)


def _group(events: list[dict], experiment_id: str) -> list[dict]:
    group = [e for e in events if e.get("experiment_id") == experiment_id]
    if not group:
        raise ImprovementError(f"unknown experiment: {experiment_id}")
    return group


def _one(events: list[dict], type_: str) -> dict | None:
    return next((e for e in reversed(events) if e.get("type") == type_), None)


def _params_key(params: dict) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)


#: Rejections that measured nothing. A smoke that produced no metric the
#: expectation could be compared against says nothing about the params it was
#: carrying, so it must not close that branch: excluding the params would
#: shrink the search space for a reason unrelated to their merit — while the
#: next-best config fails identically.
UNMEASURED_REJECTIONS = {
    "insufficient_evidence",
}


def _rejection_reason(verdict: dict) -> str:
    """What a `candidate_rejected` actually means for these params.

    An UNMEASURED rejection is not a judgment on the config — the smoke never
    got to compare anything, ``refuted_params`` deliberately leaves the branch
    open, and the next sweep may (correctly) select it again. Saying "refuted
    — the next sweep will exclude them" there is false in both clauses, and it
    reads as an instruction to abandon a candidate whose only failing was that
    nothing happened while it was watched.
    """
    outcome = verdict.get("outcome", "")
    detail = f"/{verdict['diagnosis']}" if verdict.get("diagnosis") else ""
    head = f"the smoke rejected this candidate ({outcome}{detail}); "
    if outcome in UNMEASURED_REJECTIONS:
        return head + (
            "the smoke could not judge these params, so they are NOT refuted and "
            "the next sweep may select them again — re-stage the same config with "
            "a longer smoke (a strategy that acts rarely needs a window long "
            "enough to contain one of its signals)"
        )
    return head + (
        "these params are refuted — the next sweep will exclude them and select "
        "the next-best config"
    )


def refuted_params(events: list[dict]) -> set[str]:
    """Configurations whose recorded outcome says not to circle back.

    Ordinary non-winners are not refuted: only an explicit failed/refuted
    diagnosis, rollback, or overfit outcome closes that branch — plus any
    candidate whose behavioral smoke actually judged it and said no. A
    rejection that could not compare anything is not a judgment (see
    ``UNMEASURED_REJECTIONS``).
    """
    closed = {"refuted", "failed", "overfit", "rolled_back"}
    return {
        _params_key(e.get("params") or {})
        for e in events
        if e.get("params")
        and (
            (
                e.get("type") == "candidate_rejected"
                and e.get("outcome") not in UNMEASURED_REJECTIONS
            )
            or (e.get("type") == "variant_evaluated" and e.get("outcome") in closed)
        )
    }


def _resolve_space(params: dict | None) -> dict:
    """The candidate space you named, normalized.

    Each value may be a scalar (one point on that axis) or a list (several),
    so a single proposed config and a narrowed search are the same input at
    different cardinalities.
    """
    if not params:
        return {}
    space: dict[str, list] = {}
    for key, value in params.items():
        values = list(value) if isinstance(value, (list, tuple)) else [value]
        if not values:
            raise ImprovementError(f"params {key!r} has no values to test")
        space[key] = values
    return space


# -- the bot lane: expectations from hbot, smokes in a scratch prefix ---------


def _grid(space: dict) -> list[dict]:
    """The cartesian product of a resolved candidate space, in stable order."""
    import itertools

    keys = sorted(space)
    return [
        dict(zip(keys, values))
        for values in itertools.product(*(space[key] for key in keys))
    ]


def _write_bot_config(prefix: Path, name: str, fields: dict) -> Path:
    """Author the candidate controller YAML into a scratch prefix's conf dir.

    ``hbot`` resolves configs prefix-relative (4a), so a config written here
    is what a backtest or ``start --paper`` under ``HBOT_PREFIX=<prefix>``
    runs — no ``--set`` plumbing, no writes into the live install.
    """
    from hagent.bots.configs import canonical_yaml

    path = prefix / "conf" / "controllers" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_yaml(fields))
    return path


def _metrics_from_trades(rows: list[dict]) -> dict:
    """Canonical observed metrics from a short bot run's trade rows.

    Delegates to :func:`hagent.bots.performance.metrics_from_trades` — the
    ONE implementation of the canonical observed-metrics schema, shared with
    run performance reads. Deliberately simple: this prices a minutes-long
    zero-capital smoke, and the tolerance verification (§3.5) is what
    absorbs the model's coarseness.
    """
    from hagent.bots.performance import metrics_from_trades

    return metrics_from_trades(rows)


def _default_bot_smoke(
    *, config: str, fields: dict, duration_s: float = 45.0, poll_s: float = 5.0
) -> dict:
    """The bot lane's zero-capital smoke: ``hbot start --paper`` (4c) in a
    SCRATCH prefix (4a), so it runs beside the live bot it is evaluating a
    candidate for. Brief by design — run, poll trades, stop."""
    import tempfile
    import time as _time

    from hagent.bots.hbot import Hbot

    prefix = Path(tempfile.mkdtemp(prefix="hagent-bot-smoke-"))
    _write_bot_config(prefix, config, fields)
    hbot = Hbot(prefix=str(prefix))
    hbot.start(config, paper=True)
    rows: list[dict] = []
    deadline = _time.time() + float(duration_s)
    try:
        while _time.time() < deadline:
            _time.sleep(float(poll_s))
            rows = hbot.trades()
    finally:
        hbot.stop()
    return {
        "run_id": f"bot-paper:{prefix.name}",
        "observed": _metrics_from_trades(rows),
    }


def _default_bot_backtest(*, config: str, fields: dict, window: dict, resolution: str) -> dict:
    """``hbot backtest --json`` (4b) on the candidate config in a scratch
    prefix. Raises ``HbotError(code=CONFIG_ERROR)`` when the engine cannot
    model the config — the caller's designed fallback signal."""
    import tempfile

    from hagent.bots.hbot import Hbot

    prefix = Path(tempfile.mkdtemp(prefix="hagent-bot-backtest-"))
    _write_bot_config(prefix, config, fields)
    return Hbot(prefix=str(prefix)).backtest(
        config,
        start=str(window["start"]),
        end=str(window["end"]),
        resolution=resolution,
    )


def _default_bot_eval_run(*, config: str, fields: dict) -> dict:
    """The short-eval-run expectation source — the bottom of the §3.5
    fallback chain, used only when the backtester cannot model the config."""
    return _default_bot_smoke(config=config, fields=fields, duration_s=120.0, poll_s=10.0)[
        "observed"
    ]


def _mean_metrics(per_window: list[dict]) -> dict:
    """Mean of the numeric canonical fields present in every window."""
    keys = set(per_window[0])
    for metrics in per_window[1:]:
        keys &= set(metrics)
    out: dict[str, float] = {}
    for key in sorted(keys):
        values: list[float] = []
        for metrics in per_window:
            try:
                values.append(float(metrics[key]))
            except (TypeError, ValueError):
                break
        else:
            out[key] = sum(values) / len(values)
    if "net_pnl_quote" not in out:
        raise ImprovementError(
            "hbot backtest returned no net_pnl_quote — the canonical metrics "
            "schema (§3.5) requires it"
        )
    return out


def _bot_expectation(
    fields: dict,
    *,
    config: str,
    windows: list[dict],
    resolution: str,
    backtest_fn=None,
    eval_run_fn=None,
) -> dict:
    """One candidate's expectation: hbot backtest over the walk-forward
    windows, or — when the engine cannot model the config (exit 4) — the
    DESIGNED fallback to a short evaluation run, recorded as such. Never a
    silent switch: the returned ``source`` is what the log carries."""
    from hagent.bots.hbot import CONFIG_ERROR, HbotError

    try:
        per_window = [
            (backtest_fn or _default_bot_backtest)(
                config=config, fields=fields, window=window, resolution=resolution
            )
            for window in windows
        ]
    except HbotError as exc:
        if exc.code != CONFIG_ERROR:
            raise
        metrics = (eval_run_fn or _default_bot_eval_run)(config=config, fields=fields)
        return {
            "source": "eval-run",
            "metrics": dict(metrics),
            "detail": f"hbot backtest cannot model this config: {exc.message[:200]}",
        }
    return {
        "source": "hbot-backtest",
        "metrics": _mean_metrics(per_window),
        "windows": [dict(window) for window in windows],
    }


def run_bot_sweep(
    agent_slug: str,
    *,
    params: dict,
    why: str = "",
    windows: list[dict] | None = None,
    resolution: str = "1m",
    agent_store=None,
    experiment_store=None,
    hbot=None,
    backtest_fn=None,
    eval_run_fn=None,
) -> dict:
    """Evaluate a bot-config candidate space; record the outcome whole.

    Writes the canonical stage shapes: ``experiment_started``
    (``candidate_type: "bot-config"``), one ``variant_evaluated`` per point
    carrying its recorded expectation, and ``baseline_compared`` when a novel
    candidate was selected. The incumbent is the RUNNING bot's config (the
    improve loop evaluates candidates for the bot that exists), backtested
    over the same windows.

    ``windows`` is explicit — ``[{"start": ..., "end": ...}, ...]`` — because
    hbot's backtester re-fetches data for the window it is given; there is no
    frozen fixture to derive one from.

    Every event this stage produces is appended as ONE batch after the sweep
    has succeeded. A sweep that raises writes nothing: no dangling opening
    event, no phantom iteration, the failure surfaces to the caller.
    """
    agents = _agents(agent_store)
    experiments = _experiments(experiment_store)
    agent, events = _load(agent_slug, agents, experiments)

    space = _resolve_space(params)
    if not space:
        raise ImprovementError(
            "a bot-config sweep needs a named candidate space (params) — a "
            "controller config declares no PARAM_SPACE to fall back on"
        )
    if not why.strip():
        raise ImprovementError(
            "a config you supply needs a stated reason; the experiment log "
            "is the memory that stops the loop circling"
        )
    windows = [dict(window) for window in (windows or [])]
    if not windows or not all(w.get("start") and w.get("end") for w in windows):
        raise ImprovementError(
            "a bot-config sweep needs explicit walk-forward windows "
            '([{"start": ..., "end": ...}, ...]) — hbot backtest re-fetches '
            "data for the window it is given"
        )

    from hagent.bots import supervisor

    run = supervisor.current_bot_run(agent_slug)
    if run is None:
        raise ImprovementError(
            f"agent {agent_slug!r} has no open bot run — a bot-config sweep "
            "evaluates candidates for the RUNNING bot (deploy one first)"
        )
    config = str(run.get("artifact_ref") or "")
    base_fields = supervisor._strategy_fields(hbot or supervisor.Hbot())

    def _expect(fields: dict) -> dict:
        return _bot_expectation(
            fields,
            config=config,
            windows=windows,
            resolution=resolution,
            backtest_fn=backtest_fn,
            eval_run_fn=eval_run_fn,
        )

    grid = _grid(space)
    evaluated = [(point, _expect({**base_fields, **point})) for point in grid]
    baseline_expectation = _expect(dict(base_fields))

    def _net(expectation: dict) -> float:
        return float(expectation["metrics"]["net_pnl_quote"])

    refuted = refuted_params(events)
    novel = [
        (point, expectation)
        for point, expectation in evaluated
        if _params_key(point) not in refuted
        and any(str(base_fields.get(key)) != str(value) for key, value in point.items())
    ]
    selected = max(novel, key=lambda item: _net(item[1])) if novel else None

    parent_hash = source_spec_hash(agents.source_text(agent_slug))
    experiment_id = new_ulid()
    iteration = 1 + max((int(e.get("iteration", 0)) for e in events), default=0)
    batch: list[tuple[str, dict]] = [
        (
            "experiment_started",
            {
                "experiment_id": experiment_id,
                "iteration": iteration,
                "parent_spec_hash": parent_hash,
                "candidate_type": "bot-config",
                "strategy": config,
                "bot_fields": dict(base_fields),
                "thesis": agent.thesis,
                "objective": agent.objective,
                "evaluation": {
                    "n_evaluated": len(evaluated),
                    "n_grid": len(grid),
                    "windows": windows,
                    "resolution": resolution,
                },
                "actor": "improve",
            },
        )
    ]
    for point, expectation in evaluated:
        batch.append(
            (
                "variant_evaluated",
                {
                    "experiment_id": experiment_id,
                    "iteration": iteration,
                    "parent_spec_hash": parent_hash,
                    "params": point,
                    "stats": dict(expectation["metrics"]),
                    "expectation": expectation,
                    "outcome": (
                        "selected"
                        if selected is not None and point is selected[0]
                        else (
                            "skipped_refuted"
                            if _params_key(point) in refuted
                            else "not_selected"
                        )
                    ),
                    "actor": "improve",
                },
            )
        )
    delta = None
    if selected is not None:
        delta_quote = _net(selected[1]) - _net(baseline_expectation)
        delta = {
            "baseline_params": {key: base_fields.get(key) for key in space},
            "baseline_metrics": dict(baseline_expectation["metrics"]),
            "baseline_expectation_source": baseline_expectation["source"],
            "delta_quote": delta_quote,
            "verdict": "better" if delta_quote > 0 else "worse",
        }
        batch.append(
            (
                "baseline_compared",
                {
                    "experiment_id": experiment_id,
                    "iteration": iteration,
                    "summary": (
                        f"{delta_quote:+.2f} net quote vs the running config "
                        f"over {len(windows)} window(s) ({delta['verdict']})"
                    ),
                    "feasibility": "undetermined",
                    "feasibility_report": None,
                    "actor": "improve",
                    **delta,
                },
            )
        )
    experiments.append_batch(agent_slug, batch)

    return {
        "status": "evaluated",
        "experiment_id": experiment_id,
        "iteration": iteration,
        "parent_spec_hash": parent_hash,
        "candidate_type": "bot-config",
        "strategy": config,
        "source": "operator",
        "selected_params": dict(selected[0]) if selected is not None else None,
        "expectation": selected[1] if selected is not None else None,
        "baseline_delta": delta,
        "next": (
            "stage_and_smoke the selected params"
            if selected is not None
            else "no novel candidate beat the log's memory — widen the space "
            "or abandon the experiment"
        ),
    }


def _expectation_for(group: list[dict], params: dict) -> dict:
    """The sweep-recorded expectation for exactly these params — the §3.5
    standard the smoke will be verified against. Loud when absent: a
    candidate with no recorded expectation has nothing to be verified
    within tolerance OF."""
    key = _params_key(dict(params))
    for event in reversed(group):
        if (
            event.get("type") == "variant_evaluated"
            and _params_key(event.get("params") or {}) == key
            and event.get("expectation")
        ):
            return dict(event["expectation"])
    raise ImprovementError(
        "this experiment's sweep recorded no expectation for these params; "
        "re-run the sweep (it records one per evaluated variant)"
    )


def stage_and_smoke(
    agent_slug: str,
    experiment_id: str,
    *,
    params: dict,
    why: str,
    tolerance_pct: float = DEFAULT_TOLERANCE_PCT,
    agent_store=None,
    experiment_store=None,
    bot_smoke_fn=None,
) -> dict:
    """Archive the immutable candidate and run its zero-capital smoke.

    One step, because a candidate is not staged until it is being proved.
    Requires the experiment's ``baseline_compared`` to already be on the log —
    the delta is what makes the candidate worth the wall-clock of a smoke, and
    it is what the operator reads at the one approval this loop asks for.

    The candidate is a ``default_config`` patch on the agent spec; the smoke
    is ``hbot start --paper`` in a scratch prefix. The ``candidate_smoked``
    event carries the recorded expectation, the declared ``tolerance_pct``,
    and the smoke's synchronously observed metrics, so the verification is
    fully determined by the log.
    """
    agents = _agents(agent_store)
    experiments = _experiments(experiment_store)
    if agents.get(agent_slug) is None:
        raise ImprovementError(f"unknown agent: {agent_slug}")
    events = experiments.events(agent_slug)
    group = _group(events, experiment_id)
    started = _one(group, "experiment_started")
    if started is None:
        raise ImprovementError(
            f"experiment {experiment_id} has no experiment_started event"
        )
    if _one(group, "baseline_compared") is None:
        raise ImprovementError(
            "this experiment has no baseline comparison on the log; the sweep "
            "records one when it selects a candidate — a candidate with no "
            "delta has no case to stage"
        )
    if _params_key(dict(params)) in refuted_params(events):
        raise ImprovementError(
            "these params are already refuted on the experiment log; a "
            "recorded rejection is not re-litigated by staging it again"
        )
    if str(started.get("candidate_type") or "") != "bot-config":
        raise ImprovementError(RETIRED_DIRECT_POLICY)
    expectation = _expectation_for(group, params)
    iteration = max(int(e.get("iteration", 0)) for e in group)
    staged = experiments.stage_candidate(
        agent_store=agents,
        agent_slug=agent_slug,
        default_config_patch=dict(params),
        expected_parent_hash=str(started.get("parent_spec_hash") or ""),
        experiment_id=experiment_id,
        iteration=iteration,
        why=why,
        actor="improve",
        evidence=[f"experiment://{agent_slug}/{experiment_id}"],
    )
    candidate_hash = staged["candidate_spec_hash"]

    smoke = (bot_smoke_fn or _default_bot_smoke)(
        config=str(started.get("strategy") or ""),
        fields={**dict(started.get("bot_fields") or {}), **dict(params)},
    )
    run_id = str(smoke["run_id"])
    experiments.append(
        agent_slug,
        "candidate_smoked",
        experiment_id=experiment_id,
        iteration=iteration,
        run_id=run_id,
        candidate_spec_hash=candidate_hash,
        candidate_type="bot-config",
        execution_mode="paper",
        expectation=expectation,
        tolerance_pct=float(tolerance_pct),
        actor="improve",
        # The bot smoke is synchronous, so its observed metrics land on the
        # log with the smoke itself; verify reads them back from here.
        observed=dict(smoke["observed"]),
    )
    return {
        "status": "smoke_running",
        "experiment_id": experiment_id,
        "iteration": iteration,
        "run_id": run_id,
        "candidate_spec_hash": candidate_hash,
        "parent_spec_hash": staged["parent_spec_hash"],
        "candidate_type": "bot-config",
        "params": dict(params),
        "expectation": expectation,
        "tolerance_pct": float(tolerance_pct),
        "next": "verify_candidate once the smoke run ends",
    }


def compare_metrics(
    expectation: dict,
    observed: dict,
    tolerance_pct: float,
    *,
    floor_quote: float = TOLERANCE_FLOOR_QUOTE,
) -> dict:
    """The one verification rule (§3.5): every canonical metric the
    expectation carries and the smoke observed must land within the declared
    tolerance of it.

    Deviations are scaled against ``max(|expected|, floor_quote)`` so an
    expectation near zero does not read every observation as infinitely
    wrong. No comparable field at all is an ``insufficient_evidence``
    outcome — an unmeasured rejection, deliberately not a refutation.
    """
    deviations: dict[str, dict] = {}
    within_all = True
    for key in sorted(dict((expectation or {}).get("metrics") or {})):
        expected = float(expectation["metrics"][key])
        try:
            got = float(observed[key])
        except (KeyError, TypeError, ValueError):
            continue
        scale = max(abs(expected), float(floor_quote))
        deviation_pct = abs(got - expected) / scale * 100.0
        within = deviation_pct <= float(tolerance_pct)
        deviations[key] = {
            "expected": expected,
            "observed": got,
            "deviation_pct": round(deviation_pct, 4),
            "within": within,
        }
        within_all = within_all and within
    if not deviations:
        return {
            "outcome": "insufficient_evidence",
            "diagnosis": "no_comparable_metrics",
            "deviations": {},
        }
    return {
        "outcome": "within_tolerance" if within_all else "tolerance_exceeded",
        "diagnosis": None,
        "deviations": deviations,
    }


def verify_candidate(
    agent_slug: str,
    experiment_id: str,
    *,
    experiment_store=None,
) -> dict:
    """ONE definition for every candidate (§3.5): the smoke's observed
    metrics within the declared tolerance of the recorded expectation, the
    verdict recorded either way. ``candidate_verified`` in
    ``ExperimentStore.apply_experiment`` means exactly this.

    Idempotent PER SMOKE: a verdict already recorded for the smoke being asked
    about is returned rather than re-derived — the observed run has not
    changed and neither has the answer.

    Scoped to the run, though, because a rejection is not always final. An
    ``insufficient_evidence`` verdict explicitly means "the smoke observed
    nothing the expectation could be compared against" — retryable, and the
    params it carried are deliberately not refuted. Re-staging appends a NEW
    ``candidate_smoked``, and an unscoped guard answered that newer run with
    the older run's verdict: a stale answer, presented as this smoke's.
    """
    experiments = _experiments(experiment_store)
    events = experiments.events(agent_slug)
    group = _group(events, experiment_id)

    candidate = _one(group, "candidate_prepared")
    if candidate is None:
        raise ImprovementError(
            f"experiment {experiment_id} has no staged candidate to verify"
        )
    smoked = _one(group, "candidate_smoked")
    if smoked is None:
        raise ImprovementError(
            f"experiment {experiment_id} records no smoke run; stage_and_smoke "
            "launches one"
        )
    smoke_run = str(smoked.get("run_id") or "")
    for terminal in ("candidate_verified", "candidate_rejected"):
        prior = _one(group, terminal)
        if prior is not None and str(prior.get("run_id") or "") == smoke_run:
            return {
                "status": terminal,
                "experiment_id": experiment_id,
                "already_recorded": True,
                "run_id": smoke_run,
                "outcome": prior.get("outcome"),
                "diagnosis": prior.get("diagnosis"),
            }

    if str(smoked.get("candidate_type") or "") != "bot-config":
        raise ImprovementError(RETIRED_DIRECT_POLICY)
    candidate_hash = str(candidate.get("candidate_spec_hash") or "")
    params = dict((candidate.get("what_changed") or {}).get("default_config") or {})
    run_id = smoke_run
    iteration = max(int(e.get("iteration", 0)) for e in group)
    expectation = dict(smoked.get("expectation") or {})
    if not expectation.get("metrics"):
        raise ImprovementError(
            "the candidate_smoked event carries no expectation; a smoke with "
            "nothing to be verified against was staged before phase 5 — "
            "re-run the sweep and stage again"
        )
    tolerance_pct = float(smoked.get("tolerance_pct") or DEFAULT_TOLERANCE_PCT)

    observed = smoked.get("observed")
    if observed is None:
        raise ImprovementError(
            "the candidate_smoked event carries no observed metrics — a bot "
            "smoke records them synchronously with the smoke itself; re-run "
            "stage_and_smoke"
        )
    observed = dict(observed)

    verdict = compare_metrics(expectation, observed, tolerance_pct)
    common = {
        "experiment_id": experiment_id,
        "iteration": iteration,
        "run_id": run_id,
        "candidate_spec_hash": candidate_hash,
        "candidate_type": "bot-config",
        "params": params,
        "expectation": expectation,
        "observed": observed,
        "tolerance_pct": tolerance_pct,
        "actor": "improve",
    }
    if verdict["outcome"] != "within_tolerance":
        experiments.append(agent_slug, "candidate_rejected", **common, **verdict)
        return {
            "status": "candidate_rejected",
            "experiment_id": experiment_id,
            "run_id": run_id,
            "candidate_spec_hash": candidate_hash,
            "candidate_type": "bot-config",
            "params": params,
            "outcome": verdict["outcome"],
            "diagnosis": verdict.get("diagnosis"),
            "verdict": verdict,
            "reason": _rejection_reason(verdict),
        }
    experiments.append(
        agent_slug,
        "candidate_verified",
        **common,
        **verdict,
        # The evidence label promotion carries forward (§3.5): a paper smoke
        # within tolerance of a backtest still says nothing about fills.
        execution_claim="execution_unmeasured",
    )
    compared = _one(group, "baseline_compared")
    worst = max(
        (entry["deviation_pct"] for entry in verdict["deviations"].values()),
        default=0.0,
    )
    return {
        "status": "candidate_verified",
        "experiment_id": experiment_id,
        "run_id": run_id,
        "candidate_spec_hash": candidate_hash,
        "candidate_type": "bot-config",
        "params": params,
        "expectation": expectation,
        "observed": observed,
        "tolerance_pct": tolerance_pct,
        "deviations": verdict["deviations"],
        "approval_summary": (
            f"Candidate {candidate_hash[:12]} — "
            f"{(compared or {}).get('summary', '')}. Its smoke landed within "
            f"{tolerance_pct:g}% of the {expectation.get('source', 'recorded')} "
            f"expectation (worst deviation {worst:.1f}%); execution is "
            "unmeasured until it runs live. Promote this immutable config?"
        ),
        "next": "apply_candidate after the operator approves",
    }


def _apply_bot_candidate(agent_slug: str, changed: dict, *, hbot=None) -> dict:
    """Land a promoted bot-config candidate on the RUNNING bot (§3.6).

    ``update_bot_config`` per changed field while every field applies live —
    each accepted change rolls the run, no engine restart. The first field
    hbot refuses as not-live means the whole change set lands by stop +
    fresh deploy instead (the on-disk config a refused set may have touched
    is superseded by the redeploy's ``--set`` overrides).
    """
    from hagent.bots import supervisor

    run = supervisor.current_bot_run(agent_slug)
    if run is None:
        raise ImprovementError(
            f"agent {agent_slug!r} has no open bot run to promote into — "
            "deploy the bot, then apply"
        )
    rolled: dict = {}
    for key, value in changed.items():
        try:
            rolled = supervisor.update_bot_config(agent_slug, key, value, hbot=hbot)
        except supervisor.BotLaneError:
            stopped = supervisor.stop_bot(
                agent_slug,
                reason="stopped",
                detail=f"promoting candidate ({', '.join(sorted(changed))})",
                hbot=hbot,
            )
            deployed = supervisor.deploy_bot(
                agent_slug,
                str(run.get("artifact_ref") or ""),
                dict(changed),
                hbot=hbot,
            )
            return {
                "mode": "redeployed",
                "run_id": deployed["run_id"],
                "artifact_hash": deployed["artifact_hash"],
                "stopped_run_id": stopped["run_id"],
            }
    return {
        "mode": "tuned",
        "run_id": rolled["run_id"],
        "artifact_hash": rolled["artifact_hash"],
        "changes": {key: str(value) for key, value in changed.items()},
    }


def apply_candidate(
    agent_slug: str,
    experiment_id: str,
    *,
    why: str = "",
    ask_id: str | None = None,
    agent_store=None,
    experiment_store=None,
    hbot=None,
) -> dict:
    """Promote the staged candidate into AGENT.md — the one mutation.

    The gates are not here: ``apply_experiment`` itself refuses without a
    ``candidate_verified`` for the exact rendered spec and a
    ``baseline_compared`` for this experiment. This function only finds the
    immutable snapshot the approval was about, then lands the change on the
    running bot per §3.6 (:func:`_apply_bot_candidate`).
    """
    agents = _agents(agent_store)
    experiments = _experiments(experiment_store)
    events = experiments.events(agent_slug)
    group = _group(events, experiment_id)
    candidate = _one(group, "candidate_prepared")
    if candidate is None:
        raise ImprovementError(
            f"experiment {experiment_id} has no immutable candidate snapshot"
        )
    started = _one(group, "experiment_started")
    if str((started or {}).get("candidate_type") or "") != "bot-config":
        raise ImprovementError(RETIRED_DIRECT_POLICY)
    params = dict((candidate.get("what_changed") or {}).get("default_config") or {})
    iteration = max(int(e.get("iteration", 0)) for e in group)
    applied = experiments.apply_experiment(
        agents,
        agent_slug,
        spec_patch={"default_config": params},
        expected_parent_hash=str(candidate.get("parent_spec_hash") or ""),
        expected_candidate_hash=str(candidate.get("candidate_spec_hash") or ""),
        why=(
            why.strip()
            or "operator approved the candidate after a baseline comparison "
            "and a smoke within tolerance of its expectation"
        ),
        evidence=[f"experiment://{agent_slug}/{experiment_id}"],
        actor="user",
        outcome="promoted_within_tolerance",
        ask_id=ask_id,
        experiment_id=experiment_id,
        iteration=iteration,
    )
    bot = _apply_bot_candidate(agent_slug, params, hbot=hbot)
    return {
        "status": "applied",
        "experiment_id": experiment_id,
        "iteration": iteration,
        "spec_hash": applied["new_spec_hash"],
        "candidate_type": "bot-config",
        "params": params,
        "execution_claim": applied.get("execution_claim"),
        "bot": bot,
        "next": (
            "the running bot carries the promoted config "
            f"({bot['mode']}); measure the new run when it has traded"
        ),
    }


def abandon_experiment(
    agent_slug: str,
    experiment_id: str,
    *,
    why: str,
    experiment_store=None,
) -> dict:
    """Close an iteration with its reason on the log — closed, not erased."""
    if not why.strip():
        raise ImprovementError(
            "abandonment needs a stated reason; the experiment log is the "
            "memory that stops the loop circling"
        )
    experiments = _experiments(experiment_store)
    events = experiments.events(agent_slug)
    group = _group(events, experiment_id)
    for closed in ("experiment_applied", "experiment_abandoned"):
        if _one(group, closed) is not None:
            raise ImprovementError(
                f"experiment {experiment_id} is already closed ({closed})"
            )
    iteration = max(int(e.get("iteration", 0)) for e in group)
    experiments.append(
        agent_slug,
        "experiment_abandoned",
        experiment_id=experiment_id,
        iteration=iteration,
        why=why.strip(),
        actor="user",
    )
    return {
        "status": "abandoned",
        "experiment_id": experiment_id,
        "iteration": iteration,
        "why": why.strip(),
    }


def _collapse_runs(types: list[str]) -> list[str]:
    """``[a, b, b, b]`` → ``["a", "b x3"]`` — order kept, repetition counted."""
    out: list[str] = []
    for name in types:
        if out and out[-1].split(" x")[0] == name:
            prior = out[-1]
            count = int(prior.split(" x")[1]) if " x" in prior else 1
            out[-1] = f"{name} x{count + 1}"
        else:
            out.append(str(name))
    return out


def improvement_status(
    agent_slug: str,
    *,
    experiment_store=None,
    limit: int = 5,
) -> dict:
    """Where the loop stands, read from the experiment log.

    One experiment per entry, newest first: its iteration, the ordered event
    types on its log, and the last one — which IS the phase. Approval lives
    in the chat session (§3.8): the operator approving IS the apply call, so
    there is no separate pending-question store to surface.

    Runs of one type are collapsed to ``type xN``: a sweep of a wide space
    writes one ``variant_evaluated`` per point, and sixty identical strings
    tell the reader nothing the count does not.
    """
    experiments = _experiments(experiment_store)
    events = experiments.events(agent_slug)
    groups: dict[str, list[dict]] = {}
    for event in events:
        experiment_id = str(event.get("experiment_id") or "")
        if experiment_id:
            groups.setdefault(experiment_id, []).append(event)
    ordered = sorted(
        groups.items(),
        key=lambda item: max(int(e.get("iteration", 0)) for e in item[1]),
        reverse=True,
    )
    return {
        "agent_slug": agent_slug,
        "experiments": [
            {
                "experiment_id": experiment_id,
                "iteration": max(int(e.get("iteration", 0)) for e in group),
                "events": _collapse_runs([e.get("type") for e in group]),
                "phase": group[-1].get("type"),
                "candidate_spec_hash": next(
                    (
                        e.get("candidate_spec_hash")
                        for e in reversed(group)
                        if e.get("candidate_spec_hash")
                    ),
                    None,
                ),
            }
            for experiment_id, group in ordered[: max(1, int(limit))]
        ],
    }


# -- the §3.8 task substrate: the long stages as durable job kinds ------------


def register_job_kinds() -> None:
    """Register the long improve stages on the job substrate (§3.8).

    Called once at backend startup (the control-handler bootstrap). The MCP
    layer submits these kinds over the control socket and returns
    ``{job_id, status}`` immediately; the backend runs the stage and the
    durable :class:`hagent.jobs.JobStore` record carries the result across
    sessions and restarts. Registration is idempotent — re-registering
    replaces the callable with an identical one.
    """
    import asyncio

    from hagent import jobs

    async def _sweep_job(params: dict):
        params = dict(params)
        agent_slug = str(params.pop("agent_slug"))
        candidate_type = str(params.pop("candidate_type", "bot-config"))
        if candidate_type != "bot-config":
            raise ImprovementError(RETIRED_DIRECT_POLICY)
        return await asyncio.to_thread(lambda: run_bot_sweep(agent_slug, **params))

    async def _smoke_job(params: dict):
        params = dict(params)
        agent_slug = str(params.pop("agent_slug"))
        experiment_id = str(params.pop("experiment_id"))
        return await asyncio.to_thread(
            lambda: stage_and_smoke(agent_slug, experiment_id, **params)
        )

    async def _verify_job(params: dict):
        params = dict(params)
        agent_slug = str(params.pop("agent_slug"))
        experiment_id = str(params.pop("experiment_id"))
        return await asyncio.to_thread(
            lambda: verify_candidate(agent_slug, experiment_id, **params)
        )

    jobs.register_kind("improve.sweep", _sweep_job)
    jobs.register_kind("improve.smoke", _smoke_job)
    jobs.register_kind("improve.verify", _verify_job)
