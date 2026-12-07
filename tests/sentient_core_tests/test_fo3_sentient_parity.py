"""Focused FO3 parity contracts that can run without launching Fallout 3."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import game_memory
import main as daemon
from sentient_core.actions import validate_engine_actions
from sentient_core.model_stream import parse_engine_action_tags
from sentient_core.web_panel import ControlPanelBackend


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


def test_player_speak_records_the_player_line_and_honors_hearing_denial(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)

    def unexpected_model_call(*_args, **_kwargs):
        raise AssertionError("a denied-hearing player_speak request must not ask an NPC to answer")

    monkeypatch.setattr(daemon, "call_gemini_api", unexpected_model_call)
    world_id = "world_player_speak_contract"
    response = json.loads(
        daemon.handle_player_speak(
            "",
            "unused-model",
            world_id,
            {
                "command": "player_speak",
                "prompt": "Keep your head down near the crater.",
                "active_cell": "Megaton",
                "player_data": {"name": "Wanderer", "race": "Caucasian", "gender": "Male"},
                "nearby_entities": [
                    {
                        "id": "megaton_settler#1",
                        "name": "Megaton Settler",
                        "type": "NPC",
                        "distance": 120,
                    }
                ],
                "_canonical_context": {
                    "core_scene": {"detected_player": False, "npc_ids": []},
                },
            },
        )
    )

    assert response["mode"] == "player_speak"
    assert response["reply"] == "Keep your head down near the crater."
    assert response["subtitle"] == {"speaker": "Wanderer", "text": response["reply"]}
    assert response["display_name"] == "Wanderer"

    memory = daemon.load_memory(world_id, "player_Wanderer")
    assert any("I said aloud" in str(entry.get("text", "")) for entry in memory["short_term"])
    action_log = daemon.load_action_log(world_id)
    assert any("spoke aloud in Megaton" in entry for entry in action_log["short_term"])


def test_player_speak_allows_a_heard_but_undetected_actor_to_answer(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)

    _key, settler = daemon._resolve_actor_identity("world_player_speak_hearing", "megaton_settler#1", "Megaton Settler")
    monkeypatch.setattr(
        daemon,
        "call_gemini_api",
        lambda *_args, **_kwargs: f"RESPONDING_NPC: {settler}\nREPLY: Keep your voice down, but I hear you.",
    )
    response = json.loads(
        daemon.handle_player_speak(
            "",
            "unused-model",
            "world_player_speak_hearing",
            {
                "command": "player_speak",
                "prompt": "Hello there.",
                "active_cell": "Megaton",
                "player_data": {"name": "Wanderer", "race": "Caucasian", "gender": "Male"},
                "nearby_entities": [{
                    "id": "megaton_settler#1",
                    "name": "Megaton Settler",
                    "type": "NPC",
                    "distance": 300,
                }],
                "_canonical_context": {
                    "core_scene": {
                        "detected_player": False,
                        "npc_ids": ["megaton_settler#1"],
                        "perception": {"heard_entity_ids": ["megaton_settler#1"]},
                    },
                },
            },
        )
    )

    assert response["display_name"] == settler
    assert response["reply"] == "Keep your voice down, but I hear you."
    assert response["subtitle"] == {"speaker": settler, "text": response["reply"]}


def test_microphone_failure_returns_control_and_next_request_recovers(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    calls = {"listen": 0, "transcribe": 0}

    def fake_listen(*_args, **_kwargs):
        calls["listen"] += 1
        if calls["listen"] == 1:
            raise RuntimeError("Whisper offline")
        return "capture.wav"

    def fake_transcribe(path: str) -> str:
        calls["transcribe"] += 1
        assert path == "capture.wav"
        return "I need help."

    monkeypatch.setattr(daemon.sentient_voice, "listen_for_speech_auto_vad", fake_listen)
    monkeypatch.setattr(daemon.sentient_voice, "transcribe_audio", fake_transcribe)

    first = json.loads(
        daemon._process_request_impl(
            "",
            "unused-model",
            json.dumps({"command": "listen_for_speech", "world_id": "world_mic", "player_name": "Wanderer"}),
        )
    )
    second = json.loads(
        daemon._process_request_impl(
            "",
            "unused-model",
            json.dumps({"command": "listen_for_speech", "world_id": "world_mic", "player_name": "Wanderer"}),
        )
    )

    assert first["status"] == "error"
    assert "Whisper offline" in first["error"]
    assert first["reply"] == "Voice input unavailable."
    assert second == {
        "status": "ok",
        "transcript": "I need help.",
        "subtitle": {"speaker": "Wanderer", "text": "I need help."},
    }
    assert calls == {"listen": 2, "transcribe": 1}


def test_fo3_actions_keep_real_services_and_drop_invalid_speaker_or_skill_actions() -> None:
    clean, parsed = parse_engine_action_tags(
        "I can help. [HEAL] [TRAIN: Small Guns] [PARDON]"
    )
    kept, dropped = validate_engine_actions(
        parsed,
        {"name": "Doctor Li", "class": "Doctor", "factions": []},
    )

    assert clean == "I can help."
    assert {action["action"] for action in kept} == {"heal", "train_skill"}
    train = next(action for action in kept if action["action"] == "train_skill")
    assert train["skill_av"] == "SmallGuns"
    assert any("pardon" in reason for reason in dropped)

    _, invalid_parsed = parse_engine_action_tags("I cannot train that. [TRAIN: Made Up Skill]")
    invalid_kept, invalid_dropped = validate_engine_actions(
        invalid_parsed,
        {"name": "Doctor Li", "class": "Doctor", "factions": []},
    )
    assert invalid_kept == []
    assert any("Made Up Skill" in reason for reason in invalid_dropped)


def test_vanilla_dialogue_labels_are_not_stored_as_player_speech(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    monkeypatch.setattr(daemon, "handle_compression", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(daemon, "handle_action_compression", lambda *_args, **_kwargs: None)
    world_id = "world_vanilla_label_contract"

    daemon.process_request("", "unused-model", json.dumps({
        "command": "record_dialogue",
        "world_id": world_id,
        "npc": "Megaton Settler",
        "npc_id": "00003B4B",
        "instance_id": "00018ABC",
        "prompt": "Voice",
        "reply": "A passing bark should not become a memory.",
    }))
    daemon.process_request("", "unused-model", json.dumps({
        "command": "record_dialogue",
        "world_id": world_id,
        "npc": "Megaton Settler",
        "npc_id": "00003B4B",
        "instance_id": "00018ABC",
        "prompt": "Greeting",
        "reply": "Welcome to Megaton.",
    }))

    memory = daemon.load_memory(world_id, "00003B4B#00018ABC")
    texts = [str(entry.get("text") or "") for entry in memory["short_term"] if isinstance(entry, dict)]
    assert "Voice" not in texts
    assert "Greeting" not in texts
    assert "A passing bark should not become a memory." not in texts
    assert "Welcome to Megaton." in texts
    assert daemon.is_vanilla_prompt_label("[Greeting]") is True
    assert daemon.is_vanilla_prompt_label("Ask about the town") is False


def test_open_db_repairs_legacy_vanilla_label_memory_once(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_legacy_label_repair"
    db = game_memory.open_db(world_id)
    assert db is not None
    db.execute(
        "INSERT INTO character_memory (world_id, npc_id, long_term_summary, intermediate_chunks, short_term, permanent_entries) VALUES (?, ?, ?, ?, ?, ?)",
        (
            world_id,
            "00003B4B#00018ABC",
            "",
            "[]",
            json.dumps([
                {"role": "user", "text": "GREETING"},
                {"role": "model", "text": "Welcome to Megaton."},
            ]),
            "[]",
        ),
    )
    db.execute(
        "INSERT INTO action_logs (world_id, long_term_summary, intermediate_chunks, short_term) VALUES (?, ?, ?, ?)",
        (
            world_id,
            "",
            "[]",
            json.dumps(["Wanderer spoke with Megaton Settler about 'GREETING', who responded: \\\"Welcome to Megaton.\\\""]),
        ),
    )
    db.execute("DELETE FROM metadata WHERE key = ?", (game_memory._VANILLA_REPAIR_KEY,))
    db.commit()
    db.close()

    repaired = game_memory.open_db(world_id)
    assert repaired is not None
    short_term = json.loads(repaired.execute(
        "SELECT short_term FROM character_memory WHERE world_id=? AND npc_id=?",
        (world_id, "00003B4B#00018ABC"),
    ).fetchone()[0])
    action_log = json.loads(repaired.execute(
        "SELECT short_term FROM action_logs WHERE world_id=?",
        (world_id,),
    ).fetchone()[0])
    assert short_term == [{"role": "model", "text": "Welcome to Megaton."}]
    assert action_log == ['Megaton Settler greeted Wanderer: \\\"Welcome to Megaton.\\\"']
    assert game_memory._repair_vanilla_prompt_feed(repaired) == {"skipped": True}
    repaired.close()


def test_control_panel_health_and_feed_report_the_active_fo3_world(tmp_path: Path) -> None:
    world_id = "world_health_feed"
    world_dir = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / world_id
    world_dir.mkdir(parents=True)
    (world_dir / "environment.json").write_text(
        json.dumps({
            "active_cell": "Megaton",
            "player": {"name": "Wanderer", "health": {"current": 85, "base": 100}},
        }),
        encoding="utf-8",
    )
    (world_dir / "Global_Action_Tracker_memory.json").write_text(
        json.dumps({"short_term": ["Wanderer spoke with Moira in Megaton."]}),
        encoding="utf-8",
    )
    (tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / ".active_world.json").write_text(
        json.dumps({"world_id": world_id}),
        encoding="utf-8",
    )
    (tmp_path / "daemon_ready.json").write_text(json.dumps({"ready": True}), encoding="utf-8")

    backend = ControlPanelBackend(root=tmp_path)
    feed = backend.get_feed()
    health = backend.get_health()

    assert feed["world_id"] == world_id
    assert any(
        item["kind"] == "deed" and "spoke with Moira" in item["text"]
        for item in feed["items"]
    )
    assert health["ok"] is True
    assert health["totals"]["worlds"] == 1
    assert health["totals"]["sessions"] == 1
    assert health["totals"]["damaged"] == 0
    assert {check["name"] for check in health["checks"]} == {
        "control_panel",
        "world_data",
        "daemon",
        "model",
        "integrity",
    }


def test_control_panel_health_counts_memories_and_reports_read_only_integrity_failures(tmp_path: Path) -> None:
    world_id = "world_integrity_save"
    world_dir = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / world_id
    world_dir.mkdir(parents=True)
    (world_dir / ".frozen").write_text("checkpoint", encoding="utf-8")
    (world_dir / "environment.json").write_text(json.dumps({"active_cell": "Megaton"}), encoding="utf-8")
    (tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / ".active_world.json").write_text(
        json.dumps({"world_id": world_id}),
        encoding="utf-8",
    )
    (tmp_path / "daemon_ready.json").write_text(json.dumps({"ready": True}), encoding="utf-8")

    legacy = sqlite3.connect(world_dir / "fallout3_ai.db")
    try:
        legacy.execute(
            "CREATE TABLE character_memory (world_id TEXT, npc_id TEXT, long_term_summary TEXT, intermediate_chunks TEXT, short_term TEXT, permanent_entries TEXT, PRIMARY KEY (world_id, npc_id))"
        )
        legacy.execute(
            "INSERT INTO character_memory VALUES (?, ?, ?, ?, ?, ?)",
            (world_id, "moira", "", "[]", "[]", "[]"),
        )
        legacy.commit()
    finally:
        legacy.close()
    (world_dir / "sentient_core.db").write_bytes(b"not a sqlite database")

    backend = ControlPanelBackend(root=tmp_path)
    health = backend.get_health()

    assert health["ok"] is False
    assert health["totals"]["worlds"] == 1
    assert health["totals"]["saves"] == 1
    assert health["totals"]["memories"] == 1
    assert health["totals"]["damaged"] == 1
    assert health["checks"][-1]["name"] == "integrity"
    assert health["checks"][-1]["ok"] is False
    assert any("Timeline database cannot be opened" in finding["text"] for finding in health["findings"])


def test_control_panel_health_reports_a_stale_active_world_marker(tmp_path: Path) -> None:
    worlds_dir = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    (worlds_dir / "world_valid").mkdir(parents=True)
    (worlds_dir / ".active_world.json").write_text(
        json.dumps({"world_id": "world_missing"}),
        encoding="utf-8",
    )
    (tmp_path / "daemon_ready.json").write_text(json.dumps({"ready": True}), encoding="utf-8")

    health = ControlPanelBackend(root=tmp_path).get_health()

    assert health["ok"] is False
    assert any("active-world marker" in finding["text"] for finding in health["findings"])


# Megaton's church, 2026-12-05: four NPCs all named "Child of Atom", two men and two women (refs, voice types and
# distances from the game's own snapshot). The daemon cloned the voice of the nearest one (a woman) while the game,
# given only the name, played the line on the first "Child of Atom" it found (a man).
_CHURCH = [
    {"id": "00000A70", "refId": "00003B49", "name": "Mother Maya", "gender": "female", "race": "Caucasian Old",
     "voice_type": "00019FD5", "distance": 171, "type": "NPC"},
    {"id": "FF001213", "refId": "00041721", "name": "Child of Atom", "gender": "female", "race": "Caucasian Old",
     "voice_type": "00019FD5", "distance": 236, "type": "NPC"},
    {"id": "FF001091", "refId": "00041720", "name": "Child of Atom", "gender": "male", "race": "Caucasian Old",
     "voice_type": "0000002D", "distance": 373, "type": "NPC"},
    {"id": "FF001092", "refId": "00041722", "name": "Child of Atom", "gender": "female", "race": "Asian",
     "voice_type": "00019FCB", "distance": 438, "type": "NPC"},
    {"id": "FF001090", "refId": "0004171F", "name": "Child of Atom", "gender": "male", "race": "African American",
     "voice_type": "0000002D", "distance": 629, "type": "NPC"},
]


def _church_names() -> dict:
    """ref -> assigned name; names persist per base#ref, so the handler resolves the same ones."""
    return {
        e["refId"]: daemon._resolve_actor_identity(
            "world_church_voices", e["id"], e["name"], race=e["race"], gender=e["gender"], instance_id=e["refId"],
        )[1]
        for e in _CHURCH
    }


