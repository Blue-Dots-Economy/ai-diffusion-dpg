"""
agent_core/src/session_context.py

Pure mapper for the ``user_context`` session-bootstrap step: turns the per-call
``metadata.user_context`` object into session/persistent memory writes.

Block: Agent Core, session bootstrap. This module does no I/O and no logging;
the caller (``session_bootstrap``) applies the writes and logs key names and
reasons. Values never appear in ``dropped`` or anywhere else but ``writes``.
Never raises; unexpected failures are reported via ``UserContextOutcome.error``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from src.schema.config import FRAMEWORK_PROTECTED_TARGETS

OUTCOMES: tuple[str, ...] = (
    "applied",
    "overridden",
    "empty",
    "unmapped",
    "coerce_failed",
    "too_long",
    "protected",
)
"""Metric outcome tags for ``user_context_keys_total``."""

_INT_RE = re.compile(r"^[+-]?\d+$", re.ASCII)


def _norm(text: str) -> str:
    """Normalise a key or alias: strip, lower-case, ``-`` to ``_``."""
    return text.strip().lower().replace("-", "_")


@dataclass(frozen=True)
class _KeyRule:
    """Resolved mapping rule for one canonical key."""

    canonical: str
    aliases: tuple[str, ...]
    targets: tuple[str, ...]
    type: str
    values: tuple[str, ...]
    max_length: int
    scope: str


@dataclass(frozen=True)
class UserContextStep:
    """Runtime form of a validated ``user_context`` bootstrap step."""

    rules: tuple[_KeyRule, ...]
    alias_index: dict[str, tuple[_KeyRule, int]]
    empty_values: frozenset[str]
    protected: frozenset[str]

    @classmethod
    def from_config(cls, step: dict, protected: frozenset[str]) -> "UserContextStep":
        """Build the runtime step from its validated config dict.

        Args:
            step: ``UserContextBootstrapStep`` in ``model_dump`` form.
            protected: Framework/connector-protected target names; the step's
                own ``protected_targets`` are added.

        Returns:
            The immutable runtime step.
        """
        rules: list[_KeyRule] = []
        index: dict[str, tuple[_KeyRule, int]] = {}
        for canonical, cfg in step["keys"].items():
            rule = _KeyRule(
                canonical=canonical,
                aliases=tuple(_norm(a) for a in cfg["aliases"]),
                targets=tuple(cfg["targets"]),
                type=cfg.get("type", "string"),
                values=tuple(cfg.get("values", [])),
                max_length=cfg.get("max_length", 200),
                scope=cfg.get("scope", "session"),
            )
            rules.append(rule)
            for pos, alias in enumerate(rule.aliases):
                index.setdefault(alias, (rule, pos))
        return cls(
            rules=tuple(rules),
            alias_index=index,
            empty_values=frozenset(_norm_empty(v) for v in step.get("empty_values", [])),
            protected=frozenset(protected) | frozenset(step.get("protected_targets", [])),
        )


def protected_targets(config: dict | None, step: dict) -> frozenset[str]:
    """Compute the protected target set for a ``user_context`` step.

    Mirrors the load-time check in ``MergedConfig._check_user_context_step``:
    framework fields, every connector's ``invocation_rules.consent_session_fields``
    (read, write, identity and internal connectors — every group the runtime
    consent check covers), and the step's ``protected_targets``.

    Args:
        config: Merged agent_core config dict.
        step: The ``user_context`` step dict.

    Returns:
        Target names a ``user_context`` key may never write.
    """
    protected = set(FRAMEWORK_PROTECTED_TARGETS) | set(step.get("protected_targets") or [])
    connectors = (config or {}).get("connectors") or {}
    for group in ("read", "write", "identity", "internal"):
        for conn in connectors.get(group) or []:
            rules = (conn or {}).get("invocation_rules") or {}
            protected.update(rules.get("consent_session_fields") or [])
    return frozenset(protected)


def _norm_empty(value: str) -> str:
    """Normalise an empty-marker for comparison (trim, case-insensitive)."""
    return value.strip().lower()


@dataclass(frozen=True)
class UserContextOutcome:
    """Result of mapping one ``user_context`` object."""

    writes: list[tuple[str, str, Any]] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    overridden: list[str] = field(default_factory=list)
    dropped: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    """Exception class name if mapping failed unexpectedly (writes are then empty); never a value."""


class _Reject(Exception):
    """Internal: a value failed a check; carries the reason (never the value)."""


def _coerce(rule: _KeyRule, value: Any) -> Any:
    """Coerce a trimmed-or-raw value to the key's declared type.

    Args:
        rule: The key rule.
        value: Incoming value (str, int or float; bool is rejected).

    Returns:
        The coerced value.

    Raises:
        _Reject: With reason ``coerce_failed``.
    """
    if isinstance(value, bool):
        raise _Reject("coerce_failed")
    coerced = None
    if rule.type == "string":
        coerced = _coerce_string(value)
    elif rule.type == "int":
        coerced = _coerce_int(value)
    elif rule.type == "enum":
        coerced = _coerce_enum(rule, value)
    if coerced is None:
        raise _Reject("coerce_failed")
    return coerced


def _coerce_string(value: Any) -> str | None:
    """Coerce a non-bool value to a string, or ``None`` if unsupported.

    Args:
        value: Incoming value.

    Returns:
        The string form, or ``None`` when the type is not str, int or float.
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, int):
        return str(value)
    return None


