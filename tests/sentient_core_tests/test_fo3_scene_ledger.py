"""Fallout 3, 2026-12-07. The player walked from Megaton into the Brass Lantern while a Megaton scene was being
written. The game dropped the scene, but the AI was never told: it finished writing it (50 s) and saved it to six
memories and the feed. A scene is now recorded only with the lines the game reports it played, and the AI stops
writing a scene the game dropped. Also: 7 bios asked for in a 700-token reply were cut off and all lost."""
from __future__ import annotations

import json
import re
from pathlib import Path

import game_ipc
import game_memory
import main as daemon
from sentient_core.model_stream import StreamStopped
from sentient_core.scene_ledger import SceneLedger

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "src" / "Fallout3AIChat"

LINES = [
    {"speaker": "Jericho", "text": "Trading with those gate-scum is begging for trouble."},
    {"speaker": "Jack Pickett", "text": "We can't live on scraps forever."},
    {"speaker": "Jericho", "text": "You're selling out our safety for a few extra caps!"},
]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _ledger(clock: Clock | None = None, logs: list | None = None) -> SceneLedger:
    return SceneLedger(clock=clock or Clock(), log=logs.append if logs is not None else (lambda _m: None), sweep_interval=None)


def _keys(scene_key: str, *indexes: int) -> list[str]:
    return [SceneLedger.line_key(scene_key, i) for i in indexes]


# ---------------------------------------------------------------- the ledger

def test_a_fully_played_scene_is_recorded_once() -> None:
    ledger, recorded = _ledger(), []
    key = ledger.open("fose_27")
    ledger.finish(key, LINES, recorded.append)
    assert recorded == []  # written, not yet played
    ledger.report(played=_keys(key, 0, 1, 2))
    assert recorded == [LINES]
    ledger.report(played=_keys(key, 0))
    assert len(recorded) == 1 and ledger.pending() == 0


def test_a_scene_the_game_dropped_is_never_recorded() -> None:
    clock, logs, recorded = Clock(), [], []
    ledger = _ledger(clock, logs)
    key = ledger.open("fose_11")
    ledger.cancel("fose_11")  # the player walked through a door while the scene was being written
    assert ledger.request_cancelled("fose_11")
    ledger.finish(key, LINES, recorded.append)
    clock.now += 11
    ledger.sweep()
    assert recorded == [] and ledger.pending() == 0
    assert any("0 of 3" in m and "not recorded" in m for m in logs)


def test_only_the_lines_heard_are_recorded() -> None:
    ledger, recorded = _ledger(), []
    key = ledger.open("fose_30")
    ledger.finish(key, LINES, recorded.append)
    ledger.report(played=_keys(key, 0, 1))
    assert recorded == []  # the third line is still waiting in the game
    ledger.report(dropped=_keys(key, 2))  # the conversation ended: the game stopped the rest
    assert recorded == [LINES[:2]]


def test_a_line_the_game_never_reports_ends_the_wait_after_a_timeout() -> None:
    clock, recorded = Clock(), []
    ledger = _ledger(clock)
    key = ledger.open("fose_31")
    ledger.finish(key, LINES, recorded.append)
    ledger.report(played=_keys(key, 0))
    clock.now += 239
    ledger.sweep()
    assert recorded == []
    clock.now += 2
    ledger.sweep()
    assert recorded == [LINES[:1]]


def test_after_a_cancel_the_lines_already_played_still_count() -> None:
    clock, recorded = Clock(), []
    ledger = _ledger(clock)
    key = ledger.open("fose_32")
    ledger.emitted(key, 0, LINES[0])
    ledger.report(played=_keys(key, 0))  # a streamed line played while the rest was being written
    ledger.cancel("fose_32")
    ledger.finish(key, LINES[:2], recorded.append)  # the AI stopped after two lines
    assert recorded == []
    clock.now += 10
    ledger.sweep()
    assert recorded == [LINES[:1]]


