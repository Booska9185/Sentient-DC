"""Fallout 3 audit fixes, 2026-12-06: one identity per generic NPC, Atom faith in scenes, the player-speak shadow
check, bio articles, and no PyTorch import without lip weights."""
from __future__ import annotations

import builtins
import json
import sqlite3
from pathlib import Path

import fo3_lip
import game_memory
import main as daemon
from sentient_core import dialogue_context


def _isolate_worlds(tmp_path: Path, monkeypatch) -> Path:
    worlds_root = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)
    world_dir = lambda world_id: str(worlds_root / str(world_id or "default"))
    monkeypatch.setattr(daemon, "get_world_dir", world_dir)
    monkeypatch.setattr(game_memory, "get_world_dir", world_dir)
    monkeypatch.setattr(daemon, "check_and_import_game_database", lambda _world_id: None)
    monkeypatch.setattr(daemon, "check_and_import_custom_lore", lambda _world_id: None)
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "enabled", False)
    return worlds_root


BELIEVER = {
    "id": "FF001090",
    "instance_id": "0004171F",
    "refId": "0004171F",
    "name": "Child of Atom",
    "type": "NPC",
    "distance": 200,
    "race": "African American",
    "class": "Settler",
}


def test_player_speak_answers_under_the_scene_identity(tmp_path: Path, monkeypatch) -> None:
    """Megaton's church, 2026-12-05: the reply path used the bare base id and "Child of Atom" while scenes used
    "base#ref" and "Horace Carver (Child of Atom)", so one NPC had two memories and two bios."""
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_identity_split"
    key, name = daemon._resolve_actor_identity(
        world_id, BELIEVER["id"], BELIEVER["name"], race=BELIEVER["race"], role=BELIEVER["class"],
        instance_id=BELIEVER["instance_id"],
    )
    assert key != BELIEVER["id"] and key.split("#", 1)[0] == BELIEVER["id"]

    monkeypatch.setattr(
        daemon, "call_gemini_api",
        lambda *_a, **_k: f"RESPONDING_NPC: {name}\nREPLY: Atom keeps us, stranger.",
    )
    response = json.loads(daemon.handle_player_speak("", "unused-model", world_id, {
        "command": "player_speak",
        "prompt": "Quiet in here today.",
        "active_cell": "Children of Atom",
        "player_data": {"name": "Wanderer", "race": "Caucasian", "gender": "Male"},
        "nearby_entities": [dict(BELIEVER)],
    }))

    assert response["display_name"] == name
    assert response["speaker_id"] == BELIEVER["refId"]
    heard = daemon.load_memory(world_id, key)
    assert any("Quiet in here today." in str(e.get("text", "")) for e in heard["short_term"])
    assert daemon.load_memory(world_id, BELIEVER["id"])["short_term"] == []
    db = game_memory.open_db(world_id)
    try:
        ids = {row[0] for row in db.execute("SELECT npc_id FROM character_personality")}
    finally:
        db.close()
    assert key in ids and BELIEVER["id"] not in ids


