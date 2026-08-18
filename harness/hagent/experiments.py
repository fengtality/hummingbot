"""S3 append-only experiment history and spec-hash lineage.

The improvement loop may not edit AGENT.md directly.  ``apply_experiment`` is
the R0 mutation surface: it archives both versions, writes a durable prepared
event, atomically replaces the one-file agent spec, then commits an applied
event.  A dangling prepared event is recoverable after a crash.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from hagent.agents.agent import render_agent_source
from hagent.agents.config import AgentConfig
from hagent.agents.runstore import new_ulid, redact
from hagent.agents.spec import source_spec_hash, validate_agent_spec


class ExperimentError(RuntimeError):
    pass


class ExperimentConflictError(ExperimentError):
    pass


def _default_root() -> Path:
    override = os.environ.get("HAGENT_DATA_ROOT")
    return (
        Path(override) if override else Path(__file__).resolve().parent.parent / "data"
    )


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


# R0 changes strategy parameters only.  Cadence, custody, venue, model, and risk
# remain operator-owned and cannot be smuggled through default_config.
_R0_BLOCKED_CONFIG_KEYS = set(AgentConfig.model_fields) | {
    "venue",
    "account",
    "denomination",
}


class ExperimentStore:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else _default_root()
        self._thread_lock = threading.Lock()

    def path(self, agent_slug: str) -> Path:
        return self.root / "experiments" / f"{agent_slug}.jsonl"

    def version_path(self, agent_slug: str, spec_hash: str) -> Path:
        return self.root / "spec-versions" / agent_slug / f"{spec_hash}.md"

    def _lock_path(self, agent_slug: str) -> Path:
        return self.root / "experiments" / f"{agent_slug}.lock"

    @contextmanager
    def _locked(self, agent_slug: str) -> Iterator[Any]:
        import fcntl

        path = self.path(agent_slug)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        with self._thread_lock:
            with open(self._lock_path(agent_slug), "a+", encoding="utf-8") as lock:
                os.chmod(self._lock_path(agent_slug), 0o600)
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    with open(path, "a+", encoding="utf-8") as stream:
                        os.chmod(path, 0o600)
                        yield stream
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _read(stream) -> list[dict]:
        stream.seek(0)
        events: list[dict] = []
        for line_no, raw in enumerate(stream, 1):
            if not raw.endswith("\n"):
                break
            try:
                events.append(json.loads(raw))
            except json.JSONDecodeError as exc:
                raise ExperimentError(
                    f"corrupt experiment stream at line {line_no}"
                ) from exc
        return events

    @staticmethod
    def _append(stream, event: dict) -> dict:
        event = redact(event)
        stream.seek(0, os.SEEK_END)
        stream.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
        return event

    @staticmethod
    def _event(type_: str, agent_slug: str, **payload) -> dict:
        return {
            "v": 1,
            "type": type_,
            "ts": datetime.now(timezone.utc).isoformat(),
            "agent_slug": agent_slug,
            **payload,
        }

    def events(self, agent_slug: str) -> list[dict]:
        with self._locked(agent_slug) as stream:
            return self._read(stream)

    def append(self, agent_slug: str, type_: str, **payload) -> dict:
        """Append a typed experiment/lifecycle event without mutating a spec."""
        event = self._event(type_, agent_slug, **payload)
        with self._locked(agent_slug) as stream:
            return self._append(stream, event)

    def append_batch(self, agent_slug: str, batch: list[tuple[str, dict]]) -> list[dict]:
        """Append several typed events under one lock, all prepared up front.

        This is how a whole evaluation lands on the log at once: the caller
        computes everything first, and a failure anywhere before this call
        writes nothing — so the log can never hold an opening event with no
        outcome behind it.
        """
        events = [self._event(type_, agent_slug, **payload) for type_, payload in batch]
        with self._locked(agent_slug) as stream:
            return [self._append(stream, event) for event in events]

    @staticmethod
    def _iteration(events: list[dict]) -> int:
        return 1 + max((int(e.get("iteration", 0)) for e in events), default=0)

    def _archive(self, agent_slug: str, spec_hash: str, text: str) -> Path:
        if source_spec_hash(text) != spec_hash:
            raise ExperimentError("spec archive hash mismatch")
        path = self.version_path(agent_slug, spec_hash)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        if path.exists():
            if path.read_text() != text:
                raise ExperimentConflictError(
                    f"version archive collision for {agent_slug}/{spec_hash}"
                )
            return path
        tmp = path.with_suffix(f".tmp-{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return path

    @staticmethod
    def _replace_spec(path: Path, text: str) -> None:
        tmp = path.with_name(f".{path.name}.experiment-{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        try:
            dfd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    @staticmethod
    def _recover_dangling(stream, events: list[dict], current_hash: str) -> list[dict]:
        applied = {
            e.get("experiment_id")
            for e in events
            if e.get("type") == "experiment_applied"
        }
        for prepared in reversed(events):
            if prepared.get("type") != "experiment_prepared":
                continue
            if prepared.get("experiment_id") in applied:
                continue
            if prepared.get("new_spec_hash") == current_hash:
                recovered = dict(prepared)
                recovered["type"] = "experiment_applied"
                recovered["ts"] = datetime.now(timezone.utc).isoformat()
                recovered["recovered"] = True
                ExperimentStore._append(stream, recovered)
                events.append(recovered)
            break
        return events

    @staticmethod
    def _validate_r0_patch(default_config_patch: dict) -> None:
        if not isinstance(default_config_patch, dict) or not default_config_patch:
            raise ValueError("R0 default_config patch must be a non-empty mapping")
        blocked = sorted(set(default_config_patch) & _R0_BLOCKED_CONFIG_KEYS)
        if blocked:
            raise ValueError(
                f"S3 R0 may not change operator-owned config fields: {blocked}"
            )

    @staticmethod
    def _candidate_source(agent, default_config_patch: dict) -> tuple[str, str]:
        candidate = copy.deepcopy(agent)
        candidate.default_config = _deep_merge(
            candidate.default_config, default_config_patch
        )
        validate_agent_spec(candidate)
        text = render_agent_source(candidate)
        return text, source_spec_hash(text)

    def read_spec_version(self, agent_slug: str, spec_hash: str) -> str:
        path = self.version_path(agent_slug, spec_hash)
        if not path.exists():
            raise ExperimentError(f"unknown archived spec: {agent_slug}/{spec_hash}")
        text = path.read_text()
        if source_spec_hash(text) != spec_hash:
            raise ExperimentError("archived spec failed its content hash")
        return text

    def stage_candidate(
        self,
        *,
        agent_store,
        agent_slug: str,
        default_config_patch: dict,
        expected_parent_hash: str,
        experiment_id: str,
        iteration: int,
        why: str,
        actor: str = "improve",
        evidence: list[str] | None = None,
    ) -> dict:
        """Archive an immutable R0 candidate for paper without changing AGENT.md."""
        self._validate_r0_patch(default_config_patch)
        if not experiment_id or iteration < 1 or not why.strip() or not actor.strip():
            raise ValueError(
                "experiment_id, positive iteration, why, and actor are required"
            )
        agent = agent_store.get(agent_slug)
        if agent is None:
            raise ExperimentError(f"unknown agent: {agent_slug}")

        with self._locked(agent_slug) as stream:
            events = self._read(stream)
            prior = next(
                (
                    event
                    for event in reversed(events)
                    if event.get("type") == "candidate_prepared"
                    and event.get("experiment_id") == experiment_id
                ),
                None,
            )
            current_text = agent_store.source_text(agent_slug)
            current_hash = source_spec_hash(current_text)
            if current_hash != expected_parent_hash:
                raise ExperimentConflictError(
                    f"parent spec hash changed: expected {expected_parent_hash}, "
                    f"current {current_hash}"
                )
            candidate_text, candidate_hash = self._candidate_source(
                agent, default_config_patch
            )
            if candidate_hash == current_hash:
                raise ExperimentConflictError("candidate produces no spec change")
            if prior is not None:
                if (
                    prior.get("candidate_spec_hash") == candidate_hash
                    and prior.get("parent_spec_hash") == current_hash
                ):
                    return prior
                raise ExperimentConflictError(
                    f"experiment {experiment_id} already staged a different candidate"
                )

            self._archive(agent_slug, current_hash, current_text)
            self._archive(agent_slug, candidate_hash, candidate_text)
            event = self._event(
                "candidate_prepared",
                agent_slug,
                experiment_id=experiment_id,
                iteration=iteration,
                parent_spec_hash=current_hash,
                candidate_spec_hash=candidate_hash,
                what_changed={"default_config": dict(default_config_patch)},
                why=why.strip(),
                evidence=list(evidence or []),
                actor=actor.strip(),
            )
            return self._append(stream, event)

    def apply_experiment(
        self,
        agent_store,
        agent_slug: str,
        *,
        spec_patch: dict,
        expected_parent_hash: str,
        why: str,
        actor: str,
        evidence: list[str] | None = None,
        outcome: str = "",
        ask_id: str | None = None,
        experiment_id: str | None = None,
        iteration: int | None = None,
        expected_candidate_hash: str | None = None,
        execution_claim: str = "",
    ) -> dict:
        """Apply one R0 parameter mutation through a recoverable write-ahead log.

        Fail-closed on the two gates: the experiment log must already hold a
        ``candidate_verified`` for the exact rendered spec hash and a
        ``baseline_compared`` for this experiment. Sequencing is whoever calls
        the tools in whatever order; the evidence requirement is this function.
        """
        if set(spec_patch) != {"default_config"} or not isinstance(
            spec_patch.get("default_config"), dict
        ):
            raise ValueError(
                "S3 v1 apply_experiment is the R0 surface: only a default_config "
                "strategy-parameter patch is allowed"
            )
        blocked = sorted(set(spec_patch["default_config"]) & _R0_BLOCKED_CONFIG_KEYS)
        if blocked:
            raise ValueError(
                f"S3 R0 may not change operator-owned config fields: {blocked}"
            )
        if not why.strip() or not actor.strip():
            raise ValueError("why and actor are required")

        agent = agent_store.get(agent_slug)
        if agent is None:
            raise ExperimentError(f"unknown agent: {agent_slug}")
        path = agent.path

        with self._locked(agent_slug) as stream:
            events = self._read(stream)
            current_text = agent_store.source_text(agent_slug)
            current_hash = source_spec_hash(current_text)
            events = self._recover_dangling(stream, events, current_hash)
            if experiment_id:
                prior_applied = next(
                    (
                        event
                        for event in reversed(events)
                        if event.get("type") == "experiment_applied"
                        and event.get("experiment_id") == experiment_id
                    ),
                    None,
                )
                if prior_applied is not None:
                    if (
                        prior_applied.get("new_spec_hash") == current_hash
                        and prior_applied.get("parent_spec_hash")
                        == expected_parent_hash
                        and prior_applied.get("what_changed") == spec_patch
                    ):
                        return prior_applied
                    raise ExperimentConflictError(
                        f"experiment {experiment_id} is already applied with different content"
                    )
            if current_hash != expected_parent_hash:
                raise ExperimentConflictError(
                    f"parent spec hash changed: expected {expected_parent_hash}, "
                    f"current {current_hash}"
                )

            candidate = copy.deepcopy(agent)
            candidate.default_config = _deep_merge(
                candidate.default_config, spec_patch["default_config"]
            )
            validate_agent_spec(candidate)
            new_text = render_agent_source(candidate)
            new_hash = source_spec_hash(new_text)
            if new_hash == current_hash:
                raise ExperimentConflictError("experiment produces no spec change")
            if expected_candidate_hash and new_hash != expected_candidate_hash:
                raise ExperimentConflictError(
                    "approved candidate hash does not match the rendered spec: "
                    f"expected {expected_candidate_hash}, rendered {new_hash}"
                )

            # The two gates live HERE, at the mutation surface, not in whatever
            # sequenced the calls that led to this one. The log must already
            # hold behavioral parity for the exact bytes being applied and a
            # baseline delta for this experiment — an approval cannot conjure
            # evidence that was never collected, and a caller cannot skip what
            # this function refuses to do.
            verified = next(
                (
                    e
                    for e in reversed(events)
                    if e.get("type") == "candidate_verified"
                    and e.get("candidate_spec_hash") == new_hash
                ),
                None,
            )
            if verified is None:
                raise ExperimentError(
                    "apply requires a candidate_verified event for the exact "
                    f"rendered spec ({new_hash}); the behavioral smoke has not "
                    "proved this candidate"
                )
            compared = next(
                (
                    e
                    for e in reversed(events)
                    if e.get("type") == "baseline_compared"
                    and e.get("experiment_id") == experiment_id
                ),
                None,
            )
            if compared is None:
                raise ExperimentError(
                    "apply requires a baseline_compared event for this "
                    "experiment; a candidate with no recorded delta against "
                    "the running config has no case to apply"
                )
            execution_claim = execution_claim or str(
                verified.get("execution_claim") or "execution_unmeasured"
            )

            self._archive(agent_slug, current_hash, current_text)
            self._archive(agent_slug, new_hash, new_text)
            experiment_id = experiment_id or new_ulid()
            iteration = iteration or self._iteration(events)
            common = {
                "experiment_id": experiment_id,
                "iteration": iteration,
                "parent_spec_hash": current_hash,
                "new_spec_hash": new_hash,
                "what_changed": spec_patch,
                "why": why.strip(),
                "evidence": list(evidence or []),
                "outcome": outcome,
                # What the promoted config's performance evidence actually is.
                # Behavioral parity says the code is deterministic and the
                # agent submits what it proposed; it says nothing about fills.
                # The label rides the applied event so lineage never has to
                # infer it.
                "execution_claim": execution_claim,
                "actor": actor.strip(),
                "ask_id": ask_id,
            }
            prepared = self._event("experiment_prepared", agent_slug, **common)
            self._append(stream, prepared)
            self._replace_spec(path, new_text)
            applied = self._event("experiment_applied", agent_slug, **common)
            self._append(stream, applied)
            return applied

    def rollback(
        self,
        agent_store,
        agent_slug: str,
        *,
        target_hash: str,
        expected_current_hash: str,
        why: str,
        actor: str,
        ask_id: str | None = None,
    ) -> dict:
        target = self.version_path(agent_slug, target_hash)
        if not target.exists():
            raise ExperimentError(f"unknown archived spec: {target_hash}")
        target_text = target.read_text()
        if source_spec_hash(target_text) != target_hash:
            raise ExperimentError("archived rollback target failed its hash")

        agent = agent_store.get(agent_slug)
        if agent is None:
            raise ExperimentError(f"unknown agent: {agent_slug}")
        with self._locked(agent_slug) as stream:
            current_text = agent_store.source_text(agent_slug)
            current_hash = source_spec_hash(current_text)
            if current_hash != expected_current_hash:
                raise ExperimentConflictError(
                    f"current spec hash changed: expected {expected_current_hash}, "
                    f"current {current_hash}"
                )
            self._archive(agent_slug, current_hash, current_text)
            self._replace_spec(agent.path, target_text)
            event = self._event(
                "experiment_rolled_back",
                agent_slug,
                experiment_id=new_ulid(),
                iteration=self._iteration(self._read(stream)),
                parent_spec_hash=current_hash,
                new_spec_hash=target_hash,
                what_changed={"rollback_to": target_hash},
                why=why.strip(),
                evidence=[],
                outcome="rolled_back",
                actor=actor.strip(),
                ask_id=ask_id,
            )
            self._append(stream, event)
            return event


_experiment_store: ExperimentStore | None = None


def get_experiment_store() -> ExperimentStore:
    global _experiment_store
    if _experiment_store is None:
        _experiment_store = ExperimentStore()
    return _experiment_store


def set_experiment_store(store: ExperimentStore | None) -> None:
    global _experiment_store
    _experiment_store = store
