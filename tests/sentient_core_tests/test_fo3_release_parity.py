"""Comprehensive Fallout 3 1.0.0 Nexus-release parity tests.

Covers all non-game-specific Sentient features plus Fallout 3-specific systems:
- gameplay.py toggles, CREATURE_SPEECH filtering, write_engine_config
- llm_client.py structured JSON fallback (json_object -> json_schema -> none) & trailing user turn guard
- name_generator.py NameBook cross-save uniqueness & canon surname/single exclusion
- prompt_generator.py build_player_spoken_prompt Fallout 3 fields & zero Morrowind leakage
- actions.py [KARMA: +/-N], [REPAIR], [HEAL], and [PARDON] drop
- lore.py Capital Wasteland TOML pack & ESM quest/location lookups
- game_assets.py Fallout - Textures.bsa v104 decode to valid PNG
- web_panel.py Pip-Boy panel.html at /, /classic, /asset/*, /api/*, POST /api/chat, POST /api/settings
- fo3_lip.py loudness_gate silence suppression & overflow-free prediction
- voice_adapter.py XTTS 503 /status retry, Whisper 500 single retry, custom VOICE_SPEED payload
- Data/Sentient.esp contains SentMeet topic & tools/check_public_release.py passes on built archive
"""
from __future__ import annotations

import http.server
import io
import json
import math
import struct
import sys
import threading
import urllib.request
import warnings
import wave
from pathlib import Path
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_aux_tool_discovery_skips_packaged_source_only_voice_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import main as fo3_main

    game_root = tmp_path / "Fallout 3"
    packaged = game_root / "tools" / "voice-clone"
    shared = tmp_path / "tools" / "voice-clone"
    packaged.mkdir(parents=True)
    shared_python = shared / "venv" / "Scripts" / "python.exe"
    shared_python.parent.mkdir(parents=True)
    (packaged / "clone_server.py").write_text("# packaged source", encoding="utf-8")
    (shared / "clone_server.py").write_text("# installed server", encoding="utf-8")
    shared_python.write_bytes(b"runtime marker")

    monkeypatch.setattr(fo3_main, "__file__", str(game_root / "main.py"))
    monkeypatch.setattr(fo3_main, "read_setting", lambda _key: "")
    monkeypatch.delenv("VOICE_CLONE_DIR", raising=False)

    found = fo3_main._find_aux_tool_dir(
        "VOICE_CLONE_DIR",
        "voice-clone",
        required_paths=("clone_server.py", "venv/Scripts/python.exe"),
    )

    assert found == str(shared)


def test_fo3_voice_server_prefers_same_voice_variant_for_missing_generic_clip(tmp_path: Path) -> None:
    import importlib.util

    server_path = ROOT / "tools" / "voice-clone" / "clone_server.py"
    spec = importlib.util.spec_from_file_location("fo3_clone_server_under_test", server_path)
    assert spec and spec.loader
    clone_server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(clone_server)

    speakers = tmp_path / "speakers"
    speakers.mkdir()
    (speakers / "fo3_cbradioconversationdc.wav").write_bytes(b"unrelated clip")
    expected = speakers / "fo3_maleadult01defaultdc.wav"
    expected.write_bytes(b"same voice family")

    engine = clone_server.VoiceEngine("cpu", speakers)
    assert engine.resolve_speaker("fo3_maleadult01default") == expected