def test_overhearing_writes_to_the_scene_identity(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_overhear_identity"
    key, _ = daemon._resolve_actor_identity(
        world_id, BELIEVER["id"], BELIEVER["name"], race=BELIEVER["race"], role=BELIEVER["class"],
        instance_id=BELIEVER["instance_id"],
    )
    daemon.distribute_proximity_overhearing(world_id, [dict(BELIEVER)], [], "[Overheard a sermon]", 1200.0)
    assert any("sermon" in str(e.get("text", "")) for e in daemon.load_memory(world_id, key)["short_term"])
    assert daemon.load_memory(world_id, BELIEVER["id"])["short_term"] == []


def test_identity_repair_folds_bare_rows_once(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_repair"
    db = game_memory.open_db(world_id)
    db.execute("DELETE FROM metadata WHERE key = ?", (game_memory._IDENTITY_REPAIR_KEY,))
    mem = "INSERT INTO character_memory VALUES (?,?,?,?,?,?)"
    db.execute(mem, (world_id, "FF001090", "", "[]", json.dumps([{"role": "user", "text": "bare"}]), "[]"))
    db.execute(mem, (world_id, "FF001090#0004171F", "", "[]", json.dumps([{"role": "user", "text": "ref"}]), "[]"))
    db.execute(mem, (world_id, "FF001091", "", "[]", json.dumps([{"role": "user", "text": "only bare"}]), "[]"))
    db.execute(mem, (world_id, "00000A70", "", "[]", json.dumps([{"role": "user", "text": "Maya"}]), "[]"))
    db.execute(mem, (world_id, "FF0000AA", "", "[]", "[]", "[]"))
    bio = "INSERT INTO character_personality (world_id, npc_id, personality_summary, long_term_goals, initialized) VALUES (?,?,?,?,?)"
    db.execute(bio, (world_id, "FF001090", "A Caucasian citizen in Megaton.", "", 0))
    db.execute(bio, (world_id, "FF001090#0004171F", "A African American Settler living in the Capital Wasteland.", "", 0))
    names = "INSERT INTO character_names (world_id, id, name) VALUES (?,?,?)"
    db.execute(names, (world_id, "FF001091#00041720", "Walt Caldwell (Child of Atom)"))
    db.execute(names, (world_id, "FF0000AA#00000001", "One"))
    db.execute(names, (world_id, "FF0000AA#00000002", "Two"))
    db.commit()

    stats = game_memory._repair_generic_identity_split(db)
    assert stats == {"memories": 2, "bios": 1, "world_state": 0}
    assert game_memory._repair_generic_identity_split(db) == {"skipped": True}

    rows = {r[0]: json.loads(r[1]) for r in db.execute("SELECT npc_id, short_term FROM character_memory")}
    bios = dict(db.execute("SELECT npc_id, personality_summary FROM character_personality").fetchall())
    db.close()
    assert [e["text"] for e in rows["FF001090#0004171F"]] == ["ref", "bare"]
    assert "FF001090" not in rows
    assert [e["text"] for e in rows["FF001091#00041720"]] == ["only bare"]
    assert "00000A70" in rows  # unique NPC: no per-reference key, untouched
    assert "FF0000AA" in rows  # one base, two references: ambiguous, untouched
    assert bios == {"FF001090#0004171F": "An African American Settler living in the Capital Wasteland."}


def test_bio_article() -> None:
    assert daemon._a_or_an("African American Settler") == "an"
    assert daemon._a_or_an("Old Settler") == "an"
    assert daemon._a_or_an("Caucasian citizen") == "a"
    assert daemon._a_or_an("") == "a"


def test_scene_prompt_states_atom_faith_and_bans_invented_factions() -> None:
    church = dialogue_context.build_listen_scene_prompt(
        npc_names=["Mother Maya", "Horace Carver (Child of Atom)"], participant_sheets=[],
    )
    assert "## Faith & Belief" in church and "worship Atom" in church and "'the Lord'" in church
    assert "Real factions only" in church and "New Order" in church

    saloon = dialogue_context.build_listen_scene_prompt(npc_names=["Gob", "Nova"], participant_sheets=[])
    assert "## Faith & Belief" not in saloon
    assert "Real factions only" in saloon


def test_generic_believer_gets_the_faith_rules() -> None:
    speaker = dialogue_context.Speaker(npc_id="FF001090#0004171F", name="Horace Carver (Child of Atom)")
    observation = {"target": {"name": "Horace Carver (Child of Atom)", "class": "Settler"}}
    assert "religion" in dialogue_context.situation_groups(speaker, observation, {}, dialogue_context.Turn("Hello."))
    settler = {"target": {"name": "Gladys Whitaker (Megaton Settler)", "class": "Settler"}}
    assert "religion" not in dialogue_context.situation_groups(speaker, settler, {}, dialogue_context.Turn("Hello."))


def _shadow(capsys, req, response) -> str:
    daemon._log_core_shadow(req, json.dumps(response))
    return capsys.readouterr().out


def test_shadow_player_speak_compares_hearing_not_sight(capsys) -> None:
    req = {
        "command": "player_speak",
        "request_id": "fose_14",
        "nearby_entities": [{"id": "FF001090", "refId": "0004171F"}],
        "_canonical_context": {"core_scene": {
            "mode": "eavesdrop", "detected_player": False, "npc_ids": ["FF001090"],
            "perception": {"heard_entity_ids": ["FF001090"]},
        }},
    }
    answered = {"mode": "player_speak", "speaker_id": "0004171F"}
    assert "divergent=no" in _shadow(capsys, req, answered)

    req["_canonical_context"]["core_scene"]["perception"]["heard_entity_ids"] = []
    assert "divergent=yes" in _shadow(capsys, req, answered)
    assert "divergent=no" in _shadow(capsys, req, {"mode": "player_speak"})  # nobody answered


def test_lip_loader_never_imports_torch_without_weights(tmp_path: Path, monkeypatch) -> None:
    real_import = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name.split(".", 1)[0] in ("torch", "numpy"):
            raise AssertionError(f"{name} imported although no lip_model.pt exists")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded)
    assert fo3_lip.NeuralLipSync(search_dirs=[tmp_path]).ensure_loaded() is False
