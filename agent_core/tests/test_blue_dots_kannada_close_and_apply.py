"""Kannada v2: the call ends on "ok, thanks", and apply turns cannot loop.

Regression tests for the VoicERA test calls of 17 Dec 2026: every call ran to
the 5-minute cap because "ok, thanks" to "end the call?" matched no rule, and
"what should I change?" was asked 19 times with no way out.
"""
from pathlib import Path

import pytest

from eval.nlu.offline import OfflineGateway, load_merged_config
from src.models import NLUResult
from src.schema.config import MergedConfig
from src.tool_registry import ToolRegistry
from src.understanding.config import DialogueActConfig
from src.understanding.models import DialogueActResult
from src.understanding.pending import PendingResolver
from src.understanding.postprocess import derive_intent, gate_passes
from src.workflow_loader import AgentWorkflowLoader
from tests.test_stream_turn import _make_agent_core

# A session where the caller has not named a new trade or city yet.
_NOTHING_NAMED = {"trade": "", "location": "", "update_stage": ""}
KANNADA_V2 = Path(__file__).resolve().parents[2] / "dev-kit" / "configs" / "blue-dots-kannada-v2"


@pytest.fixture(scope="module")
def loaded():
    cfg = load_merged_config(KANNADA_V2)
    MergedConfig.validate_full(cfg)
    wf = AgentWorkflowLoader().load(config=cfg, tool_registry=ToolRegistry(cfg, OfflineGateway(cfg)))
    return cfg, wf, DialogueActConfig.from_config(cfg)


def _intent(da, acts, pending, relation="answers_pending", gate_ok=True):
    result = DialogueActResult(acts=tuple(acts), relation=relation)
    return derive_intent(result, pending, da, gate_ok=gate_ok, resolved=False)[0]


def _route(wf, sid, state, intent):
    return _make_agent_core(workflow=wf)._resolve_next_subagent(
        current_subagent=wf.subagents[sid],
        nlu_result=NLUResult(intent=intent, entities={}, confidence=1.0),
        session=state)[0]


@pytest.mark.parametrize("pending", ["close_confirm", "closing_offer"])
def test_thanks_to_a_closing_question_ends_the_call(loaded, pending):
    _, _, da = loaded
    assert _intent(da, ["acknowledge"], pending) == "termination_intent"


def test_ok_thanks_at_confirm_close_reaches_ended(loaded):
    _, wf, _ = loaded
    state = {"close_return_to": "job_match"}
    assert _route(wf, "confirm_close", state, "termination_intent") == "ended"


@pytest.mark.parametrize("pending", ["wants_services", "more_jobs_offer", "offer_other_city"])
def test_thanks_to_an_offer_asks_to_close(loaded, pending):
    _, _, da = loaded
    assert _intent(da, ["acknowledge"], pending) == "termination_blocked"


def test_job_list_hands_a_blocked_close_to_confirm_close(loaded):
    _, wf, _ = loaded
    assert _route(wf, "job_match", {}, "termination_blocked") == "confirm_close"


@pytest.mark.parametrize("acts", [["acknowledge"], ["affirm"]])
def test_thanks_or_yes_to_what_to_change_leaves_profile_update(loaded, acts):
    _, wf, da = loaded
    intent = _intent(da, acts, "what_to_change")
    assert intent == "profile_update_declined"
    assert _route(wf, "profile_update", {}, intent) == "job_match"


def test_profile_update_never_asks_a_fourth_time(loaded):
    _, wf, _ = loaded
    state = {**_NOTHING_NAMED, "subagent_entry_count": {"profile_update": 4}}
    assert _route(wf, "profile_update", state, "any_input") == "job_match"


def test_profile_update_still_waits_on_early_turns(loaded):
    _, wf, _ = loaded
    state = {**_NOTHING_NAMED, "subagent_entry_count": {"profile_update": 2}}
    assert _route(wf, "profile_update", state, "any_input") == "profile_update"


def test_only_closing_phases_get_the_goodbye_policy(loaded):
    cfg, _, _ = loaded
    allow = set(cfg["conversation"]["session_end_eval"]["subagents"])
    assert "job_match" not in allow
    assert "profile_update" not in allow


def _pending(wf, sid, question):
    pending = PendingResolver(wf).resolve(sid, {"current_question": question})
    return pending.id if pending else None


def _routed(wf, sid, state, intent):
    return _make_agent_core(workflow=wf)._resolve_next_subagent(
        current_subagent=wf.subagents[sid],
        nlu_result=NLUResult(intent=intent, entities={}, confidence=1.0),
        session=state)


@pytest.mark.parametrize("sid", ["job_match", "service_match"])
def test_yes_to_a_phase_asking_to_close_ends_the_call(loaded, sid):
    _, wf, da = loaded
    pending = _pending(wf, sid, "ಕಾಲ್ ಇಲ್ಲಿಗೆ ಮುಗಿಸಲಾ?")
    assert pending == "close_confirm"
    state = {"current_question": "ಕಾಲ್ ಇಲ್ಲಿಗೆ ಮುಗಿಸಲಾ?"}
    gate_ok = gate_passes(da, pending, state)
    intent = _intent(da, ["affirm"], pending, gate_ok=gate_ok)
    assert intent == "termination_intent"
    assert _route(wf, sid, state, intent) == "ended"


def test_goodbye_policy_leaves_the_close_question_to_confirm_close(loaded):
    cfg, _, _ = loaded
    prompt = cfg["agent_workflow"]["agent_system_prompt"]
    assert "only the `confirm_close` phase asks" in prompt
    assert 'ask "ಕಾಲ್ ಇಲ್ಲಿಗೆ ಮುಗಿಸಲಾ?" instead' not in prompt