def test_xtts_autostart_pairs_fo3_server_with_installed_shared_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from types import SimpleNamespace

    import main as fo3_main

    game_root = tmp_path / "Fallout 3"
    local_voice_source = game_root / "tools" / "voice-clone"
    shared_voice_runtime = tmp_path / "tools" / "voice-clone"
    local_voice_source.mkdir(parents=True)
    (local_voice_source / "clone_server.py").write_text("# Fallout 3 server", encoding="utf-8")
    shared_python = shared_voice_runtime / "venv" / "Scripts" / "python.exe"
    shared_python.parent.mkdir(parents=True)
    shared_python.write_bytes(b"runtime marker")
    shared_license = shared_voice_runtime / "LICENSE_ACCEPTED.txt"
    shared_license.write_text("accepted", encoding="utf-8")
    shared_speakers = shared_voice_runtime / "speakers"
    shared_speakers.mkdir()
    (shared_speakers / "fo3_maleadult01defaultdc.wav").write_bytes(b"voice clip")

    monkeypatch.setattr(fo3_main, "__file__", str(game_root / "main.py"))
    monkeypatch.setattr(fo3_main, "read_setting", lambda _key: "")
    monkeypatch.setattr(fo3_main, "_is_local_port_open", lambda _host, _port: False)
    monkeypatch.setattr(fo3_main, "LLM_CONFIG", {"provider": "cloud"})
    monkeypatch.setattr(fo3_main, "sentient_voice", SimpleNamespace(VOICE_CONFIG={"mic_enabled": False, "tts_enabled": True}))
    monkeypatch.setattr(fo3_main, "_LOCAL_AUX_PROCESSES", [])
    monkeypatch.delenv("VOICE_CLONE_DIR", raising=False)
    monkeypatch.delenv("XTTS_SPEAKERS_DIR", raising=False)

    launches: list[tuple[list[str], dict]] = []

    def fake_popen(args: list[str], **kwargs: object) -> object:
        launches.append((args, kwargs))
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    fo3_main.autostart_local_services()

    assert len(launches) == 1
    args, kwargs = launches[0]
    assert args[0] == str(shared_python)
    assert args[2] == str(local_voice_source / "clone_server.py")
    assert args[args.index("--speakers") + 1] == str(shared_speakers)
    assert args[args.index("--license-marker") + 1] == str(shared_license)
    assert kwargs["cwd"] == str(local_voice_source)

import fo3_lip
import prompt_generator
import voice_adapter as adapter
from sentient_core import actions, game_assets, gameplay, llm_client, lore, model_stream, name_generator
from sentient_core.http_local import urlopen_local
from sentient_core.web_panel import WebControlPanelServer


def test_gameplay_creatures_speed_language_and_engine_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "CREATURE_SPEECH=sentient\nVOICE_SPEED=1.3\nAI_REPLY_LANGUAGE=Spanish\nPIPBOY_THEME=green\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gameplay, "ENV_FILE", env_path)

    # Sentient creatures vs non-sentient creatures
    assert gameplay.creature_can_talk(entity_type="Creature", name="Fawkes", creature_type="Super Mutant", env_path=env_path) is True
    assert gameplay.creature_can_talk(entity_type="Creature", name="Wadsworth", creature_type="Robot", env_path=env_path) is True
    assert gameplay.creature_can_talk(entity_type="Creature", name="Harold", env_path=env_path) is True
    assert gameplay.creature_can_talk(entity_type="Creature", name="Feral Ghoul Roamer", creature_type="Feral Ghoul", env_path=env_path) is False
    assert gameplay.creature_can_talk(entity_type="Creature", name="Mole Rat", creature_type="Animal", env_path=env_path) is False

    # All mode permits every creature; none blocks creatures but still allows humans
    env_all = tmp_path / "all.env"
    env_all.write_text("CREATURE_SPEECH=all\n", encoding="utf-8")
    assert gameplay.creature_can_talk(entity_type="Creature", name="Mole Rat", creature_type="Animal", env_path=env_all) is True

    env_none = tmp_path / "none.env"
    env_none.write_text("CREATURE_SPEECH=none\n", encoding="utf-8")
    assert gameplay.creature_can_talk(entity_type="Creature", name="Super Mutant", creature_type="Super Mutant", env_path=env_none) is False
    assert gameplay.creature_can_talk(entity_type="NPC", name="Moira Brown", env_path=env_none) is True

    assert gameplay.voice_speed(env_path=env_path) == pytest.approx(1.3)
    assert gameplay.voice_language_code(env_path=env_path) == "es"
    assert "Spanish" in gameplay.language_instruction(env_path=env_path)
    assert gameplay.get("PIPBOY_THEME", env_path=env_path) == "green"

    cfg_dir = tmp_path / "config"
    written = gameplay.write_engine_config(cfg_dir, env_path=env_path)
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload["creature_speech"] == "sentient"


