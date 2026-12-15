"""Unit tests for the session bootstrap unit (session-bootstrap spec §5)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest

from src.models import ToolResult
from src.session_bootstrap import LATCH, SessionBootstrap
from src.tool_results import ToolResultPolicies

CONFIG = {
    "connectors": {"read": [{"name": "fetch_profile", "cache": {"scope": "session", "ttl_seconds": 1800}}]},
    "session_bootstrap": {"timeout_ms": 500, "steps": [{"type": "tool", "tool": "fetch_profile"}]},
}
POL = ToolResultPolicies.from_config(CONFIG)


def bundle(session=None):
    return SimpleNamespace(session=dict(session or {}), profile={}, tool_results=[])


def ok_result(**session_values):
    return ToolResult(tool_use_id="bootstrap-0", tool_name="fetch_profile", result={}, success=True,
                      result_text=json.dumps({"items": [{"item_id": "p1"}]}), projected=True,
                      session_values=session_values)


class Rec:
    def __init__(self):
        self.writes, self.batches, self.calls = [], [], []


def sync_deps(rec, result=None, consent=True, raise_exc=None):
    def execute(tc):
        rec.calls.append(tc)
        if raise_exc:
            raise raise_exc
        return result or ok_result(has_age=True, profile_item_id="p1")
    return dict(execute=execute, check_consent=lambda t: consent,
                write_session=lambda k, v: rec.writes.append((k, v)),
                apply_tool_results=lambda b: rec.batches.append(b))


def test_from_config_none_without_section():
    assert SessionBootstrap.from_config({}, POL) is None


def test_needed_respects_latch():
    boot = SessionBootstrap.from_config(CONFIG, POL)
    assert boot.needed(bundle()) is True
    assert boot.needed(bundle({LATCH: True})) is False


def test_sync_success_writes_values_cache_and_latch_first():
    boot, rec, b = SessionBootstrap.from_config(CONFIG, POL), Rec(), bundle()
    report = boot.run_sync(b, **sync_deps(rec))
    assert report.outcomes == {"fetch_profile": "ok"}
    assert rec.writes[0] == (LATCH, True)                     # latch before anything else
    assert ("has_age", True) in rec.writes and b.session["has_age"] is True
    assert b.session["profile_item_id"] == "p1" and b.session[LATCH] is True
    assert len(b.tool_results) == 1 and b.tool_results[0]["origin"] == "bootstrap"
    assert rec.batches[0]["puts"][0]["origin"] == "bootstrap"
    assert rec.calls[0].tool_use_id == "bootstrap-0" and rec.calls[0].input_params == {}


def test_shape_applied_before_cache():
    shape = lambda r: dataclasses.replace(r, result_text="[]")  # noqa: E731
    boot, rec, b = SessionBootstrap.from_config(CONFIG, POL, shape=shape), Rec(), bundle()
    report = boot.run_sync(b, **sync_deps(rec))
    assert report.outcomes == {"fetch_profile": "ok"}
    assert b.tool_results[0]["data"] == []
    assert rec.batches[0]["puts"][0]["data"] == []


def test_sync_failure_sets_latch_writes_nothing_else():
    boot, rec, b = SessionBootstrap.from_config(CONFIG, POL), Rec(), bundle()
    bad = ToolResult(tool_use_id="x", tool_name="fetch_profile", result={}, success=False, error="boom")
    report = boot.run_sync(b, **sync_deps(rec, result=bad))
    assert report.outcomes == {"fetch_profile": "failed"}
    assert rec.writes == [(LATCH, True)] and b.tool_results == [] and rec.batches == []


def test_sync_exception_never_raises():
    boot, rec, b = SessionBootstrap.from_config(CONFIG, POL), Rec(), bundle()
    report = boot.run_sync(b, **sync_deps(rec, raise_exc=RuntimeError("down")))
    assert report.outcomes == {"fetch_profile": "failed"} and b.session[LATCH] is True


def test_step_line_mark_reflects_outcomes(caplog):
    boot = SessionBootstrap.from_config(CONFIG, POL)
    bad = ToolResult(tool_use_id="x", tool_name="fetch_profile", result={}, success=False, error="boom")
    with caplog.at_level("INFO"):
        boot.run_sync(bundle(), **sync_deps(Rec(), result=bad))
    line = next(r.getMessage() for r in caplog.records if "[STEP 1b]" in r.getMessage())
    assert "✗" in line and "✓" not in line
    caplog.clear()
    with caplog.at_level("INFO"):
        boot.run_sync(bundle(), **sync_deps(Rec()))
    line = next(r.getMessage() for r in caplog.records if "[STEP 1b]" in r.getMessage())
    assert "✓" in line and "✗" not in line


def test_turn_log_status_reflects_outcomes(caplog):
    """Test that session_bootstrap.turn log status is 'success' only when all outcomes are 'ok'."""
    boot = SessionBootstrap.from_config(CONFIG, POL)
    bad = ToolResult(tool_use_id="x", tool_name="fetch_profile", result={}, success=False, error="boom")
    # Test failure case
    with caplog.at_level("INFO", logger="src.session_bootstrap"):
        boot.run_sync(bundle(), **sync_deps(Rec(), result=bad))
    record = next(r for r in caplog.records if r.getMessage() == "session_bootstrap.turn")
    assert record.status == "failure"
    caplog.clear()
    # Test success case
    with caplog.at_level("INFO", logger="src.session_bootstrap"):
        boot.run_sync(bundle(), **sync_deps(Rec()))
    record = next(r for r in caplog.records if r.getMessage() == "session_bootstrap.turn")
    assert record.status == "success"


def test_consent_skip():
    cfg = {**CONFIG, "session_bootstrap": {"steps": [{"type": "tool", "tool": "fetch_profile", "requires_consent": True}]}}
    boot, rec, b = SessionBootstrap.from_config(cfg, POL), Rec(), bundle()
    report = boot.run_sync(b, **sync_deps(rec, consent=False))
    assert report.outcomes == {"fetch_profile": "skipped_consent"} and rec.calls == []


def test_sync_late_result_discarded(monkeypatch):
    import src.session_bootstrap as sb
    times = iter([0.0, 0.0, 10.0, 10.0, 10.0])          # start, pre-step check, after call (past 0.5s), ...
    monkeypatch.setattr(sb.time, "monotonic", lambda: next(times, 10.0))
    boot, rec, b = SessionBootstrap.from_config(CONFIG, POL), Rec(), bundle()
    report = boot.run_sync(b, **sync_deps(rec))
    assert report.outcomes == {"fetch_profile": "timeout"}
    assert "has_age" not in b.session and b.tool_results == [] and rec.batches == []


async def test_async_success_and_timeout_discard():
    boot = SessionBootstrap.from_config(CONFIG, POL)
    rec, b = Rec(), bundle()

    async def execute(tc):
        return ok_result(has_age=True)

    async def noop(*a):
        rec.writes.append(a) if len(a) == 2 else rec.batches.append(a[0])

    async def consent(t):
        return True

    report = await boot.run_async(b, execute=execute, check_consent=consent, write_session=noop,
                                  apply_tool_results=noop)
    assert report.outcomes == {"fetch_profile": "ok"} and b.session["has_age"] is True

    rec2, b2 = Rec(), bundle()

    async def slow(tc):
        await asyncio.sleep(2)
        return ok_result(has_age=True)

    report2 = await boot.run_async(b2, execute=slow, check_consent=consent, write_session=noop,
                                   apply_tool_results=noop)
    assert report2.outcomes == {"fetch_profile": "timeout"}
    assert "has_age" not in b2.session and b2.tool_results == [] and b2.session[LATCH] is True


# ── user_context step (session-user-context spec §6.3, §6.9) ────────────────

UC_STEP = {"type": "user_context",
           "keys": {"location": {"aliases": ["location", "city"], "targets": ["stored_location"]},
                    "age": {"aliases": ["age"], "targets": ["campaign_age"], "type": "int"}},
           "empty_values": ["", "-", "NA", "N/A", "Not Available", "null", "None"]}
TOOL_STEP = {"type": "tool", "tool": "fetch_profile"}


def uc_config(*steps, timeout_ms=500, connectors=None):
    return {"connectors": connectors or CONFIG["connectors"],
            "session_bootstrap": {"timeout_ms": timeout_ms, "steps": list(steps)}}


def profile_result():
    return ok_result(stored_location="Hubli")


class AsyncRec(Rec):
    def __init__(self):
        super().__init__()
        self.persistent = []


def async_deps(rec, result=None, delay=0.0):
    async def execute(tc):
        rec.calls.append(tc)
        if delay:
            await asyncio.sleep(delay)
        return result or profile_result()

    async def consent(t):
        return True

    async def write(k, v):
        rec.writes.append((k, v))

    async def apply(b):
        rec.batches.append(b)

    async def persist(k, v):
        rec.persistent.append((k, v))
    return dict(execute=execute, check_consent=consent, write_session=write,
                apply_tool_results=apply, write_persistent=persist)


async def _run(boot, b, rec, mode, user_context, result=None, delay=0.0):
    if mode == "sync":
        deps = sync_deps(rec, result=result or profile_result())
        deps["write_persistent"] = lambda k, v: rec.persistent.append((k, v))
        return boot.run_sync(b, user_context=user_context, **deps)
    return await boot.run_async(b, user_context=user_context, **async_deps(rec, result, delay))


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_user_context_after_tool_overrides_same_target(mode):
    boot, rec, b = SessionBootstrap.from_config(uc_config(TOOL_STEP, UC_STEP), POL), AsyncRec(), bundle()
    report = await _run(boot, b, rec, mode, {"City": "Dharwad"})
    assert b.session["stored_location"] == "Dharwad"
    loc_writes = [w for w in rec.writes if w[0] == "stored_location"]
    assert loc_writes[-1] == ("stored_location", "Dharwad")
    assert report.outcomes == {"fetch_profile": "ok", "user_context": "ok"}


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_user_context_before_tool_loses(mode):
    boot, rec, b = SessionBootstrap.from_config(uc_config(UC_STEP, TOOL_STEP), POL), AsyncRec(), bundle()
    await _run(boot, b, rec, mode, {"location": "Dharwad"})
    assert b.session["stored_location"] == "Hubli"
    loc_writes = [w for w in rec.writes if w[0] == "stored_location"]
    assert loc_writes[-1] == ("stored_location", "Hubli")


async def test_user_context_applies_when_tool_step_times_out():
    boot = SessionBootstrap.from_config(uc_config(TOOL_STEP, UC_STEP, timeout_ms=50), POL)
    rec, b = AsyncRec(), bundle()
    report = await _run(boot, b, rec, "async", {"location": "Dharwad"}, delay=1.0)
    assert report.outcomes == {"fetch_profile": "timeout", "user_context": "ok"}
    assert b.session["stored_location"] == "Dharwad"
    assert ("stored_location", "Dharwad") in rec.writes


def test_user_context_sync_runs_after_deadline(monkeypatch):
    import src.session_bootstrap as sb
    times = iter([0.0, 0.0, 10.0])                      # start, pre-step check, after call (late)
    monkeypatch.setattr(sb.time, "monotonic", lambda: next(times, 10.0))
    boot, rec, b = SessionBootstrap.from_config(uc_config(TOOL_STEP, UC_STEP), POL), AsyncRec(), bundle()
    report = boot.run_sync(b, user_context={"location": "Dharwad"}, **sync_deps(rec, result=profile_result()))
    assert report.outcomes == {"fetch_profile": "timeout", "user_context": "ok"}
    assert b.session["stored_location"] == "Dharwad"


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("user_context", [None, {}])
async def test_user_context_skipped_when_empty(mode, user_context):
    boot, rec, b = SessionBootstrap.from_config(uc_config(UC_STEP), POL), AsyncRec(), bundle()
    report = await _run(boot, b, rec, mode, user_context)
    assert report.outcomes == {"user_context": "skipped"}
    assert rec.writes == [(LATCH, True)]
    assert rec.persistent == []
    assert rec.calls == []


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_user_context_only_config(mode):
    boot, rec, b = SessionBootstrap.from_config(uc_config(UC_STEP), POL), AsyncRec(), bundle()
    assert boot.has_tool_steps is False
    report = await _run(boot, b, rec, mode, {"age": "34"})
    assert report.outcomes == {"user_context": "ok"}
    assert b.session["campaign_age"] == 34
    assert rec.writes == [(LATCH, True), ("campaign_age", 34)]


def test_has_tool_steps_true_with_tool_step():
    assert SessionBootstrap.from_config(uc_config(TOOL_STEP, UC_STEP), POL).has_tool_steps is True


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_user_context_persistent_scope_uses_write_persistent(mode):
    step = {**UC_STEP, "keys": {"lang": {"aliases": ["lang"], "targets": ["preferred_language"],
                                         "scope": "persistent"}}}
    boot, rec, b = SessionBootstrap.from_config(uc_config(step), POL), AsyncRec(), bundle()
    report = await _run(boot, b, rec, mode, {"lang": "kn"})
    assert report.outcomes == {"user_context": "ok"}
    assert rec.persistent == [("preferred_language", "kn")]
    assert rec.writes == [(LATCH, True)]                  # not written as a session value


def test_user_context_persistent_without_writer_warns(caplog):
    step = {**UC_STEP, "keys": {"lang": {"aliases": ["lang"], "targets": ["preferred_language"],
                                         "scope": "persistent"}}}
    boot, rec, b = SessionBootstrap.from_config(uc_config(step), POL), Rec(), bundle()
    with caplog.at_level("WARNING", logger="src.session_bootstrap"):
        boot.run_sync(b, user_context={"lang": "kn"}, **sync_deps(rec))
    assert any(r.getMessage() == "session_bootstrap.persistent_skipped" for r in caplog.records)


def test_user_context_log_and_metric_have_no_values(caplog, monkeypatch):
    import src.session_bootstrap as sb
    calls = []
    monkeypatch.setattr(sb, "_user_context_counter",
                        lambda: SimpleNamespace(add=lambda n, attrs: calls.append((n, attrs))))
    boot = SessionBootstrap.from_config(uc_config(TOOL_STEP, UC_STEP), POL)
    rec, b = Rec(), bundle()
    with caplog.at_level("INFO", logger="src.session_bootstrap"):
        boot.run_sync(b, user_context={"city": "SecretTown", "age": "NA", "foo": "SecretBar"},
                      **sync_deps(rec, result=profile_result()))
    record = next(r for r in caplog.records if r.getMessage() == "session_bootstrap.user_context")
    assert record.operation == "session_bootstrap.user_context"
    assert record.status == "success"
    assert record.applied == ["location"]
    assert record.overridden == ["location"]
    assert record.dropped == {"age": "empty", "foo": "unmapped"}
    assert isinstance(record.latency_ms, int)
    for r in caplog.records:
        text = r.getMessage() + repr(r.__dict__)
        assert "SecretTown" not in text
        assert "SecretBar" not in text
    assert all(set(attrs) == {"outcome"} for _, attrs in calls)
    assert sorted(a["outcome"] for _, a in calls) == ["empty", "overridden", "unmapped"]


def test_user_context_mapper_error_marks_failed(caplog, monkeypatch):
    import src.session_bootstrap as sb
    from src.session_context import UserContextOutcome
    calls = []
    monkeypatch.setattr(sb, "_user_context_counter",
                        lambda: SimpleNamespace(add=lambda n, attrs: calls.append(attrs)))
    monkeypatch.setattr(sb, "apply_user_context", lambda *a: UserContextOutcome(error="KeyError"))
    boot, rec, b = SessionBootstrap.from_config(uc_config(UC_STEP), POL), Rec(), bundle()
    with caplog.at_level("INFO", logger="src.session_bootstrap"):
        report = boot.run_sync(b, user_context={"location": "X"}, **sync_deps(rec))
    assert report.outcomes == {"user_context": "failed"}
    assert rec.writes == [(LATCH, True)]
    record = next(r for r in caplog.records if r.getMessage() == "session_bootstrap.user_context")
    assert record.status == "failure"
    assert record.error == "KeyError"
    assert calls == [{"outcome": "error"}]


def test_from_config_protects_consent_fields():
    connectors = {"read": [{"name": "fetch_profile", "cache": {"scope": "session", "ttl_seconds": 1800}}],
                  "write": [{"name": "save", "invocation_rules": {"consent_session_fields": ["user_terms"]}}]}
    step = {**UC_STEP, "keys": {"t": {"aliases": ["t"], "targets": ["user_terms"]}}}
    boot, rec, b = SessionBootstrap.from_config(uc_config(step, connectors=connectors), POL), Rec(), bundle()
    boot.run_sync(b, user_context={"t": "yes"}, **sync_deps(rec))
    assert "user_terms" not in b.session
    assert rec.writes == [(LATCH, True)]


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_latch_blocks_second_run(mode):
    boot, rec, b = SessionBootstrap.from_config(uc_config(TOOL_STEP, UC_STEP), POL), AsyncRec(), bundle()
    await _run(boot, b, rec, mode, {"location": "Dharwad"})
    assert boot.needed(b) is False
    rec2 = AsyncRec()
    report = await _run(boot, b, rec2, mode, {"location": "Mysuru"})
    assert report.outcomes == {}
    assert rec2.writes == []
    assert rec2.calls == []
    assert b.session["stored_location"] == "Dharwad"


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_user_context_before_tool_visible_to_tool_at_call_time(mode):
    boot, b = SessionBootstrap.from_config(uc_config(UC_STEP, TOOL_STEP), POL), bundle()
    seen = []

    def observe(tc):
        seen.append(dict(b.session))
        return profile_result()

    if mode == "sync":
        rec = Rec()
        deps = sync_deps(rec)
        deps["execute"] = observe
        boot.run_sync(b, user_context={"location": "Dharwad"}, **deps)
    else:
        rec = AsyncRec()
        deps = async_deps(rec)

        async def execute(tc):
            return observe(tc)
        deps["execute"] = execute
        await boot.run_async(b, user_context={"location": "Dharwad"}, **deps)
    assert seen   # campaign value visible to the tool
    assert seen[0]["stored_location"] == "Dharwad"
    assert b.session["stored_location"] == "Hubli"            # later tool still wins (config order)
    assert [w for w in rec.writes if w[0] == "stored_location"] == [
        ("stored_location", "Dharwad"), ("stored_location", "Hubli")]


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_user_context_mapper_error_marks_failed_both_paths(mode, monkeypatch):
    import src.session_bootstrap as sb
    from src.session_context import UserContextOutcome
    calls = []
    monkeypatch.setattr(sb, "_user_context_counter",
                        lambda: SimpleNamespace(add=lambda n, attrs: calls.append(attrs)))
    monkeypatch.setattr(sb, "apply_user_context", lambda *a: UserContextOutcome(error="KeyError"))
    boot, rec, b = SessionBootstrap.from_config(uc_config(UC_STEP), POL), AsyncRec(), bundle()
    report = await _run(boot, b, rec, mode, {"location": "X"})
    assert report.outcomes == {"user_context": "failed"}
    assert rec.writes == [(LATCH, True)]
    assert rec.persistent == []
    assert "stored_location" not in b.session
    assert calls == [{"outcome": "error"}]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("user_context", ["Dharwad", ["location", "Dharwad"], 42])
async def test_user_context_non_dict_skipped(mode, user_context):
    boot, rec, b = SessionBootstrap.from_config(uc_config(UC_STEP), POL), AsyncRec(), bundle()
    report = await _run(boot, b, rec, mode, user_context)
    assert report.outcomes == {"user_context": "skipped"}
    assert rec.writes == [(LATCH, True)]
    assert rec.persistent == []
    assert "stored_location" not in b.session


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_write_persistent_error_logged_without_value(mode, caplog):
    step = {**UC_STEP, "keys": {"lang": {"aliases": ["lang"], "targets": ["preferred_language"],
                                         "scope": "persistent"}}}
    boot, rec, b = SessionBootstrap.from_config(uc_config(step), POL), AsyncRec(), bundle()
    if mode == "sync":
        def boom(k, v):
            raise RuntimeError("down")
        deps = {**sync_deps(rec), "write_persistent": boom}
        call = lambda: boot.run_sync(b, user_context={"lang": "SecretLang"}, **deps)  # noqa: E731
    else:
        async def aboom(k, v):
            raise RuntimeError("down")
        deps = {**async_deps(rec), "write_persistent": aboom}
        call = lambda: boot.run_async(b, user_context={"lang": "SecretLang"}, **deps)  # noqa: E731
    with caplog.at_level("INFO", logger="src.session_bootstrap"):
        report = call() if mode == "sync" else await call()
    assert report.outcomes == {"user_context": "ok"}
    record = next(r for r in caplog.records if r.getMessage() == "session_bootstrap.persist_error")
    assert record.scope == "persistent"
    assert record.status == "failure"
    assert record.error == "RuntimeError"
    assert all("SecretLang" not in (r.getMessage() + repr(r.__dict__)) for r in caplog.records)


def test_user_context_apply_failure_persists_nothing(monkeypatch):
    class BadSession(dict):
        def __setitem__(self, k, v):
            if k == "campaign_age":
                raise RuntimeError("readonly")
            super().__setitem__(k, v)
    step = {**UC_STEP, "keys": {"lang": {"aliases": ["lang"], "targets": ["preferred_language"],
                                         "scope": "persistent"},
                                "age": {"aliases": ["age"], "targets": ["campaign_age"], "type": "int"}}}
    boot, rec = SessionBootstrap.from_config(uc_config(step), POL), AsyncRec()
    b = SimpleNamespace(session=BadSession(), profile={}, tool_results=[])
    deps = {**sync_deps(rec), "write_persistent": lambda k, v: rec.persistent.append((k, v))}
    report = boot.run_sync(b, user_context={"lang": "kn", "age": "34"}, **deps)
    assert report.outcomes == {"user_context": "failed"}
    assert rec.writes == [(LATCH, True)]
    assert rec.persistent == []


def test_user_context_dropped_log_is_bounded(caplog):
    """MCP callers reach Agent Core without bridge caps: the dropped-key log stays bounded."""
    boot = SessionBootstrap.from_config(uc_config(UC_STEP), POL)
    rec, b = Rec(), bundle()
    uc = {f"k{i:03d}_" + "x" * 200: "v" for i in range(50)}
    uc.update({"bad key!": "v", "€uro": "v"})                 # fail the key pattern
    with caplog.at_level("INFO", logger="src.session_bootstrap"):
        boot.run_sync(b, user_context=uc, **sync_deps(rec))
    record = next(r for r in caplog.records if r.getMessage() == "session_bootstrap.user_context")
    assert record.dropped_count == 52
    assert record.dropped_invalid_key_count == 2
    assert len(record.dropped) == 32
    assert all(len(k) <= 64 for k in record.dropped)
    assert all(v == "unmapped" for v in record.dropped.values())
    text = repr(record.__dict__)
    assert "bad key" not in text
    assert "uro" not in text
    assert "x" * 65 not in text
