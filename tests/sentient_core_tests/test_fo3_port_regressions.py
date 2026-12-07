"""Regression tests for Fallout 3 port fixes (item heuristics, FormID prefixes, canonical handoff)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import game_ipc
import game_memory
import main as daemon


def _isolate_worlds(tmp_path: Path, monkeypatch) -> None:
    worlds_root = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(game_memory, "get_world_dir", lambda w: str(worlds_root / str(w or "default")))
    monkeypatch.setattr(game_memory, "get_actor_names_export_path", lambda: str(tmp_path / "actor_names.json"))
    monkeypatch.setattr(daemon, "get_world_dir", lambda w: str(worlds_root / str(w or "default")))
    monkeypatch.setattr(daemon, "check_and_import_game_database", lambda _w: None)
    monkeypatch.setattr(daemon, "check_and_import_custom_lore", lambda _w: None)
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "tts_enabled", False)


def test_atomic_environment_write_preserves_previous_snapshot_on_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = tmp_path / "environment.json"
    previous = {"active_cell": "Megaton", "player": {"name": "Booska"}}
    snapshot.write_text(json.dumps(previous), encoding="utf-8")

    def fail_replace(source: str, destination: str) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(daemon.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        daemon._atomic_write_text(str(snapshot), '{"active_cell":"Tenpenny Tower"}')

    assert json.loads(snapshot.read_text(encoding="utf-8")) == previous
    assert list(tmp_path.iterdir()) == [snapshot]


def test_environment_context_does_not_invent_player_stats(tmp_path: Path, monkeypatch) -> None:
    snapshot = tmp_path / "environment.json"
    snapshot.write_text(
        json.dumps({
            "player": {
                "name": "Booska",
                "karma": 75,
                "health": {"current": 80},
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(daemon, "get_world_dir", lambda _world_id: str(tmp_path))

    context = daemon.format_environment_context("world_test")

    assert "**Level**: Unknown" in context
    assert "Health 80" in context
    assert "Magicka" not in context
    assert "Bounty" not in context
    assert "Reputation" not in context
    assert "**Karma**: 75" in context


def test_moira_greeting_does_not_false_trigger_item_offer(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    monkeypatch.setattr(
        daemon,
        "call_gemini_api",
        lambda *_a, **_kw: "Hey there. You look like you've been trekking through a fair amount of dust to get here.",
    )
    req = {
        "command": "dialogue",
        "world_id": "world_moira_test",
        "active_cell": "Megaton, Craterside Supply",
        "npc": "Moira Brown",
        "npc_id": "00015690",
        "prompt": "Greet the player.",
        "player_data": {
            "id": "00000007",
            "name": "Wanderer",
            "race": "Caucasian",
            "cell": "Megaton, Craterside Supply",
            "inventory": [{"recordId": "Caps001", "formId": "0x0000000F", "name": "Bottle Caps", "quantity": 212}],
        },
        "target_data": {
            "id": "00015690",
            "name": "Moira Brown",
            "race": "Caucasian",
            "gender": "female",
            "inventory": [{"recordId": "Caps001", "formId": "0x0000000F", "name": "Bottle Caps", "quantity": 350}],
        },
    }
    res = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(req)))
    assert res.get("offered_items", []) == []
    assert res.get("requested_items", []) == []


def test_explicit_caps_offer_uses_caps001(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    monkeypatch.setattr(
        daemon,
        "call_gemini_api",
        lambda *_a, **_kw: "Take these 25 bottle caps for your trouble.",
    )
    req = {
        "command": "dialogue",
        "world_id": "world_caps_test",
        "active_cell": "Megaton, Craterside Supply",
        "npc": "Moira Brown",
        "npc_id": "00015690",
        "prompt": "Here is the data.",
        "player_data": {"name": "Wanderer", "race": "Caucasian", "cell": "Megaton, Craterside Supply"},
        "target_data": {
            "id": "00015690",
            "name": "Moira Brown",
            "race": "Caucasian",
            "gender": "female",
            "inventory": [{"recordId": "Caps001", "formId": "0x0000000F", "name": "Bottle Caps", "quantity": 350}],
        },
    }
    res = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(req)))
    assert res["offered_items"] == [{"id": "Caps001", "name": "Bottle Caps", "count": 25}]


def test_get_clean_memory_file_prefix_preserves_hex_formid(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    monkeypatch.setattr(daemon, "get_clean_name_for_display", lambda _w, _eid, name: name)
    assert daemon.get_clean_memory_file_prefix("world_hex", "00015690") == "Memory_00015690"
    assert daemon.get_clean_memory_file_prefix("world_hex", "00015A24") == "Memory_00015A24"


def test_ensure_request_id_enables_canonical_handoff(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    seen: list[str] = []

    def _fake_ingest(payload: str, engine: str) -> dict:
        data = json.loads(payload)
        seen.append(data["request_id"])
        return {"event_id": data["request_id"], "core_scene": {"mode": "direct"}}

    game_ipc.configure([False], lambda *_a: "{}", lambda x: x, _fake_ingest)
    enriched, req_id = game_ipc._ensure_request_id(json.dumps({"command": "dialogue", "npc": "Moira Brown"}))
    assert req_id.startswith("ipc_")
    game_ipc._record_canonical(enriched, "fose")
    assert seen == [req_id]
    ctx = game_ipc.consume_canonical_context(req_id)
    assert ctx == {"event_id": req_id, "core_scene": {"mode": "direct"}}


def test_fose_cpp_client_parity_features_present() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    src = repo_root / "src" / "Fallout3AIChat"
    common_h = (src / "common.h").read_text(encoding="utf-8")
    gstate = (src / "game_state.cpp").read_text(encoding="utf-8")
    ctrl = (src / "controller.cpp").read_text(encoding="utf-8")
    wevents = (src / "world_events.cpp").read_text(encoding="utf-8")

    # 1. ProcessManager high-process actor scan (no GridCellArray / cell-object walk) & distance sorting
    assert "kTESPtr = 0x0107A0D8" in common_h
    assert "kProcessObjects" in common_h
    assert "NearbyActors(" in gstate
    assert "addr::kProcessObjects" in gstate
    assert "std::sort(out.begin(), out.end()" in gstate

    # 2. Real inventory, equipment, and faction serialization
    assert "kExtraData_ContainerChanges" in gstate
    assert "kExtraData_FactionChanges" in gstate
    assert "ActorItems(p)" in gstate
    assert "EquipmentJson(items)" in gstate
    assert "ReadFactionsJson(" in gstate
    assert '\\"instance_id\\"' in gstate
    assert "kPlayerAttributes[]" in gstate
    assert "kPlayerSkills[]" in gstate
    assert '"Small Guns", 41' in gstate
    assert '"Throwing", 44' in gstate
    assert '"Big Guns", 33' in gstate
    assert '"reputation\\":"' not in gstate
    assert '"bounty":0' not in gstate
    assert '"class":"Wanderer"' not in gstate

    # 3. actor_names.json mtime-cached HUD naming, instance_id, candidate_groups & switch_group
    assert "actor_names.json" in ctrl
    assert "GetFileAttributesExA(" in ctrl
    # 4. Inventory transfers are bounded in Python and defensively capped in the native client.
    assert "kMaxItemTransferCount = 10000" in ctrl
    assert "rawCount >= static_cast<double>(kMaxItemTransferCount)" in ctrl
    # 5. A cancelled request cannot resurrect subtitles/audio from a late IPC frame.
    assert "g_pending == Pending::None" in ctrl
    assert "late frame" in ctrl
    assert "DisplayActorName(" in ctrl
    assert '\\"candidate_groups\\":' in ctrl
    assert "ApplyListenDirectorResult(" in ctrl
    assert "switch_group" in ctrl

    # 4. Barter, book, container, note, equipment & vanilla DialogMenu world events
    assert "IsMenuOpen(kMenuType_Barter)" in wevents
    assert "IsMenuOpen(kMenuType_Book)" in wevents
    assert "IsMenuOpen(kMenuType_Container)" in wevents
    assert "IsMenuOpen(kMenuType_Dialog)" in wevents
    assert "ReadActiveDialogMenu(" in wevents
    assert "record_dialogue" in ctrl
    assert "ActivePlayerNoteName()" in wevents
    assert "PollEquipment()" in wevents

    # 5. HUD subtitle full 0..255 opacity (never 1.0f = 1/255 invisible), status line & speaking-creature guard
    pres_h = (src / "presentation.h").read_text(encoding="utf-8")
    pres_cpp = (src / "presentation.cpp").read_text(encoding="utf-8")
    assert "SetHudStatus(" in pres_h
    assert "kHudFullAlpha = 255.0f" in pres_cpp
    assert "kMenuAddTileFromTemplate" in common_h
    assert "kDialogMenuPtr = 0x01076138" in common_h
    assert "CanActorSpeak(" in gstate
    assert "CanActorSpeak(" in ctrl


def test_dialog_menu_dedup_keeps_distinct_topics_with_identical_replies() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    wevents = (repo_root / "src" / "Fallout3AIChat" / "world_events.cpp").read_text(encoding="utf-8")

    assert "g_lastDialogPrompt" in wevents
    assert "dm.prompt != g_lastDialogPrompt" in wevents
    assert "g_lastDialogPrompt = dm.prompt;" in wevents
    assert wevents.count("g_lastDialogPrompt.clear();") >= 2


def test_generic_fo3_settlers_get_distinct_instance_names_and_export(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    # Dialogue post-process runs on bg_executor and opens fallout3_ai.db via cwd-relative paths.
    monkeypatch.setattr(daemon.bg_executor, "submit", lambda fn, *a, **kw: None)
    daemon.dm_director.reset_listen_scene_history()
    daemon.clear_recent_player_sightings()
    world_id = "world_fo3_settlers_test"

    settler_a = {
        "id": "00003B4B",
        "instance_id": "00018ABC",
        "name": "Megaton Settler",
        "type": "NPC",
        "race": "Caucasian",
        "gender": "male",
        "class": "Commoner",
        "voice_type": "00013AD2",
        "distance_to_player": 190,
        "los_to_player": True,
        "detected_player": True,
    }
    settler_b = {
        "id": "00003B4B",
        "instance_id": "00018DEF",
        "name": "Megaton Settler",
        "type": "NPC",
        "race": "Caucasian",
        "gender": "female",
        "class": "Commoner",
        "voice_type": "00013ADE",
        "distance_to_player": 220,
        "los_to_player": True,
        "detected_player": True,
    }

    monkeypatch.setattr(daemon, "call_gemini_api", lambda *_a, **_kw: "Keep your head down in this dust.")
    res_a = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "dialogue",
        "world_id": world_id,
        "active_cell": "Megaton",
        "npc": "Megaton Settler",
        "npc_id": "00003B4B",
        "instance_id": "00018ABC",
        "prompt": "Greet the player.",
        "target_data": settler_a,
        "player_data": {"name": "Wanderer", "race": "Caucasian", "cell": "Megaton"},
        "nearby_entities": [settler_a, settler_b],
    })))
    res_b = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "dialogue",
        "world_id": world_id,
        "active_cell": "Megaton",
        "npc": "Megaton Settler",
        "npc_id": "00003B4B",
        "instance_id": "00018DEF",
        "prompt": "Greet the player.",
        "target_data": settler_b,
        "player_data": {"name": "Wanderer", "race": "Caucasian", "cell": "Megaton"},
        "nearby_entities": [settler_a, settler_b],
    })))
    assert res_a["display_name"] != res_b["display_name"]
    assert res_a["display_name"].endswith(" (Megaton Settler)")
    assert res_b["display_name"].endswith(" (Megaton Settler)")

    names_file = tmp_path / "actor_names.json"
    exported = json.loads(names_file.read_text(encoding="utf-8"))["names"]
    assert exported["00003b4b#00018abc"] == res_a["display_name"]
    assert exported["00018abc"] == res_a["display_name"]
    assert exported["00003b4b#00018def"] == res_b["display_name"]
    assert exported["00018def"] == res_b["display_name"]


def test_fo3_lip_gracefully_handles_numpy_import_overflow(tmp_path: Path, monkeypatch) -> None:
    import builtins
    import struct
    import wave
    import fo3_lip

    wav_path = tmp_path / "line.wav"
    lip_path = tmp_path / "line.lip"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<8000h", *([600, -600] * 4000)))

    real_import = builtins.__import__

    def _boom_numpy(name, *args, **kwargs):
        if name == "numpy":
            raise OverflowError("cannot convert longdouble infinity to integer")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _boom_numpy)
    monkeypatch.setattr(fo3_lip, "_DEFAULT_NEURAL", fo3_lip.NeuralLipSync([]))

    out_path, duration, frame_count = fo3_lip.generate_lip_from_wav(wav_path, "Got any work for me?", lip_path)
    assert out_path == lip_path and lip_path.is_file()
    assert duration > 0.4 and frame_count > 10
    ver, offset, frames = fo3_lip.decode_lip(lip_path.read_bytes())
    assert ver == 1 and offset == 0 and len(frames) == frame_count


def test_creatures_never_get_human_settler_names_or_pregen_queue(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_ant_guard_test"
    with daemon.PREGEN_LOCK:
        daemon.PENDING_PREGEN_QUEUE.clear()
    daemon.KNOWN_INITIALIZED_NPCS.clear()

    nearby = [
        {"id": "0001E60D", "instance_id": "00099111", "name": "Giant Ant", "entityType": "creature"},
        {"id": "0001E60D", "instance_id": "00099112", "name": "Giant Ant", "entityType": "creature"},
        {"id": "00003B4B", "instance_id": "00018ABC", "name": "Megaton Settler", "entityType": "npc", "race": "Caucasian", "gender": "female"},
    ]
    daemon.discover_and_queue_nearby_entities(world_id, nearby, "Wasteland")
    with daemon.PREGEN_LOCK:
        queued_names = [c["name"] for c in daemon.PENDING_PREGEN_QUEUE if c.get("world_id") == world_id]
        daemon.PENDING_PREGEN_QUEUE.clear()

    assert len(queued_names) == 1
    assert queued_names[0].endswith(" (Megaton Settler)")
    assert not any("Giant Ant" in nm for nm in queued_names)

    # Even if resolved directly via _resolve_actor_dict, a creature uses the creature pool (single token), never "First Last".
    resolved_ant = daemon._resolve_actor_dict(world_id, nearby[0])
    personal_part = resolved_ant["name"].split(" (", 1)[0]
    assert " " not in personal_part


def test_sync_environment_activates_session_once_per_world(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    export_calls: list[str] = []
    orig_export = game_memory.export_active_actor_names
    monkeypatch.setattr(game_memory, "export_active_actor_names", lambda w: (export_calls.append(w), orig_export(w))[1])
    monkeypatch.setattr(daemon, "_LAST_ACTIVATED_WORLD_ID", None, raising=False)

    payload = {
        "command": "sync_environment",
        "world_id": "world_sync_once",
        "active_cell": "Megaton",
        "player_data": {"name": "Wanderer", "cell": "Megaton"},
        "nearby_entities": [],
    }
    assert json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(payload))) == {"status": "ok"}
    assert json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(payload))) == {"status": "ok"}
    assert export_calls == ["world_sync_once"]


def test_record_dialogue_persists_under_canonical_instance_memory(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    monkeypatch.setattr(daemon, "handle_compression", lambda *_a, **_kw: None)
    monkeypatch.setattr(daemon, "handle_action_compression", lambda *_a, **_kw: None)
    world_id = "world_vanilla_dialog_test"

    res = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "record_dialogue",
        "world_id": world_id,
        "npc": "Megaton Settler",
        "npc_id": "00003B4B",
        "instance_id": "00018ABC",
        "prompt": "Megaton",
        "reply": "Keep your head down around Moriarty's saloon.",
    })))
    assert res == {"status": "ok"}
    mem = daemon.load_memory(world_id, "00003B4B#00018ABC")
    assert any("Moriarty's saloon" in entry.get("text", "") for entry in mem.get("short_term", []))
