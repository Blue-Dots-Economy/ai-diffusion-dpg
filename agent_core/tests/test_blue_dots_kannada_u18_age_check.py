"""Kannada v2: an under-18 age on file is checked with the caller before the call ends.

Business rule (2026-12-08): the participant read refusing a caller with
U18_NOT_ALLOWED does not end the call. The caller is asked their age in
age_check; eighteen or under ends in u18_blocked, anyone older goes on.
"""
from pathlib import Path

import pytest

from eval.nlu.offline import OfflineGateway, load_merged_config
from src.models import NLUResult
from src.schema.config import MergedConfig
from src.tool_registry import ToolRegistry
from src.workflow_loader import AgentWorkflowLoader
from tests.test_stream_turn import _make_agent_core

KANNADA_V2 = Path(__file__).resolve().parents[2] / "dev-kit" / "configs" / "blue-dots-kannada-v2"
_U18 = {"fetch_error": "U18_NOT_ALLOWED"}


@pytest.fixture(scope="module")
def wf():
    cfg = load_merged_config(KANNADA_V2)
    MergedConfig.validate_full(cfg)
    return AgentWorkflowLoader().load(config=cfg, tool_registry=ToolRegistry(cfg, OfflineGateway(cfg)))


def _route(wf, sid, state, intent="*"):
    return _make_agent_core(workflow=wf)._resolve_next_subagent(
        current_subagent=wf.subagents[sid],
        nlu_result=NLUResult(intent=intent, entities={}, confidence=1.0),
        session=state)[0]


def test_a_u18_read_asks_the_age_instead_of_ending(wf):
    assert _route(wf, "opening", dict(_U18)) == "age_check"


def test_age_check_waits_until_an_age_is_given(wf):
    assert _route(wf, "age_check", dict(_U18)) == "age_check"


@pytest.mark.parametrize("age", [12, 17, 18])
def test_eighteen_or_under_ends_the_call(wf, age):
    assert _route(wf, "age_check", {**_U18, "age": age}) == "u18_blocked"


@pytest.mark.parametrize("age", [19, 25])
def test_an_adult_age_goes_on(wf, age):
    assert _route(wf, "age_check", {**_U18, "age": age}) == "profile_resolve"


def test_goodbye_still_ends_the_call(wf):
    assert _route(wf, "age_check", dict(_U18), intent="termination_intent") == "ended"


def test_a_declined_close_returns_to_age_check(wf):
    state = {**_U18, "close_return_to": "age_check"}
    assert _route(wf, "confirm_close", state, intent="close_declined") == "age_check"


def test_age_check_asks_the_age_verbatim_and_calls_no_tool(wf):
    sa = wf.subagents["age_check"]
    assert "ವಯಸ್ಸು" in sa.fixed_opening
    assert sa.fixed_opening_requires == ["fetch_error"]
    assert not sa.tools


def test_other_fetch_failures_do_not_ask_the_age(wf):
    assert _route(wf, "opening", {"fetch_error": "INTERNAL_ERROR"}) == "profile_resolve"
