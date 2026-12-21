"""The Blue Dots Kannada v2 config maps campaign ``user_context`` into ``campaign_*`` fields."""
from pathlib import Path

import yaml

from eval.nlu.offline import load_merged_config
from src.schema.config import MergedConfig

KANNADA_V2 = Path(__file__).resolve().parents[2] / "dev-kit" / "configs" / "blue-dots-kannada-v2"

CAMPAIGN_FIELDS = ("campaign_name", "campaign_location", "campaign_notes", "campaign_id")


def _walk(node):
    """Yield every dict nested anywhere inside ``node``."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_kannada_v2_user_context_mapping():
    cfg = load_merged_config(KANNADA_V2)
    MergedConfig.validate_full(cfg)

    steps = cfg["session_bootstrap"]["steps"]
    assert [(s["type"], s.get("tool")) for s in steps] == [
        ("tool", "fetch_profile"),
        ("user_context", None),
    ]
    uc = steps[1]
    assert {k: v["targets"] for k, v in uc["keys"].items()} == {
        "name": ["campaign_name"],
        "location": ["campaign_location"],
        "notes": ["campaign_notes"],
        "campaign_id": ["campaign_id"],
    }
    assert uc["keys"]["notes"]["max_length"] == 300
    assert {"has_age", "fetch_error", "profile_item_id", "acting_as_user_id"} <= set(
        uc["protected_targets"]
    )

    spo = [d["session_only_params"] for d in _walk(cfg) if "session_only_params" in d]
    save = [p for p in spo if "work_experience" in p]
    assert save, "save_profile session_only_params not found"
    for p in save:
        # stored_name only exists for live profiles; on the create path it is
        # empty or a placeholder, so it must never be a save_profile fallback.
        assert p["name"] == ["name", "campaign_name"]
        assert p["location"] == ["location", "campaign_location", "stored_location"]


def test_kannada_v2_declares_campaign_session_fields():
    ml = yaml.safe_load((KANNADA_V2 / "memory_layer.yaml").read_text(encoding="utf-8"))
    fields = ml["state"]["session"]["schema"]
    for f in CAMPAIGN_FIELDS:
        assert fields[f]["type"] == "string", f


# --- The campaign town is used (VoicERA test calls, 17 Dec: Dharwad ignored) ---

import pytest  # noqa: E402

from eval.nlu.offline import OfflineGateway  # noqa: E402
from src.models import NLUResult  # noqa: E402
from src.predispatch.rules import resolve_args  # noqa: E402
from src.tool_registry import ToolRegistry  # noqa: E402
from src.workflow_loader import AgentWorkflowLoader  # noqa: E402
from tests.test_stream_turn import _make_agent_core  # noqa: E402


@pytest.fixture(scope="module")
def kn():
    cfg = load_merged_config(KANNADA_V2)
    wf = AgentWorkflowLoader().load(config=cfg, tool_registry=ToolRegistry(cfg, OfflineGateway(cfg)))
    return cfg, wf


def _search_query(cfg, wf, session):
    rule = wf.subagents["job_match"].predispatch[0]
    args, _ = resolve_args(rule, session, cfg["agent"].get("predispatch_tables") or {}, None)
    return (args or {}).get("query_text", "")


def test_campaign_town_beats_the_saved_town(kn):
    cfg, wf = kn
    q = _search_query(cfg, wf, {"stored_trade": "Welder", "stored_location": "Bengaluru",
                                "campaign_location": "Dharwad"})
    assert "Dharwad" in q
    assert "Bengaluru" not in q


def test_the_callers_own_town_beats_the_campaign(kn):
    cfg, wf = kn
    q = _search_query(cfg, wf, {"stored_trade": "Welder", "location": "Hubli",
                                "campaign_location": "Dharwad"})
    assert "Dharwad" not in q


def test_no_campaign_town_keeps_the_saved_one(kn):
    cfg, wf = kn
    q = _search_query(cfg, wf, {"stored_trade": "Welder", "stored_location": "Bengaluru"})
    assert "Bengaluru" in q


def test_saved_town_fixed_line_steps_aside_for_a_campaign_town(kn):
    _, wf = kn
    assert wf.subagents["profile_resolve"].fixed_opening_skip_if == ["campaign_location"]


def test_new_caller_with_campaign_town_needs_only_a_trade(kn):
    _, wf = kn
    agent = _make_agent_core(workflow=wf)
    nxt = agent._resolve_next_subagent(
        current_subagent=wf.subagents["profile_resolve"],
        nlu_result=NLUResult(intent="any_input", entities={}, confidence=1.0),
        session={"trade": "Welder", "location": "", "campaign_location": "Dharwad",
                 "profile_item_id": ""})[0]
    assert nxt == "job_match"


def test_the_model_sees_the_campaign_town(kn):
    cfg, _ = kn
    assert "campaign_location" in cfg["agent"]["prompt_session_fields"]
