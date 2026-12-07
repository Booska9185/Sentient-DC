from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fallout3_adapters import MWSEAdapter, OpenMWAdapter


FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _items(items: list[dict[str, Any]] | None) -> list[tuple[Any, ...]] | None:
    if items is None:
        return None
    return [
        (item["id"], item["name"], item["count"], item["slot"], item["description"])
        for item in items
    ]


def _semantic(result: dict[str, Any]) -> dict[str, Any]:
    observations = result["observations"]
    player = observations["player"]
    return {
        "location": observations["location"]["cell"],
        "player": {
            "identity": (player["name"], player["kind"], player["race"], player["gender"], player["class"], player["level"]),
            "vitals": player["vitals"],
            "attributes": player["attributes"],
            "skills": player["skills"],
            "inventory": _items(player["inventory"]),
            "equipment": _items(player["equipment"]),
        "factions": [(item["name"], item["rank"], item["rank_name"]) for item in player["factions"]],
            "magic": {
                key: _items(value)
                for key, value in player["magic"].items()
            },
        },
        "target": {
            key: observations["target"][key]
            for key in ("id", "name", "kind", "race", "gender", "class", "level", "vitals", "disposition")
        },
        "nearby": [
            (item["kind"], item["id"], item["name"], item["distance"], item["proximity"], item["position"])
            for item in observations["nearby_entities"]
        ],
        "quests": [(item["id"], item["name"], item["status"], item["stage"]) for item in observations["quests"]],
        "journal": [(item["quest_id"], item["index"], item["text"]) for item in observations["journal"]["entries"]],
        "dialogue": {key: observations["dialogue"][key] for key in ("actor_id", "actor", "topic", "text", "type")},
        "line_of_sight": {key: observations["line_of_sight"][key] for key in ("target_id", "has_line_of_sight", "visible", "raycast")},
        "detection": {key: observations["detection"][key] for key in ("target_id", "detected", "distance")},
        "combat": observations["combat"],
        "death": observations["death"],
        "environmental_events": [
            {key: event[key] for key in ("type", "cell", "weather", "cause", "entity_id")}
            for event in observations["environmental_events"]
        ],
    }


def test_comprehensive_mwse_openmw_payloads_have_equal_semantic_observations() -> None:
    mwse = MWSEAdapter().normalize_observation(load_fixture("mwse_observation.json"))
    openmw = OpenMWAdapter().normalize_observation(load_fixture("openmw_observation.json"))

    assert _semantic(mwse) == _semantic(openmw)


def test_recorded_event_shapes_normalize_to_versioned_envelopes() -> None:
    fixtures = load_fixture("recorded_events.json")
    dialogue = MWSEAdapter().normalize_event(fixtures["mwse_dialogue"])
    journal = OpenMWAdapter().normalize_event(fixtures["openmw_journal"])
    environmental = MWSEAdapter().normalize_event(fixtures["mwse_environmental"])

    assert dialogue["event"]["type"] == "dialogue"
    assert dialogue["event"]["payload"]["reply"] == "Welcome, outlander."
    assert journal["event"]["type"] == "journal"
    assert environmental["event"]["type"] == "death"
    assert environmental["event"]["payload"]["environmental_events"][0]["type"] == "death"
    assert environmental["event"]["payload"]["line_of_sight"]["has_line_of_sight"] is False
    assert environmental["event"]["payload"]["detection"]["detected"] is True
    for envelope, key in ((dialogue, "mwse_dialogue"), (journal, "openmw_journal"), (environmental, "mwse_environmental")):
        assert envelope["source_payload"] == fixtures[key]
        assert envelope["contract"]["version"] == "1.0.0"
