"""Caller identity extraction — spec 11.2.

The phone number is the job-seeker's identity in this domain: every Signals
record is keyed on it. A malformed value does not fail loudly downstream, it
silently matches nothing and writes a record no employer can ring, so this
module rejects rather than passes anything through.
"""

from __future__ import annotations

import pytest

from src.identity import (
    IdentityError,
    UserContextLimits,
    extract_caller_phone,
    extract_user_context,
)


def test_extracts_phone_from_metadata():
    body = {"metadata": {"caller_phone": "919900112233"}}
    assert extract_caller_phone(body) == "919900112233"


def test_ignores_other_metadata_keys():
    body = {"metadata": {"caller_phone": "919900112233", "trace": "abc"}}
    assert extract_caller_phone(body) == "919900112233"


@pytest.mark.parametrize("body", [
    {},
    {"metadata": None},
    {"metadata": {}},
    {"metadata": {"caller_phone": ""}},
    {"metadata": {"caller_phone": "   "}},
])
def test_missing_phone_raises(body):
    with pytest.raises(IdentityError) as exc:
        extract_caller_phone(body)
    assert exc.value.param == "metadata.caller_phone"


@pytest.mark.parametrize("value", [
    "+919900112233",      # a "+" would render as "++91..." on the write
    "91 99001 12233",     # spaces are rejected by the upstream
    "91-99001-12233",
    "9900112233",         # no country code: silently matches nothing
    "abc",
    "666d8cbe-b297-4bda-981a-0f14a7ffe2a5",
])
def test_malformed_phone_raises(value):
    with pytest.raises(IdentityError) as exc:
        extract_caller_phone({"metadata": {"caller_phone": value}})
    assert exc.value.param == "metadata.caller_phone"


def test_non_string_phone_raises():
    with pytest.raises(IdentityError):
        extract_caller_phone({"metadata": {"caller_phone": 919900112233}})


@pytest.mark.parametrize("value", [
    "9" * 11,   # shortest valid length
    "9" * 15,   # longest valid length (E.164 maximum)
])
def test_boundary_length_accepted(value):
    assert extract_caller_phone({"metadata": {"caller_phone": value}}) == value


@pytest.mark.parametrize("value", [
    "9" * 10,   # one digit short of the minimum
    "9" * 16,   # one digit over the E.164 maximum
])
def test_boundary_length_rejected(value):
    with pytest.raises(IdentityError) as exc:
        extract_caller_phone({"metadata": {"caller_phone": value}})
    assert exc.value.param == "metadata.caller_phone"


def test_devanagari_numerals_rejected():
    r"""Non-ASCII decimal digits must be rejected, not just non-digit chars.

    Python's `\d` in a str regex is Unicode-aware by default, so it matches
    any Unicode decimal digit, not just 0-9 -- full-width, Arabic-Indic, and
    Devanagari numerals all pass `\d` without `re.ASCII`. Devanagari is the
    realistic case here, not a hypothetical: this domain's callers speak
    Hindi. A Devanagari-numeral phone number would pass a Unicode-aware
    check and then fail the exact same silent way as a missing country
    code -- it looks like a valid query upstream and matches nothing.
    """
    devanagari_phone = "९१९९००११२२३३"  # 919900112233 in Devanagari numerals
    with pytest.raises(IdentityError) as exc:
        extract_caller_phone({"metadata": {"caller_phone": devanagari_phone}})
    assert exc.value.param == "metadata.caller_phone"


# -- user_context ------------------------------------------------------------

L = UserContextLimits()


def test_user_context_absent_is_empty():
    assert extract_user_context({"metadata": {}}, L) == ({}, [])


def test_user_context_not_object_is_empty():
    assert extract_user_context({"metadata": {"user_context": "x"}}, L) == ({}, [])


def test_user_context_keeps_scalars_drops_others():
    kept, dropped = extract_user_context({"metadata": {"user_context": {
        "contact_name": "Ravi", "age": 25, "ok": True, "n": None,
        "l": [1], "o": {"a": 1}}}}, L)
    assert kept == {"contact_name": "Ravi", "age": 25, "ok": True}
    assert sorted(dropped) == ["l", "n", "o"]


def test_user_context_bad_key_and_oversize_value_dropped():
    kept, dropped = extract_user_context(
        {"metadata": {"user_context": {"bad key": "x", "v": "a" * 513}}}, L)
    assert kept == {}
    assert sorted(dropped) == ["bad key", "v"]


def test_user_context_key_cap():
    uc = {f"k{i}": "x" for i in range(40)}
    kept, dropped = extract_user_context({"metadata": {"user_context": uc}}, L)
    assert len(kept) == 32
    assert len(dropped) == 8


def test_user_context_non_dict_body_or_metadata_is_empty():
    assert extract_user_context({"metadata": "x"}, L) == ({}, [])
    assert extract_user_context({}, L) == ({}, [])