def _church_reply(tmp_path: Path, monkeypatch, answer) -> tuple[dict, dict, str]:
    _isolate_worlds(tmp_path, monkeypatch)
    if callable(answer):
        answer = answer(_church_names())
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "enabled", True)
    voiced: dict = {}
    prompts: list[str] = []

    def fake_model(_key, _model, prompt, *_args, **_kwargs):
        prompts.append(str(prompt))
        return answer if "NPC Reaction System" in str(prompt) else ""

    def fake_npc_speech(**kwargs):
        voiced.update(kwargs)
        return "Sound/sentient_voice/generated/test_reply.wav"

    monkeypatch.setattr(daemon, "call_gemini_api", fake_model)
    monkeypatch.setattr(daemon.sentient_voice, "generate_npc_speech", fake_npc_speech)
    monkeypatch.setattr(daemon.sentient_voice, "generate_player_speech", lambda *_a, **_k: None)
    monkeypatch.setattr(daemon.sentient_voice, "get_audio_duration_seconds", lambda *_a, **_k: 2.0)
    response = json.loads(daemon.handle_player_speak("", "unused-model", "world_church_voices", {
        "command": "player_speak",
        "prompt": "Hey there. You look like you've seen your fair share of the wastes.",
        "active_cell": "Children of Atom",
        "player_data": {"name": "Main", "race": "Caucasian", "gender": "Male"},
        "nearby_entities": [dict(e) for e in _CHURCH],
    }))
    reaction_prompt = next(p for p in prompts if "NPC Reaction System" in p)
    return response, voiced, reaction_prompt


