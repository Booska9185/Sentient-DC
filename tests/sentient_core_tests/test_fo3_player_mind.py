"""Fallout 3 player character's own mind, 2026-12-07. Before: player memory was the last 30 lines with no
compression, personality and goals were seeded once and never changed, and F6/mic saves had the roles
swapped (the player's words stored as someone else's). Now older memories fold into first-person chunks
and a chronicle, and the personality and goals grow from the player's own spoken words.
"""
from __future__ import annotations

import json
from pathlib import Path

import game_memory
import main as daemon

ROOT = Path(__file__).resolve().parents[2]
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")
WORLD = "world_mind"
PID = "player_Ana"


def _isolate(tmp_path: Path, monkeypatch) -> None:
    worlds_root = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)
    world_dir = lambda world_id: str(worlds_root / str(world_id or "default"))
    monkeypatch.setattr(daemon, "get_world_dir", world_dir)
    monkeypatch.setattr(game_memory, "get_world_dir", world_dir)
    monkeypatch.setattr(daemon, "check_and_import_game_database", lambda _world_id: None)
    monkeypatch.setattr(daemon, "check_and_import_custom_lore", lambda _world_id: None)
    monkeypatch.setattr(daemon, "background_should_wait", lambda: False)
    monkeypatch.setitem(daemon._PLAYER_MIND_MODEL, "model", "test-model")


def _fake_model(calls):
    def fake(_api_key, _model, prompt, max_tokens=400, system_instruction="", response_mime_type=None, should_stop=None):
        calls.append(prompt)
        if "character sheet" in prompt:
            return json.dumps({
                "personality": "Ana is blunt and protective of Megaton's people, quick to promise help and slow to trust strangers.",
                "goals": "Disarm the Megaton bomb for Lucas Simms and find her father.",
            })
        if "life story" in prompt:
            return "I came to Megaton and promised Lucas Simms I would deal with the bomb."
        return "I told Lucas Simms I would look at the bomb. He thanked me and asked me to keep it quiet."
    return fake


def test_the_players_own_words_are_stored_as_theirs() -> None:
    assert 'save_player_dialogue_memory(world_id, p_name, "model", f"I spoke to {npc_name}: \\"{clean_p}\\"")' in MAIN
    assert 'save_player_dialogue_memory(world_id, p_name, "user", f"{npc_name} said: \\"{clean_r}\\"")' in MAIN


