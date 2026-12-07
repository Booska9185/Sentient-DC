"""Hearing normalization, hearing-driven scenes, and the opt-in core authority gate.

Core modules only. main.py is not imported here (its import-time side effects
redirect output into the live daemon log).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from fallout3_adapters import MWSEAdapter, OpenMWAdapter
from fallout3_adapters.normalization import HEARING_RANGE_UNITS
from sentient_core.snapshot import gate_addressees, read_scene_authority, shadow_scene


def _adapter_npc(entity_id: str, distance: float, **extra) -> dict:
    payload = {
        "id": entity_id,
        "name": entity_id.title(),
        "type": "NPC",
        "distance": distance,
        "cell": "Seyda Neen",
    }
    payload.update(extra)
    return payload


def _observation(*nearby: dict) -> dict:
    return {
        "active_cell": "Seyda Neen",
        "player": {"id": "player", "name": "Nerevarine", "cell": "Seyda Neen"},
        "nearby_entities": list(nearby),
    }


def _nearby_hearing(adapter, entity: dict) -> dict:
    normalized = adapter.normalize_observation(_observation(entity))
    return normalized["observations"]["nearby_entities"][0]["hearing"]


@pytest.mark.parametrize("adapter", [MWSEAdapter(), OpenMWAdapter()], ids=["mwse", "openmw"])
def test_derived_hearing_uses_the_legacy_earshot(adapter) -> None:
    inside = _nearby_hearing(adapter, _adapter_npc("guard", HEARING_RANGE_UNITS - 1))
    outside = _nearby_hearing(adapter, _adapter_npc("guard", HEARING_RANGE_UNITS + 1))

    assert inside == {
        "possible": True,
        "source": "derived_legacy_earshot",
        "range": HEARING_RANGE_UNITS,
        "distance": HEARING_RANGE_UNITS - 1,
    }
    assert outside["possible"] is False


def test_engine_reported_hearing_overrides_the_derived_value() -> None:
    adapter = MWSEAdapter()
    hearing = _nearby_hearing(adapter, _adapter_npc("guard", 10.0, hearing={"possible": False}))

    assert hearing == {"possible": False, "source": "engine"}


def test_missing_distance_yields_unknown_hearing_not_a_guess() -> None:
    entity = {"id": "ghost", "name": "Ghost", "type": "Creature"}
    hearing = _nearby_hearing(MWSEAdapter(), entity)

    assert hearing == {"possible": None, "source": "unknown"}


def test_hearing_without_line_of_sight_makes_an_eavesdrop_scene_without_the_player() -> None:
    # Spec example: distance within hearing range, line of sight false, not detected.
    canonical = {
        "observations": {
            "location": {"cell": "Seyda Neen"},
            "player": {"id": "player", "name": "Nerevarine", "kind": "player"},
            "nearby_entities": [{
                "id": "fargoth",
                "name": "Fargoth",
                "kind": "npc",
                "distance": 800.0,
                "line_of_sight": {"has_line_of_sight": False, "visible": False},
                "detection": {"detected": False},
                "hearing": {"possible": True, "source": "derived_legacy_earshot"},
            }],
        }
    }

    decision = shadow_scene(canonical, timeline_id="t")

    assert decision["mode"] == "eavesdrop"
    assert decision["detected_player"] is False
    assert decision["npc_ids"] == ["fargoth"]
    assert "player" not in decision["npc_ids"]


def test_out_of_earshot_and_hidden_npc_produces_no_scene() -> None:
    canonical = {
        "observations": {
            "location": {"cell": "Seyda Neen"},
            "player": {"id": "player", "name": "Nerevarine", "kind": "player"},
            "nearby_entities": [{
                "id": "fargoth",
                "name": "Fargoth",
                "kind": "npc",
                "distance": 4000.0,
                "line_of_sight": {"has_line_of_sight": False},
                "detection": {"detected": False},
                "hearing": {"possible": False, "source": "derived_legacy_earshot"},
            }],
        }
    }

    assert shadow_scene(canonical, timeline_id="t")["mode"] == "none"


# --- authority switch -------------------------------------------------------

def test_core_scene_authority_is_always_active(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SENTIENT_SCENE_AUTHORITY=legacy\n", encoding="utf-8")

    assert read_scene_authority({}, None) == "core"
    assert read_scene_authority({"SENTIENT_SCENE_AUTHORITY": "legacy"}, env_file) == "core"
    assert read_scene_authority({"SENTIENT_SCENE_AUTHORITY": "core"}, env_file) == "core"


# --- addressee gate ---------------------------------------------------------

CANDIDATES = [
    {"id": "fargoth", "name": "Fargoth", "distance": 3.0},
    {"id": "guard_01", "name": "Guard", "distance": 5.0},
    {"id": "hrisskar", "name": "Hrisskar", "distance": 9.0},
]


def test_undetected_player_gets_no_direct_addressee() -> None:
    allowed, reason = gate_addressees(CANDIDATES, {"detected_player": False, "npc_ids": ["fargoth"]})

    assert allowed == []
    assert "not detected" in reason


def test_player_speak_allows_an_actor_who_heard_but_did_not_detect_the_player() -> None:
    core = {
        "detected_player": False,
        "npc_ids": ["fargoth"],
        "perception": {"heard_entity_ids": ["fargoth"]},
    }
    allowed, reason = gate_addressees(CANDIDATES, core, allow_heard=True)

    assert [item["id"] for item in allowed] == ["fargoth"]
    assert "audible" in reason


def test_player_speak_still_rejects_an_actor_outside_hearing_range() -> None:
    core = {
        "detected_player": False,
        "npc_ids": ["fargoth"],
        "perception": {"heard_entity_ids": []},
    }
    allowed, reason = gate_addressees(CANDIDATES, core, allow_heard=True)

    assert allowed == []
    assert "no NPC heard" in reason


def test_detected_player_keeps_only_the_core_scene_npcs_in_order() -> None:
    core = {"detected_player": True, "npc_ids": ["hrisskar", "fargoth"]}
    allowed, _ = gate_addressees(CANDIDATES, core)

    assert [item["id"] for item in allowed] == ["fargoth", "hrisskar"]


def test_duplicate_record_ids_are_matched_by_base_id() -> None:
    core = {"detected_player": True, "npc_ids": ["guard_01#2"]}
    allowed, _ = gate_addressees(CANDIDATES, core)

    assert [item["id"] for item in allowed] == ["guard_01"]


@pytest.mark.parametrize("core", [
    None,
    {"error": "ValueError: boom"},
    {"mode": "none", "npc_ids": [], "reason": "no observation block"},
])
def test_missing_or_failed_core_decision_keeps_legacy_candidates(core) -> None:
    allowed, reason = gate_addressees(CANDIDATES, core)

    assert [item["id"] for item in allowed] == [item["id"] for item in CANDIDATES]
    assert "legacy" in reason
