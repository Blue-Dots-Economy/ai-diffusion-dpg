"""reach_layer/bridge/src/identity.py

Caller identity for the bridge channel (spec 11.2).

The caller's phone number is the job-seeker's identity in this domain, not an
attribute stored alongside one: Signals DPG keys profile lookup, profile
writes and job applications on it. A chat-completions request carries no field
for it, so the client sends it deliberately in ``metadata.caller_phone``.

Validation is strict because the failure is silent rather than loud. A number
without a country code is still a valid query upstream — it simply matches
nothing, so every call looks like a first-time caller, duplicate records
accumulate, and the profile written holds a number no employer can ring. A
leading "+" breaks a different way: the Action Gateway renders ``"+{user_id}"``
on the write, so a supplied "+" produces ``"++91..."``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Digits only. The minimum length excludes a bare national number: an Indian
# mobile is 10 digits, so 11 is the shortest value that can carry a country
# code. The upper bound is E.164's maximum. re.ASCII is required: \d in a str
# pattern is Unicode-aware by default and matches non-ASCII decimal digits
# (e.g. full-width, Arabic-Indic, Devanagari) as well as 0-9 — a number typed
# in Devanagari numerals would pass this check and then match nothing
# upstream, the same silent-corruption failure as a missing country code.
_PHONE_RE = re.compile(r"^\d{11,15}$", re.ASCII)

METADATA_PHONE_KEY = "caller_phone"
_PARAM_PATH = f"metadata.{METADATA_PHONE_KEY}"


class IdentityError(ValueError):
    """The caller's identity is absent or unusable.

    Attributes:
        param: Dotted path of the offending request field, for the OpenAI
            error envelope's ``param`` member.
    """

    def __init__(self, message: str, param: str = _PARAM_PATH) -> None:
        super().__init__(message)
        self.param = param


def extract_caller_phone(body: dict) -> str:
    """Pull the caller's phone number out of an OpenAI request body.

    Args:
        body: The parsed chat-completions request body.

    Returns:
        The validated phone number, digits only, country code first.

    Raises:
        IdentityError: When the value is absent, not a string, or malformed.
    """
    metadata = body.get("metadata")
    if not isinstance(metadata, dict):
        raise IdentityError(
            "metadata.caller_phone is required: the caller's phone number "
            "identifies the job-seeker and every record is keyed on it."
        )

    raw = metadata.get(METADATA_PHONE_KEY)
    if not isinstance(raw, str):
        raise IdentityError(
            "metadata.caller_phone must be a string of digits."
        )

    phone = raw.strip()
    if not phone:
        raise IdentityError(
            "metadata.caller_phone is required and must not be empty."
        )

    if not _PHONE_RE.match(phone):
        raise IdentityError(
            "metadata.caller_phone must be digits only, country code first, "
            "with no '+', spaces or punctuation — for example 919900112233."
        )

    return phone


_USER_CONTEXT_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$", re.ASCII)


@dataclass(frozen=True)
class UserContextLimits:
    """Caps applied to ``metadata.user_context`` before it is forwarded.

    Attributes:
        max_keys: Most entries kept; later ones are dropped.
        max_key_length: Longest accepted key, in characters.
        max_value_length: Longest accepted string value, in characters.
    """

    max_keys: int = 32
    max_key_length: int = 64
    max_value_length: int = 512


def extract_user_context(
    body: dict, limits: UserContextLimits
) -> tuple[dict[str, str | int | float | bool], list[str]]:
    """Pull the per-call campaign data out of an OpenAI request body.

    Never raises: anything unusable is dropped so a malformed context cannot
    fail the call. Only scalar values (str, int, float, bool) are kept.

    Args:
        body: The parsed chat-completions request body.
        limits: Caps on key count, key length and string value length.

    Returns:
        ``(kept, dropped_key_names)``. Dropped names are returned for logging
        only; values are never returned for dropped entries.
    """
    metadata = body.get("metadata") if isinstance(body, dict) else None
    raw = metadata.get("user_context") if isinstance(metadata, dict) else None
    if not isinstance(raw, dict):
        return {}, []

    kept: dict[str, str | int | float | bool] = {}
    dropped: list[str] = []
    for key, value in raw.items():
        name = str(key)
        valid_key = (
            isinstance(key, str)
            and len(key) <= limits.max_key_length
            and bool(_USER_CONTEXT_KEY_RE.match(key))
        )
        valid_value = isinstance(value, (str, int, float, bool)) and not (
            isinstance(value, str) and len(value) > limits.max_value_length
        )
        if not valid_key or not valid_value or len(kept) >= limits.max_keys:
            dropped.append(name)
            continue
        kept[key] = value
    return kept, dropped


_MAX_LOGGED_DROPPED = 32
_MAX_LOGGED_KEY_LENGTH = 64


def dropped_keys_log_fields(dropped: list[str]) -> dict[str, list[str] | int]:
    """Bound dropped ``user_context`` key names for logging.

    Key names come from the client, so they are untrusted: at most 32 names
    are logged, each cut to 64 characters, and a name that does not match the
    plain key pattern is counted only — its text is never logged.

    Args:
        dropped: Dropped key names from ``extract_user_context``.

    Returns:
        ``dropped`` (bounded, sorted names), ``dropped_count`` (all dropped
        entries) and ``dropped_invalid_key_count`` (names counted only).
    """
    names: list[str] = []
    invalid = 0
    for name in dropped:
        if not _USER_CONTEXT_KEY_RE.match(name):
            invalid += 1
            continue
        if len(names) < _MAX_LOGGED_DROPPED:
            names.append(name[:_MAX_LOGGED_KEY_LENGTH])
    return {"dropped": sorted(names), "dropped_count": len(dropped),
            "dropped_invalid_key_count": invalid}