def test_llm_client_json_fallback_and_trailing_user_turn() -> None:
    seen_payloads: list[dict] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_payloads.append(req)
            if req.get("response_format", {}).get("type") == "json_object":
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"response_format json_object unsupported"}')
                return
            if req.get("response_format", {}).get("type") == "json_schema":
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"response_format json_schema rejected"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": "Watch the rads, wanderer."}}]}).encode())

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        text = llm_client.call_openai_compatible_api(
            base,
            "none",
            "local-model",
            "System rule",
            [
                {"role": "user", "text": "Hi"},
                {"role": "model", "text": "Hello"},
            ],
            response_mime_type="application/json",
        )
        assert text == "Watch the rads, wanderer."
        assert len(seen_payloads) == 3
        assert seen_payloads[0]["response_format"]["type"] == "json_object"
        assert seen_payloads[1]["response_format"]["type"] == "json_schema"
        assert "response_format" not in seen_payloads[2]
        # Trailing message must always be a non-empty user turn
        assert seen_payloads[-1]["messages"][-1]["role"] == "user"
        assert seen_payloads[-1]["messages"][-1]["content"] == "Continue with the requested response."
    finally:
        srv.shutdown()
        srv.server_close()


def test_namebook_cross_save_uniqueness_and_canon_exclusion() -> None:
    book = name_generator.NameBook(canon_names={"Moira Brown", "Gob"})
    assert not book.claim("0001", "Moira Brown")
    assert not book.claim("0001", "Gob")
    assert not book.claim("0001", "Rachel Brown")  # shares canon surname

    first = book.generate("000A", "save1|000A", race="caucasian", gender="male", role="Megaton Settler", append_role=False)
    second = book.generate("000B", "save2|000B", race="caucasian", gender="male", role="Megaton Settler", append_role=False)
    assert first != second
    assert first.split()[-1].casefold() != second.split()[-1].casefold()
    assert book.owner(first) == "000A"
    assert book.owner(second) == "000B"


def test_player_spoken_prompt_is_fallout3_specific() -> None:
    prompt = prompt_generator.build_player_spoken_prompt(
        player_data={
            "name": "Lone Wanderer",
            "race": "Caucasian",
            "gender": "Male",
            "level": 9,
            "karma": 320,
            "health": {"current": 140, "base": 180},
            "stats": {
                "action_points": 82,
                "radiation": 115,
                "left_arm_condition": 45,
            },
            "attributes": {"Strength": 6, "Perception": 7, "Endurance": 6, "Charisma": 5, "Intelligence": 8, "Agility": 7, "Luck": 6},
            "skills": {"Small Guns": 78, "Speech": 65, "Science": 70, "Medicine": 55, "Repair": 60},
            "perks": ["Educated", "Bloody Mess"],
            "companions": ["Dogmeat"],
            "equipped_gear": [{"name": "Armored Vault 101 Jumpsuit"}, {"name": "10mm Pistol"}],
            "inventory": [{"id": "0000000F", "name": "Bottle Cap", "count": 420}],
            "cell": "Megaton",
        },
        player_memory={"long_term_summary": "Escaped Vault 101 to find dad."},
        cell_entities=[{"name": "Lucas Simms", "distance": 120}],
        action_history=["Assisted Moira Brown with Wasteland Survival Guide"],
        quest_log=["Following in His Footsteps"],
    )
    assert "Lone Wanderer" in prompt
    assert "Good" in prompt
    assert "Bottle Caps" in prompt or "420" in prompt
    assert "Left Arm (45%)" in prompt
    assert "Dogmeat" in prompt
    assert "Educated" in prompt
    for forbidden in ("Spellsword", "Magicka", "Fatigue", "Bounty"):
        assert forbidden not in prompt


