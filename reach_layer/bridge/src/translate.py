"""reach_layer/bridge/src/translate.py

Translation between the OpenAI chat-completions contract and Agent Core's turn
API. Pure functions only — no I/O, no network, no globals — so every mapping
rule is testable without a server.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections import OrderedDict
from typing import Any, Optional

from src.identity import (
    IdentityError,
    UserContextLimits,
    dropped_keys_log_fields,
    extract_caller_phone,
    extract_user_context,
)
from src.openai_models import (
    ZERO_USAGE,
    build_chunk,
    build_completion,
    new_completion_id,
)

logger = logging.getLogger(__name__)


class RequestError(ValueError):
    """The inbound request cannot be translated.

    Attributes:
        param: Dotted path of the offending field, for the error envelope.
    """

    def __init__(self, message: str, param: Optional[str] = None) -> None:
        super().__init__(message)
        self.param = param


def _content_to_text(content: Any) -> str:
    """Flatten a message's content to plain text.

    The contract allows content to be a string or an array of typed parts.
    Non-text parts (image, audio, file) are skipped: this channel is text in,
    text out. A part whose ``text`` is present but not a string is also
    skipped rather than coerced — ``str(123)`` would silently turn the number
    123 into the user "saying" the word "123", which is a worse failure than
    dropping the part.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict)
            and p.get("type") == "text"
            and isinstance(p.get("text"), str)
        ]
        return "".join(parts)
    return ""


# Phone -> (session id, last-seen epoch) for the call in progress, used only
# when the client sends no call identifier of its own. Bounded because a
# long-lived bridge would otherwise hold one entry per caller forever.
_MINTED_SESSIONS: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
_MINTED_SESSIONS_MAX = 1000

# A gap longer than this means the previous call ended and this is a new one.
# Turns inside a call arrive seconds apart (2-5 s of processing plus the
# caller's reply); a redial is minutes later. Chosen generously so an unusually
# long pause mid-call does not split the session, while still being four orders
# of magnitude tighter than the 2-day session TTL that caused the bug.
_CALL_IDLE_GAP_S = 120.0


def call_id_of(body: dict) -> Optional[str]:
    """Return the client's ``metadata.call_id``, stripped.

    Args:
        body: Parsed chat-completions request body.

    Returns:
        The call id, or None when it is absent, not a string, or blank.
    """
    metadata = body.get("metadata")
    call_id = metadata.get("call_id") if isinstance(metadata, dict) else None
    if isinstance(call_id, str) and call_id.strip():
        return call_id.strip()
    return None


def session_id_for(
    body: dict, phone: str, now: float | None = None
) -> tuple[str, bool]:
    """Session id for this turn: one per CALL, not one per caller.

    The phone identifies the person and stays in ``user_id``, which is what
    persistent profile state is keyed on. The session is the conversation, so
    it must not outlive the call. Using the phone for both meant a caller who
    rang back inside the session TTL resumed the previous call: observed on the
    VM landing a caller mid-flow in `services_offer`, reading out a job no tool
    had fetched, and announcing an application that was never attempted.

    Preference order:
      1. ``metadata.call_id`` from the client — genuinely unique per call,
         stable across its turns, and unaffected by timing or restarts. This is
         the intended source.
      2. Idle-gap inference. The client sends only the newest utterance
         (spec 11.1), so the request body cannot tell us whether a call is
         starting — there is never any history in it. Time is the only signal
         left: a turn arriving more than ``_CALL_IDLE_GAP_S`` after the last one
         from this caller is treated as a new call.

    Args:
        body: Parsed chat-completions request body.
        phone: The caller's phone number, already validated.
        now: Epoch seconds; injectable for tests.

    Returns:
        ``(session_id, is_new_call)``. The second value tells Agent Core to
        start clean: a new session id alone is not enough, because Memory Layer
        ADOPTS the most recent session's state for the same ``user_id`` unless
        ``fresh`` is set — and adoption copies ``current_subagent_id``, which
        is exactly the state that must not survive a hang-up.
    """
    now = time.time() if now is None else now
    call_id = call_id_of(body)
    if call_id:
        session = f"{phone}:{call_id}"
        seen = _MINTED_SESSIONS.get(phone)
        is_new = seen is None or seen[0] != session
        _MINTED_SESSIONS[phone] = (session, now)
        _MINTED_SESSIONS.move_to_end(phone)
    else:
        remembered = _MINTED_SESSIONS.get(phone)
        if remembered is not None and now - remembered[1] <= _CALL_IDLE_GAP_S:
            session, is_new = remembered[0], False
            _MINTED_SESSIONS[phone] = (session, now)
            _MINTED_SESSIONS.move_to_end(phone)
        else:
            session, is_new = f"{phone}:{uuid.uuid4().hex[:12]}", True
            _MINTED_SESSIONS[phone] = (session, now)
            _MINTED_SESSIONS.move_to_end(phone)

    while len(_MINTED_SESSIONS) > _MINTED_SESSIONS_MAX:
        _MINTED_SESSIONS.popitem(last=False)
    return session, is_new


