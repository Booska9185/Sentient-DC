"""End-to-end tests for Save/Load branching, Permanent Memories, and the DM Game Director."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import main as daemon
import game_memory
from fallout3_adapters.normalization import normalize_observation
from sentient_core import dialogue_context, dm_director
from sentient_core.memory import MemoryStore
from sentient_core.model_stream import parse_engine_action_tags
from sentient_core.web_panel import ControlPanelBackend


def _isolate_worlds(tmp_path: Path, monkeypatch) -> Path:
    worlds_root = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)
    wdir = lambda wid: str(worlds_root / daemon.sanitize_world_id(wid))
    monkeypatch.setattr(daemon, "get_world_dir", wdir)
    monkeypatch.setattr(game_memory, "get_world_dir", wdir)
    monkeypatch.setattr(daemon.bg_executor, "submit", lambda fn, *a, **kw: None)
    return worlds_root


def test_save_freeze_and_load_rekey_preserves_all_memories_even_when_canonical_db_exists(tmp_path, monkeypatch):
    worlds_root = _isolate_worlds(tmp_path, monkeypatch)

    # 1. Active session 1 builds NPC memory, permanent facts, personality, DM state, chronicle, quest
    sess1 = "world_Booska_1000_session_1001"
    fargoth_mem = daemon.load_memory(sess1, "fargoth")
    fargoth_mem["short_term"].append({"role": "user", "text": "Here is your engraved ring."})
    fargoth_mem["short_term"].append({"role": "model", "text": "Thank you! You are my best friend in Seyda Neen."})
    fargoth_mem["long_term_summary"] = "Booska returned Fargoth's ring."
    dm_director.append_permanent_memory(fargoth_mem, "Booska gave me Engraved Ring of Healing in Seyda Neen.")
    daemon.save_memory(sess1, "fargoth", fargoth_mem)

    daemon.save_dm_state(sess1, {
        "archetype": "The Ashlands Arbiter",
        "mood": "Tense",
        "notes": "Smugglers near Seyda Neen are watching the docks closely.",
    })
    daemon.persist_organic_quest_seed(sess1, {
        "title": "Fargoth's Missing Ring",
        "description": "Watch the hollow stump at night.",
        "giver_npc_id": "fargoth",
        "status": "offered",
        "location": "Seyda Neen",
    })
    dm_director.record_world_chronicle(sess1, "Booska befriended Fargoth in Seyda Neen.", scope="local")
    dm_director.update_player_legend(sess1, deed="Returned Fargoth's ring", epithet="Friend of Seyda Neen")

    # 2. Player saves the game -> freezes `save1`, creates mutable `sess2`
    save1 = "world_Booska_2000_1"
    sess2 = "world_Booska_2000_1_session_2000_1"
    save_req = json.dumps({
        "command": "save_game",
        "world_id": save1,
        "parent_world_id": sess1,
        "new_session_id": sess2,
        "save_id": save1,
        "active_cell": "Seyda Neen",
        "player_data": {"name": "Booska", "cell": "Seyda Neen"},
    })
    assert json.loads(daemon._process_request_impl("", "", save_req))["status"] == "ok"
    assert (worlds_root / save1 / ".frozen").exists()

    # 3. Post-save gameplay mutates `sess2` (e.g. player insults Fargoth)
    mem_s2 = daemon.load_memory(sess2, "fargoth")
    assert "Booska gave me Engraved Ring of Healing in Seyda Neen." in mem_s2["permanent_entries"]
    dm_director.append_permanent_memory(mem_s2, "Booska insulted me after the save.")
    daemon.save_memory(sess2, "fargoth", mem_s2)

    # Seed a stale conversation cache entry & pregen job before reload
    daemon._conversations.start((sess2, "fargoth"), "sig", "old prompt")
    with daemon.PREGEN_LOCK:
        daemon.PENDING_PREGEN_QUEUE.append({"world_id": sess2, "id": "stale_npc"})

    # 4. Player reloads `save1` -> creates `sess3`. Simulate `game_ipc` creating `sentient_core.db` FIRST!
    sess3 = "world_Booska_2000_1_session_3000_2"
    pre_store = MemoryStore(str(worlds_root / sess3 / "sentient_core.db"), timeline_id=sess3)
    pre_store.close()
    assert not daemon.is_world_dir_populated(str(worlds_root / sess3))

    load_req = json.dumps({
        "command": "load_game",
        "world_id": sess3,
        "parent_world_id": save1,
        "save_id": save1,
        "active_cell": "Seyda Neen",
        "player_data": {"name": "Booska", "cell": "Seyda Neen"},
    })
    assert json.loads(daemon._process_request_impl("", "", load_req))["status"] == "ok"

    # 5. Verify reload inherited save1's rekeyed memories WITHOUT post-save contamination from sess2
    mem_s3 = daemon.load_memory(sess3, "fargoth")
    assert "Booska gave me Engraved Ring of Healing in Seyda Neen." in mem_s3["permanent_entries"]
    assert "Booska insulted me after the save." not in mem_s3["permanent_entries"]
    assert mem_s3["long_term_summary"] == "Booska returned Fargoth's ring."

    # Verify DB rows were actually rekeyed to sess3
    conn = sqlite3.connect(worlds_root / sess3 / "fallout3_ai.db")
    try:
        wids = {r[0] for r in conn.execute("SELECT world_id FROM character_memory").fetchall()}
        assert wids == {sess3}
    finally:
        conn.close()

    # Verify DM state, quests, chronicle, legend survived reload AND stale caches were cleared
    dm_s3 = daemon.load_dm_state(sess3)
    assert dm_s3["mood"] == "Tense"
    assert "Smugglers" in dm_s3["notes"]
    snap_s3 = dm_director.load_dm_snapshot(sess3, npc_id="fargoth", active_cell="Seyda Neen")
    assert any(q["title"] == "Fargoth's Missing Ring" for q in snap_s3["active_quests"])
    assert any("befriended Fargoth" in c for c in snap_s3["chronicle"])
    assert snap_s3["legend"].get("epithet") == "Friend of Seyda Neen"
    assert daemon._conversations.resume((sess2, "fargoth"), "sig", "") is None
    with daemon.PREGEN_LOCK:
        assert all(c.get("world_id") != sess2 for c in daemon.PENDING_PREGEN_QUEUE)


def test_permanent_memories_and_dm_director_shape_rpg_npc_context_and_quest_lifecycle(tmp_path, monkeypatch):
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_dm_rpg_test"

    daemon.save_dm_state(world_id, {
        "archetype": "The Vvardenfell Arbiter",
        "mood": "Suspicious",
        "notes": "Imperial guards in Seyda Neen are cracking down on moon sugar smugglers.",
    })
    daemon.persist_organic_quest_seed(world_id, {
        "title": "Check the Lighthouse",
        "description": "See if smugglers are signaling from the lighthouse.",
        "giver_npc_id": "socucius ergalla",
        "status": "offered",
        "location": "Seyda Neen",
    })
    dm_director.record_world_chronicle(world_id, "A tax collector was found dead outside Seyda Neen.", scope="regional")

    # Test deterministic permanent memory extraction & [QUEST_COMPLETE: ...] tag parsing
    cleaned, actions = parse_engine_action_tags(
        "Good work checking the tower. Take these drakes and consider the matter closed. "
        "[DISP:+10] [QUEST_COMPLETE: Check the Lighthouse]"
    )
    assert cleaned == "Good work checking the tower. Take these drakes and consider the matter closed."
    assert {"action": "disposition", "value": 10} in actions
    assert {"action": "complete_quest", "title": "Check the Lighthouse"} in actions

    facts = dm_director.extract_permanent_memories(
        player_name="Booska",
        npc_name="Socucius Ergalla",
        prompt_text="The player handed over Smuggler Ledger to you.",
        engine_actions=actions,
        active_cell="Seyda Neen",
    )
    assert any("gave me Smuggler Ledger" in f for f in facts)
    assert any("+10 disposition" in f for f in facts)
    assert any("completed my task 'Check the Lighthouse'" in f for f in facts)

    # Verify DM direction for a guard facing a bountied sneaking player
    obs = normalize_observation(
        {
            "active_cell": "Seyda Neen",
            "player_data": {"name": "Booska", "bounty": 120, "is_sneaking": True, "level": 4},
            "target_data": {
                "id": "guard_seyda_neen",
                "name": "Imperial Guard",
                "class": "Guard",
                "race": "Imperial",
                "gender": "male",
                "disposition": 30,
            },
        },
        engine="openmw",
        adapter="test",
    )["observations"]
    direction = dm_director.build_dm_direction(world_id, "guard_seyda_neen", "Imperial Guard", obs)
    assert "ANTI-CHATBOT RPG RULE" in direction
    assert "120-cap bounty" in direction
    assert "Check the Lighthouse" in direction
    assert "tax collector was found dead" in direction

    # Verify permanent_entries and dm_direction both enter start_context()
    speaker = dialogue_context.Speaker(npc_id="guard_seyda_neen", name="Imperial Guard")
    mem = {"permanent_entries": ["Booska was caught skulking near the warehouse."]}
    built = dialogue_context.start_context(
        speaker,
        obs,
        mem,
        action_log={},
        quest_log={},
        configs={},
        turn=dialogue_context.Turn(text="Evening, guard."),
        dm_direction=direction,
    )
    assert "### Permanent memories (unforgettable facts)" in built.system_prompt
    assert "Booska was caught skulking near the warehouse." in built.system_prompt
    assert "## Game Master Direction" in built.system_prompt
    assert "ANTI-CHATBOT RPG RULE" in built.system_prompt

    # Completing the quest marks it completed in SQLite and removes it from active_quests
    assert dm_director.complete_organic_quest(world_id, "Check the Lighthouse", completed_by="Booska") is True
    snap_after = dm_director.load_dm_snapshot(world_id, npc_id="socucius ergalla", active_cell="Seyda Neen")
    assert not any(q["title"] == "Check the Lighthouse" for q in snap_after["active_quests"])


def test_web_panel_reads_and_updates_real_character_memory_and_dm_state(tmp_path, monkeypatch):
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_panel_real_db"
    mem = daemon.load_memory(world_id, "arrille")
    dm_director.append_permanent_memory(mem, "Booska bought a chitin dagger.")
    daemon.save_memory(world_id, "arrille", mem)

    backend = ControlPanelBackend(root=tmp_path)
    mems = backend.get_memories(world_id=world_id, query="arrille")
    arrille = next(a for a in mems["actors"] if a["npc_id"] == "arrille")
    assert "Booska bought a chitin dagger." in arrille["permanent_entries"]

    # Updating permanent memories via Web Control Panel must persist back to daemon's real character_memory table
    backend.update_memory(
        world_id,
        "arrille",
        permanent_entries=["Booska bought a chitin dagger.", "Booska is a trusted regular."],
        long_term_summary="Frequent trader at Arrille's Tradehouse.",
    )
    reloaded = daemon.load_memory(world_id, "arrille")
    assert "Booska is a trusted regular." in reloaded["permanent_entries"]
    assert reloaded["long_term_summary"] == "Frequent trader at Arrille's Tradehouse."

    # Updating DM Director state via Web Control Panel persists to dm_campaign_state
    backend.update_dm_state(world_id, archetype="The Tribunal Shadow", mood="Ominous", notes="Blight winds rise over Seyda Neen.")
    world_info = backend.get_world(world_id=world_id)
    assert world_info["dm_state"]["archetype"] == "The Tribunal Shadow"
    assert world_info["dm_state"]["mood"] == "Ominous"
    assert "Blight winds" in world_info["dm_state"]["notes"]


def test_save_preserves_canonical_checkpoint_case_insensitive_memory_no_flat_json_and_tracks_active_world(tmp_path, monkeypatch):
    from sentient_core.compat import LegacyRuntimeBridge

    worlds_root = _isolate_worlds(tmp_path, monkeypatch)
    bridge = LegacyRuntimeBridge(root=tmp_path)
    try:
        sess1 = "world_Booska_5000_session_5001"
        mem = daemon.load_memory(sess1, "Fargoth")
        mem["short_term"].append({"role": "user", "text": "Remember the codeword: Ashfall."})
        dm_director.append_permanent_memory(mem, "Booska told me the secret codeword Ashfall.")
        daemon.save_memory(sess1, "Fargoth", mem)

        # Case-insensitive lookup must find the exact same memory without creating split rows
        lower_mem = daemon.load_memory(sess1, "fargoth")
        assert "Booska told me the secret codeword Ashfall." in lower_mem["permanent_entries"]
        daemon.save_memory(sess1, "fargoth", lower_mem)
        conn = sqlite3.connect(worlds_root / sess1 / "fallout3_ai.db")
        try:
            row_count = conn.execute("SELECT COUNT(*) FROM character_memory WHERE LOWER(npc_id) = 'fargoth'").fetchone()[0]
            assert row_count == 1
        finally:
            conn.close()

        # No legacy flat JSON memory/action/quest files should be written
        daemon.save_action_log(sess1, {"short_term": ["Booska spoke with Fargoth."], "intermediate_chunks": [], "long_term_summary": ""})
        daemon.save_quest_log(sess1, {"short_term": ["Journal: Spoke to Fargoth."], "intermediate_chunks": [], "long_term_summary": ""})
        assert not (worlds_root / sess1 / "NPCs").exists()
        assert not (worlds_root / sess1 / "Global_Action_ShortTerm.json").exists()
        assert not (worlds_root / sess1 / "Quest_ShortTerm.json").exists()

        # Simulate live save_game: compat.ingest runs FIRST (writing checkpoint to frozen_save_id/sentient_core.db),
        # then daemon._process_request_impl runs handle_save_game()
        save1 = "world_Booska_6000_1"
        sess2 = "world_Booska_6000_1_session_6000_1"
        save_payload = {
            "command": "save_game",
            "world_id": save1,
            "parent_world_id": sess1,
            "new_session_id": sess2,
            "save_id": save1,
            "active_cell": "Seyda Neen",
            "player_data": {"name": "Booska", "cell": "Seyda Neen"},
        }
        bridge.ingest(save_payload, engine="openmw")
        # Simulate an active WAL sidecar in sess1 before copy_memory_folder runs
        (worlds_root / sess1 / "sentient_core.db-wal").write_bytes(b"stale_wal_bytes_from_sess1")
        (worlds_root / sess1 / "sentient_core.db-shm").write_bytes(b"stale_shm_bytes_from_sess1")
        assert json.loads(daemon._process_request_impl("", "", json.dumps(save_payload)))["status"] == "ok"

        # Bug #1 + WAL sidecar regression check: frozen checkpoint MUST still be a valid SQLite DB
        # with save1's checkpoint intact and ZERO stale WAL bytes copied from sess1!
        wal_frozen = worlds_root / save1 / "sentient_core.db-wal"
        if wal_frozen.exists():
            assert wal_frozen.read_bytes() != b"stale_wal_bytes_from_sess1"
        conn_cp = sqlite3.connect(worlds_root / save1 / "sentient_core.db")
        try:
            cps = [r[0] for r in conn_cp.execute("SELECT name FROM checkpoints").fetchall()]
            assert save1 in cps, f"Checkpoint {save1} was overwritten! Found: {cps}"
        finally:
            conn_cp.close()

        # Bug #4 regression check: Web Control Panel active_world_id must follow mutable sess2 (NOT .frozen save1!)
        backend = ControlPanelBackend(root=tmp_path)
        assert backend.active_world_id() == sess2
        timelines = backend.get_timelines()
        save1_entry = next(w for w in timelines["worlds"] if w["world_id"] == save1)
        assert any(cp["name"] == save1 for cp in save1_entry["checkpoints"])

        # Post-save reload creates sess3 -> Web Control Panel must immediately switch active_world_id to sess3
        sess3 = "world_Booska_6000_1_session_7000_2"
        load_payload = {
            "command": "load_game",
            "world_id": sess3,
            "parent_world_id": save1,
            "save_id": save1,
            "active_cell": "Seyda Neen",
            "player_data": {"name": "Booska", "cell": "Seyda Neen"},
        }
        bridge.ingest(load_payload, engine="openmw")
        assert json.loads(daemon._process_request_impl("", "", json.dumps(load_payload)))["status"] == "ok"
        assert backend.active_world_id() == sess3
        reloaded_mem = daemon.load_memory(sess3, "fargoth")
        assert "Booska told me the secret codeword Ashfall." in reloaded_mem["permanent_entries"]
    finally:
        bridge.close()

