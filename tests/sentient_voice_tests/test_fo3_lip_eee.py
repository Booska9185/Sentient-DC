"""E mouth-shape fix: vanilla meshes name the morph "Ee" but the engine loads "Eee", so .lip channel 5 is dead."""

from __future__ import annotations

import importlib.util
import math
import struct
import wave
from pathlib import Path

import pytest

import fo3_lip

ROOT = Path(__file__).resolve().parents[2]
MESHES_BSA = ROOT / "Data" / "Fallout - Meshes.bsa"


def _frame(channels: dict[int, float]) -> list[float]:
    row = [0.0] * fo3_lip.LIP_TRACKS
    for idx, value in channels.items():
        row[idx] = value
    return row


def test_remap_moves_eee_onto_working_shapes() -> None:
    row = _frame({fo3_lip.VISEME_EEE: 1.0, fo3_lip.TRACK_BLINK_L: 0.7})
    (out,) = fo3_lip.remap_unsupported_shapes([row])
    assert out[fo3_lip.VISEME_EEE] == 0.0
    for ch, k in fo3_lip.EEE_SUBSTITUTE:
        assert out[ch] == pytest.approx(k)
    assert out[fo3_lip.TRACK_BLINK_L] == pytest.approx(0.7)  # non-mouth tracks untouched
    assert row[fo3_lip.VISEME_EEE] == 1.0  # input not mutated


def test_remap_adds_to_existing_weight_and_clamps() -> None:
    row = _frame({fo3_lip.VISEME_EEE: 1.4, fo3_lip.VISEME_EH: 1.2})
    (out,) = fo3_lip.remap_unsupported_shapes([tuple(row)])  # decode_lip yields tuples
    assert out[fo3_lip.VISEME_EH] == pytest.approx(fo3_lip.NEURAL_MAX_WEIGHT)
    assert out[fo3_lip.VISEME_AAH] == pytest.approx(1.4 * dict(fo3_lip.EEE_SUBSTITUTE)[fo3_lip.VISEME_AAH])


def _tone_wav(path: Path, seconds: float = 1.5, rate: int = 16000) -> None:
    n = int(seconds * rate)
    samples = [int(9000 * math.sin(2 * math.pi * 180 * i / rate) * (0.6 + 0.4 * math.sin(2 * math.pi * 3 * i / rate))) for i in range(n)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack(f"<{n}h", *samples))


def test_generated_lip_never_uses_dead_eee_channel(tmp_path: Path) -> None:
    wav = tmp_path / "line.wav"
    _tone_wav(wav)
    text = "We see three green trees, eh? Keep the seeds."

    fo3_lip.generate_lip_from_wav(wav, text, tmp_path / "raw.lip", use_neural=False, fix_eee=False)
    _, _, raw = fo3_lip.decode_lip((tmp_path / "raw.lip").read_bytes())
    assert max(f[fo3_lip.VISEME_EEE] for f in raw) > 0.1  # the generator does want an E here

    fo3_lip.generate_lip_from_wav(wav, text, tmp_path / "fixed.lip", use_neural=False)
    _, _, fixed = fo3_lip.decode_lip((tmp_path / "fixed.lip").read_bytes())
    assert len(fixed) == len(raw)
    assert all(f[fo3_lip.VISEME_EEE] == 0.0 for f in fixed)
    assert sum(f[fo3_lip.VISEME_EH] for f in fixed) > sum(f[fo3_lip.VISEME_EH] for f in raw)


def test_backend_keeps_e_channel_only_when_plugin_fixed_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import voice_adapter

    log = tmp_path / "Fallout3AIChat.log"
    mo2_log = tmp_path / "overwrite" / "Fallout3AIChat.log"
    monkeypatch.setattr(voice_adapter, "_PLUGIN_LOGS", (log, mo2_log))
    monkeypatch.setattr(voice_adapter, "_STARTED_AT", 0.0)
    assert voice_adapter._engine_loads_ee() is False  # no log: keep the remap

    mo2_log.parent.mkdir()
    mo2_log.write_text("Fallout3AIChat loading\nFaceGen E morph fixed\n", encoding="utf-8")
    assert voice_adapter._engine_loads_ee() is True  # found in MO2's overwrite folder
    mo2_log.unlink()

    log.write_text("10:00:00.000 Fallout3AIChat loading (FOSE 01010040, runtime 01070030)\n"
                   "10:00:00.001 FaceGen E morph fixed: engine now loads the meshes' \"Ee\" morph\n", encoding="utf-8")
    assert voice_adapter._engine_loads_ee() is True

    with log.open("a", encoding="utf-8") as fh:  # a later session where the patch was refused
        fh.write("11:00:00.000 Fallout3AIChat loading (FOSE 01010040, runtime 01070030)\n"
                 "11:00:00.001 FaceGen E morph entry did not match 1.7.0.3; left unchanged\n")
    assert voice_adapter._engine_loads_ee() is False

    monkeypatch.setattr(voice_adapter, "_STARTED_AT", 4102444800.0)  # log older than this backend: stale
    log.write_text("Fallout3AIChat loading\nFaceGen E morph fixed\n", encoding="utf-8")
    assert voice_adapter._engine_loads_ee() is False


@pytest.mark.skipif(not MESHES_BSA.is_file(), reason="vanilla Fallout - Meshes.bsa not installed")
def test_substitute_matches_vanilla_meshes() -> None:
    spec = importlib.util.spec_from_file_location("derive_eee_substitute", ROOT / "tools" / "lip" / "derive_eee_substitute.py")
    tool = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(tool)

    names = tool.e_morph_names(MESHES_BSA)
    assert names["headhuman.tri"] == ["Ee"]  # the misnamed morph the engine never loads
    assert all("Eee" not in v for v in names.values())

    shapes = {fo3_lip.VISEME_EH: "Eh", fo3_lip.VISEME_AAH: "Aah", fo3_lip.VISEME_DST: "DST",
              fo3_lip.VISEME_N: "N", fo3_lip.VISEME_CHJSH: "ChJSh"}
    weights, err = tool.derive(MESHES_BSA, tuple(shapes[ch] for ch, _ in fo3_lip.EEE_SUBSTITUTE))
    for ch, k in fo3_lip.EEE_SUBSTITUTE:
        assert weights[shapes[ch]] == pytest.approx(k, abs=0.01)
    assert err < 0.35