def test_fo3_karma_repair_heal_and_dropped_pardon() -> None:
    cleaned, tags = model_stream.parse_engine_action_tags(
        "I can fix that rifle and patch your leg. [KARMA: +15] [HEAL] [REPAIR] [PARDON]"
    )
    assert cleaned == "I can fix that rifle and patch your leg."
    kinds = [t["action"] for t in tags]
    assert kinds == ["karma", "heal", "repair", "pardon"]
    assert tags[0]["value"] == 15

    _, clamped_tags = model_stream.parse_engine_action_tags("[KARMA: -999]")
    assert clamped_tags[0]["value"] == -100

    kept_doc, dropped_doc = actions.validate_engine_actions(tags, speaker={"name": "Doc Church", "id": "doc_church"})
    assert [a["action"] for a in kept_doc] == ["karma", "heal"]
    assert any("repair" in reason for reason in dropped_doc)
    assert any("pardon" in reason for reason in dropped_doc)

    kept_mech, dropped_mech = actions.validate_engine_actions(tags, speaker={"name": "Moira Brown", "id": "moira_brown", "class": "Merchant"})
    assert [a["action"] for a in kept_mech] == ["karma", "repair"]
    assert any("heal" in reason for reason in dropped_mech)


def test_wasteland_lore_pack_and_bsa_assets() -> None:
    bio = lore.lookup_notable_bio("Moira Brown", root=ROOT)
    assert isinstance(bio, str) and "Craterside Supply" in bio

    snippets = lore.select_lore_snippets(
        cell="Megaton",
        speaker_name="Lucas Simms",
        prompt_text="water purifier",
        root=ROOT,
    )
    assert snippets

    kb = lore.load_wasteland_knowledge(ROOT)
    assert len(kb["quests"]) >= 250
    assert len(kb["locations"]) >= 450

    if (ROOT / "Data" / "Fallout - Textures.bsa").is_file():
        assets = game_assets.GameAssets(ROOT)
        for key in (
            "special/strength", "karma/good", "mood/happy",
            "limb/head", "limb/head_broken",
            "limb/torso", "limb/torso_broken",
            "limb/left_arm", "limb/left_arm_broken",
            "limb/right_arm", "limb/right_arm_broken",
            "limb/left_leg", "limb/left_leg_broken",
            "limb/right_leg", "limb/right_leg_broken",
        ):
            png = assets.png(key)
            assert png is not None, f"Failed to decode BSA asset {key}"
            assert png.startswith(b"\x89PNG\r\n\x1a\n")


def test_fo3_page_art_routes_serve_decoded_pngs() -> None:
    if not (ROOT / "Data" / "Fallout - Textures.bsa").is_file():
        pytest.skip("Fallout 3 texture archive is not installed")
    keys = (
        *("hero/" + key for key in ("overview", "character", "inventory", "quests", "legend", "chronicle", "people", "timelines", "world", "health", "settings", "diagnostics")),
        *("nav/" + key for key in ("overview", "character", "inventory", "quests", "legend", "chronicle", "people", "saves", "world", "health", "settings", "diagnostics")),
        *("karma/" + key for key in ("bad", "evil", "good", "neutral", "saintly")),
        *("special/" + key for key in ("strength", "perception", "endurance", "charisma", "intelligence", "agility", "luck")),
        "limb/torso", "mood/happy", "perk/Swift Learner",
    )
    server = WebControlPanelServer(root=ROOT, port=0)
    base = server.start()
    try:
        for key in keys:
            with urlopen_local(f"{base}/asset/{quote(key, safe='/')}") as response:
                assert response.status == 200, key
                assert response.headers.get_content_type() == "image/png", key
                assert response.read().startswith(b"\x89PNG\r\n\x1a\n"), key
    finally:
        server.close()


