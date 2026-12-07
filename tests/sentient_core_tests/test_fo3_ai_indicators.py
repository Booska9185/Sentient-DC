"""Fallout 3 AI indicators, 2026-12-07: "an indicator at every part so players are never guessing what's
happening with the AI system". The AI reports each step of a request (progress frames) and its own health
(ai_health.json); the game names the step in the top-right corner next to the icon.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import game_ipc
import main as daemon

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "Fallout3AIChat"
CONTROLLER = (SRC / "controller.cpp").read_text(encoding="utf-8")
PRESENTATION = (SRC / "presentation.cpp").read_text(encoding="utf-8")
IPC_CLIENT = (SRC / "ipc_client.cpp").read_text(encoding="utf-8")
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")


def _section(source: str, start: str, end: str) -> str:
    i = source.index(start)
    return source[i: source.index(end, i)]


# --- the AI side ----------------------------------------------------------------------------------------------

def test_progress_reaches_the_request_sink_and_is_silent_without_one() -> None:
    got = []
    game_ipc.set_progress_sink(lambda stage, detail: got.append((stage, detail)))
    try:
        game_ipc.emit_stream_progress("voicing", "Lucas Simms")
    finally:
        game_ipc.set_progress_sink(None)
    game_ipc.emit_stream_progress("voicing", "nobody hears this")
    assert got == [("voicing", "Lucas Simms")]


def test_the_mic_reports_hearing_then_transcribing_and_says_when_it_caught_no_words(monkeypatch) -> None:
    def fake_listen(*_a, on_speech_start=None, **_k):
        on_speech_start()
        return "heard.wav"

    monkeypatch.setattr(daemon.sentient_voice, "listen_for_speech_auto_vad", fake_listen)
    monkeypatch.setattr(daemon.sentient_voice, "transcribe_audio", lambda _path: "   ")
    stages = []
    game_ipc.set_progress_sink(lambda stage, detail: stages.append(stage))
    try:
        out = json.loads(daemon.process_request("", "model", json.dumps(
            {"command": "listen_for_speech", "world_id": "world_hud", "timeout": 1})))
    finally:
        game_ipc.set_progress_sink(None)
    assert stages == ["hearing", "transcribing"]
    assert out["status"] == "no_speech" and out["reason"] == "unclear"


def test_silence_is_not_reported_as_unclear(monkeypatch) -> None:
    monkeypatch.setattr(daemon.sentient_voice, "listen_for_speech_auto_vad", lambda *_a, **_k: None)
    out = json.loads(daemon.process_request("", "model", json.dumps(
        {"command": "listen_for_speech", "world_id": "world_hud", "timeout": 1})))
    assert out["reason"] == "silence"


def test_every_stage_the_ai_reports_has_a_label_in_the_game() -> None:
    stages = set(re.findall(r'emit_stream_progress\("([a-z_]+)"', MAIN))
    assert {"hearing", "transcribing", "player_line", "voicing_player", "npc_answer", "voicing_npc", "voicing"} <= stages
    labels = _section(CONTROLLER, "std::string ProgressIndicator(", "void RefreshHudStatus(")
    for stage in stages:
        assert f'st == "{stage}"' in labels, stage


def test_health_says_off_for_disabled_services_and_down_for_a_dead_local_model(monkeypatch) -> None:
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "enabled", False)
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "mic_enabled", False)
    monkeypatch.setitem(daemon.LLM_CONFIG, "provider", "local")
    monkeypatch.setitem(daemon.LLM_CONFIG, "local_llm_url", "http://127.0.0.1:9/v1/chat/completions")
    monkeypatch.setattr(daemon, "_LOCAL_LLM_PROCESS", None)
    health = daemon.probe_ai_health()
    assert health == {"model": "down", "voice": "off", "mic": "off"}


def test_the_health_file_is_whole_json_with_a_time_and_the_latest_background_note(tmp_path: Path) -> None:
    path = tmp_path / "Sentient" / "ai_health.json"
    daemon.post_ai_event("Ana's personality grew from your words")
    daemon.write_ai_health({"model": "ready", "voice": "starting", "mic": "off"}, path=str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == "ready" and data["voice"] == "starting"
    assert data["updated"] > 0 and data["event_id"] >= 1
    assert data["event"] == "Ana's personality grew from your words"
    assert not (tmp_path / "Sentient" / "ai_health.json.tmp").exists()


def test_the_health_monitor_starts_with_the_ai() -> None:
    body = _section(MAIN, "    report_provider_status()\n", "\n\n")
    assert 'threading.Thread(target=ai_health_worker, name="AI-Health", daemon=True).start()' in body


# --- the game side ---------------------------------------------------------------------------------------------

def test_a_progress_frame_is_read_before_the_mic_looks_for_a_transcript() -> None:
    handler = _section(CONTROLLER, "void HandleFrame(const IpcFrame& f) {", "void PollPendingWebChat()")
    progress = handler.index('if (!v["progress"].IsNull()) {')
    assert progress < handler.index('std::string said = v["transcript"].Str();')
    assert "if (!f.last) return;" in handler[progress: progress + 400]


def test_unclear_speech_is_told_and_silence_just_listens_again() -> None:
    handler = _section(CONTROLLER, "void HandleFrame(const IpcFrame& f) {", "void PollPendingWebChat()")
    assert 'if (v["reason"].Str() == "unclear") HudMessage("Didn\'t catch that - say it again.", 2.5f);' in handler


def test_every_state_has_a_named_indicator() -> None:
    status = _section(CONTROLLER, "void RefreshHudStatus(bool menuMode) {", "}  // namespace")
    for label in (
        "AI offline - waiting for Sentient to start",
        "AI model not answering - NPC replies paused",
        "Writing your line...",
        "Looking around...",
        " thinking...",
        "subtitles only",
        " is speaking",
        "Overhearing ",
        "Listening - speak",
        "Speech recognition starting...",
        "Speech recognition offline",
        "Listening in - nearby NPCs are about to talk",
        "Nearby NPCs are about to talk",
        "Nearby NPCs are gathering to talk",
        "Mic on - listening next",
        "Talking with ",
        "Listen-in on",
        "AI model loading...",
        "NPC voices warming up...",
    ):
        assert label in status, label
    assert "PollAiHealth();" in status


def test_every_indicator_icon_has_a_picture() -> None:
    used = set(re.findall(r'Indicator\("([a-z]+)"', CONTROLLER))
    assert used == {"error", "think", "talk", "wait", "listen", "mic", "hear"}
    icons = _section(PRESENTATION, "const char* StatusIconFile(", "double EstimateSeconds(")
    for name in used:
        assert f'name == "{name}"' in icons, name


def test_the_label_sits_left_of_the_corner_icon() -> None:
    tiles = _section(PRESENTATION, "void EnsureOverlayTiles(", "void SyncHudOverlay(")
    assert 'addTile(hud, nullptr, menuTile, "template_justify_right_text", 0)' in tiles
    assert "addr::kTileValueX, iconX - 8.0f" in tiles
    sync = _section(PRESENTATION, "void SyncHudOverlay(", "void SetHudSubtitle(")
    assert "StatusIconLabel(g_activeStatus)" in sync
    # hidden together with the icon
    assert sync.count("g_iconLabelTile, nullptr, addr::kTileValueVisible, 0.0f") >= 1


def test_the_health_file_is_polled_and_changes_are_told_once() -> None:
    poll = _section(CONTROLLER, "void PollAiHealth() {", "std::string ProgressIndicator(")
    assert 'Data\\\\FOSE\\\\Plugins\\\\Sentient\\\\ai_health.json' in poll
    assert "g_nextHealthPollMs = now + 2000;" in poll
    assert "h.fresh = age >= -5.0 && age <= 15.0;" in poll
    assert 'HudMessage("NPC voices ready.", 2.5f);' in poll
    assert 'HudMessage(v["event"].Str(), 3.0f);' in poll


def test_toggles_say_what_they_did() -> None:
    mic = _section(CONTROLLER, "void OnMic() {", "void OnListen() {")
    assert 'HudMessage("Mic off.", 1.5f);' in mic
    assert 'HudMessage("Mic on: listening when they finish.", 2.0f);' in mic
    listen = _section(CONTROLLER, "void OnListen() {", "void OnPlayerSpeak() {")
    assert 'HudMessage("Listen-in off.", 1.5f);' in listen
    assert 'HudMessage("Listen-in on: you will overhear nearby talk.", 2.0f);' in listen


def test_the_game_knows_when_the_ai_cannot_be_reached() -> None:
    connect = _section(IPC_CLIENT, "SOCKET Connect() {", "bool SendAll(")
    assert "g_reachable = 0;" in connect and "g_reachable = 1;" in connect
    assert "int IpcAiReachable() { return g_reachable.load(); }" in IPC_CLIENT
