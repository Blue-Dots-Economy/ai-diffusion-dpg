"""Tests for the pure ``user_context`` mapper (Agent Core, session bootstrap)."""

from __future__ import annotations

from src.session_context import OUTCOMES, UserContextStep, apply_user_context

PROTECTED = frozenset({"user_id", "journey_id", "bootstrap_done"})


def _step(keys=None, protected=PROTECTED, empty_values=None, protected_targets=None):
    keys = keys or {
        "name": {"aliases": ["contact_name", "full_name"], "targets": ["campaign_name"]},
    }
    cfg = {
        "type": "user_context",
        "keys": {
            k: {"type": "string", "values": [], "max_length": 200, "scope": "session", **v}
            for k, v in keys.items()
        },
        "empty_values": empty_values or ["", "-", "NA", "N/A", "Not Available", "null", "None"],
        "protected_targets": protected_targets or [],
    }
    return UserContextStep.from_config(cfg, protected)


def test_alias_maps_to_targets():
    s = _step({"name": {"aliases": ["contact_name"], "targets": ["campaign_name", "name"]}})
    o = apply_user_context(s, {"contact_name": "Asha"}, {})
    assert o.writes == [("session", "campaign_name", "Asha"), ("session", "name", "Asha")]
    assert o.applied == ["name"]


def test_alias_normalisation():
    o = apply_user_context(_step(), {"Contact-Name": "Asha"}, {})
    assert o.writes == [("session", "campaign_name", "Asha")]


def test_first_alias_wins_on_collision():
    o = apply_user_context(_step(), {"full_name": "A", "contact_name": "B"}, {})
    assert o.writes == [("session", "campaign_name", "B")]
    assert o.dropped == {"full_name": "duplicate"}


def test_empty_values_never_write():
    for v in ("Not Available", "na", "", None):
        o = apply_user_context(_step(), {"contact_name": v}, {})
        assert o.writes == []
        assert o.dropped == {"contact_name": "empty"}


def test_whitespace_values():
    assert apply_user_context(_step(), {"contact_name": "  "}, {}).dropped == {"contact_name": "empty"}
    o = apply_user_context(_step(), {"contact_name": " Dharwad "}, {})
    assert o.writes == [("session", "campaign_name", "Dharwad")]


def test_unmapped_dropped():
    o = apply_user_context(_step(), {"source_uuid": "x"}, {})
    assert o.dropped == {"source_uuid": "unmapped"}
    assert o.writes == []


def test_too_long_dropped():
    o = apply_user_context(_step(), {"contact_name": "a" * 201}, {})
    assert o.dropped == {"contact_name": "too_long"}
    assert apply_user_context(_step(), {"contact_name": "a" * 200}, {}).applied == ["name"]


def _one(type_, incoming, values=None):
    s = _step({"k": {"aliases": ["k"], "targets": ["t"], "type": type_, "values": values or []}})
    return apply_user_context(s, {"k": incoming}, {})


def test_coercion_table():
    assert _one("string", 560010).writes[0][2] == "560010"
    assert _one("string", 560010.0).writes[0][2] == "560010"
    assert _one("string", True).dropped == {"k": "coerce_failed"}
    assert _one("int", "25").writes[0][2] == 25
    assert _one("int", " -3 ").writes[0][2] == -3
    assert _one("int", 25.0).writes[0][2] == 25
    assert _one("int", 25).writes[0][2] == 25
    assert _one("int", True).dropped == {"k": "coerce_failed"}
    assert _one("int", 2.5).dropped == {"k": "coerce_failed"}
    assert _one("int", "twenty").dropped == {"k": "coerce_failed"}
    assert _one("enum", "Male", ["male", "female"]).writes[0][2] == "male"
    assert _one("enum", "MALE", ["Male", "female"]).writes[0][2] == "Male"
    assert _one("enum", "x", ["male", "female"]).dropped == {"k": "coerce_failed"}


def test_overridden_when_target_has_value():
    s = _step({"location": {"aliases": ["city"], "targets": ["campaign_location"]}})
    o = apply_user_context(s, {"city": "Dharwad"}, {"campaign_location": "Hubli"})
    assert o.overridden == ["location"]
    assert o.applied == ["location"]
    assert o.writes == [("session", "campaign_location", "Dharwad")]
    o2 = apply_user_context(s, {"city": "Dharwad"}, {"campaign_location": ""})
    assert o2.overridden == []


def test_protected_target_never_written():
    s = _step(
        {"t": {"aliases": ["t"], "targets": ["user_terms"]}, "u": {"aliases": ["u"], "targets": ["user_id"]}},
        protected_targets=["user_terms"],
    )
    o = apply_user_context(s, {"t": "x", "u": "y"}, {})
    assert o.writes == []
    assert o.dropped == {"t": "protected", "u": "protected"}


def test_scope_carried_in_writes():
    s = _step({"k": {"aliases": ["k"], "targets": ["t"], "scope": "persistent"}})
    assert apply_user_context(s, {"k": "v"}, {}).writes == [("persistent", "t", "v")]


def test_non_dict_incoming_is_noop():
    for bad in (None, "x", 5, ["a"]):
        o = apply_user_context(_step(), bad, {})
        assert o.writes == []
        assert o.applied == []
        assert o.overridden == []
        assert o.dropped == {}


def test_does_not_mutate_session_and_outcomes_fixed():
    session = {"campaign_name": "Old"}
    apply_user_context(_step(), {"contact_name": "New"}, session)
    assert session == {"campaign_name": "Old"}
    assert OUTCOMES == ("applied", "overridden", "empty", "unmapped", "coerce_failed", "too_long", "protected")


def test_unsupported_value_types_and_bad_keys_never_raise():
    o = apply_user_context(_step(), {"contact_name": {"a": 1}, 5: "x"}, {})
    assert o.writes == []
    assert o.dropped["contact_name"] == "coerce_failed"


def test_unexpected_failure_reports_error_class_only():
    class Boom(dict):
        def get(self, *a):
            raise RuntimeError("secret-value-123")

    o = apply_user_context(_step(), {"contact_name": "Asha"}, Boom())
    assert o.writes == []
    assert o.error == "RuntimeError"
    assert "secret" not in repr(o)
    assert apply_user_context(_step(), {"contact_name": "Asha"}, {}).error is None


def test_same_normalised_key_twice_is_not_dropped_as_duplicate():
    o = apply_user_context(_step(), {"Contact-Name": "A", "contact_name": "B"}, {})
    assert o.writes == [("session", "campaign_name", "A")]
    assert o.applied == ["name"]
    assert o.dropped == {}


def test_user_storage_mode_dropped_as_protected_at_runtime():
    """A consent-gate target slipped past load is still dropped by the runtime protected set."""
    from src.session_context import protected_targets

    keys = {"mode": {"aliases": ["mode"], "targets": ["user_storage_mode"]}}
    cfg = {"type": "user_context", "keys": {
        k: {"type": "string", "values": [], "max_length": 200, "scope": "session", **v}
        for k, v in keys.items()}, "empty_values": [], "protected_targets": []}
    s = UserContextStep.from_config(cfg, protected_targets({}, cfg))
    o = apply_user_context(s, {"mode": "saved"}, {})
    assert o.writes == []
    assert o.dropped == {"mode": "protected"}
