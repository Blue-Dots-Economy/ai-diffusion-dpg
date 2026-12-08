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