def test_every_game_art_path_in_the_panel_exists() -> None:
    """The panel hides an image that fails to load, which leaves a blank gap: the Books & holotapes shelf asked for
    items/books_medicine, a file Fallout 3 does not have (the real one is "items_skill books_medicine"), 2026-12-07."""
    if not (ROOT / "Data" / "Fallout - Textures.bsa").is_file():
        pytest.skip("Fallout 3 texture archive is not installed")
    import re
    from urllib.parse import unquote

    from sentient_core import game_assets

    html = (ROOT / "sentient_core" / "panel.html").read_text(encoding="utf-8")
    literal = re.findall(r"UI\(\s*'([^'$`]+)'\s*\)", html) + re.findall(r"'(icons/[^'$`]+)'", html)
    paths = {"textures\\interface\\" + p.replace("/", "\\") + ".dds" for p in literal if not p.endswith("_")}  # skills_<slug> is built at runtime
    paths |= {unquote(p).replace("/", "\\") for p in re.findall(r"/asset/raw/(textures/interface/[^'\")\s$`]+\.dds)", html)}
    assets = game_assets.GameAssets(ROOT)
    assert len(paths) >= 30
    missing = sorted(p for p in paths if assets._read_raw(p) is None)
    assert not missing, missing


def test_pipboy_panel_mic_only_surface_keeps_chat_api_and_gameplay_settings(tmp_path: Path) -> None:
    worlds = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / "world_1"
    worlds.mkdir(parents=True)
    (worlds / "environment.json").write_text(
        json.dumps({
            "active_cell": "Megaton",
            "player": {
                "name": "Wanderer",
                "level": 5,
                "karma": 300,
                "caps": 250,
                "perks": ["Swift Learner"],
                "companions": ["Dogmeat"],
                "limbs": {"head": 100, "left_arm": 65},
                "stats": {"action_points": 75, "radiation": 40},
                "active_quests": ["The Power of the Atom"],
                "inventory": [{"id": "0000000F", "name": "Bottle Cap", "count": 250}],
                "equipped_gear": [{"id": "00015103", "name": "10mm Pistol"}],
            },
            "nearby_entities": [
                {"id": "00000A71", "name": "Moira Brown", "type": "NPC", "entityType": "npc", "isDead": False, "distance": 120},
                {"id": "0000DEAD", "name": "Dead Raider", "type": "Dead NPC", "entityType": "npc", "isDead": True, "is_dead": True, "distance": 180},
            ],
        }),
        encoding="utf-8",
    )
    (tmp_path / "env_template.txt").write_text((ROOT / "env_template.txt").read_text(encoding="utf-8"), encoding="utf-8")

    server = WebControlPanelServer(root=tmp_path, port=0)
    base = server.start()
    try:
        html = urlopen_local(f"{base}/").read().decode("utf-8")
        assert "Pip-Boy" in html
        assert 'id="quick-chat-card"' not in html
        assert "Panel Quick-Chat typing box" not in html
        assert 'id="key-mic">F7' in html
        assert "Sentient Fallout 3 — Web Control Panel (127.0.0.1)" in html

        status = json.loads(urlopen_local(f"{base}/api/status").read().decode("utf-8"))
        assert status["text_input_enabled"] is True
        assert status["player"]["stats"]["action_points"] == 75
        assert status["player"]["stats"]["radiation"] == 40
        assert [a["name"] for a in status["nearby_actors"]] == ["Moira Brown"]

        classic = urlopen_local(f"{base}/classic").read().decode("utf-8")
        assert "Web Control Panel" in classic

        inv = json.loads(urlopen_local(f"{base}/api/inventory").read().decode("utf-8"))
        assert inv["caps"] == 250
        assert inv["equipment"][0]["name"] == "10mm Pistol"

        legend = json.loads(urlopen_local(f"{base}/api/legend").read().decode("utf-8"))
        assert legend["karma_tier"] == "Good"

        chronicle = json.loads(urlopen_local(f"{base}/api/chronicle").read().decode("utf-8"))
        assert "chronicle" in chronicle and "history" in chronicle

        lore_data = json.loads(urlopen_local(f"{base}/api/lore?q=Megaton").read().decode("utf-8"))
        assert lore_data["setting_name"]

        # POST /api/chat writes pending_chat.json atomically
        chat_req = urllib.request.Request(
            f"{base}/api/chat",
            data=json.dumps({"text": "Got any spare Stimpaks?"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        chat_res = json.loads(urlopen_local(chat_req).read().decode("utf-8"))
        assert chat_res["status"] == "queued"
        pending = json.loads((tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "pending_chat.json").read_text(encoding="utf-8"))
        assert pending["text"] == "Got any spare Stimpaks?"

        # POST /api/settings syncs gameplay.json and .env
        set_req = urllib.request.Request(
            f"{base}/api/settings",
            data=json.dumps({"CREATURE_SPEECH": "sentient", "PIPBOY_THEME": "green"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        json.loads(urlopen_local(set_req).read().decode("utf-8"))
        gp = json.loads((tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "config" / "gameplay.json").read_text(encoding="utf-8"))
        assert gp["creature_speech"] == "sentient"
        assert "PIPBOY_THEME=green" in (tmp_path / ".env").read_text(encoding="utf-8")
    finally:
        server.close()


def test_fo3_lip_loudness_gate_and_zero_overflow_warning(tmp_path: Path) -> None:
    rate = 16000
    mono = [0.4 if i < 8000 else 0.0001 for i in range(16000)]
    gate = fo3_lip.loudness_gate(mono, rate, 30)
    assert len(gate) == 30
    assert gate[2] > 0.9
    assert gate[25] < 0.05

    wav_path = tmp_path / "test_speech.wav"
    out_lip = tmp_path / "test_speech.lip"
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        samples = [int(14000 * math.sin(2.0 * math.pi * 240.0 * i / rate)) for i in range(rate)]
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        written, dur, nframes = fo3_lip.generate_lip_from_wav(
            wav_path,
            "Watch the rads, wanderer.",
            out_lip,
            game_root=ROOT,
        )
    assert written.is_file()
    assert dur == pytest.approx(1.0, abs=0.05)
    assert nframes > 0
    _, _, frames = fo3_lip.decode_lip(written.read_bytes())
    assert len(frames) == nframes
    assert not any("overflow" in str(w.message).lower() for w in caught)


def test_voice_adapter_503_500_retries_and_custom_speed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, int] = {"tts": 0, "status": 0, "stt": 0}
    seen_payloads: list[dict] = []

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x00\x00" * 1000)
    wav_bytes = buf.getvalue()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/status":
                calls["status"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "loading" if calls["status"] < 2 else "ok"}).encode())
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            if self.path == "/tts_to_audio/":
                calls["tts"] += 1
                seen_payloads.append(json.loads(body.decode("utf-8")))
                if calls["tts"] == 1:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"loading")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()
                self.wfile.write(wav_bytes)
                return
            if self.path == "/inference":
                calls["stt"] += 1
                if calls["stt"] == 1:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"busy")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"text": "What news from Rivet City?"}).encode())
                return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    created: Path | None = None
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        env_file = tmp_path / ".env"
        env_file.write_text("VOICE_SPEED=1.3\nAI_REPLY_LANGUAGE=English\n", encoding="utf-8")
        monkeypatch.setattr(gameplay, "ENV_FILE", env_file)
        adapter.init_voice_config({
            "MIC_ENABLED": "true",
            "VOICE_OUTPUT_ENABLED": "true",
            "WHISPER_SERVER_URL": base,
            "XTTS_SERVICE_URL": base,
        })
        mic_wav = tmp_path / "mic.wav"
        mic_wav.write_bytes(wav_bytes)
        assert adapter.transcribe_audio(str(mic_wav)) == "What news from Rivet City?"
        assert calls["stt"] == 2

        vfs = adapter.generate_npc_speech("Stay sharp.", race="Caucasian", gender="male", npc_name="Lucas Simms", req_id="retry_test")
        assert vfs is not None
        created = ROOT / "Data" / vfs.replace("/", "\\")
        assert created.is_file()
        assert calls["status"] >= 2
        assert calls["tts"] == 2
        assert seen_payloads[-1]["speed"] == pytest.approx(1.3)
    finally:
        if created and created.exists():
            for ext in ("", ".tmp.ogg", ".ogg", ".lip"):
                p = created.with_suffix(ext) if ext else created
                p.unlink(missing_ok=True)
        srv.shutdown()
        srv.server_close()


