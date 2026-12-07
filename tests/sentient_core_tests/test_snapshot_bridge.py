"""Shadow snapshot and scene decisions built from canonical observations.

These checks run against the core modules only. They do not import main.py,
whose import-time side effects redirect output into the live daemon log.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from fallout3_adapters import MWSEAdapter
from sentient_core.compat import LegacyRuntimeBridge
from sentient_core.memory import MemoryStore
from sentient_core.models import GameSnapshot
from sentient_core.snapshot import observations_from_canonical, shadow_scene, snapshot_from_canonical

FIXTURES = Path(__file__).resolve().parents[1] / "sentient_adapter_tests" / "fixtures"


def _npc(entity_id, *, distance, visible=True, detected=False, kind="npc", name=None):
    return {
        "id": entity_id,
        "name": name or entity_id,
        "kind": kind,
        "alive": True,
        "distance": distance,
        "cell": "Seyda Neen",
        "line_of_sight": {"has_line_of_sight": visible, "visible": visible},
        "detection": {"detected": detected},
    }


def _canonical(nearby, *, target=None):
    return {
        "observations": {
            "location": {"cell": "Seyda Neen"},
            "player": {"id": "player", "name": "Nerevarine", "kind": "player", "cell": "Seyda Neen"},
            "target": target,
            "nearby_entities": nearby,
        }
    }


def test_detected_npc_makes_a_direct_scene_without_the_player_as_npc() -> None:
    decision = shadow_scene(_canonical([_npc("fargoth", distance=3, detected=True)]), timeline_id="t")

    assert decision["mode"] == "direct"
    assert decision["npc_ids"] == ["fargoth"]
    assert decision["detected_player"] is True
    assert "player" not in decision["npc_ids"]


def test_visible_but_undetected_npcs_make_an_eavesdrop_scene() -> None:
    decision = shadow_scene(
        _canonical([_npc("hrisskar", distance=8), _npc("guard", distance=5)]),
        timeline_id="t",
    )

    assert decision["mode"] == "eavesdrop"
    assert decision["detected_player"] is False
    assert decision["npc_ids"] == ["guard", "hrisskar"]  # nearest first


def test_hidden_npcs_produce_no_scene() -> None:
    decision = shadow_scene(_canonical([_npc("guard", distance=5, visible=False)]), timeline_id="t")

    assert decision["mode"] == "none"
    assert decision["npc_ids"] == []


def test_scene_is_capped_at_the_five_nearest_detected_npcs() -> None:
    nearby = [_npc(f"npc_{index}", distance=float(index), detected=True) for index in range(1, 8)]
    decision = shadow_scene(_canonical(nearby), timeline_id="t")

    assert len(decision["npc_ids"]) == 5
    assert decision["npc_ids"] == [f"npc_{index}" for index in range(1, 6)]


def test_duplicate_record_ids_get_unique_entity_ids() -> None:
    # Morrowind reuses record IDs: several guards can share one.
    snapshot = snapshot_from_canonical(
        _canonical([_npc("guard_01", distance=2), _npc("guard_01", distance=9)]),
        timeline_id="t",
    )

    ids = [entity.entity_id for entity in snapshot.entities]
    assert ids == ["player", "guard_01", "guard_01#2"]
    assert len(set(ids)) == len(ids)


def test_identical_target_and_nearby_record_is_included_once() -> None:
    same = _npc("fargoth", distance=3, detected=True)
    snapshot = snapshot_from_canonical(_canonical([same], target=dict(same)), timeline_id="t")

    assert [entity.entity_id for entity in snapshot.entities] == ["player", "fargoth"]


def test_dialogue_event_records_nest_the_observation_block() -> None:
    observations = _canonical([_npc("fargoth", distance=3, detected=True)])["observations"]
    event_record = {"event": {"payload": {"observation": {"observations": observations}}}}

    assert observations_from_canonical(event_record) == observations
    assert shadow_scene(event_record, timeline_id="t")["mode"] == "direct"


def test_converter_rejects_records_without_an_observation_block() -> None:
    with pytest.raises(ValueError):
        snapshot_from_canonical({}, timeline_id="t")


def test_adapter_fixture_yields_a_bounded_decision_without_image_data() -> None:
    raw = json.loads((FIXTURES / "mwse_observation.json").read_text(encoding="utf-8"))
    canonical = MWSEAdapter().normalize_observation(raw)

    decision = shadow_scene(canonical, timeline_id="fixture")

    assert decision["mode"] in {"direct", "eavesdrop", "none"}
    assert len(decision["npc_ids"]) <= 5
    assert all("image" not in key and "screenshot" not in key for key in decision)
    assert isinstance(snapshot_from_canonical(canonical, timeline_id="fixture"), GameSnapshot)


def test_bridge_ingest_returns_and_stores_the_core_scene(tmp_path: Path) -> None:
    bridge = LegacyRuntimeBridge(tmp_path)
    payload = {
        "command": "sync_environment",
        "world_id": "world_shadow",
        "request_id": "shadow-1",
        "player": {"id": "player", "name": "Nerevarine", "cell": "Seyda Neen"},
        "nearby_entities": [_npc("fargoth", distance=3, detected=True)],
    }

    result = bridge.ingest(payload, "mwse")
    timeline_id = result["timeline_id"]
    bridge.close()

    assert result["core_scene"]["mode"] == "direct"
    db = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / "world_shadow" / "sentient_core.db"
    with MemoryStore(db, timeline_id=timeline_id) as store:
        stored = [event for event in store.events() if event.event_id == "shadow-1"]
    assert stored and stored[0].payload["core_scene"]["mode"] == "direct"


def test_shadow_failure_never_breaks_ingest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("simulated core failure")

    monkeypatch.setattr("sentient_core.compat.shadow_scene", broken)
    bridge = LegacyRuntimeBridge(tmp_path)
    payload = {
        "command": "sync_environment",
        "world_id": "world_broken",
        "request_id": "shadow-2",
        "player": {"id": "player", "name": "Nerevarine", "cell": "Seyda Neen"},
        "nearby_entities": [_npc("fargoth", distance=3, detected=True)],
    }

    result = bridge.ingest(payload, "mwse")
    bridge.close()

    assert result is not None
    assert result["core_scene"] == {"error": "RuntimeError: simulated core failure"}


def test_addressed_target_with_unavailable_detection_creates_direct_scene() -> None:
    target_npc = {
        "id": "fargoth",
        "name": "Fargoth",
        "kind": "npc",
        "alive": True,
        "detection": {"available": False, "detected": None, "source": "openmw_api_unavailable"},
    }
    nearby_npc = {
        "id": "fargoth",
        "name": "Fargoth",
        "kind": "npc",
        "alive": True,
        "distance": 140,
        "cell": "Seyda Neen",
        "line_of_sight": {"available": True, "visible": True},
        "detection": {"available": False, "detected": None, "source": "openmw_api_unavailable"},
    }
    canonical = _canonical([nearby_npc], target=target_npc)
    snap = snapshot_from_canonical(canonical, timeline_id="t")
    decision = shadow_scene(canonical, timeline_id="t")

    assert [entity.entity_id for entity in snap.entities] == ["player", "fargoth"]
    assert decision["mode"] == "direct"
    assert decision["detected_player"] is True
    assert decision["npc_ids"] == ["fargoth"]