def _validated_user_text(body: Any) -> str:
    """Validate the request envelope and return the caller's newest utterance.

    Args:
        body: Parsed chat-completions request body.

    Returns:
        The stripped text of the last ``user``-role message.

    Raises:
        RequestError: On a non-object body, missing ``model``, ``n`` other
            than 1, missing messages, or no non-empty user message.
    """
    if not isinstance(body, dict):
        raise RequestError(
            "The request body must be a JSON object.", param=None
        )

    if not body.get("model"):
        raise RequestError("'model' is a required field.", param="model")

    n = body.get("n")
    if n is not None and n != 1:
        raise RequestError(
            "'n' must be 1: this endpoint produces a single response.",
            param="n",
        )

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RequestError(
            "'messages' is required and must contain at least one message.",
            param="messages",
        )

    user_text = ""
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            user_text = _content_to_text(message.get("content")).strip()
            break

    if not user_text:
        raise RequestError(
            "'messages' must contain a user message with non-empty content.",
            param="messages",
        )
    return user_text


def to_turn_request(
    body: dict,
    *,
    channel: str,
    user_context_limits: UserContextLimits = UserContextLimits(),
) -> dict[str, Any]:
    """Translate an OpenAI request body into an Agent Core turn request.

    The client sends only the caller's newest utterance (spec 11.1), but the
    last ``user``-role message is taken rather than ``messages[0]`` so a client
    that sends more than agreed still works.

    ``session_id`` is the phone number (spec 11.3): it identifies the person,
    and a caller who rings back inside the session TTL resumes where they left
    off rather than starting again.

    Args:
        body: Parsed chat-completions request body.
        channel: Channel name to declare to Agent Core. Must exist in the
            domain's ``channels`` config or Agent Core rejects the turn.
        user_context_limits: Caps applied to ``metadata.user_context``.

    Returns:
        A ``ProcessTurnRequest`` payload. Carries
        ``metadata.user_context`` only when the client sent usable entries.

    Raises:
        RequestError: On any malformed or unsupported field.
    """
    user_text = _validated_user_text(body)

    try:
        phone = extract_caller_phone(body)
    except IdentityError as exc:
        raise RequestError(str(exc), param=exc.param) from exc

    _session, _is_new_call = session_id_for(body, phone)
    user_context, dropped = extract_user_context(body, user_context_limits)
    if _is_new_call and (user_context or dropped):
        # Key names only: values are caller data and must not reach logs.
        logger.info(
            "bridge.user_context",
            extra={"operation": "bridge.user_context", "status": "success",
                   "keys": sorted(user_context), **dropped_keys_log_fields(dropped)},
        )
    turn: dict[str, Any] = {
        # One session per CALL; the phone stays as the identity in user_id,
        # which is what persistent profile state is keyed on.
        "session_id": _session,
        "user_id": phone,
        # A new session id is not enough on its own: Memory Layer adopts the
        # previous session's state for this user_id unless `fresh` is set, and
        # adoption carries `current_subagent_id` — so a caller who hung up in
        # services_offer would resume there despite the new id.
        "fresh": _is_new_call,
        "user_message": user_text,
        "channel": channel,
        "timestamp_ms": int(time.time() * 1000),
    }
    if user_context:
        turn["metadata"] = {"user_context": user_context}
    return turn


