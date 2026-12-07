from __future__ import annotations

import http.server
import importlib.util
import json
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

import voice_adapter as adapter

ROOT = Path(__file__).resolve().parents[2]
VOICE_LIBRARY_PATH = Path(__file__).resolve().parents[2] / "tools" / "voice-clone" / "voice_library.py"


class _MockVoiceHandler(http.server.BaseHTTPRequestHandler):
    seen_paths: list[str] = []
    seen_bodies: list[bytes] = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length)
        self.__class__.seen_paths.append(self.path)
        self.__class__.seen_bodies.append(body)
        if self.path == "/inference":
            payload = json.dumps({"text": "  Hello   Fargoth!  "}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/tts_to_audio/":
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.end_headers()
            self.wfile.write(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


def test_mic_and_tts_switches_are_independent() -> None:
    adapter.init_voice_config({"MIC_ENABLED": "true", "VOICE_OUTPUT_ENABLED": "false"})

    assert adapter.VOICE_CONFIG["mic_enabled"] is True
    assert adapter.VOICE_CONFIG["tts_enabled"] is False
    assert adapter.VOICE_CONFIG["enabled"] is False
    assert adapter.generate_npc_speech("Hello", race="bosmer", gender="male", npc_name="Fargoth") is None


def test_fallout3_speaker_mapping_uses_each_npcs_own_voice_type() -> None:
    assert adapter.resolve_fallout3_speaker("African American", "male", npc_name="Three Dog") == "fo3_maleuniquethreedog"
    assert adapter.resolve_fallout3_speaker("Caucasian", "female", npc_name="Moira Brown") == "fo3_femaleuniquemoira"
    assert adapter.resolve_fallout3_speaker("Caucasian", "male", voice_type="00019FE1") == "fo3_maleuniquethreedog"
    assert adapter.resolve_fallout3_speaker("Caucasian", "male", npc_name="Earl Hendricks (Raider)") == "fo3_malegroupraider"
    assert adapter.resolve_fallout3_speaker("Ghoul", "female", npc_name="Some Ghoul") == "fo3_femalegenericghoul"
    assert not hasattr(adapter, "resolve_morrowind_speaker")


def test_generic_npc_voice_respects_gender_and_forwards_voice_type() -> None:
    assert adapter.resolve_fallout3_speaker("Caucasian", "male", npc_name="Earl Hendricks (Megaton Settler)") == "fo3_maleadult01default"
    assert adapter.resolve_fallout3_speaker("Caucasian", "female", npc_name="Dottie Kowalski (Megaton Settler)") == "fo3_femaleadult01default"
    assert adapter.resolve_fallout3_speaker("Caucasian", "male", npc_name="Wastelander") == "fo3_maleadult01default"
    assert adapter.resolve_fallout3_speaker("Caucasian", "female", npc_name="Rivet City Security") == "fo3_femaleadult01default"
    assert adapter.resolve_fallout3_speaker("Caucasian", "female", npc_name="Slaver") == "fo3_femaleadult01default"
    assert adapter.resolve_fallout3_speaker("Caucasian", "female", npc_name="Scavenger") == "fo3_femaleadult01default"

    seen: dict[str, object] = {}
    orig_post = adapter._post_xtts
    orig_enabled = adapter.VOICE_CONFIG.get("tts_enabled")
    adapter.VOICE_CONFIG["tts_enabled"] = True
    try:
        def _fake_post(text: str, speaker_wav: str, req_id: str) -> str:
            seen["speaker_wav"] = speaker_wav
            return "Sound/sentient_voice/generated/voice_slot_00.wav"

        adapter._post_xtts = _fake_post
        out = adapter.generate_npc_speech(
            "Testing.",
            race="Caucasian",
            gender="male",
            npc_name="Generic Guard",
            voice_type="00019FE1",
            npc_id="00015690",
        )
        assert out == "Sound/sentient_voice/generated/voice_slot_00.wav"
        assert seen["speaker_wav"] == "fo3_maleuniquethreedog"
    finally:
        adapter._post_xtts = orig_post
        adapter.VOICE_CONFIG["tts_enabled"] = orig_enabled


def test_fo3_lip_roundtrip_and_vanilla_bsa_decode() -> None:
    import struct
    import zlib
    import fo3_lip

    frames = [[0.0] * fo3_lip.LIP_TRACKS for _ in range(12)]
    frames[2][fo3_lip.VISEME_AAH] = 0.85
    frames[3][fo3_lip.VISEME_BMP] = 0.7
    blob = fo3_lip.encode_lip(frames)
    ver, soff, decoded = fo3_lip.decode_lip(blob)
    assert ver == 1 and soff == 0 and len(decoded) == 12
    assert abs(decoded[2][fo3_lip.VISEME_AAH] - 0.85) < 1e-4

    bsa_path = ROOT / "Data" / "Fallout - Voices.bsa"
    if bsa_path.is_file():
        with bsa_path.open("rb") as bsa:
            _magic, _ver, _foff, aflags, fcnt, cnt, _tfnl, tfnl, _ffl = struct.unpack("<4s8I", bsa.read(36))
            folders = [struct.unpack("<QII", bsa.read(16)) for _ in range(fcnt)]
            recs = []
            for _h, n, _o in folders:
                if aflags & 0x1:
                    bsa.read(bsa.read(1)[0])
                for _ in range(n):
                    recs.append(struct.unpack("<QII", bsa.read(16)))
            names = bsa.read(tfnl).split(b"\x00")[:cnt]
            checked = 0
            for idx, raw_n in enumerate(names):
                if raw_n.decode("latin-1", "replace").endswith(".lip"):
                    _fh, sz, doff = recs[idx]
                    comp = bool(sz & 0x40000000) ^ bool(aflags & 0x4)
                    bsa.seek(doff)
                    raw = bsa.read(sz & 0x3FFFFFFF)
                    if comp:
                        raw = zlib.decompress(raw[4:])
                    v, _so, fr = fo3_lip.decode_lip(raw)
                    assert v == 1 and len(fr) >= 1
                    checked += 1
                    if checked >= 10:
                        break
            assert checked == 10


def test_creature_and_modded_speaker_routing_and_tts_prosody() -> None:
    # Robots, super mutants and feral ghouls (vanilla & modded names)
    assert adapter.resolve_fallout3_speaker("creature", "creature", npc_name="Protectron") == "fo3_robotprotectron"
    assert adapter.resolve_fallout3_speaker("creature", "creature", npc_name="Mister Gutsy") == "fo3_robotmistergutsy"
    assert adapter.resolve_fallout3_speaker("creature", "creature", npc_name="Liberty Prime") == "fo3_robotlibertyprime"
    assert adapter.resolve_fallout3_speaker("creature", "creature", npc_name="Super Mutant Brute") == "fo3_creaturesupermutant"
    assert adapter.resolve_fallout3_speaker("creature", "creature", npc_name="Feral Ghoul Roamer") == "fo3_malegenericghoul"
    # Voice types without recorded lines fall back to the nearest real voice
    assert adapter.resolve_fallout3_speaker(voice_type="FemaleOld02") == "fo3_femaleold01"
    assert adapter.resolve_fallout3_speaker(voice_type="MaleUniqueNobodyRecorded") == "fo3_maleadult01default"
    # Prosody text preparation preserves clean sentences verbatim and turns spaced dashes into pause commas
    assert adapter._prepare_tts_prosody_text("Wealth beyond measure.") == "Wealth beyond measure."
    assert adapter._prepare_tts_prosody_text("Wait — don't step near that Mole-Rat!") == "Wait, don't step near that Mole-Rat!"
    assert adapter._prepare_tts_prosody_text("Hah!! Are you serious?!") == "Hah! Are you serious?"


def test_whisper_server_and_xtts_use_correct_routes_even_with_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    _MockVoiceHandler.seen_paths = []
    _MockVoiceHandler.seen_bodies = []

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockVoiceHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    created_wav: Path | None = None
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        adapter.init_voice_config({
            "MIC_ENABLED": "true",
            "VOICE_OUTPUT_ENABLED": "true",
            "WHISPER_SERVER_URL": base,
            "XTTS_SERVICE_URL": base,
        })
        sample_wav = tmp_path / "mic.wav"
        sample_wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

        transcript = adapter.transcribe_audio(str(sample_wav))
        assert transcript == "Hello Fargoth!"
        assert b'name="file"' in _MockVoiceHandler.seen_bodies[0]

        vfs_path = adapter.generate_npc_speech(
            "Wealth beyond measure.",
            race="Caucasian",
            gender="female",
            npc_name="Moira Brown",
            req_id="test_moira",
        )
        assert vfs_path is not None
        assert vfs_path.startswith("Sound/sentient_voice/generated/")
        created_wav = ROOT / "Data" / vfs_path.replace("/", "\\")
        assert created_wav.is_file()

        tts_req = json.loads(_MockVoiceHandler.seen_bodies[1].decode("utf-8"))
        assert tts_req == {
            "text": "Wealth beyond measure.",
            "speaker_wav": "fo3_femaleuniquemoira",
            "language": "en",
        }
        assert _MockVoiceHandler.seen_paths == ["/inference", "/tts_to_audio/"]
    finally:
        server.shutdown()
        if created_wav is not None and created_wav.exists():
            created_wav.unlink()


def test_shared_voice_library_resolves_fallout3_and_fo4_without_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    if not VOICE_LIBRARY_PATH.is_file():
        pytest.skip("shared voice_library.py is not installed")
    # Resolution logic does not need audio libraries; stub them so a broken numpy build cannot break the test.
    for mod_name in ("numpy", "soundfile"):
        monkeypatch.setitem(sys.modules, mod_name, types.ModuleType(mod_name))
    spec = importlib.util.spec_from_file_location("shared_voice_library_test", VOICE_LIBRARY_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "shared_voice_library_test", module)
    spec.loader.exec_module(module)

    voices_bsa = ROOT / "Data" / "Fallout - Voices.bsa"
    if voices_bsa.is_file():
        fo3 = {vt for vt, *_rest in module._scan_fo3_bsa(str(voices_bsa))}
        assert "fo3_maleuniquethreedog" in fo3 and "fo3_robotprotectron" in fo3 and len(fo3) > 50

    fake_index = {
        "npcmpaladindanse": [{"loose": "danse.fuz", "unpacked": 1000, "name": "danse.fuz"}],
        "fo3_maleuniquethreedog": [{"ob_bsa": "v.bsa", "offset": 0, "unpacked": 40_000, "compressed": False,
                                    "name": "sound\\voice\\fallout3.esm\\maleuniquethreedog\\a_b_000657cc_1.ogg", "ext": "ogg"}],
        "mw_dunmer_m": [{"loose_audio": "d/m/Hlo_DM001.mp3", "unpacked": 25_000, "name": "morrowind\\d\\m\\Hlo_DM001.mp3"}],
    }
    monkeypatch.setattr(module, "build_index", lambda force=False: fake_index)
    monkeypatch.setattr(module, "_parse_csv", lambda index=None: ({"danse": "npcmpaladindanse"}, {}))

    assert module.resolve("danse") == "npcmpaladindanse"
    assert module.resolve("fo3_maleuniquethreedog") == "fo3_maleuniquethreedog"
    assert module.resolve("mw_dunmer_m") == "mw_dunmer_m"
    assert module.resolve("fo3_nobody") is None

    venv_py = VOICE_LIBRARY_PATH.parent / "venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        probe = (
            f"import sys; sys.path.insert(0, {str(VOICE_LIBRARY_PATH.parent)!r}); "
            "import voice_library as vl; "
            "vl.build_index = lambda force=False: {'npcmpaladindanse': [], 'fo3_maleuniquethreedog': []}; "
            "vl._parse_csv = lambda index=None: ({'danse': 'npcmpaladindanse'}, {}); "
            "assert vl.resolve('danse') == 'npcmpaladindanse'; "
            "assert vl.resolve('fo3_maleuniquethreedog') == 'fo3_maleuniquethreedog'; "
            "print('VENV_OK')"
        )
        res = subprocess.run([str(venv_py), "-B", "-c", probe], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip().splitlines()[-1] == "VENV_OK"
