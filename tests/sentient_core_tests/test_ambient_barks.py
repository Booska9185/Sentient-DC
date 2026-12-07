"""Tests for Ambient Barks (passing remarks & self-mutters across OpenMW and MWSE)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import main as daemon
import game_memory
from sentient_core.model_stream import StreamStopped
from sentient_core.web_panel import ControlPanelBackend


def _isolate_worlds(tmp_path: Path, monkeypatch) -> Path:
    worlds_root = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)

    def _get_world_dir(world_id: str) -> str:
        safe = str(world_id or "world_Traveler")
        return str(worlds_root / safe)

    monkeypatch.setattr(game_memory, "get_world_dir", _get_world_dir)
    monkeypatch.setattr(game_memory, "get_actor_names_export_path", lambda: str(tmp_path / "actor_names.json"))
    monkeypatch.setattr(daemon, "get_world_dir", _get_world_dir)
    monkeypatch.setattr(daemon, "check_and_import_game_database", lambda _w: None)
    monkeypatch.setattr(daemon, "check_and_import_custom_lore", lambda _w: None)
    monkeypatch.setattr(daemon, "background_should_wait", lambda: False)
    monkeypatch.setattr(daemon, "read_setting", lambda k: "true" if k == "AMBIENT_BARKS_ENABLED" else "")
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "tts_enabled", False)
    with daemon._ambient_bark_lock:
        daemon._ambient_bark_last.clear()
    return worlds_root


def test_ambient_bark_pass_by_tag_stripping_cooldown_and_load_reset(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_bark_test_1"
    captured_prompts: list[str] = []

    def _fake_llm(_api_key, _model, sys_prompt, _history, **_kwargs):
        captured_prompts.append(sys_prompt)
        return '*spits in the dirt* "Watch your step in this ash, outlander." [GIVE:gold_001:50] [AI:FOLLOW]'

    monkeypatch.setattr(daemon, "call_gemini_api", _fake_llm)

    payload = {
        "command": "ambient_bark",
        "world_id": world_id,
        "active_cell": "Seyda Neen",
        "weather": "Ashstorm",
        "game_time": "14:20, 16 Last Seed, 3E 427 (Afternoon)",
        "request_id": "bark_1",
        "npc": "Fargoth",
        "npc_id": "fargoth",
        "entity_type": "NPC",
        "bark_mode": "pass_by",
        "distance_to_player": 280,
        "los_to_player": True,
        "detected_player": True,
        "target_data": {
            "id": "fargoth",
            "name": "Fargoth",
            "race": "Wood Elf",
            "gender": "male",
            "class": "Commoner",
            "disposition": 60,
        },
        "player_data": {
            "name": "Booska",
            "race": "Dark Elf",
            "bounty": 0,
            "is_sneaking": False,
            "cell": "Seyda Neen",
        },
    }

    raw = daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(payload))
    res = json.loads(raw)
    assert res["status"] == "ok"
    assert res["bark"] is True
    assert res["bark_mode"] == "pass_by"
    assert res["speaker"] == "Fargoth"
    assert res["speaker_id"] == "fargoth"
    # Stage directions and bracketed engine action tags MUST be stripped
    assert "*" not in res["reply"]
    assert "[" not in res["reply"]
    assert "GIVE" not in res["reply"]
    assert "AI:FOLLOW" not in res["reply"]
    assert "Watch your step in this ash, outlander." in res["reply"]

    # Lightweight memory note recorded so follow-up K/V chat knows what they muttered
    mem = daemon.load_memory(world_id, "fargoth")
    assert any("[Ambient remark in Seyda Neen]" in str(m.get("text", "")) for m in mem.get("short_term", []))

    # Immediate repeat from the same NPC is suppressed by 120s per-NPC cooldown
    raw_repeat = daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**payload, "request_id": "bark_2"}))
    res_repeat = json.loads(raw_repeat)
    assert res_repeat["status"] == "skipped"
    assert res_repeat["reason"] == "cooldown"

    # Manual [L] press with force_immediate=True bypasses the 120s per-NPC cooldown
    raw_forced = daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**payload, "request_id": "bark_2b", "force_immediate": True}))
    assert json.loads(raw_forced)["status"] == "ok"

    # Loading a game clears cooldowns so the same NPC can bark again in the new session
    daemon.process_request(
        "",
        "google/gemma-4-12b-qat",
        json.dumps({"command": "load_game", "world_id": world_id, "player_data": {"name": "Booska", "cell": "Seyda Neen"}}),
    )
    raw_after_load = daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**payload, "request_id": "bark_3"}))
    assert json.loads(raw_after_load)["status"] == "ok"


def test_ambient_bark_strict_stealth_forces_self_mode_without_player_leakage(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_bark_stealth"
    captured_prompts: list[str] = []

    def _fake_llm(_api_key, _model, sys_prompt, _history, **_kwargs):
        captured_prompts.append(sys_prompt)
        return "My boots are soaked through again."

    monkeypatch.setattr(daemon, "call_gemini_api", _fake_llm)

    # Even if client asks for pass_by, undetected/no-LOS MUST force self mode and omit player details
    payload = {
        "command": "ambient_bark",
        "world_id": world_id,
        "active_cell": "Seyda Neen",
        "weather": "Rain",
        "game_time": "21:10, 16 Last Seed, 3E 427 (Evening)",
        "request_id": "bark_stealth_1",
        "npc": "Arrille",
        "npc_id": "arrille",
        "entity_type": "NPC",
        "bark_mode": "pass_by",
        "distance_to_player": 300,
        "los_to_player": True,
        "detected_player": False,
        "target_data": {"id": "arrille", "name": "Arrille", "race": "High Elf", "gender": "male", "class": "Trader"},
        "player_data": {"name": "SecretSneakHero", "race": "Khajiit", "bounty": 500, "is_sneaking": True},
        "nearby_entities": [
            {
                "id": "arrille",
                "name": "Arrille",
                "line_of_sight": {"available": True, "visible": True},
                "detection": {"available": True, "detected": True},
            }
        ],
    }

    res = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(payload)))
    assert res["status"] == "ok"
    assert res["bark_mode"] == "self"
    assert len(captured_prompts) == 1
    assert "SecretSneakHero" not in captured_prompts[0]
    assert "500" not in captured_prompts[0]


def test_ambient_bark_disabled_busy_and_stream_yield(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    base_payload = {
        "command": "ambient_bark",
        "world_id": "world_bark_gates",
        "active_cell": "Balmora",
        "npc": "Habasi",
        "npc_id": "habasi",
        "bark_mode": "self",
        "los_to_player": False,
        "detected_player": False,
    }

    # 1. Disabled via setting
    monkeypatch.setattr(daemon, "read_setting", lambda k: "false" if k == "AMBIENT_BARKS_ENABLED" else "")
    res_dis = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(base_payload)))
    assert res_dis == {"status": "skipped", "reason": "disabled"}

    # 2. Player busy (single-slot priority)
    monkeypatch.setattr(daemon, "read_setting", lambda k: "true" if k == "AMBIENT_BARKS_ENABLED" else "")
    monkeypatch.setattr(daemon, "background_should_wait", lambda: True)
    res_busy = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(base_payload)))
    assert res_busy["status"] == "skipped" and res_busy["reason"] == "player_busy"
    assert res_busy["retry_after"] >= 1.0  # the game waits this long instead of asking again at once

    # 3. Yields immediately on StreamStopped
    monkeypatch.setattr(daemon, "background_should_wait", lambda: False)

    def _raising_llm(*_args, **_kwargs):
        raise StreamStopped("player spoke")

    monkeypatch.setattr(daemon, "call_gemini_api", _raising_llm)
    res_yield = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps(base_payload)))
    assert res_yield == {"status": "skipped", "reason": "yielded_to_player"}


def test_ambient_bark_settings_and_fose_client_parity(tmp_path: Path) -> None:
    backend = ControlPanelBackend(root=tmp_path)
    settings = backend.get_settings()["settings"]
    assert settings.get("AMBIENT_BARKS_ENABLED") == "true"
    updated = backend.update_settings({"AMBIENT_BARKS_ENABLED": "false"})
    assert updated["settings"]["AMBIENT_BARKS_ENABLED"] == "false"

    repo_root = Path(__file__).resolve().parents[2]
    ctrl = (repo_root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    assert 'BasePayload("ambient_bark")' in ctrl, "controller.cpp missing ambient_bark command"
    assert "g_barkCooldown" in ctrl, "controller.cpp missing per-NPC bark cooldown map"
    assert '\\"participants\\":' in ctrl, "controller.cpp missing participants payload"
    assert "g_sceneRound" in ctrl, "controller.cpp missing g_sceneRound tracking"


def test_dm_directed_listen_scene_continue_switch_and_bark(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    daemon.dm_director.reset_listen_scene_history()
    world_id = "world_dm_scene_casting"

    downstairs = [
        {"id": "arrille", "name": "Arrille", "type": "NPC", "race": "High Elf", "gender": "male", "class": "Trader", "distance_to_player": 210, "los_to_player": True, "detected_player": True},
        {"id": "tolvise othralen", "name": "Tolvise Othralen", "type": "NPC", "race": "Dark Elf", "gender": "female", "class": "Commoner", "distance_to_player": 195, "los_to_player": True, "detected_player": True},
    ]
    upstairs = [
        {"id": "hrisskar flat-foot", "name": "Hrisskar Flat-Foot", "type": "NPC", "race": "Nord", "gender": "male", "class": "Rogue", "distance_to_player": 410, "los_to_player": False, "detected_player": False},
        {"id": "elone", "name": "Elone", "type": "NPC", "race": "Redguard", "gender": "female", "class": "Scout", "distance_to_player": 360, "los_to_player": False, "detected_player": False},
    ]
    base_req = {
        "command": "listen_to_conversation",
        "world_id": world_id,
        "active_cell": "Seyda Neen, Arrille's Tradehouse",
        "weather": "Indoors",
        "game_time": "11:40, 16 Last Seed, 3E 427 (Morning)",
        "participants": downstairs,
        "candidate_groups": [downstairs, upstairs],
        "player_data": {"name": "Booska", "race": "Dark Elf", "bounty": 0, "is_sneaking": False, "cell": "Seyda Neen, Arrille's Tradehouse"},
        "nearby_entities": downstairs + upstairs,
    }

    # Queue explicit LLM DM decisions:
    # 1) Round 1 -> new_scene on downstairs
    # 2) Round 2 -> continue downstairs
    # 3) Round 3 -> continue downstairs AGAIN (verifies NO rigid 2-round cap!)
    # 4) Round 4 -> switch_group to upstairs (group_index=1)
    # 5) Round 5 -> cut to ambient bark on Elone with custom dm_cue
    dm_replies = iter([
        json.dumps({"action": "continue", "group_index": 0, "npc_id": "", "direction": "Tolvise questions Arrille about unpaid tavern tabs."}),
        json.dumps({"action": "continue", "group_index": 0, "npc_id": "", "direction": "Arrille lowers his voice about Hrisskar's debt."}),
        json.dumps({"action": "continue", "group_index": 0, "npc_id": "", "direction": "Tolvise pushes Arrille to cut Hrisskar off tonight."}),
        json.dumps({"action": "switch_group", "group_index": 1, "npc_id": "", "direction": "Upstairs, Hrisskar brags about Fargoth's stash while Elone warns him."}),
        json.dumps({"action": "bark", "group_index": 0, "npc_id": "elone", "direction": "Elone mutters about keeping watch over the stairs."}),
    ])
    monkeypatch.setattr(daemon, "call_gemini_single_prompt", lambda *_a, **_kw: next(dm_replies))

    seen_prompts: list[str] = []

    def _fake_dialogue(_api_key, _model, sys_prompt, _history, **_kwargs):
        seen_prompts.append(sys_prompt)
        if "STRICT RULES: This is NOT a conversation" in sys_prompt:
            return "Someone ought to watch those stairs tonight."
        if "Hrisskar Flat-Foot" in sys_prompt:
            return "Hrisskar Flat-Foot: That little Bosmer hides his gold in the swamp.\nElone: Keep your voice down, Nord."
        return "Arrille: Tabs come due by sundown.\nTolvise Othralen: Then collect from Hrisskar first."

    monkeypatch.setattr(daemon, "call_gemini_api", _fake_dialogue)

    # Round 1
    r1 = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**base_req, "is_continue": "false", "scene_round": 1})))
    assert r1["scene_action"] in ("new_scene", "continue")
    assert set(r1["active_speaker_ids"]) == {"arrille", "tolvise othralen"}

    # Round 2 (continue)
    r2 = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**base_req, "is_continue": "true", "scene_round": 2})))
    assert r2["scene_action"] == "continue"
    assert r2["scene_round"] == 2

    # Round 3 (continue AGAIN — unconstrained DM quality!)
    r3 = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**base_req, "is_continue": "true", "scene_round": 3})))
    assert r3["scene_action"] == "continue"
    assert r3["scene_round"] == 3

    # Round 4 (DM switches to upstairs group!)
    r4 = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**base_req, "is_continue": "true", "scene_round": 4})))
    assert r4["scene_action"] == "switch_group"
    assert r4["scene_round"] == 1
    assert set(r4["active_speaker_ids"]) == {"hrisskar flat-foot", "elone"}
    # Upstairs group has los_to_player=False so strict privacy MUST be enforced
    assert "STRICT PRIVACY" in seen_prompts[-1]

    # Round 5 (DM cuts to ambient bark with custom dm_cue!)
    r5 = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({**base_req, "participants": upstairs, "is_continue": "true", "scene_round": 2})))
    assert r5["bark"] is True
    assert r5["scene_action"] == "bark"
    assert r5["scene_round"] == 0
    assert r5["speaker_id"].lower() == "elone"
    assert "keeping watch over the stairs" in seen_prompts[-1]


def test_three_tier_eavesdrop_memory_remembers_recent_sighting_and_clears_on_load(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    daemon.dm_director.reset_listen_scene_history()
    daemon.clear_recent_player_sightings()
    world_id = "world_eavesdrop_tiers"

    arrille_visible = {
        "id": "arrille", "name": "Arrille", "type": "NPC", "race": "High Elf",
        "gender": "male", "class": "Trader", "distance_to_player": 180,
        "los_to_player": True, "detected_player": True,
    }
    tolvise_visible = {
        "id": "tolvise othralen", "name": "Tolvise Othralen", "type": "NPC", "race": "Dark Elf",
        "gender": "female", "class": "Commoner", "distance_to_player": 200,
        "los_to_player": True, "detected_player": True,
    }
    arrille_hidden = {**arrille_visible, "distance_to_player": 420, "los_to_player": False, "detected_player": False}
    tolvise_hidden = {**tolvise_visible, "distance_to_player": 430, "los_to_player": False, "detected_player": False}
    upstairs_unseen = [
        {"id": "hrisskar flat-foot", "name": "Hrisskar Flat-Foot", "type": "NPC", "race": "Nord", "gender": "male", "class": "Rogue", "distance_to_player": 310, "los_to_player": False, "detected_player": False},
        {"id": "elone", "name": "Elone", "type": "NPC", "race": "Redguard", "gender": "female", "class": "Scout", "distance_to_player": 320, "los_to_player": False, "detected_player": False},
    ]

    # Step 1: Player walks downstairs where Arrille & Tolvise see them (sync_environment)
    daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "sync_environment",
        "world_id": world_id,
        "active_cell": "Seyda Neen, Arrille's Tradehouse",
        "player_data": {"name": "Booska", "race": "Dark Elf", "cell": "Seyda Neen, Arrille's Tradehouse", "skills": {"Sneak": 15}},
        "nearby_entities": [arrille_visible, tolvise_visible] + upstairs_unseen,
    }))

    dm_briefings: list[str] = []
    dialogue_prompts: list[str] = []

    def _fake_dm(_api_key, _model, prompt, **_kwargs):
        dm_briefings.append(prompt)
        return json.dumps({"action": "continue", "group_index": 0, "npc_id": "", "direction": "Keep voices low about tavern accounts."})

    def _fake_dialogue(_api_key, _model, sys_prompt, _history, **_kwargs):
        dialogue_prompts.append(sys_prompt)
        return "Arrille: Keep your voice down, someone was just downstairs.\nTolvise Othralen: Best lock the ledger then."

    monkeypatch.setattr(daemon, "call_gemini_single_prompt", _fake_dm)
    monkeypatch.setattr(daemon, "call_gemini_api", _fake_dialogue)

    # Step 2: Player moves upstairs out of LOS -> downstairs group gets Tier 2 EAVESDROP PRIVACY
    res_tier2 = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "listen_to_conversation",
        "world_id": world_id,
        "active_cell": "Seyda Neen, Arrille's Tradehouse",
        "participants": [arrille_hidden, tolvise_hidden],
        "candidate_groups": [[arrille_hidden, tolvise_hidden]],
        "player_data": {"name": "Booska", "race": "Dark Elf", "cell": "Seyda Neen, Arrille's Tradehouse", "skills": {"Sneak": 15}},
        "nearby_entities": [arrille_hidden, tolvise_hidden],
    })))
    assert res_tier2["status"] == "ok"
    assert res_tier2["player_can_be_included"] is False
    assert res_tier2["player_recently_detected"] is True
    assert "Arrille" in res_tier2["recent_witnesses"]
    assert "EAVESDROP PRIVACY" in dialogue_prompts[-1]
    assert "OUT OF SIGHT NOW (eavesdropping), BUT recently spotted" in dm_briefings[-1]
    # Never leak player's private name during Tier 2 eavesdropping
    assert "Booska" not in dialogue_prompts[-1]

    # Step 3: Upstairs group (never saw the player) still gets Tier 3 STRICT PRIVACY
    res_tier3 = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "listen_to_conversation",
        "world_id": world_id,
        "active_cell": "Seyda Neen, Arrille's Tradehouse",
        "participants": upstairs_unseen,
        "candidate_groups": [upstairs_unseen],
        "player_data": {"name": "Booska", "race": "Dark Elf", "cell": "Seyda Neen, Arrille's Tradehouse", "skills": {"Sneak": 15}},
        "nearby_entities": upstairs_unseen,
    })))
    assert res_tier3["player_can_be_included"] is False
    assert res_tier3["player_recently_detected"] is False
    assert res_tier3["recent_witnesses"] == []
    assert "STRICT PRIVACY" in dialogue_prompts[-1]

    # Step 4: Loading a game clears recent sightings so Arrille reverts to Tier 3 STRICT PRIVACY
    daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "load_game",
        "world_id": world_id,
        "player_data": {"name": "Booska", "cell": "Seyda Neen, Arrille's Tradehouse"},
    }))
    res_after_load = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "listen_to_conversation",
        "world_id": world_id,
        "active_cell": "Seyda Neen, Arrille's Tradehouse",
        "participants": [arrille_hidden, tolvise_hidden],
        "candidate_groups": [[arrille_hidden, tolvise_hidden]],
        "player_data": {"name": "Booska", "race": "Dark Elf", "cell": "Seyda Neen, Arrille's Tradehouse"},
        "nearby_entities": [arrille_hidden, tolvise_hidden],
    })))
    assert res_after_load["player_recently_detected"] is False
    assert "STRICT PRIVACY" in dialogue_prompts[-1]


def test_dm_pacing_signal_encourages_varied_barks_after_consecutive_conversations(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    daemon.dm_director.reset_listen_scene_history()
    world_id = "world_dm_pacing"

    group = [
        {"id": "arrille", "name": "Arrille", "type": "NPC", "race": "High Elf", "gender": "male", "class": "Trader", "distance_to_player": 240, "los_to_player": True, "detected_player": True},
        {"id": "tolvise othralen", "name": "Tolvise Othralen", "type": "NPC", "race": "Dark Elf", "gender": "female", "class": "Commoner", "distance_to_player": 260, "los_to_player": True, "detected_player": True},
    ]
    solo_close = {
        "id": "fargoth", "name": "Fargoth", "type": "NPC", "race": "Wood Elf", "gender": "male",
        "class": "Commoner", "distance_to_player": 190, "los_to_player": True, "detected_player": True,
    }
    captured_briefings: list[str] = []
    captured_systems: list[str] = []
    decisions = iter([
        json.dumps({"action": "continue", "group_index": 0, "npc_id": "", "direction": "Discuss ledger totals."}),
        json.dumps({"action": "continue", "group_index": 0, "npc_id": "", "direction": "Dispute shipping tariffs."}),
        json.dumps({"action": "bark", "group_index": 0, "npc_id": "fargoth", "direction": "Fargoth grumbles about the guards."}),
    ])

    def _capture_dm(dm_sys: str, dm_prompt: str) -> str:
        captured_systems.append(dm_sys)
        captured_briefings.append(dm_prompt)
        return next(decisions)

    # Conversation 1 -> conversations_since_last_bark becomes 1
    d1 = daemon.dm_director.direct_listen_scene(
        world_id, group, llm_call=_capture_dm, candidate_groups=[group], nearby_entities=group + [solo_close],
        active_cell="Seyda Neen", is_continue=False, scene_round=1, player_can_be_included=True,
    )
    assert d1["mode"] == "conversation"
    assert "ONLY when" not in captured_systems[0]

    # Conversation 2 -> sees close-range pacing signal; streak becomes 2
    d2 = daemon.dm_director.direct_listen_scene(
        world_id, group, llm_call=_capture_dm, candidate_groups=[group], nearby_entities=group + [solo_close],
        active_cell="Seyda Neen", is_continue=True, scene_round=2, player_can_be_included=True,
    )
    assert d2["mode"] == "conversation"
    assert "Pacing Signal:" in captured_briefings[1]

    # Turn 3 -> sees explicit 2-conversation streak pacing signal and cuts to bark, resetting streak to 0
    d3 = daemon.dm_director.direct_listen_scene(
        world_id, group, llm_call=_capture_dm, candidate_groups=[group], nearby_entities=group + [solo_close],
        active_cell="Seyda Neen", is_continue=True, scene_round=3, player_can_be_included=True,
    )
    assert d3["mode"] == "bark"
    assert d3["bark_actor"]["id"] == "fargoth"
    assert "2 full multi-NPC conversations have played in a row" in captured_briefings[2]
    assert daemon.dm_director._read_listen_state_snapshot(world_id)["conversations_since_last_bark"] == 0


def test_generic_openmw_guards_get_distinct_instance_keys_and_custom_names_in_listen_and_bark(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    daemon.dm_director.reset_listen_scene_history()
    daemon.clear_recent_player_sightings()
    world_id = "world_generic_guards_live"

    guard_a = {
        "id": "imperial guard", "instance_id": "1_101", "name": "Guard", "type": "NPC",
        "race": "Imperial", "gender": "male", "class": "Guard",
        "distance_to_player": 220, "los_to_player": True, "detected_player": True,
    }
    guard_b = {
        "id": "imperial guard", "instance_id": "1_202", "name": "Guard", "type": "NPC",
        "race": "Imperial", "gender": "female", "class": "Guard",
        "distance_to_player": 240, "los_to_player": True, "detected_player": True,
    }

    monkeypatch.setattr(
        daemon,
        "call_gemini_single_prompt",
        lambda *_a, **_kw: json.dumps({"action": "continue", "group_index": 0, "npc_id": "", "direction": "Discuss dock patrols."}),
    )

    seen_listen_prompt: list[str] = []

    def _fake_llm(_api_key, _model, sys_prompt, _history, **_kwargs):
        seen_listen_prompt.append(sys_prompt)
        if "STRICT RULES: This is NOT a conversation" in sys_prompt:
            return "Move along, citizen."
        return "Guard: Watch the docks tonight.\nGuard: Already checked the pier."

    monkeypatch.setattr(daemon, "call_gemini_api", _fake_llm)

    res = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "listen_to_conversation",
        "world_id": world_id,
        "active_cell": "Seyda Neen",
        "participants": [guard_a, guard_b],
        "candidate_groups": [[guard_a, guard_b]],
        "nearby_entities": [guard_a, guard_b],
        "player_data": {"name": "Booska", "race": "Dark Elf", "cell": "Seyda Neen"},
    })))
    assert res["status"] == "ok"
    assert set(res["active_speaker_ids"]) == {"imperial guard#1_101", "imperial guard#1_202"}

    # Ambient bark on Guard A must return its persistent custom name & per-instance speaker_id
    bark_res = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "ambient_bark",
        "world_id": world_id,
        "active_cell": "Seyda Neen",
        "npc_id": "imperial guard",
        "instance_id": "1_101",
        "npc": "Guard",
        "entity_type": "NPC",
        "los_to_player": True,
        "detected_player": True,
        "distance_to_player": 200,
        "target_data": guard_a,
        "player_data": {"name": "Booska", "race": "Dark Elf", "cell": "Seyda Neen"},
    })))
    assert bark_res["status"] == "ok"
    assert bark_res["speaker_id"] == "imperial guard#1_101"
    assert bark_res["speaker"] != "Guard"
    assert "Duskmaw" not in bark_res["speaker"]
    assert "Ashwing" not in bark_res["speaker"]


def test_parenthesized_guard_names_never_double_and_typos_match_roster() -> None:
    from sentient_core.conversation import parse_multi_speaker_lines

    participants = [
        {"id": "imperial guard#1_101", "name": "Valerian Vitellius (Guard)", "race": "Imperial", "gender": "male"},
        {"id": "vodunius nuccius", "name": "Vodunius Nuccius", "race": "Imperial", "gender": "male"},
    ]
    raw = (
        "Valerian Vitellius (Guard): Then keep your head down and your mouth shut.\n"
        "Valerian Vitellius (Guard): Valerian Vitellius (Guard): The shadows in these docks have ears.\n"
        "Vodius Nuccius: I just want to reach the docks safely."
    )
    parsed = parse_multi_speaker_lines(raw, participants)
    assert len(parsed) == 3
    assert parsed[0]["speaker"] == "Valerian Vitellius (Guard)"
    assert parsed[0]["speaker_id"] == "imperial guard#1_101"
    assert parsed[0]["text"] == "Then keep your head down and your mouth shut."
    assert parsed[1]["text"] == "The shadows in these docks have ears."
    assert "Valerian Vitellius" not in parsed[1]["text"]
    assert parsed[2]["speaker"] == "Vodunius Nuccius"
    assert parsed[2]["speaker_id"] == "vodunius nuccius"

    # clean_dialogue_text must also strip parenthesized speaker labels even when repeated
    cleaned = daemon.clean_dialogue_text(
        "Valerian Vitellius (Guard): Valerian Vitellius (Guard): Move along, citizen.",
        "Valerian Vitellius (Guard)",
        "world_test_clean",
    )
    assert cleaned == "Move along, citizen."


def test_creature_ambient_bark_dm_candidates_and_fose_parity(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_creature_bark_parity"
    captured_prompts: list[str] = []

    def _fake_llm(_api_key, _model, sys_prompt, _history, **_kwargs):
        captured_prompts.append(sys_prompt)
        return "Hrrgh... fresh meat in the aisle..."

    monkeypatch.setattr(daemon, "call_gemini_api", _fake_llm)

    # 1. Creature ambient bark (vanilla + modded) uses creature-authentic framing, never "(creature Citizen)"
    ghoul_res = json.loads(daemon.process_request("", "google/gemma-4-12b-qat", json.dumps({
        "command": "ambient_bark",
        "world_id": world_id,
        "active_cell": "Super-Duper Mart",
        "npc_id": "feralghoul",
        "instance_id": "1_777",
        "npc": "Feral Ghoul",
        "entity_type": "Creature",
        "los_to_player": True,
        "detected_player": True,
        "distance_to_player": 220,
        "target_data": {
            "id": "feralghoul",
            "instance_id": "1_777",
            "name": "Feral Ghoul",
            "race": "Creature",
            "gender": "creature",
            "class": "Feral",
            "creature_type": "Feral",
            "entity_type": "Creature",
        },
        "player_data": {"name": "Wanderer", "race": "Caucasian", "cell": "Super-Duper Mart"},
    })))
    assert ghoul_res["status"] == "ok"
    assert ghoul_res["speaker_id"] == "feralghoul#1_777"
    assert ghoul_res["speaker"].endswith(" (Feral Ghoul)")
    assert "creature Citizen" not in captured_prompts[-1]
    assert "feral ghoul" in captured_prompts[-1].lower()

    # 2. DM Director _collect_bark_candidates includes creatures from nearby_entities & secondary groups
    modded_mutant = {
        "id": "fo3_supermutant_behemoth",
        "instance_id": "1_888",
        "name": "Super Mutant Behemoth",
        "type": "Creature",
        "creature_type": "Mutant",
        "distance_to_player": 240,
        "los_to_player": True,
        "detected_player": True,
    }
    candidates = daemon.dm_director._collect_bark_candidates(
        primary_group=[],
        valid_groups=[[modded_mutant]],
        nearby_entities=[modded_mutant],
        current_key=(),
        recent_bark_ids=[],
    )
    assert any(c.get("id") == "fo3_supermutant_behemoth" for c in candidates)

    # 3. FOSE C++ client parity: TryAmbientBark handles creatures as well as NPCs,
    #    ConversationWatch does not drop conversations on combat state, and ActorJson exports entityType & voice_type.
    repo_root = Path(__file__).resolve().parents[2]
    ctrl = (repo_root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    gstate = (repo_root / "src" / "Fallout3AIChat" / "game_state.cpp").read_text(encoding="utf-8")
    assert 'chosen->creature ? "Creature" : "NPC"' in ctrl
    assert '\\"entityType\\"' in gstate and '\\"voice_type\\"' in gstate
    assert "if (!FindActor(g_targetRef, t) || t.dead || t.distance > 1400.0f) EndConversation(true);" in ctrl

    # 4. actor_names.json export indexes both recordId#instance_id and raw instance_id
    export_path = tmp_path / "actor_names.json"
    monkeypatch.setattr(game_memory, "get_actor_names_export_path", lambda: str(export_path))
    exported = game_memory.export_active_actor_names(world_id)
    assert exported.get("feralghoul#1_777") == ghoul_res["speaker"]
    assert exported.get("1_777") == ghoul_res["speaker"]
    disk_data = json.loads(export_path.read_text(encoding="utf-8"))
    assert disk_data["names"]["1_777"] == ghoul_res["speaker"]