def _coerce_int(value: Any) -> int | None:
    """Coerce a non-bool value to an int, or ``None`` if not representable.

    Args:
        value: Incoming value.

    Returns:
        The int, or ``None`` when the value is not an int-like number or string.
    """
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if _INT_RE.match(text):
            return int(text)
    return None


def _coerce_enum(rule: _KeyRule, value: Any) -> str | None:
    """Match a string value case-insensitively against the rule's enum values.

    Args:
        rule: The key rule carrying the allowed values.
        value: Incoming value.

    Returns:
        The canonical enum value, or ``None`` when there is no match.
    """
    if not isinstance(value, str):
        return None
    wanted = value.strip().lower()
    for canonical in rule.values:
        if canonical.lower() == wanted:
            return canonical
    return None


def _validate(step: UserContextStep, rule: _KeyRule, value: Any) -> Any:
    """Run empty, length, coerce and protected checks for one value.

    Args:
        step: Runtime step.
        rule: The key rule the value maps to.
        value: Raw incoming value.

    Returns:
        The value ready to write.

    Raises:
        _Reject: With the drop reason.
    """
    if value is None:
        raise _Reject("empty")
    if isinstance(value, str):
        if _norm_empty(value) in step.empty_values:
            raise _Reject("empty")
        text = value.strip()
    elif isinstance(value, bool):
        text = ""
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        raise _Reject("coerce_failed")
    if len(text) > rule.max_length:
        raise _Reject("too_long")
    coerced = _coerce(rule, value)
    if any(t in step.protected for t in rule.targets):
        raise _Reject("protected")
    return coerced


def _has_value(session: Any, target: str) -> bool:
    """Whether ``session[target]`` holds a non-empty value.

    Errors from ``session.get`` propagate to ``apply_user_context``, which
    reports them through ``UserContextOutcome.error``.
    """
    current = session.get(target)
    if current is None:
        return False
    return not (isinstance(current, str) and not current.strip())


def _pick_winners(
    step: UserContextStep, incoming: dict[Any, Any], dropped: dict[str, str]
) -> dict[str, tuple[int, str, Any]]:
    """Validate incoming keys and choose one winning alias per canonical key.

    Args:
        step: Runtime step.
        incoming: The flat ``user_context`` object.
        dropped: Mutated in place: normalised key to drop reason (never a value).

    Returns:
        Map of canonical key to ``(alias position, incoming key, coerced value)``.
    """
    winners: dict[str, tuple[int, str, Any]] = {}
    for raw_key, raw_value in incoming.items():
        if not isinstance(raw_key, str):
            continue
        key = _norm(raw_key)
        hit = step.alias_index.get(key)
        if hit is None:
            dropped[key] = "unmapped"
            continue
        rule, pos = hit
        try:
            value = _validate(step, rule, raw_value)
        except _Reject as rej:
            dropped[key] = str(rej)
            continue
        current = winners.get(rule.canonical)
        if current is None:
            winners[rule.canonical] = (pos, key, value)
        elif pos == current[0]:
            continue  # same normalised key sent twice: keep the first, no collision entry
        elif pos < current[0]:
            dropped[current[1]] = "duplicate"
            winners[rule.canonical] = (pos, key, value)
        else:
            dropped[key] = "duplicate"
    return winners


def apply_user_context(step: UserContextStep, incoming: Any, session: Any) -> UserContextOutcome:
    """Map ``metadata.user_context`` onto memory writes.

    Pure: never mutates ``session`` and never raises. When two incoming keys
    alias the same canonical key, the one whose alias is listed earlier wins and
    the other is dropped with reason ``duplicate``.

    Args:
        step: Runtime step from ``UserContextStep.from_config``.
        incoming: The flat ``user_context`` object (anything else is a no-op).
        session: Current session state, read only to detect overrides.

    Returns:
        Writes as ``(scope, target, value)`` plus applied/overridden canonical
        keys and a ``dropped`` map of key to reason (never a value).
    """
    if not isinstance(incoming, dict):
        return UserContextOutcome()
    try:
        dropped: dict[str, str] = {}
        winners = _pick_winners(step, incoming, dropped)
        outcome = UserContextOutcome(dropped=dropped)
        for rule in step.rules:
            won = winners.get(rule.canonical)
            if won is None:
                continue
            value = won[2]
            if any(_has_value(session, t) for t in rule.targets):
                outcome.overridden.append(rule.canonical)
            outcome.applied.append(rule.canonical)
            outcome.writes.extend((rule.scope, t, value) for t in rule.targets)
        return outcome
    except Exception as exc:
        return UserContextOutcome(error=type(exc).__name__)