def _by_ref(ref: str) -> dict:
    return next(e for e in _CHURCH if e["refId"].lower() == str(ref).lower())


def test_same_named_npcs_the_voiced_npc_is_the_npc_the_game_plays(tmp_path: Path, monkeypatch) -> None:
    response, voiced, prompt = _church_reply(tmp_path, monkeypatch, "RESPONDING_NPC: Child of Atom\nREPLY: Well, you ain't wrong, traveler.")

    # The game gets the exact NPC, not just a name four people share...
    who = _by_ref(response["speaker_id"])
    names = _church_names()
    assert response["display_name"] == names[who["refId"]]
    # ...and the voice was cloned from that same NPC: gender and voice type match the one the game plays.
    assert voiced["gender"] == who["gender"]
    assert voiced["voice_type"] == who["voice_type"]
    # The model saw them apart: each believer under its own assigned name, the one scenes use.
    believers = [names[e["refId"]] for e in _CHURCH if e["name"] == "Child of Atom"]
    assert len(set(believers)) == 4
    # The reaction prompt takes the four nearest people: Mother Maya and the three nearest believers.
    assert all(n in prompt for n in believers[:3]) and "Child of Atom #" not in prompt


def test_a_labelled_answer_picks_that_npc_and_a_man_gets_a_mans_voice(tmp_path: Path, monkeypatch) -> None:
    response, voiced, _prompt = _church_reply(
        tmp_path, monkeypatch, lambda names: f"RESPONDING_NPC: {names['00041720']}\nREPLY: Atom keeps us all.")

    assert response["speaker_id"].lower() == "00041720"
    assert voiced["gender"] == "male" and voiced["voice_type"] == "0000002D"
    speaker = daemon.sentient_voice.resolve_fallout3_speaker(
        voiced["race"], voiced["gender"], npc_name=voiced["npc_name"], voice_type=voiced["voice_type"], npc_id=voiced["npc_id"])
    assert speaker == "fo3_maleadult01default"
