"""Tests for the local Web Control Panel on 127.0.0.1 (Vision §18 & §20)."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from sentient_core.http_local import urlopen_local
from sentient_core.memory import MemoryStore
from sentient_core.models import EventEnvelope
from sentient_core.web_panel import ControlPanelBackend, WebControlPanelServer


def _http_json(url: str, payload: dict | None = None) -> dict:
    if payload is None:
        with urlopen_local(url, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    body = json.dumps(payload).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen_local(req, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_web_control_panel_serves_dashboard_and_manages_timelines_memories_world_settings_and_diagnostics(
    tmp_path: Path,
) -> None:
    # Seed a workspace structure with two save timelines, checkpoints, logs, and factions
    worlds_dir = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    w1 = worlds_dir / "world_Booska_save1"
    w2 = worlds_dir / "world_Booska_save2"
    w1.mkdir(parents=True)
    w2.mkdir(parents=True)

    store1 = MemoryStore(str(w1 / "sentient_core.db"), timeline_id="world_Booska_save1")
    store1.append_event(
        EventEnvelope(
            event_id="evt-1",
            timeline_id="world_Booska_save1",
            event_type="dialogue.turn",
            payload={"speaker": "Fargoth", "text": "Seen my ring?"},
        )
    )
    store1.save(name="save_0001", metadata={"cell": "Seyda Neen"})
    store1.create_branch(branch_id="branch_after_ring", source_timeline_id="world_Booska_save1")
    store1.close()

    branch_store = MemoryStore(str(w1 / "sentient_core.db"), timeline_id="branch_after_ring")
    branch_store.append(
        "dialogue.turn",
        {"speaker": "Fargoth", "text": "The branch remembers the returned ring."},
        event_id="evt-branch-only",
    )
    branch_store.close()

    store2 = MemoryStore(str(w2 / "sentient_core.db"), timeline_id="world_Booska_save2")
    store2.save(name="save_0002", metadata={"cell": "Balmora"})
    store2.close()

    (tmp_path / "sentient_data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "sentient_data" / "esm_factions.csv").write_text(
        "faction_id,display_name,ranks\nBrotherhoodSteelFaction,Brotherhood of Steel,Initiate|Knight|Paladin|Elder\n",
        encoding="utf-8",
    )
    (tmp_path / "daemon_debug.log").write_text(
        "[AI CORE HUB] Python Daemon starting...\n[AI CORE WARNING] Sample test warning line\n",
        encoding="utf-8",
    )

    server = WebControlPanelServer(root=tmp_path, host="127.0.0.1", port=0)
    base_url = server.start()
    try:
        # 1. Dashboard HTML renders with hidden-by-default diagnostics drawer and upgraded telemetry/DM/memory UI
        with urlopen_local(f"{base_url}/", timeout=5.0) as resp:
            html = resp.read().decode("utf-8")
        assert "Sentient Fallout 3 — Web Control Panel (127.0.0.1)" in html
        assert "<details id=\"diag-drawer\"" in html
        assert "Live Player Telemetry" in html
        assert "Permanent Memories" in html
        assert "saveDMState" in html
        assert "id=\"panel-notice\"" in html
        assert "async function apiJson(url, options)" in html
        assert "Panel request failed:" in html
        assert "await fetch('/api/" not in html

        # 2. Status endpoint reports active timeline, provider, and 3,041+ canon NPC keys
        status = _http_json(f"{base_url}/api/status")
        assert status["connected"] is True
        assert status["canon_npc_count"] > 2000
        assert status["active_timeline_id"] == status["active_world_id"]

        # 3. Saves & Timelines: list worlds/branches, restore a branch/checkpoint, delete a branch
        timelines = _http_json(f"{base_url}/api/timelines")
        world_ids = {w["world_id"] for w in timelines["worlds"]}
        assert {"world_Booska_save1", "world_Booska_save2"} <= world_ids

        restored = _http_json(
            f"{base_url}/api/timelines/restore",
            {
                "world_id": "world_Booska_save1",
                "checkpoint_name": "save_0001",
                "timeline_id": "world_Booska_save1",
                "branch_id": "restored_branch_01",
            },
        )
        assert restored["status"] == "restored"
        assert restored["active_world_id"] == "world_Booska_save1"
        assert restored["active_timeline_id"] == "restored_branch_01"
        refreshed_timelines = _http_json(f"{base_url}/api/timelines")
        refreshed_world = next(w for w in refreshed_timelines["worlds"] if w["world_id"] == "world_Booska_save1")
        assert refreshed_world["active_timeline_id"] == "restored_branch_01"
        assert refreshed_world["event_count"] == 1

        refreshed_status = _http_json(f"{base_url}/api/status")
        assert refreshed_status["active_timeline_id"] == "restored_branch_01"

        memories_view = _http_json(f"{base_url}/api/memories?world_id=world_Booska_save1&q=fargoth")
        assert memories_view["timeline_id"] == "restored_branch_01"

        with pytest.raises(ValueError, match="active world"):
            server.backend.delete_timeline_branch("world_Booska_save1")
        assert w1.exists()
        with pytest.raises(ValueError, match="active timeline"):
            server.backend.delete_timeline_branch("world_Booska_save1", timeline_id="restored_branch_01")
        assert w1.exists()

        deleted = _http_json(
            f"{base_url}/api/timelines/delete",
            {"world_id": "world_Booska_save2"},
        )
        assert deleted["status"] == "deleted_world"
        assert not w2.exists()

        # 4. Memories & Bios: search 3,041-NPC canon index and update/correct an NPC's bio & memory
        search_res = _http_json(f"{base_url}/api/memories?q=moira")
        assert any(a["npc_id"] == "moirabrown" and a["voice_profile"] == "fo3_femaleuniquemoira" for a in search_res["actors"])

        updated_mem = _http_json(
            f"{base_url}/api/memories/update",
            {
                "world_id": "world_Booska_save1",
                "npc_id": "fargoth",
                "personality_summary": "Brave wood elf ring-guardian.",
                "long_term_goals": "Stand up to Hrisskar.",
                "long_term_summary": "Booska returned his Engraved Ring of Healing.",
                "permanent_entries": ["Returned ring in Seyda Neen."],
            },
        )
        assert updated_mem["status"] == "updated"
        assert updated_mem["personality"]["personality_summary"] == "Brave wood elf ring-guardian."

        mem_after = _http_json(f"{base_url}/api/memories?world_id=world_Booska_save1&q=fargoth")
        fargoth_rec = next(a for a in mem_after["actors"] if a["npc_id"] == "fargoth")
        assert fargoth_rec["personality_summary"] == "Brave wood elf ring-guardian."
        assert fargoth_rec["long_term_summary"] == "Booska returned his Engraved Ring of Healing."
        assert "Returned ring in Seyda Neen." in fargoth_rec["permanent_entries"]

        # 5. World, DM Game Director & Organic Quests
        updated_dm = _http_json(
            f"{base_url}/api/dm",
            {
                "world_id": "world_Booska_save1",
                "archetype": "Ashland Fateweaver",
                "mood": "Tense & Mysterious",
                "notes": "Smugglers near Seyda Neen are moving moon sugar.",
            },
        )
        assert updated_dm["status"] == "updated"
        assert updated_dm["dm_state"]["archetype"] == "Ashland Fateweaver"

        created_q = _http_json(
            f"{base_url}/api/world/quest",
            {
                "world_id": "world_Booska_save1",
                "quest_id": "quest_smuggler_ring",
                "title": "The Smuggler's Ledger",
                "giver_entity_id": "habasi",
                "objectives": ["Recover the ledger from Addamasartus"],
                "faction_id": "BrotherhoodSteelFaction",
                "location": "Seyda Neen",
            },
        )
        assert created_q["status"] == "created"
        world_state = _http_json(f"{base_url}/api/world?world_id=world_Booska_save1")
        assert world_state["dm_state"]["archetype"] == "Ashland Fateweaver"
        assert world_state["dm_state"]["mood"] == "Tense & Mysterious"
        assert any(f["faction_id"] == "BrotherhoodSteelFaction" for f in world_state["factions"])
        assert any(q["quest_id"] == "quest_smuggler_ring" for q in world_state["organic_quests"])

        # 6. Settings & Hotkeys: edit provider, model, voices, hotkeys, and debug flag
        saved_settings = _http_json(
            f"{base_url}/api/settings",
            {
                "API_PROVIDER": "local",
                "LOCAL_LLM_MODEL": "google/gemma-4-12b-qat",
                "VOICE_OUTPUT_ENABLED": "true",
                "HOTKEY_TALK": "K",
                "MICROPHONE_HOTKEY": "V",
                "SENTIENT_DEBUG": "1",
            },
        )
        assert saved_settings["status"] == "ok"
        assert saved_settings["settings"]["VOICE_OUTPUT_ENABLED"] == "true"
        assert (tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "config" / "hotkeys.json").exists()

        # 7. Diagnostics endpoint returns recent warnings/errors and log tails
        diag = _http_json(f"{base_url}/api/diagnostics")
        assert any("WARNING" in line for line in diag["recent_errors"])
    finally:
        server.close()


def test_fallout3_status_reads_entity_type_nearby_snapshot(tmp_path: Path) -> None:
    world = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / "world_test"
    world.mkdir(parents=True)
    (world / "environment.json").write_text(
        '{"active_cell":"Megaton","nearby_entities":['
        '{"refId":"0001E60D","name":"Giant Ant","entityType":"creature","distance":331},'
        '{"refId":"00015690","name":"Moira Brown","entityType":"npc","distance":408},'
        '{"name":"Cabinet","entityType":"object","distance":20},'
        '{"name":"Legacy Settler","type":"NPC","distance":589}]}',
        encoding="utf-8",
    )

    status = ControlPanelBackend(root=tmp_path).get_status()

    assert status["active_cell"] == "Megaton"
    assert [(actor["name"], actor["type"]) for actor in status["nearby_actors"]] == [
        ("Giant Ant", "Creature"),
        ("Moira Brown", "NPC"),
        ("Legacy Settler", "NPC"),
    ]


def test_fallout3_character_api_prefers_live_current_stats(tmp_path: Path) -> None:
    world = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / "world_test"
    world.mkdir(parents=True)
    (world / "character_sheet.json").write_text(
        '{"attributes":[{"name":"Strength","current":1}],'
        '"skills":[{"name":"Barter","current":1}]}',
        encoding="utf-8",
    )
    (world / "environment.json").write_text(
        '{"active_cell":"Megaton","player":{"name":"Booska","class":"Lone Wanderer",'
        '"karma":75,"health":{"current":80},"attributes":{"Strength":6},'
        '"skills":{"Barter":30,"Small Guns":65},"stats":{"action_points":75,"radiation":10},'
        '"inventory":[],"equipment":[]}}',
        encoding="utf-8",
    )

    character = ControlPanelBackend(root=tmp_path).get_character()

    assert character["karma"] == 75
    assert character["health"] == {"current": 80}
    assert character["class"]["name"] == "Lone Wanderer"
    assert character["attributes"] == [{"id": "strength", "name": "Strength", "current": 6}]
    assert character["skills"] == [
        {"name": "Barter", "current": 30},
        {"name": "Small Guns", "current": 65},
    ]
    assert character["stats"] == {"action_points": 75, "radiation": 10}
    assert "reputation" not in character
    assert "bounty" not in character


def test_dashboard_never_calls_json_on_already_decoded_api_data() -> None:
    # 2026-11-30: apiJson() was added (it returns the decoded JSON) but nine tab loaders still called r.json() on its
    # result, so every tab showed "Panel request failed: r.json is not a function".
    import re

    from sentient_core.web_panel import _DASHBOARD_HTML

    assert "async function apiJson" in _DASHBOARD_HTML
    for match in re.finditer(r"const (\w+) = await apiJson\(", _DASHBOARD_HTML):
        assert f"{match.group(1)}.json()" not in _DASHBOARD_HTML, f"{match.group(1)}.json() after apiJson()"
