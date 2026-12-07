"""Sentient Fallout 3 voice-clone server: XTTS v2 on 127.0.0.1:8021.

API matches voice_adapter.py:
  POST /tts_to_audio/   {"text": ..., "speaker_wav": "fo3_maleadult01default", "language": "en", "speed": 1.15}
  GET  /speakers_list   -> ["fo3_maleadult01default", ...]
  GET  /status          -> {"status": "ok"|"loading"|"error", "device": ..., "gpu": ...}
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_PATH = HERE / "clone_server.log"
LICENSE_MARKER = Path(os.environ.get("XTTS_LICENSE_MARKER") or (HERE / "LICENSE_ACCEPTED.txt"))
MODEL_NAME = "tts_models/multilingual/multi-dataset/xtts_v2"
SAMPLE_RATE = 24000
XTTS_LANGS = {"en", "es", "fr", "de", "it", "pt", "pl", "tr", "ru", "nl", "cs", "ar", "zh-cn", "ja", "hu", "ko", "hi"}
MAX_CHUNK_CHARS = 220
DEFAULT_SPEED = 1.15

log = logging.getLogger("fo3_clone_server")


def _setup_logging() -> None:
    logging.basicConfig(
        filename=str(LOG_PATH),
        filemode="w",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )


def install_audio_shims() -> None:
    import importlib.machinery
    import importlib.util
    import types

    added = False
    if importlib.util.find_spec("torchcodec") is None:
        shim = types.ModuleType("torchcodec")
        shim.__spec__ = importlib.machinery.ModuleSpec("torchcodec", None)
        sys.modules["torchcodec"] = shim
        added = True
    try:
        import TTS  # noqa: F401
    finally:
        if added:
            sys.modules.pop("torchcodec", None)

    import soundfile as sf
    import torch
    import torchaudio
    from TTS.tts.models import xtts

    def load_audio(audiopath, sampling_rate):
        data, sr = sf.read(str(audiopath), dtype="float32", always_2d=True)
        audio = torch.from_numpy(data.T.copy())
        if audio.size(0) != 1:
            audio = torch.mean(audio, dim=0, keepdim=True)
        if sr != sampling_rate:
            audio = torchaudio.functional.resample(audio, sr, sampling_rate)
        return audio.clip_(-1, 1)

    xtts.load_audio = load_audio


def pick_device(requested: str, gpu_index: int | None) -> tuple[str, str]:
    import torch

    if requested == "cpu" or not torch.cuda.is_available():
        return "cpu", "CPU"
    count = torch.cuda.device_count()
    if gpu_index is not None and 0 <= gpu_index < count:
        return f"cuda:{gpu_index}", torch.cuda.get_device_name(gpu_index)
    best, best_score = 0, -1.0
    for i in range(count):
        props = torch.cuda.get_device_properties(i)
        score = props.multi_processor_count * 1e6 + props.total_memory / 2**20
        if score > best_score:
            best, best_score = i, score
    return f"cuda:{best}", torch.cuda.get_device_name(best)


def split_text(text: str) -> list[str]:
    text = " ".join(str(text or "").split())
    if len(text) <= MAX_CHUNK_CHARS:
        return [text] if text else []
    parts, cur = [], ""
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        if len(cur) + len(sentence) + 1 <= MAX_CHUNK_CHARS:
            cur = f"{cur} {sentence}".strip()
        else:
            if cur:
                parts.append(cur)
            while len(sentence) > MAX_CHUNK_CHARS:
                cut = max(sentence.rfind(",", 0, MAX_CHUNK_CHARS), sentence.rfind(" ", 0, MAX_CHUNK_CHARS))
                cut = cut if cut > 40 else MAX_CHUNK_CHARS
                parts.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip(" ,")
            cur = sentence
    if cur:
        parts.append(cur)
    return parts


def to_wav_bytes(samples) -> bytes:
    import numpy as np

    pcm = (np.clip(np.nan_to_num(np.asarray(samples, dtype=np.float32)), -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


class VoiceEngine:
    def __init__(self, device: str, speakers_dir: Path) -> None:
        self.device = device
        self.speakers_dir = speakers_dir
        self.lock = threading.Lock()
        self.latents: dict[str, tuple] = {}
        self.model = None

    def load(self) -> None:
        if not LICENSE_MARKER.is_file():
            raise RuntimeError("XTTS v2 license (CPML) not accepted. Run setup_voice.py first.")
        os.environ["COQUI_TOS_AGREED"] = "1"
        install_audio_shims()
        from TTS.api import TTS
        import torch

        if getattr(torch.version, "hip", None) and self.device.startswith("cuda"):
            torch.backends.cudnn.enabled = False
        tts = TTS(MODEL_NAME, progress_bar=False).to(self.device)
        self.model = tts.synthesizer.tts_model

    def speakers(self) -> list[str]:
        return sorted(p.stem for p in self.speakers_dir.glob("*.wav"))

    def resolve_speaker(self, requested: str) -> Path:
        raw = str(requested or "").strip()
        direct = Path(raw)
        if raw and direct.suffix.lower() == ".wav" and direct.is_file():
            return direct
        name = Path(raw).stem.lower() or "fo3_maleadult01default"
        female = "female" in name or name.endswith("_f")
        if name.startswith("fo3_"):
            same_voice = sorted(self.speakers_dir.glob(f"{name}*.wav"))
            if same_voice:
                return same_voice[0]
        gender_prefix = "fo3_female" if female else "fo3_male"
        adult_clips = sorted(
            clip for clip in self.speakers_dir.glob(f"{gender_prefix}*.wav")
            if "adult" in clip.stem.lower()
        )
        if adult_clips:
            return adult_clips[0]
        same_gender_clips = sorted(self.speakers_dir.glob(f"{gender_prefix}*.wav"))
        if same_gender_clips:
            return same_gender_clips[0]
        any_fo3_clip = next(iter(sorted(self.speakers_dir.glob("fo3_*.wav"))), None)
        if any_fo3_clip is None:
            raise FileNotFoundError(f"no voice clips in {self.speakers_dir}")
        return any_fo3_clip

    def _latents_for(self, clip: Path) -> tuple:
        key = str(clip).lower()
        cached = self.latents.get(key)
        if cached is None:
            cached = self.model.get_conditioning_latents(audio_path=[str(clip)])
            self.latents[key] = cached
        return cached

    def synthesize(self, text: str, speaker: str, language: str, speed: float | None = None) -> bytes:
        import numpy as np
        import torch

        try:
            spd = float(speed if speed is not None else os.environ.get("XTTS_SPEED", DEFAULT_SPEED))
        except (TypeError, ValueError):
            spd = DEFAULT_SPEED
        spd = min(max(spd, 0.5), 2.0)
        lang = str(language or "en").strip().lower()
        lang = "zh-cn" if lang.startswith("zh") else lang
        if lang not in XTTS_LANGS:
            lang = "en"
        chunks = split_text(text)
        if not chunks:
            return to_wav_bytes(np.zeros(int(SAMPLE_RATE * 0.05), dtype=np.float32))
        clip = self.resolve_speaker(speaker)
        with torch.inference_mode():
            with self.lock:
                gpt_cond_latent, speaker_embedding = self._latents_for(clip)
                pieces = []
                for chunk in chunks:
                    out = self.model.inference(
                        chunk, lang, gpt_cond_latent, speaker_embedding,
                        temperature=0.65, top_p=0.85, speed=spd,
                    )
                    pieces.append(np.asarray(out["wav"], dtype=np.float32))
                    pieces.append(np.zeros(int(SAMPLE_RATE * 0.12), dtype=np.float32))
        return to_wav_bytes(np.concatenate(pieces[:-1]))


ENGINE: VoiceEngine | None = None
STATUS = {"status": "loading", "device": "", "gpu": ""}
MODEL_READY = threading.Event()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("", "/docs", "/status"):
            self._json(200, STATUS)
        elif path in ("/speakers_list", "/speakers"):
            names = ENGINE.speakers() if ENGINE else []
            self._json(200, names if path == "/speakers_list" else [{"name": n} for n in names])
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0].rstrip("/") != "/tts_to_audio":
            self._json(404, {"error": "not found"})
            return
        if ENGINE is None or ENGINE.model is None:
            MODEL_READY.wait(28.0)
        if ENGINE is None or ENGINE.model is None:
            self._json(503, {"error": "voice model is still loading"})
            return
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)) or b"{}")
            audio = ENGINE.synthesize(req.get("text", ""), req.get("speaker_wav", ""), req.get("language", "en"), req.get("speed"))
            self._send(200, audio, "audio/wav")
        except Exception as exc:
            log.exception("Synthesis failed")
            self._json(500, {"error": str(exc)})

    def log_message(self, fmt, *args) -> None:
        pass


def main() -> int:
    global ENGINE, LICENSE_MARKER
    _setup_logging()
    parser = argparse.ArgumentParser(description="Sentient Fallout 3 XTTS v2 voice-clone server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8021)
    parser.add_argument("--device", default=os.environ.get("XTTS_DEVICE", "auto"), choices=["auto", "cuda", "cpu"])
    parser.add_argument("--gpu-index", type=int, default=None)
    parser.add_argument("--speakers", default=os.environ.get("XTTS_SPEAKERS_DIR") or str(HERE / "speakers"))
    parser.add_argument("--license-marker", default=str(LICENSE_MARKER))
    parser.add_argument("--download-only", action="store_true")
    args = parser.parse_args()
    LICENSE_MARKER = Path(args.license_marker)

    speakers_dir = Path(args.speakers)
    speakers_dir.mkdir(parents=True, exist_ok=True)
    device, gpu_name = pick_device(args.device, args.gpu_index)
    STATUS.update(device=device, gpu=gpu_name)
    ENGINE = VoiceEngine(device, speakers_dir)
    if args.download_only:
        ENGINE.load()
        return 0

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        ENGINE.load()
        STATUS["status"] = "ok"
        MODEL_READY.set()
        if ENGINE.speakers():
            ENGINE.synthesize("Watch yourself out in the Capital Wasteland.", ENGINE.speakers()[0], "en")
    except Exception:
        STATUS["status"] = "error"
        log.exception("Could not load XTTS v2")
        return 1
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
