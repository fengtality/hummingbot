"""The config a routine actually runs with, when an agent runs it.

An agent's ``default_config`` is where the improvement loop writes promoted
parameters. Until they reach the routine at call time, promotion changes
nothing an agent does: the params land in ``AGENT.md``, the model calls
``manage_routines`` with whatever it happened to type, and the strategy runs on
its own declared defaults. The loop would then be optimizing a config nobody
executes.

Three layers, narrowest wins:

    routine Config defaults  <  agent default_config  <  the explicit call

The middle layer is the promoted one. The explicit call still wins, because a
one-off ``manage_routines(config={"coin": "SOL"})`` is a deliberate override,
not a mistake — but it is now an override of the agent's config rather than of
nothing at all.

Only keys the routine's ``Config`` declares are forwarded. ``default_config``
also carries run plumbing (``frequency_sec``, ``execution_mode``,
``risk_limits``) that no routine accepts, and passing those through would fail
validation or be silently dropped depending on the model's ``extra`` policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def config_fields(config_class) -> set[str]:
    """The parameter names a routine's Config model accepts."""
    fields = getattr(config_class, "model_fields", None)
    if fields is None:  # pragma: no cover - pydantic v1 shim, not used here
        raise TypeError(
            f"{config_class!r} is not a pydantic BaseModel; a routine's Config "
            "must declare its parameters so the agent's config can be forwarded"
        )
    return set(fields)


@dataclass(frozen=True)
class ResolvedConfig:
    """What the routine will run with, and what was dropped getting there."""

    config: dict[str, Any]
    ignored: tuple[str, ...] = ()

    def note(self) -> str:
        if not self.ignored:
            return ""
        return (
            f"ignored config keys this routine does not declare: "
            f"{', '.join(self.ignored)}"
        )


def resolve_routine_config(
    config_class,
    *,
    default_config: dict | None,
    explicit: dict | None,
) -> ResolvedConfig:
    """Merge the agent's promoted params under an explicit call's params.

    Returns only what the routine declares, so the result is always a valid
    input to ``config_class`` regardless of what else the caller passed.

    An undeclared explicit key is REPORTED, never fatal. Refusing the call
    looked like the honest choice — a caller should not believe they
    configured something they did not — but the failure it creates is far
    worse than the one it prevents. An agent's config legitimately carries
    keys that are not routine params (``venue`` identifies where orders
    trade, not what the signal computes), and refusing on one of them killed
    every signal call for a whole run: no decision section, so no
    ``paper_decision``, so a behavioral gate with nothing to replay. The
    routine runs; the caller is told what was dropped.
    """
    fields = config_fields(config_class)
    resolved = {
        key: value for key, value in (default_config or {}).items() if key in fields
    }
    resolved.update(
        {key: value for key, value in (explicit or {}).items() if key in fields}
    )
    return ResolvedConfig(
        config=resolved, ignored=tuple(sorted(set(explicit or {}) - fields))
    )