def offered_hangup_tool(body: dict, name: str) -> Optional[str]:
    """Return ``name`` if the client offered a function tool by that name.

    The hangup call is only ever emitted against a tool the client declared in
    ``tools``: a call to a function the client does not know is a protocol
    error on its side, not a hangup.

    Args:
        body: Parsed chat-completions request body.
        name: Configured hangup tool name. Empty disables hanging up.

    Returns:
        ``name`` when offered, otherwise None.
    """
    if not name:
        return None
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        function = tool.get("function")
        if isinstance(function, dict) and function.get("name") == name:
            return name
    return None


def is_tool_result_followup(body: dict) -> bool:
    """True when the request only carries a tool result back to the model.

    After a ``tool_calls`` response the client runs the tool and re-invokes the
    model with the result as the newest message. The only tool this shim ever
    calls is the hangup, so there is nothing left to say — and forwarding the
    request would replay the caller's last utterance (the goodbye) to Agent
    Core as a fresh turn.

    Args:
        body: Parsed chat-completions request body.

    Returns:
        True if the newest message has role ``tool``.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    return isinstance(last, dict) and last.get("role") == "tool"


# ---------------------------------------------------------------------------
# Response translation (spec sections 8 and 9)
# ---------------------------------------------------------------------------

# Agent Core's /stream_turn ends after its terminal DoneEvent and sends no
# sentinel. OpenAI clients read "data: [DONE]" to know the stream is finished,
# so the shim appends it.
SSE_DONE = "data: [DONE]\n\n"


def sse(payload: dict) -> str:
    """Frame one payload as a Server-Sent Event.

    Args:
        payload: JSON-serialisable chunk or usage object.

    Returns:
        The ``data: <json>\\n\\n`` SSE frame.
    """
    return f"data: {json.dumps(payload)}\n\n"


class StreamTranslator:
    """Turns one Agent Core event stream into one OpenAI chunk stream.

    Agent Core's ``/stream_turn`` emits a ``SignalEvent`` (pipeline progress,
    dropped here), a ``SentenceEvent`` per trust-checked sentence, then a
    terminal ``DoneEvent``. This class turns those into
    ``chat.completion.chunk`` objects.

    Holds the per-response identity — ``id`` and ``created`` are minted once
    and repeated on every chunk, as OpenAI does — so one instance serves
    exactly one request. Never share an instance across requests.
    """

    def __init__(self, model: str, terminal_word: str = "",
                 hangup_tool: Optional[str] = None,
                 tool_status_phrases: Optional[dict[str, str]] = None) -> None:
        """Initialise a translator for a single response.

        Args:
            model: The client's requested model, echoed back. Agent Core
                returns ``model_used`` as an empty string, so the request's
                value is the only meaningful one to report.
            terminal_word: Closing word spoken when the turn ends the session.
                Empty disables it.
            hangup_tool: Name of the client-offered tool to call when the
                turn ends the session (see :func:`offered_hangup_tool`). None
                when the client offered none — the stream then just stops.
            tool_status_phrases: Tool name to the line spoken while that tool
                runs (see :meth:`tool_status`). None or empty disables it.
        """
        self._model = model
        self._terminal_word = terminal_word
        self._hangup_tool = hangup_tool
        self._tool_status_phrases = tool_status_phrases or {}
        self._status_spoken = False
        self._id = new_completion_id()
        self._created = int(time.time())
        self._emitted_content = False
        self.closing_spoken = False

    def _chunk(self, **kwargs) -> dict:
        return build_chunk(self._id, self._created, self._model, **kwargs)

    def opening(self) -> dict:
        """Build the first chunk of the stream, declaring the assistant role.

        Returns:
            A ``chat.completion.chunk`` with an empty-content role delta.
        """
        return self._chunk(delta={"role": "assistant", "content": ""})

    def sentence(self, text: str) -> dict:
        """Translate one ``SentenceEvent`` into a content delta chunk.

        Agent Core emits one event per sentence with no trailing whitespace,
        so the deltas are separated here: concatenated verbatim they would
        reach the caller as "...for you yet.Which trade...", which a TTS
        engine reads as a single run-on word.

        Args:
            text: The trust-checked sentence text.

        Returns:
            A ``chat.completion.chunk`` carrying ``text`` as content.
        """
        if self._emitted_content and text and not text[0].isspace():
            text = " " + text
        if text:
            self._emitted_content = True
        return self._chunk(delta={"content": text})

    def tool_status(self, tools: Any) -> Optional[dict]:
        """Translate a ``tool_start`` signal into a spoken status line.

        Rationed so status chatter cannot back up the client's TTS queue
        behind the real reply: at most one line per response, never once the
        reply has started, and only for tools the domain mapped (the first
        mapped one, in call order).

        Args:
            tools: The signal's ``tools`` list — absent on an Agent Core that
                predates the field.

        Returns:
            A content chunk, or None when nothing should be said.
        """
        if self._status_spoken or self._emitted_content or not isinstance(tools, list):
            return None
        for name in tools:
            phrase = self._tool_status_phrases.get(name) if isinstance(name, str) else None
            if phrase:
                self._status_spoken = True
                return self.sentence(phrase)
        return None

    def finish(self, done: dict, *, include_usage: bool) -> list[dict]:
        """Build the chunks that close the stream from Agent Core's DoneEvent.

        Args:
            done: Agent Core's terminal ``DoneEvent``.
            include_usage: True when the client sent
                ``stream_options.include_usage``.

        Returns:
            The closing chunks in emission order. The caller appends
            ``SSE_DONE`` after these. ``finish_reason`` is ``"tool_calls"``
            when the session ended and the client offered a hangup tool —
            the call to it follows the terminal word, so the client speaks
            the goodbye before acting on the hangup — and ``"stop"``
            otherwise.
        """
        out: list[dict] = []
        ended = bool(done.get("session_ended"))
        if ended and self._terminal_word:
            out.append(self.sentence(self._terminal_word))
            self.closing_spoken = True
        if ended and not self._hangup_tool:
            # Agent Core ended the session but nothing will hang the call
            # up: either the domain configured no hangup tool, or the
            # client did not offer the one it configured. Both look
            # identical from the caller's side — the bot says goodbye and
            # the line stays open — and both were previously silent, so a
            # call that never ends gave an operator nothing to go on.
            logger.warning(
                "bridge.session_ended_without_hangup",
                extra={
                    "operation": "StreamTranslator.finish",
                    "status": "skipped",
                    "reason": "no hangup tool offered by the client or "
                              "configured for the domain",
                },
            )
        if ended and self._hangup_tool:
            out.append(self._chunk(delta={"tool_calls": [{
                "index": 0,
                "id": "call_" + uuid.uuid4().hex[:24],
                "type": "function",
                "function": {"name": self._hangup_tool, "arguments": "{}"},
            }]}))
            out.append(self._chunk(delta={}, finish_reason="tool_calls"))
        else:
            out.append(self._chunk(delta={}, finish_reason="stop"))
        if include_usage:
            out.append(self._chunk(usage=ZERO_USAGE, empty_choices=True))
        return out


def to_completion(turn_response: dict, model: str) -> dict:
    """Translate a blocking ``/process_turn`` response into a completion.

    Args:
        turn_response: Agent Core's ``ProcessTurnResponse``.
        model: The client's requested model, echoed back since Agent Core's
            ``model_used`` comes back as an empty string.

    Returns:
        A ``chat.completion`` object. ``session_id`` is deliberately not
        exposed: it is the caller's phone number, PII, and not part of the
        contract. ``finish_reason`` defaults to ``"stop"`` in
        :func:`src.openai_models.build_completion`, the only value this
        blocking path ever produces.
    """
    return build_completion(
        new_completion_id(),
        int(time.time()),
        model,
        turn_response.get("response_text", ""),
    )