def test_a_cancel_before_the_scene_opens_is_kept_and_bad_reports_are_ignored() -> None:
    ledger = _ledger()
    ledger.cancel("fose_40")
    assert ledger.request_cancelled("fose_40") and not ledger.request_cancelled("fose_41")
    ledger.report(played=["", None, "nonsense", "fose_1~deadbeef/x", "gone~00000000/0"], dropped=[7])
    assert ledger.pending() == 0


# --- "If I walk away a conversation shouldn't stop" (2026-12-07): a line said out of the player's earshot ---------------

def test_a_line_said_out_of_earshot_is_recorded_as_unheard() -> None:
    ledger, recorded = _ledger(), []
    key = ledger.open("scene_50")
    ledger.finish(key, LINES, recorded.append)
    ledger.report(played=_keys(key, 0), unheard=_keys(key, 1, 2))  # the player walked away after the first line
    assert recorded == [[LINES[0], dict(LINES[1], unheard=True), dict(LINES[2], unheard=True)]]


def test_a_scene_said_wholly_out_of_earshot_is_still_recorded_and_a_heard_report_wins() -> None:
    ledger, recorded = _ledger(), []
    key = ledger.open("scene_51")
    ledger.finish(key, LINES, recorded.append)
    ledger.report(unheard=_keys(key, 0))
    ledger.report(played=_keys(key, 0), dropped=_keys(key, 2), unheard=_keys(key, 1))
    assert recorded == [[LINES[0], dict(LINES[1], unheard=True)]]


# ---------------------------------------------------------------- the daemon

def _isolate(tmp_path: Path, monkeypatch) -> list[str]:
    worlds_root = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)
    world_dir = lambda world_id: str(worlds_root / str(world_id or "default"))
    monkeypatch.setattr(daemon, "get_world_dir", world_dir)
    monkeypatch.setattr(game_memory, "get_world_dir", world_dir)
    monkeypatch.setattr(daemon, "check_and_import_game_database", lambda _world_id: None)
    monkeypatch.setattr(daemon, "check_and_import_custom_lore", lambda _world_id: None)
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "enabled", False)
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "tts_enabled", False)
    monkeypatch.setitem(daemon.LLM_CONFIG, "provider", "local")
    monkeypatch.setattr(daemon, "call_gemini_single_prompt", lambda *_a, **_k: "")  # DM casting falls back to rules
    monkeypatch.setattr(daemon, "SCENE_LEDGER", SceneLedger(sweep_interval=None))
    feed: list[str] = []
    monkeypatch.setattr(daemon.console, "feed", lambda text, *_a, **_k: feed.append(str(text)))
    return feed


JERICHO = {"id": "00016F8F", "refId": "00016F90", "instance_id": "00016F90", "name": "Jericho", "race": "Caucasian",
           "gender": "male", "class": "Mercenary", "type": "NPC", "distance_to_player": 600, "distance": 600,
           "los_to_player": False, "detected_player": False}
JACK = {"id": "FF0015A2", "refId": "000208F7", "instance_id": "000208F7", "name": "Megaton Settler", "race": "Caucasian",
        "gender": "male", "class": "Settler", "type": "NPC", "distance_to_player": 650, "distance": 650,
        "los_to_player": False, "detected_player": False}
JENNY = {"id": "00003B53", "refId": "00003B53", "instance_id": "00003B53", "name": "Jenny Stahl", "race": "Caucasian",
         "gender": "female", "class": "Settler", "type": "NPC", "distance": 300}


def _scene_request(request_id: str, *, acks: bool = True) -> dict:
    request = {
        "command": "listen_to_conversation", "request_id": request_id, "engine": "fose", "world_id": "world_scene",
        "player_name": "Wanderer", "active_cell": "Megaton", "weather": "Clear", "game_time": "9:00 AM",
        "participants": [dict(JERICHO), dict(JACK)], "candidate_groups": [[dict(JERICHO), dict(JACK)]],
        "scene_round": 0, "is_continue": False, "previous_participants": [],
        "player_data": {"name": "Wanderer", "race": "Caucasian", "gender": "Male"},
        "nearby_entities": [dict(JERICHO), dict(JACK), dict(JENNY)],
    }
    if acks:
        request["line_acks"] = True
    return request


