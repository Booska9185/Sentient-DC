"""Cross-engine tracking parity tests (OpenMW + MWSE -> daemon -> normalizer -> prompt)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import main as daemon
import game_memory
from fallout3_adapters.mwse import normalize_mwse
from fallout3_adapters.openmw import normalize_openmw
from sentient_core import dialogue_context


ALL_27_SKILLS = {
    "Block": 15,
    "Armorer": 15,
    "Medium Armor": 30,
    "Heavy Armor": 10,
    "Blunt Weapon": 5,
    "Long Blade": 35,
    "Axe": 5,
    "Spear": 5,
    "Athletics": 35,
    "Enchant": 10,
    "Destruction": 40,
    "Alteration": 30,
    "Illusion": 15,
    "Conjuration": 10,
    "Mysticism": 25,
    "Restoration": 20,
    "Alchemy": 15,
    "Unarmored": 15,
    "Security": 10,
    "Sneak": 5,
    "Acrobatics": 15,
    "Light Armor": 35,
    "Short Blade": 45,
    "Marksman": 35,
    "Mercantile": 10,
    "Speechcraft": 15,
    "Hand-to-Hand": 10,
}

ALL_8_ATTRIBUTES = {
    "Strength": 40,
    "Intelligence": 40,
    "Willpower": 30,
    "Agility": 40,
    "Speed": 50,
    "Endurance": 40,
    "Personality": 30,
    "Luck": 40,
}


def _sample_payload(engine: str) -> dict:
    return {
        "command": "sync_environment",
        "world_id": f"world_parity_{engine}",
        "active_cell": "Seyda Neen",
        "weather": "Rain",
        "game_time": "14:25, 16 Last Seed, 3E 427 (Afternoon)",
        "player_data": {
            "name": "Booska",
            "race": "Dark Elf",
            "gender": "male",
            "class": "Nightblade",
            "level": 7,
            "cell": "Seyda Neen",
            "bounty": 40,
            "reputation": 12,
            "is_sneaking": True,
            "weather": "Rain",
            "game_time": "14:25, 16 Last Seed, 3E 427 (Afternoon)",
            "health": {"current": 64, "base": 72},
            "magicka": {"current": 48, "base": 60},
            "fatigue": {"current": 195, "base": 210},
            "attributes": dict(ALL_8_ATTRIBUTES),
            "skills": dict(ALL_27_SKILLS),
            "factions": [
                {
                    "id": "Fighters Guild",
                    "name": "Fighters Guild",
                    "rank": 2,
                    "rank_name": "Apprentice",
                    "reputation": 10,
                }
            ],
            "powers": [{"id": "ancestor guardian", "name": "Ancestor Guardian", "description": ""}],
            "passive_abilities": [{"id": "resist fire_75", "name": "Resist Fire", "description": ""}],
            "known_spells": [{"id": "firebite", "name": "Firebite", "description": "", "cost": 6}],
            "equipped_gear": [{"id": "common_shirt_01", "name": "Common Shirt"}],
            "inventory": [
                {"id": "gold_001", "name": "Gold", "count": 125},
                {"id": "iron dagger", "name": "Iron Dagger", "count": 1},
            ],
        },
        "target_data": {
            "id": "fargoth",
            "name": "Fargoth",
            "type": "NPC",
            "entity_type": "NPC",
            "race": "Wood Elf",
            "gender": "male",
            "class": "Commoner",
            "cell": "Seyda Neen",
            "disposition": 68,
            "faction": "None",
            "factions": [],
            "level": 1,
            "health": {"current": 45, "base": 45},
            "magicka": {"current": 40, "base": 40},
            "fatigue": {"current": 150, "base": 150},
            "attributes": dict(ALL_8_ATTRIBUTES),
            "skills": dict(ALL_27_SKILLS),
            "powers": [{"id": "beast tongue", "name": "Beast Tongue", "description": ""}],
            "passive_abilities": [],
            "known_spells": [],
            "inventory": [{"id": "gold_001", "name": "Gold", "count": 10}],
        },
        "nearby_entities": [
            {
                "id": "fargoth",
                "name": "Fargoth",
                "type": "NPC",
                "x": -11500,
                "y": -71400,
                "z": 200,
                "distance": 140,
                "proximity": "immediate",
                "stats": {
                    "health": {"current": 45, "max": 45},
                    "magicka": {"current": 40, "max": 40},
                    "fatigue": {"current": 150, "max": 150},
                    "race": "Wood Elf",
                    "gender": "male",
                    "class": "Commoner",
                    "level": 1,
                    "disposition": 68,
                },
                "line_of_sight": {"available": True, "visible": True, "source": f"{engine}_test"},
                "detection": {"available": True, "detected": True, "distance": 140, "source": f"{engine}_test"},
            }
        ],
    }


def test_openmw_and_mwse_normalize_identically():
    omw = normalize_openmw(_sample_payload("openmw"))["observations"]
    mwse = normalize_mwse(_sample_payload("mwse"))["observations"]

    for field in ("name", "race", "gender", "class", "level", "bounty", "reputation", "is_sneaking", "cell"):
        assert omw["player"][field] == mwse["player"][field], f"Mismatch on player.{field}"

    assert len(omw["skills"]) == 27
    assert omw["skills"] == mwse["skills"]
    assert omw["player"]["attributes"] == mwse["player"]["attributes"]
    assert omw["player"]["vitals"] == mwse["player"]["vitals"]
    assert omw["factions"][0]["name"] == "Fighters Guild"
    assert omw["factions"][0]["rank_name"] == "Apprentice"
    assert omw["factions"][0]["rank"] == mwse["factions"][0]["rank"] == 2
    assert omw["environment"]["weather"] == mwse["environment"]["weather"] == "Rain"
    assert omw["environment"]["game_time"] == mwse["environment"]["game_time"] == "14:25, 16 Last Seed, 3E 427 (Afternoon)"

    assert omw["target"]["disposition"] == mwse["target"]["disposition"] == 68
    assert omw["target"]["vitals"] == mwse["target"]["vitals"]
    assert omw["nearby_entities"][0]["proximity"] == mwse["nearby_entities"][0]["proximity"] == "immediate"
    assert omw["nearby_entities"][0]["detection"]["detected"] is True
    assert mwse["nearby_entities"][0]["detection"]["detected"] is True


def test_environment_persistence_factions_clears_and_context_formatting(tmp_path, monkeypatch):
    worlds_root = tmp_path / "worlds"
    _wdir = lambda wid: str(worlds_root / daemon.sanitize_world_id(wid))
    monkeypatch.setattr(daemon, "get_world_dir", _wdir)
    monkeypatch.setattr(game_memory, "get_world_dir", _wdir)

    world_id = "world_parity_test"
    payload = _sample_payload("mwse")
    payload["world_id"] = world_id
    daemon.update_environment_from_payload(world_id, payload)

    env_path = Path(daemon.get_world_dir(world_id)) / "environment.json"
    saved = json.loads(env_path.read_text(encoding="utf-8"))
    assert saved["active_cell"] == "Seyda Neen"
    assert saved["weather"] == "Rain"
    assert saved["game_time"] == "14:25, 16 Last Seed, 3E 427 (Afternoon)"
    assert saved["player"]["level"] == 7
    assert saved["player"]["reputation"] == 12
    assert saved["player"]["is_sneaking"] is True
    assert len(saved["player"]["skills"]) == 27
    assert saved["target"]["disposition"] == 68

    # Structured faction dicts must NOT crash load_player_status_from_env_json or format_environment_context
    name, race, gender, cls, fac_str = daemon.load_player_status_from_env_json(world_id)
    assert (name, race, gender, cls) == ("Booska", "Dark Elf", "male", "Nightblade")
    assert fac_str == "Fighters Guild (Apprentice)"

    # SQLite player_factions table must record clean faction name & rank_name
    db_path = Path(daemon.get_world_dir(world_id)) / "fallout3_ai.db"
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT faction_name, rank_name FROM player_factions WHERE world_id = ?", (world_id,)).fetchall()
    finally:
        conn.close()
    assert ("Fighters Guild", "Apprentice") in rows

    ctx = daemon.format_environment_context(world_id)
    assert "Weather: Rain" in ctx
    assert "14:25, 16 Last Seed, 3E 427 (Afternoon)" in ctx
    assert "Sneaking" in ctx
    assert "Fighters Guild (Apprentice)" in ctx
    assert "IMMEDIATE (140 units)" in ctx
    assert "Target Vitals" in ctx
    assert "Disposition**: 68" in ctx

    # Dialogue context scene includes weather, time, sneak, reputation, bounty, and faction rank
    speaker = dialogue_context.Speaker(npc_id="fargoth", name="Fargoth")
    obs = daemon._dialogue_observation({"world_id": world_id, "target_data": payload["target_data"]})
    built = dialogue_context.start_context(
        speaker,
        obs,
        memory={},
        action_log={},
        quest_log={},
        configs={},
        turn=dialogue_context.Turn(text="Hello Fargoth"),
    )
    assert "14:25, 16 Last Seed, 3E 427 (Afternoon), Rain" in built.system_prompt
    assert "Currently sneaking." in built.system_prompt
    assert "Fighters Guild (Apprentice)" in built.system_prompt
    assert "bounty of 40 caps" in built.system_prompt

    # Full snapshot with unequipped gear and empty cell clears stale gear & nearby actors
    clear_payload = _sample_payload("openmw")
    clear_payload["world_id"] = world_id
    clear_payload["active_cell"] = "Empty Shack"
    clear_payload["player_data"]["cell"] = "Empty Shack"
    clear_payload["player_data"]["bounty"] = 0
    clear_payload["player_data"]["equipped_gear"] = []
    clear_payload["nearby_entities"] = []
    daemon.update_environment_from_payload(world_id, clear_payload)

    saved2 = json.loads(env_path.read_text(encoding="utf-8"))
    assert saved2["active_cell"] == "Empty Shack"
    assert saved2["player"]["bounty"] == 0
    assert saved2["player"]["equipped_gear"] == []
    assert saved2["nearby_entities"] == []


def test_journal_event_routes_into_quest_log_on_both_engines(tmp_path, monkeypatch):
    worlds_root = tmp_path / "worlds"
    _wdir = lambda wid: str(worlds_root / daemon.sanitize_world_id(wid))
    monkeypatch.setattr(daemon, "get_world_dir", _wdir)
    monkeypatch.setattr(game_memory, "get_world_dir", _wdir)
    monkeypatch.setattr(daemon.bg_executor, "submit", lambda fn, *a, **kw: None)

    world_id = "world_journal_parity"
    req = json.dumps({
        "command": "record_event",
        "world_id": world_id,
        "event": "Quest Journal Updated: Fargoth asked me to find his engraved ring.",
    })
    resp = json.loads(daemon._process_request_impl("", "", req))
    assert resp["status"] == "ok"

    ql = daemon.load_quest_log(world_id)
    assert "Journal: Fargoth asked me to find his engraved ring." in ql["short_term"]


def test_fallout3_snapshot_without_bounty_or_reputation_drops_stale_values(tmp_path, monkeypatch):
    # The FO3 plugin reports karma but never bounty or reputation: older values must not linger in the snapshot,
    # while engines that do report them keep them (test above).
    worlds_root = tmp_path / "worlds"
    _wdir = lambda wid: str(worlds_root / daemon.sanitize_world_id(wid))
    monkeypatch.setattr(daemon, "get_world_dir", _wdir)
    monkeypatch.setattr(game_memory, "get_world_dir", _wdir)
    world_id = "world_fo3_stats"
    first = _sample_payload("mwse")
    first["world_id"] = world_id
    daemon.update_environment_from_payload(world_id, first)

    fo3 = _sample_payload("mwse")
    fo3["world_id"] = world_id
    fo3["player_data"] = {k: v for k, v in fo3["player_data"].items() if k not in ("bounty", "reputation")}
    fo3["player_data"]["karma"] = 260
    daemon.update_environment_from_payload(world_id, fo3)

    saved = json.loads((Path(daemon.get_world_dir(world_id)) / "environment.json").read_text(encoding="utf-8"))
    assert "bounty" not in saved["player"]
    assert "reputation" not in saved["player"]
    assert saved["player"]["karma"] == 260