def test_memory_folds_and_personality_grows_from_what_the_player_said(tmp_path: Path, monkeypatch) -> None:
    _isolate(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(daemon, "call_gemini_single_prompt", _fake_model(calls))
    queued = []
    monkeypatch.setattr(daemon, "schedule_player_mind_job", lambda _w, _p, pid: queued.append(pid))
    daemon._player_save_sheet(WORLD, PID, "Ana is an observant wanderer from Vault 101.", "Survive the wasteland.")

    for i in range(8):
        daemon.save_player_dialogue_memory(WORLD, "Ana", "model", f'I spoke to Lucas Simms: "line {i}"')
        daemon.save_player_dialogue_memory(WORLD, "Ana", "user", f'Lucas Simms said: "answer {i}"')
    assert queued and set(queued) == {PID}
    assert daemon._player_mind_state(WORLD, PID)["lines_since_evolve"] == 8

    daemon.run_player_mind_job(WORLD, "Ana", PID)

    mem = daemon.load_memory(WORLD, PID)
    assert len(mem["short_term"]) == daemon.PLAYER_MEM_KEEP_RAW
    assert mem["short_term"][-1]["text"] == 'Lucas Simms said: "answer 7"'
    assert mem["intermediate_chunks"] == ["I told Lucas Simms I would look at the bomb. He thanked me and asked me to keep it quiet."]
    personality, goals = daemon._player_load_sheet(WORLD, PID)
    assert personality.startswith("Ana is blunt") and "bomb" in goals
    state = daemon._player_mind_state(WORLD, PID)
    assert state["lines_since_evolve"] == 0 and state["evolutions"] == 1

    compress = next(c for c in calls if "first-person summary" in c)
    assert 'Me: I spoke to Lucas Simms: "line 0"' in compress
    assert '\nLucas Simms said: "answer 0"' in compress
    evolve = next(c for c in calls if "character sheet" in c)
    assert 'I spoke to Lucas Simms: "line 7"' in evolve
    assert "Ana is an observant wanderer from Vault 101." in evolve
    assert "personality grew" in daemon._AI_EVENT["text"]


def test_chunks_fold_into_a_first_person_chronicle(tmp_path: Path, monkeypatch) -> None:
    _isolate(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(daemon, "call_gemini_single_prompt", _fake_model(calls))
    mem = daemon.load_memory(WORLD, PID)
    mem["intermediate_chunks"] = [f"I did thing {i}." for i in range(daemon.PLAYER_CHUNKS_FOLD_AT)]
    mem["long_term_summary"] = "I left Vault 101."
    daemon.save_memory(WORLD, PID, mem)

    daemon._player_compress_memory(WORLD, "Ana", PID)

    mem = daemon.load_memory(WORLD, PID)
    assert mem["intermediate_chunks"] == []
    assert mem["long_term_summary"].startswith("I came to Megaton")
    assert "STORY SO FAR:\nI left Vault 101." in calls[0]


def test_a_conversation_interrupting_the_job_loses_nothing(tmp_path: Path, monkeypatch) -> None:
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(daemon, "schedule_player_mind_job", lambda *_a: None)

    def busy(*_a, **_k):
        raise daemon.StreamStopped()

    monkeypatch.setattr(daemon, "call_gemini_single_prompt", busy)
    daemon._player_save_sheet(WORLD, PID, "Ana is an observant wanderer from Vault 101.", "Survive the wasteland.")
    for i in range(9):
        daemon.save_player_dialogue_memory(WORLD, "Ana", "model", f'I said aloud: "thought {i}"')
    daemon.save_player_dialogue_memory(WORLD, "Ana", "user", "Moira said hello.")
    for i in range(6):
        daemon.save_player_dialogue_memory(WORLD, "Ana", "user", f"Moira said: {i}")

    daemon.run_player_mind_job(WORLD, "Ana", PID)

    assert len(daemon.load_memory(WORLD, PID)["short_term"]) == 16
    assert daemon._player_load_sheet(WORLD, PID)[0] == "Ana is an observant wanderer from Vault 101."
    assert daemon._player_mind_state(WORLD, PID)["lines_since_evolve"] == 9


def test_an_unusable_reply_never_overwrites_the_sheet(tmp_path: Path, monkeypatch) -> None:
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(daemon, "call_gemini_single_prompt", lambda *_a, **_k: "Sure! Here is the update.")
    daemon._player_save_sheet(WORLD, PID, "Ana is an observant wanderer from Vault 101.", "Survive the wasteland.")
    daemon._player_mind_update(WORLD, PID, lambda s: s.update({"lines_since_evolve": 7, "own_words": ["I said aloud: hi"]}))

    daemon._player_evolve_sheet(WORLD, "Ana", PID)

    assert daemon._player_load_sheet(WORLD, PID) == ("Ana is an observant wanderer from Vault 101.", "Survive the wasteland.")
    assert daemon._player_mind_state(WORLD, PID)["lines_since_evolve"] == 7


def test_only_one_job_per_player_runs_at_a_time(monkeypatch) -> None:
    started = []
    monkeypatch.setattr(daemon.threading, "Thread", lambda *a, **k: type("T", (), {"start": lambda self: started.append(k.get("name"))})())
    daemon.schedule_player_mind_job("world_one", "Ana", "player_Ana")
    daemon.schedule_player_mind_job("world_one", "Ana", "player_Ana")
    assert started == ["AI-PlayerMind"]
    daemon._player_mind_running.discard(("world_one", "player_Ana"))