def _fake_model(script: list[str], stop_after: int | None = None):
    def call(*_a, should_stop=None, on_line=None, **_k):
        for i, line in enumerate(script):
            if stop_after is not None and i == stop_after and should_stop is not None and should_stop():
                raise StreamStopped()
            if on_line is not None:
                on_line(line)
        return "\n".join(script)
    return call


def _script(participants: list[dict]) -> list[str]:
    names = [p.get("name") for p in participants]
    return [f"{names[0]}: Trading with those gate-scum is begging for trouble.",
            f"{names[1]}: We can't live on scraps forever.",
            f"{names[0]}: You're selling out our safety for a few extra caps!"]


def _memory_text(world_id: str) -> str:
    db = game_memory.open_db(world_id)
    try:
        return "\n".join(str(row[0]) for row in db.execute("SELECT short_term FROM character_memory WHERE world_id = ?", (world_id,)))
    finally:
        db.close()


def _streamed(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    def sink(index, speaker, text, audio_file=None, audio_duration=None, speaker_id=None, line_key=None):
        sent.append({"index": index, "speaker": speaker, "text": text, "line_key": line_key})

    game_ipc.set_stream_sink(sink)
    return sent


def _resolved_cast(world_id: str) -> list[dict]:
    return [daemon._resolve_actor_dict(world_id, dict(p)) for p in (JERICHO, JACK)]


def test_the_scene_is_recorded_only_with_the_lines_the_game_played(tmp_path: Path, monkeypatch) -> None:
    feed = _isolate(tmp_path, monkeypatch)
    world_id = "world_scene"
    monkeypatch.setattr(daemon, "call_gemini_api", _fake_model(_script(_resolved_cast(world_id))))
    sent = _streamed(monkeypatch)
    try:
        response = json.loads(daemon.handle_listen_to_conversation("", "model", world_id, _scene_request("fose_60")))
    finally:
        game_ipc.set_stream_sink(None)

    assert response["status"] == "ok"
    keys = [item["line_key"] for item in sent]
    assert len(keys) == 3 and all(keys) and len(set(keys)) == 3
    assert "gate-scum" not in _memory_text(world_id) and not any("gate-scum" in f for f in feed)

    daemon.SCENE_LEDGER.report(played=keys[:2])
    assert "gate-scum" not in _memory_text(world_id)  # the third line is still waiting in the game
    daemon.SCENE_LEDGER.report(dropped=keys[2:])

    memories = _memory_text(world_id)
    assert "gate-scum" in memories and "scraps forever" in memories
    assert "selling out our safety" not in memories and not any("selling out" in f for f in feed)
    assert any("gate-scum" in f for f in feed)
    assert "selling out" not in json.dumps(daemon.load_memory(world_id, "Listen_Session"))


def test_a_scene_dropped_at_a_door_stops_and_reaches_no_memory_or_feed(tmp_path: Path, monkeypatch) -> None:
    feed = _isolate(tmp_path, monkeypatch)
    world_id = "world_scene"
    script = _script(_resolved_cast(world_id))
    model = _fake_model(script, stop_after=1)

    def model_with_door(*args, **kwargs):
        # The player walks into the Brass Lantern after the first line was written: the game cancels the request.
        on_line = kwargs.get("on_line")

        def line_then_door(text):
            on_line(text)
            daemon._process_request_impl("", "model", json.dumps({"command": "scene_cancelled", "cancel_request_id": "fose_11"}))

        kwargs["on_line"] = line_then_door
        return model(*args, **kwargs)

    monkeypatch.setattr(daemon, "call_gemini_api", model_with_door)
    sent = _streamed(monkeypatch)
    try:
        response = json.loads(daemon.handle_listen_to_conversation("", "model", world_id, _scene_request("fose_11")))
    finally:
        game_ipc.set_stream_sink(None)

    assert response == {"status": "skipped", "reason": "dropped_by_game"}
    assert len(sent) == 1  # it stopped writing at the door
    daemon.SCENE_LEDGER._clock = lambda: 10**9  # the game never played the line it got
    daemon.SCENE_LEDGER.sweep()
    assert "gate-scum" not in _memory_text(world_id)
    assert not any("gate-scum" in f or "Overheard" in f for f in feed)
    assert daemon.SCENE_LEDGER.pending() == 0


def test_without_line_reports_an_older_plugin_still_records_at_once(tmp_path: Path, monkeypatch) -> None:
    _isolate(tmp_path, monkeypatch)
    world_id = "world_scene"
    monkeypatch.setattr(daemon, "call_gemini_api", _fake_model(_script(_resolved_cast(world_id))))
    response = json.loads(daemon.handle_listen_to_conversation("", "model", world_id, _scene_request("fose_61", acks=False)))
    assert response["status"] == "ok"
    assert all("line_key" not in line for line in response.get("lines") or [])
    assert "gate-scum" in _memory_text(world_id)


def test_the_reports_are_background_traffic_not_a_conversation() -> None:
    before = daemon.background_should_wait()
    out = daemon.process_request("", "model", json.dumps({"command": "scene_lines", "played": [], "dropped": []}))
    assert json.loads(out)["status"] == "ok"
    assert daemon.background_should_wait() == before
    assert daemon.ingest_live_payload(json.dumps({"command": "scene_lines", "played": []}), "fose") is None


def test_a_streamed_frame_carries_the_line_key() -> None:
    class Conn:
        def __init__(self) -> None:
            self.out = b""

        def settimeout(self, _t) -> None:
            pass

        def recv(self, n: int) -> bytes:
            data, self.pending = self.pending[:n], self.pending[n:]
            return data

        def sendall(self, data: bytes) -> None:
            self.out += data

        def close(self) -> None:
            pass

    payload = json.dumps({"command": "listen_to_conversation", "request_id": "fose_70"}).encode()
    conn = Conn()
    conn.pending = f"{len(payload)}\n".encode() + payload

    def handler(_key, _model, _payload):
        game_ipc.emit_stream_sentence(0, "Jericho", "Gate-scum.", line_key="fose_70~abc/0")
        return json.dumps({"status": "ok"})

    saved = (game_ipc._should_shutdown, game_ipc._request_handler, game_ipc._extract_json, game_ipc._ingest_payload)
    game_ipc.configure([False], handler, lambda text: json.loads(text))
    try:
        game_ipc.handle_socket_connection(conn, ("127.0.0.1", 0), "", "model")
    finally:
        game_ipc._should_shutdown, game_ipc._request_handler, game_ipc._extract_json, game_ipc._ingest_payload = saved
    frames = [json.loads(chunk) for chunk in re.split(rb"\d+\n", conn.out) if chunk.strip()]
    assert frames[0]["sentence"]["line_key"] == "fose_70~abc/0"


# ---------------------------------------------------------------- bios

def test_a_cut_off_bio_reply_keeps_the_whole_bios_before_the_cut() -> None:
    reply = ('```json\n[{"id": "A", "personality_summary": "Gruff.", "long_term_goals": "Guard."},\n'
             ' {"id": "B", "personality_summary": "Kind.", "long_term_goals": "Trade."},\n {"id": "C", "personality_sum')
    assert daemon.extract_json_from_text(reply) is None
    assert [o["id"] for o in daemon._complete_json_objects(reply)] == ["A", "B"]
    assert daemon._complete_json_objects("no json") == []


def test_the_reply_has_room_for_every_bio_in_the_batch() -> None:
    assert daemon.PREGEN_BATCH_SIZE <= 5
    assert daemon._pregen_token_budget(7) >= 7 * 140  # 700 tokens for 7 bios was the failure
    assert daemon._pregen_token_budget(daemon.PREGEN_BATCH_SIZE) >= daemon.PREGEN_BATCH_SIZE * 140


def test_a_bio_that_keeps_failing_waits_before_it_is_asked_again(monkeypatch) -> None:
    monkeypatch.setattr(daemon, "PREGEN_RETRY_AFTER", {})
    monkeypatch.setattr(daemon, "PREGEN_FAILURES", {})
    monkeypatch.setattr(daemon, "KNOWN_INITIALIZED_NPCS", {("w", "saved")})
    clock = [500.0]
    monkeypatch.setattr(daemon.time, "monotonic", lambda: clock[0])
    daemon._note_pregen_results("w", [{"id": "Saved"}, {"id": "Failed"}])
    assert ("w", "saved") not in daemon.PREGEN_RETRY_AFTER
    assert daemon.PREGEN_RETRY_AFTER[("w", "failed")] == 560.0
    daemon._note_pregen_results("w", [{"id": "Failed"}])
    assert daemon.PREGEN_RETRY_AFTER[("w", "failed")] == 620.0


# ---------------------------------------------------------------- the plugin

def test_the_plugin_reports_lines_and_dropped_scenes() -> None:
    controller = (PLUGIN / "controller.cpp").read_text(encoding="utf-8")
    presentation = (PLUGIN / "presentation.cpp").read_text(encoding="utf-8")
    assert '",\\"line_acks\\":true"' in controller
    assert controller.count("IpcCancel();") == 1  # every cancel goes through CancelActive, which tells the AI
    assert "if (IsSceneKind(g_pending)) SendSceneCancelled(g_requestKey);" in controller
    cell = controller[controller.index("void OnCellChanged() {"):]
    assert 'AbandonWorldTalk("the player left");' in cell[: cell.index("\n}\n")]  # a door still leaves the scene
    assert "line.lineKey = s[\"line_key\"].Str();" in controller
    assert controller.count('one.fields["line_key"] = v["line_key"];') == 2
    frame = controller[controller.index("void ControllerFrame() {"):]
    assert frame.index("WorldEventsPollCell(menu);") < frame.index("while (IpcPoll(f)) HandleFrame(f);") < frame.index("PresentationTick();")
    assert "ReportLine(s, fate);" in presentation
    assert "for (const Line& queued : g_lines) ReportLine(queued.spec, LineFate::Dropped);" in presentation


def test_the_people_in_a_scene_remember_all_of_it_the_player_only_what_they_heard(tmp_path: Path, monkeypatch) -> None:
    feed = _isolate(tmp_path, monkeypatch)
    player_memory: list[str] = []
    monkeypatch.setattr(daemon, "save_player_dialogue_memory", lambda _w, _n, _r, text: player_memory.append(text))
    world_id = "world_scene"
    cast = _resolved_cast(world_id)
    monkeypatch.setattr(daemon, "call_gemini_api", _fake_model(_script(cast)))
    sent = _streamed(monkeypatch)
    try:
        response = json.loads(daemon.handle_listen_to_conversation("", "model", world_id, _scene_request("fose_62")))
    finally:
        game_ipc.set_stream_sink(None)
    assert response["status"] == "ok"
    keys = [item["line_key"] for item in sent]
    daemon.SCENE_LEDGER.report(played=keys[:1], unheard=keys[1:])  # the player walked away after the first line

    for person in cast:
        remembered = json.dumps(daemon.load_memory(world_id, person["id"]))
        assert "gate-scum" in remembered and "scraps forever" in remembered and "selling out" in remembered
    assert "selling out" in json.dumps(daemon.load_memory(world_id, "Listen_Session"))  # the next round goes on from it
    assert len(player_memory) == 1 and "gate-scum" in player_memory[0]
    assert "scraps forever" not in player_memory[0] and "selling out" not in player_memory[0]
    assert any("gate-scum" in f for f in feed)
    assert not any("scraps forever" in f or "selling out" in f for f in feed)
