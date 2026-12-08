"""
agent_core/src/session_bootstrap.py

Session bootstrap (session-bootstrap spec §5): config-declared `tool` steps run
deterministically on the first turn of a session, before routing. Results go
through the same paths as a live call — session_mapping values into session
state, the projected result into the tool-result store (origin "bootstrap").

A `user_context` step (session-user-context spec §6.3) maps the per-call
``metadata.user_context`` object onto memory writes. It is folded in at its
config position, so a later step wins on a shared target; it does no I/O and
is never subject to the tool-step deadline.

Pure unit: all I/O is injected, so the sync and stream paths share one logic.
Never raises into the turn.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from src.models import ToolCall, ToolResult
from src.session_context import UserContextStep, apply_user_context, protected_targets
from src.tool_results import ToolResultPolicies, TurnToolCache

logger = logging.getLogger(__name__)

_LOG_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$", re.ASCII)
_MAX_LOGGED_DROPPED = 32
_MAX_LOGGED_KEY_LENGTH = 64
_OP_USER_CONTEXT = "session_bootstrap.user_context"
_OP_RUN = "session_bootstrap.run"
_OP_PERSIST = "session_bootstrap.persist"
_OP_PERSIST_ERROR = "session_bootstrap.persist_error"


def _dropped_log_fields(dropped: dict[str, str]) -> dict[str, Any]:
    """Bound the dropped-key log fields; caller-supplied names are untrusted.

    MCP and other direct callers reach Agent Core without the bridge's caps,
    so the key names are bounded here: at most 32 names, each cut to 64
    characters. A key that does not match the plain key pattern is counted
    only, never logged, since its text may be arbitrary caller data.

    Args:
        dropped: Map of dropped (normalised) key to reason.

    Returns:
        ``dropped`` (bounded name→reason map), ``dropped_count`` (all dropped
        keys) and ``dropped_invalid_key_count`` (keys logged as a count only).
    """
    logged: dict[str, str] = {}
    invalid = 0
    for name, reason in dropped.items():
        if not _LOG_KEY_RE.match(name):
            invalid += 1
            continue
        if len(logged) < _MAX_LOGGED_DROPPED:
            logged[name[:_MAX_LOGGED_KEY_LENGTH]] = reason
    return {"dropped": logged, "dropped_count": len(dropped), "dropped_invalid_key_count": invalid}

LATCH = "bootstrap_done"
USER_CONTEXT = "user_context"
"""Outcome key and step label for the ``user_context`` step."""

_counter = None
_uc_counter = None


def _outcome_counter():
    global _counter
    if _counter is None:
        from opentelemetry import metrics
        _counter = metrics.get_meter("agent_core.session_bootstrap").create_counter(
            "agent_core.session_bootstrap.outcomes_total",
            description="Session bootstrap step outcomes, tagged by tool and outcome.",
        )
    return _counter


def _user_context_counter():
    global _uc_counter
    if _uc_counter is None:
        from opentelemetry import metrics
        _uc_counter = metrics.get_meter("agent_core.session_bootstrap").create_counter(
            "agent_core.session_bootstrap.user_context_keys_total",
            description="user_context keys by outcome (applied, overridden or drop reason).",
        )
    return _uc_counter


def _count_user_context(tags: list[str]) -> None:
    """Increment the per-key counter once per tag; tags are fixed outcome/reason strings."""
    try:
        counter = _user_context_counter()
        for tag in tags:
            counter.add(1, {"outcome": tag})
    except Exception:  # metrics must never break a turn
        pass


def _record(tool: str, outcome: str, latency_ms: int) -> None:
    logger.info("session_bootstrap", extra={
        "operation": "session_bootstrap.step", "status": "success" if outcome == "ok" else outcome,
        "tool": tool, "outcome": outcome, "latency_ms": latency_ms})
    try:
        _outcome_counter().add(1, {"tool": tool, "outcome": outcome})
    except Exception:  # metrics must never break a turn
        pass


@dataclass(frozen=True)
class BootstrapStep:
    """One `tool` step."""

    tool: str
    args: dict
    requires_consent: bool = False


@dataclass(frozen=True)
class BootstrapReport:
    """Outcome per tool and total latency, for logging."""

    outcomes: dict
    latency_ms: int


Step = BootstrapStep | UserContextStep


def _label(step: Step) -> str:
    return step.tool if isinstance(step, BootstrapStep) else USER_CONTEXT


class SessionBootstrap:
    """Runs the configured steps once per session.

    Args:
        steps: Steps in config order (``tool`` and ``user_context``).
        timeout_ms: Budget for the whole bootstrap.
        policies: Tool-result cache policies (Spec A).
        shape: Optional result shaper applied to each result before it is cached.
    """

    def __init__(self, steps: list[Step], timeout_ms: int, policies: ToolResultPolicies,
                 shape: Callable[[ToolResult], ToolResult] | None = None) -> None:
        self._shape = shape
        self._steps = steps
        self._timeout_s = timeout_ms / 1000
        self._policies = policies

    @classmethod
    def from_config(cls, config: dict | None, policies: ToolResultPolicies,
                    shape: Callable[[ToolResult], ToolResult] | None = None) -> "SessionBootstrap | None":
        """Build from the merged (schema-validated) agent_core config; None when not configured."""
        sb = (config or {}).get("session_bootstrap")
        if not isinstance(sb, dict) or not sb.get("steps"):
            return None
        steps: list[Step] = []
        for s in sb["steps"]:
            if s.get("type", "tool") == USER_CONTEXT:
                steps.append(UserContextStep.from_config(s, protected_targets(config, s)))
            else:
                steps.append(BootstrapStep(tool=str(s["tool"]), args=dict(s.get("args") or {}),
                                           requires_consent=bool(s.get("requires_consent", False))))
        return cls(steps, int(sb.get("timeout_ms", 1500)), policies, shape)

    @property
    def has_tool_steps(self) -> bool:
        """True when at least one ``tool`` step is configured (needs a gateway)."""
        return any(isinstance(s, BootstrapStep) for s in self._steps)

    def needed(self, bundle) -> bool:
        """True when this session has not been bootstrapped yet."""
        return not bool((getattr(bundle, "session", None) or {}).get(LATCH))

    def _call(self, i: int, step: BootstrapStep) -> ToolCall:
        return ToolCall(tool_name=step.tool, tool_use_id=f"bootstrap-{i}", input_params=dict(step.args))

    def _apply(self, bundle, cache: TurnToolCache, call: ToolCall, result: ToolResult,
               writes: list) -> str:
        """Fold one result into this turn's state; returns the outcome.

        Session values are applied even when the call failed: a connector may
        map them out of an error body (``session_mapping.on_error``), and that
        is the only place a rejection reason is carried. Only the tool-result
        cache entry is withheld, so the model never sees a failed result.
        """
        result = self._shape(result) if self._shape is not None else result
        for key, value in (result.session_values or {}).items():
            bundle.session[key] = value
            writes.append((key, value))
        if not result.success:
            return "failed"
        entry = cache.after_call(call, result, origin="bootstrap")
        if entry is not None:
            bundle.tool_results.append(entry)
        return "ok"

    def _user_context(self, bundle, step: UserContextStep, user_context: dict | None,
                      writes: list, persistent: list) -> str:
        """Fold the ``user_context`` step into this turn's state; returns the outcome.

        Session writes go to ``bundle.session`` immediately (so later steps and
        routing see them) and onto ``writes``; persistent writes onto
        ``persistent``. Logs key names and reasons only, never values.

        Args:
            bundle: This turn's context bundle; ``session`` is mutated.
            step: The runtime ``user_context`` step.
            user_context: The turn's ``metadata.user_context`` (may be None).
            writes: Session ``(key, value)`` writes, in config order.
            persistent: Persistent ``(key, value)`` writes.

        Returns:
            ``"ok"``, ``"skipped"`` (no input) or ``"failed"``.
        """
        t0 = time.monotonic()
        if not isinstance(user_context, dict) or not user_context:
            logger.info(_OP_USER_CONTEXT, extra={
                "operation": _OP_USER_CONTEXT, "status": "skipped",
                "latency_ms": int((time.monotonic() - t0) * 1000)})
            return "skipped"
        outcome = apply_user_context(step, user_context, bundle.session)
        if outcome.error is not None:
            logger.error(_OP_USER_CONTEXT, extra={
                "operation": _OP_USER_CONTEXT, "status": "failure",
                "error": outcome.error, "latency_ms": int((time.monotonic() - t0) * 1000)})
            _count_user_context(["error"])
            return "failed"
        try:
            session_writes = [(t, v) for scope, t, v in outcome.writes if scope != "persistent"]
            persistent_writes = [(t, v) for scope, t, v in outcome.writes if scope == "persistent"]
            for target, value in session_writes:
                bundle.session[target] = value
        except Exception as e:                            # nothing reaches the shared lists
            logger.error(_OP_USER_CONTEXT, extra={  # NOSONAR(python:S8572): type only, no traceback (may carry values)
                "operation": _OP_USER_CONTEXT, "status": "failure",
                "error": type(e).__name__, "latency_ms": int((time.monotonic() - t0) * 1000)})
            _count_user_context(["error"])
            return "failed"
        writes.extend(session_writes)
        persistent.extend(persistent_writes)
        overridden = set(outcome.overridden)
        logger.info(_OP_USER_CONTEXT, extra={
            "operation": _OP_USER_CONTEXT, "status": "success",
            "applied": list(outcome.applied), "overridden": list(outcome.overridden),
            **_dropped_log_fields(outcome.dropped),
            "latency_ms": int((time.monotonic() - t0) * 1000)})
        _count_user_context(
            ["overridden" if k in overridden else "applied" for k in outcome.applied]
            + list(outcome.dropped.values()))
        return "ok"

    def _skip_latched(self, bundle) -> BootstrapReport | None:
        """Return an empty report when the session is already bootstrapped."""
        if self.needed(bundle):
            return None
        logger.debug("session_bootstrap.already_done", extra={
            "operation": _OP_RUN, "status": "skipped"})
        return BootstrapReport(outcomes={}, latency_ms=0)

    @staticmethod
    def _warn_no_persistent_writer(persistent: list) -> None:
        logger.warning("session_bootstrap.persistent_skipped", extra={
            "operation": _OP_PERSIST, "status": "skipped",
            "reason": "no_write_persistent", "targets": [k for k, _ in persistent]})

    def _finish(self, start: float, outcomes: dict) -> BootstrapReport:
        latency = int((time.monotonic() - start) * 1000)
        all_ok = all(o in ("ok", "skipped") for o in outcomes.values())
        mark = "✓" if all_ok else "✗"
        logger.info("  [STEP 1b] Session bootstrap  %s  tools=%s  outcomes=%s  latency=%dms",
                    mark, [_label(s) for s in self._steps], outcomes, latency)
        logger.info("session_bootstrap.turn", extra={
            "operation": _OP_RUN, "status": "success" if all_ok else "failure", "latency_ms": latency})
        return BootstrapReport(outcomes=outcomes, latency_ms=latency)

    def run_sync(self, bundle, *, execute: Callable[[ToolCall], ToolResult],
                 check_consent: Callable[[str], bool], write_session: Callable[[str, Any], None],
                 apply_tool_results: Callable[[dict], None], user_context: dict | None = None,
                 write_persistent: Callable[[str, Any], None] | None = None) -> BootstrapReport:
        """Run steps in order on the sync path. Never raises.

        Args:
            bundle: This turn's context bundle; mutated in place.
            execute: Runs one tool call.
            check_consent: Consent check for ``requires_consent`` steps.
            write_session: Persists one session value.
            apply_tool_results: Persists the tool-result cache batch.
            user_context: The turn's ``metadata.user_context``, if any.
            write_persistent: Persists one persistent (user) memory value.

        Returns:
            Outcome per step label and total latency; empty when already latched.
        """
        if (latched := self._skip_latched(bundle)) is not None:
            return latched
        start = time.monotonic()
        outcomes: dict = {}
        bundle.session[LATCH] = True
        try:
            write_session(LATCH, True)
        except Exception as e:
            logger.error("session_bootstrap.latch_error", extra={
                "operation": _OP_RUN, "status": "failure", "error": type(e).__name__})
        cache = TurnToolCache(self._policies, [], bundle.session)
        writes: list = []
        persistent: list = []
        deadline = start + self._timeout_s
        for i, step in enumerate(self._steps):
            if isinstance(step, UserContextStep):         # no I/O, outside the deadline
                outcomes[USER_CONTEXT] = self._user_context(bundle, step, user_context, writes, persistent)
                continue
            t0 = time.monotonic()
            try:
                outcomes[step.tool] = self._run_tool_step_sync(
                    i, step, t0, deadline, bundle, cache, writes, execute, check_consent)
            except Exception as e:
                logger.error("session_bootstrap.step_error", extra={
                    "operation": "session_bootstrap.step", "status": "failure",
                    "tool": step.tool, "error": type(e).__name__})
                outcomes[step.tool] = "failed"
            _record(step.tool, outcomes[step.tool], int((time.monotonic() - t0) * 1000))
        self._persist_sync(cache, writes, write_session, apply_tool_results)
        self._persist_persistent_sync(persistent, write_persistent)
        return self._finish(start, outcomes)

    def _run_tool_step_sync(self, i, step, t0, deadline, bundle, cache, writes,
                            execute, check_consent) -> str:
        """Run one tool step on the sync path and return its outcome label.

        May raise; the caller logs and maps any exception to ``"failed"``.

        Args:
            i: Step index in config order.
            step: The tool step.
            t0: Monotonic time the step started.
            deadline: Monotonic deadline for the whole bootstrap.
            bundle: This turn's context bundle; mutated in place.
            cache: Per-turn tool-result cache.
            writes: Session ``(key, value)`` writes, extended in place.
            execute: Runs one tool call.
            check_consent: Consent check for ``requires_consent`` steps.

        Returns:
            ``"timeout"``, ``"skipped_consent"`` or the ``_apply`` outcome.
        """
        if t0 >= deadline:
            return "timeout"
        if step.requires_consent and not check_consent(step.tool):
            return "skipped_consent"
        call = self._call(i, step)
        result = execute(call)
        if time.monotonic() > deadline:
            return "timeout"                                 # late: discarded, never written
        return self._apply(bundle, cache, call, result, writes)

    def _persist_sync(self, cache, writes, write_session, apply_tool_results) -> None:
        try:
            for key, value in writes:
                write_session(key, value)
            if cache.has_pending():
                apply_tool_results(cache.drain_batch())
        except Exception as e:
            logger.error(_OP_PERSIST_ERROR, extra={
                "operation": _OP_PERSIST, "status": "failure", "error": type(e).__name__})

    def _persist_persistent_sync(self, persistent: list, write_persistent) -> None:
        if not persistent:
            return
        if write_persistent is None:
            self._warn_no_persistent_writer(persistent)
            return
        try:
            for key, value in persistent:
                write_persistent(key, value)
        except Exception as e:
            logger.error(_OP_PERSIST_ERROR, extra={  # NOSONAR(python:S8572): type only, no traceback (may carry values)
                "operation": _OP_PERSIST, "status": "failure",
                "scope": "persistent", "error": type(e).__name__})

    async def run_async(self, bundle, *, execute: Callable[[ToolCall], Awaitable[ToolResult]],
                        check_consent: Callable[[str], Awaitable[bool]],
                        write_session: Callable[[str, Any], Awaitable[None]],
                        apply_tool_results: Callable[[dict], Awaitable[None]],
                        user_context: dict | None = None,
                        write_persistent: Callable[[str, Any], Awaitable[None]] | None = None,
                        ) -> BootstrapReport:
        """Run tool steps concurrently on the stream path within the budget. Never raises.

        Results (and the ``user_context`` step) are folded in config order.

        Args:
            bundle: This turn's context bundle; mutated in place.
            execute: Runs one tool call.
            check_consent: Consent check for ``requires_consent`` steps.
            write_session: Persists one session value.
            apply_tool_results: Persists the tool-result cache batch.
            user_context: The turn's ``metadata.user_context``, if any.
            write_persistent: Persists one persistent (user) memory value.

        Returns:
            Outcome per step label and total latency; empty when already latched.
        """
        if (latched := self._skip_latched(bundle)) is not None:
            return latched
        start = time.monotonic()
        outcomes: dict = {}
        bundle.session[LATCH] = True
        try:
            await write_session(LATCH, True)
        except Exception as e:
            logger.error("session_bootstrap.latch_error", extra={
                "operation": _OP_RUN, "status": "failure", "error": type(e).__name__})
        cache = TurnToolCache(self._policies, [], bundle.session)
        writes: list = []
        persistent: list = []

        # A user_context step ahead of every tool step is folded before the tasks
        # start, so tools see its values in session (matching the sync path).
        # It keeps its config-order slot for persistence and reporting.
        prefolded: set[int] = set()
        for i, step in enumerate(self._steps):
            if isinstance(step, BootstrapStep):
                break
            outcomes[USER_CONTEXT] = self._user_context(bundle, step, user_context, writes, persistent)
            prefolded.add(i)

        async def one(i: int, step: BootstrapStep):
            if step.requires_consent and not await check_consent(step.tool):
                return i, step, None, "skipped_consent"
            call = self._call(i, step)
            return i, step, (call, await execute(call)), None

        tasks = {i: asyncio.ensure_future(one(i, s)) for i, s in enumerate(self._steps)
                 if isinstance(s, BootstrapStep)}
        done, pending = set(), set()
        if tasks:
            try:
                done, pending = await asyncio.wait(tasks.values(), timeout=self._timeout_s)
            except Exception as e:
                logger.error("session_bootstrap.wait_error", extra={
                    "operation": _OP_RUN, "status": "failure", "error": type(e).__name__})
                done, pending = set(), set(tasks.values())
        pending_ids = {id(t) for t in pending}
        for t in pending:
            t.cancel()
        if pending:                                       # reap cancelled tasks; no leaked exceptions
            await asyncio.gather(*pending, return_exceptions=True)
        finished: dict = {}
        for t in done:
            try:
                i, step, payload, early = t.result()
                finished[i] = (step, payload, early)
            except Exception as e:
                logger.error("session_bootstrap.step_error", extra={
                    "operation": "session_bootstrap.step", "status": "failure", "error": type(e).__name__})
        for i, step in enumerate(self._steps):           # apply in config order
            if isinstance(step, UserContextStep):
                if i not in prefolded:
                    outcomes[USER_CONTEXT] = self._user_context(bundle, step, user_context, writes, persistent)
                continue
            if i not in finished:
                outcome = "timeout" if id(tasks[i]) in pending_ids else "failed"
            else:
                _, payload, early = finished[i]
                if early:
                    outcome = early
                else:
                    call, result = payload
                    try:
                        outcome = self._apply(bundle, cache, call, result, writes)
                    except Exception:
                        outcome = "failed"
            outcomes[step.tool] = outcome
            _record(step.tool, outcome, int((time.monotonic() - start) * 1000))
        try:
            for key, value in writes:
                await write_session(key, value)
            if cache.has_pending():
                await apply_tool_results(cache.drain_batch())
        except Exception as e:
            logger.error(_OP_PERSIST_ERROR, extra={
                "operation": _OP_PERSIST, "status": "failure", "error": type(e).__name__})
        if persistent:
            if write_persistent is None:
                self._warn_no_persistent_writer(persistent)
            else:
                try:
                    for key, value in persistent:
                        await write_persistent(key, value)
                except Exception as e:
                    logger.error(_OP_PERSIST_ERROR, extra={  # NOSONAR(python:S8572): type only, no traceback (may carry values)
                        "operation": _OP_PERSIST, "status": "failure",
                        "scope": "persistent", "error": type(e).__name__})
        return self._finish(start, outcomes)