def test_sentient_esp_contains_sentmeet_and_nexus_gate_passes(tmp_path: Path) -> None:
    esp = (ROOT / "Data" / "Sentient.esp").read_bytes()
    assert b"SentMeet" in esp

    tools_dir = ROOT / "tools"
    if not (tools_dir / "build_public_release.py").is_file() or not (
        ROOT / "src" / "Fallout3AIChat" / "build-release" / "Fallout3AIChat.dll"
    ).is_file():
        pytest.skip("the release builder and the built plugin DLL are developer-only (not in the public repository)")
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    import build_public_release
    import check_public_release

    archive = build_public_release.build_archive(output_dir=tmp_path, root=ROOT)
    assert check_public_release.check_archive(archive) == []


def test_corpse_and_silent_creature_exclusion_in_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import game_memory
    import main

    env_file = tmp_path / ".env"
    env_file.write_text("CREATURE_SPEECH=sentient\n", encoding="utf-8")
    monkeypatch.setattr(gameplay, "ENV_FILE", env_file)
    monkeypatch.setattr(game_memory, "get_world_dir", lambda wid: str(tmp_path / wid))
    monkeypatch.setattr(main, "get_world_dir", lambda wid: str(tmp_path / wid))

    assert main._entity_is_dead({"type": "Dead NPC", "isDead": True}) is True
    assert main._entity_is_dead({"type": "NPC", "isDead": False}) is False

    heard = main.distribute_proximity_overhearing(
        "w1",
        [{"id": "dead_raider", "name": "Raider", "type": "Dead NPC", "isDead": True, "distance": 80}],
        [],
        "hello",
    )
    assert heard == 0

    with main.PREGEN_LOCK:
        saved_queue = list(main.PENDING_PREGEN_QUEUE)
        main.PENDING_PREGEN_QUEUE.clear()
    try:
        main.discover_and_queue_nearby_entities(
            "w1",
            [
                {"id": "dead_raider", "name": "Raider", "type": "Dead NPC", "isDead": True},
                {"id": "molerat1", "name": "Mole Rat", "type": "Creature", "creature_type": "Animal"},
            ],
            "Megaton",
        )
        with main.PREGEN_LOCK:
            assert main.PENDING_PREGEN_QUEUE == []
    finally:
        with main.PREGEN_LOCK:
            main.PENDING_PREGEN_QUEUE.clear()
            main.PENDING_PREGEN_QUEUE.extend(saved_queue)


def test_nexus_docs_never_point_to_the_one_click() -> None:
    # 2026-12-07, the user: the Nexus side must not link or point players to the GitHub One-Click bundle.
    # The One-Click steps live only in README_ONE_CLICK.txt, which ships in the One-Click zip alone.
    import re

    mention = re.compile(r"(?i)one[- ]click|Install Sentient\.cmd|Play Sentient\.cmd|GitHub Releases|github\.com/Booska9185")
    for doc in (ROOT / "README_NEXUS.txt", ROOT / "RELEASE_NOTES.txt"):
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            assert not mention.search(line), f"{doc.name}:{lineno}: {line}"
    page = ROOT / "release" / "Sentient DC" / "Sentient DC - Nexus page.txt"
    if page.is_file():
        text = page.read_text(encoding="utf-8")
        assert "github.com/Booska9185" not in text and "Install Sentient.cmd" not in text