@pytest.mark.parametrize("sid", ["service_match", "connect_confirm"])
def test_no_to_closing_returns_to_the_service_phase(loaded, sid):
    _, wf, _ = loaded
    target, rule = _routed(wf, sid, {}, "termination_blocked")
    assert target == "confirm_close"
    assert rule.session_writes == {"close_return_to": sid}
    state = {"close_return_to": sid}
    assert _route(wf, "confirm_close", state, "any_input") == sid
    assert _route(wf, "confirm_close", state, "close_declined") == sid


def test_every_close_return_target_has_a_way_back(loaded):
    _, wf, _ = loaded
    targets = {rule.session_writes["close_return_to"]
               for sub in wf.subagents.values() for rule in sub.routing
               if rule.session_writes and "close_return_to" in rule.session_writes}
    for phase in ("confirm_close", "handoff"):
        for target in targets:
            state = {"close_return_to": target}
            assert _route(wf, phase, state, "any_input") == target, (phase, target)
            assert _route(wf, phase, state, "close_declined") == target, (phase, target)


def test_yes_to_one_organisation_picks_it(loaded):
    _, wf, da = loaded
    pending = _pending(wf, "service_match", "ಟ್ರೇನ್ ಟ್ರಸ್ಟ್ ಅಂತ ಒಂದು ಸಂಸ್ಥೆ ಇದೆ. ಇದರ ಬಗ್ಗೆ ಮುಂದುವರಿಯೋಣವಾ?")
    assert pending == "single_service_offer"
    select = DialogueActResult(acts=("select",), relation="answers_pending")
    assert derive_intent(select, pending, da, gate_ok=False, resolved=True)[0] == "service_pick"
    assert _intent(da, ["affirm"], pending) == "service_pick"
    assert _route(wf, "service_match", {"profile_item_id": "p1"}, "service_pick") == "connect_confirm"


@pytest.mark.parametrize("question", ["ಇದರ ಬಗ್ಗೆ ಮುಂದುವರಿಯೋಣವಾ?", "ಇವುಗಳಲ್ಲಿ ಯಾವುದರ ಬಗ್ಗೆ ಮಾತಾಡೋಣ?"])
@pytest.mark.parametrize("acts", [["affirm"], ["provide_info"]])
def test_asking_for_work_in_training_goes_to_jobs(loaded, question, acts):
    _, wf, da = loaded
    pending = _pending(wf, "service_match", question)
    result = DialogueActResult(acts=tuple(acts), relation="answers_other", topic="search")
    intent = derive_intent(result, pending, da, gate_ok=False, resolved=False)[0]
    assert intent == "explore_more"
    assert _route(wf, "service_match", {}, intent) == "job_match"


_ONE_ORG = "ಟ್ರೇನ್ ಟ್ರಸ್ಟ್ ಅಂತ ಒಂದು ಸಂಸ್ಥೆ ಇದೆ. ಇದರ ಬಗ್ಗೆ ಮುಂದುವರಿಯೋಣವಾ?"
_TWO_ORGS = "ಇವುಗಳಲ್ಲಿ ಯಾವುದರ ಬಗ್ಗೆ ಮಾತಾಡೋಣ?"


@pytest.mark.parametrize("question", [_ONE_ORG, _TWO_ORGS])
@pytest.mark.parametrize("acts,topic,intent,target", [
    (["acknowledge"], None, "termination_blocked", "confirm_close"),
    (["deny"], None, "explore_more", "job_match"),
    (["deny", "close"], None, "termination_blocked", "confirm_close"),
    (["deny", "request_change"], "services", "services_request", "service_match"),
])
def test_thanks_or_no_to_training_never_repeats_the_offer(loaded, question, acts, topic, intent, target):
    _, wf, da = loaded
    pending = _pending(wf, "service_match", question)
    result = DialogueActResult(acts=tuple(acts), relation="answers_pending", topic=topic)
    derived = derive_intent(result, pending, da, gate_ok=gate_passes(da, pending, {}), resolved=False)[0]
    assert derived == intent
    assert _route(wf, "service_match", {}, derived) == target


def test_yes_with_thanks_to_one_organisation_is_still_a_yes(loaded):
    _, wf, da = loaded
    assert _intent(da, ["affirm", "acknowledge"], _pending(wf, "service_match", _ONE_ORG)) == "service_pick"


@pytest.mark.parametrize("topic", [None, "services", "search"])
def test_yes_to_end_the_call_ends_it_whatever_the_topic(loaded, topic):
    _, wf, da = loaded
    result = DialogueActResult(acts=("affirm",), relation="answers_pending", topic=topic)
    intent = derive_intent(result, "close_confirm", da, gate_ok=True, resolved=False)[0]
    assert intent == "termination_intent"
    assert _route(wf, "confirm_close", {"close_return_to": "job_match"}, intent) == "ended"


@pytest.mark.parametrize("acts", [["affirm"], ["provide_info"]])
def test_yes_i_want_work_to_the_services_offer_goes_to_jobs(loaded, acts):
    _, wf, da = loaded
    result = DialogueActResult(acts=tuple(acts), relation="answers_pending", topic="search")
    intent = derive_intent(result, "wants_services", da, gate_ok=False, resolved=False)[0]
    assert intent == "explore_more"
    assert _route(wf, "job_match", {}, intent) == "job_match"


def test_plain_yes_to_the_services_offer_still_goes_to_services(loaded):
    _, _, da = loaded
    assert _intent(da, ["affirm"], "wants_services") == "services_request"
