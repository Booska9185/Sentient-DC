"""Parity and safety tests for the read-only engine adapters."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fallout3_adapters import MWSEAdapter, OpenMWAdapter


FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _entity_summary(entity: dict) -> tuple:
    return (
        entity.get("kind"),
        entity.get("id"),
        entity.get("name"),
        entity.get("distance"),
        entity.get("proximity"),
    )


def test_mwse_and_openmw_equivalent_observations_have_domain_parity() -> None:
    openmw = OpenMWAdapter().normalize_observation(load_fixture("openmw_observation.json"))
    mwse = MWSEAdapter().normalize_observation(load_fixture("mwse_observation.json"))

    assert openmw["contract"] == mwse["contract"]
    assert openmw["observations"]["location"]["cell"] == "Seyda Neen"
    assert mwse["observations"]["location"]["cell"] == "Seyda Neen"

    for result in (openmw, mwse):
        observations = result["observations"]
        assert observations["player"]["name"] == "Fixture Traveler"
        assert observations["player"]["vitals"]["health"]["current"] == 45
        assert observations["skills"]["block"] == 35
        assert observations["skills"]["medium_armor"] == 35
        assert observations["factions"][0]["name"] == "Blades"
        assert observations["factions"][0]["rank_name"] == "Associate"
        assert observations["quests"][0]["value"].get("id", observations["quests"][0]["value"].get("questId")) == "a1_1"
        assert observations["journal"]["entries"][0]["value"]["text"] == "I should deliver the package."
        assert observations["magic"]["spells"][0]["id"] == "firebite"
        assert observations["magic"]["powers"][0]["id"] == "ancestor_guardian"
        assert observations["magic"]["passive_abilities"][0]["id"] == "resist_fire"
        assert observations["dialogue"]["text"] == "Move along, traveler."
        assert observations["combat"]["in_combat"] is False
        assert observations["death"]["recent"] is False
        assert observations["environmental_events"]

    open_entities = [_entity_summary(item) for item in openmw["observations"]["nearby_entities"]]
    mwse_entities = [_entity_summary(item) for item in mwse["observations"]["nearby_entities"]]
    assert open_entities == mwse_entities

    open_los = openmw["observations"]["line_of_sight"]
    mwse_los = mwse["observations"]["line_of_sight"]
    assert open_los.get("visible") is True
    assert mwse_los.get("has_line_of_sight") is True
    assert openmw["observations"]["detection"]["detected"] is True
    assert mwse["observations"]["detection"]["detected"] is True


def test_ids_formids_provenance_and_unknown_fields_are_preserved() -> None:
    raw = load_fixture("mwse_observation.json")
    raw["future_tracker_field"] = {"preserve": True}
    result = MWSEAdapter().normalize(raw)
    observations = result["observations"]

    assert result["source_payload"] == raw
    assert observations["player"]["source_payload"] == raw["player_data"]
    equipment = observations["equipment"]
    dagger = next(item for item in equipment if item["id"] == "chargen_dagger")
    assert dagger["engine_ids"]["formId"] == "0x0000D001"
    assert dagger["source_payload"]["formId"] == "0x0000D001"
    assert result["provenance"]["engine"] == "mwse"
    assert result["provenance"]["world_id"] == "world_fixture"


def test_capabilities_are_versioned_read_only_and_cover_requested_domains() -> None:
    for adapter in (MWSEAdapter(), OpenMWAdapter()):
        metadata = adapter.capabilities.as_dict()
        assert metadata["contract"]["name"] == "sentient_core.engine_observation"
        assert metadata["contract"]["version"] == "1.0.0"
        assert metadata["read_only"] is True
        assert metadata["action_capabilities"] == []
        for feature in (
            "player_state", "npc_creature_state", "inventory_equipment", "skills",
            "factions_ranks", "quests_journal", "magic", "combat_death", "locations",
            "dialogue", "nearby_entities", "line_of_sight", "detection", "environmental_events",
        ):
            assert feature in metadata["observation_features"]

        with pytest.raises(NotImplementedError):
            adapter.actions.execute("open_container")


def test_event_envelope_is_versioned_and_keeps_raw_event_data() -> None:
    raw = load_fixture("openmw_observation.json")
    raw.update({"event_id": "death_fixture_001", "event_type": "death", "occurred_at": 123.5})
    envelope = OpenMWAdapter().normalize_event(raw)

    assert envelope["contract"] == {
        "name": "sentient_core.event_envelope",
        "version": "1.0.0",
    }
    assert envelope["event"]["type"] == "death"
    assert envelope["event"]["event_id"] == "death_fixture_001"
    assert envelope["event"]["occurred_at"] == 123.5
    assert envelope["source_payload"] == raw
    assert envelope["event"]["payload"]["source_payload"] == raw


def test_project_tracker_and_event_recordings_are_supported() -> None:
    mwse_environment = load_fixture("mwse_environment.json")
    openmw_environment = load_fixture("openmw_environment.json")
    tracker_bundle = load_fixture("openmw_tracker_bundle.json")
    events = load_fixture("recorded_events.json")

    mwse_result = MWSEAdapter().normalize_observation(mwse_environment)
    assert mwse_result["observations"]["player"]["name"] == "Test Wanderer"
    assert mwse_result["observations"]["factions"][0]["name"] == "Mages Guild"
    assert len(mwse_result["observations"]["nearby_entities"]) == 3

    openmw_result = OpenMWAdapter().normalize_observation(openmw_environment)
    assert openmw_result["observations"]["magic"]["spells"][0]["id"] == "fireball"
    assert len(openmw_result["observations"]["nearby_entities"]) == 3

    bundle_result = OpenMWAdapter().normalize_observation(tracker_bundle)
    assert bundle_result["source_payload"] == tracker_bundle
    assert bundle_result["observations"]["location"]["cell"] == "Seyda Neen"
    assert bundle_result["observations"]["nearby_entities"][0]["id"] == "fargoth"

    assert MWSEAdapter().normalize_event(events["mwse_dialogue"])["event"]["type"] == "dialogue"
    assert OpenMWAdapter().normalize_event(events["openmw_journal"])["event"]["type"] == "journal"
    assert OpenMWAdapter().normalize_event(events["mwse_environmental"])["event"]["type"] == "death"

