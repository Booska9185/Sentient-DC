"""Build Fallout 3 XTTS reference voice clips (speakers/fo3_*.wav) from the player's own BSA archives.

Reads Fallout - Voices.bsa, Fallout - MenuVoices.bsa, and DLC *- Sounds.bsa directly (BSA v104)
so zero copyrighted audio is ever shipped with Sentient Fallout 3.
"""
from __future__ import annotations

import argparse
import io
import struct
import sys
import wave
import zlib
from pathlib import Path

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent
OUT_SR = 22050
TARGET_SECONDS = 7.0
MAX_SECONDS = 9.5
GAP_SECONDS = 0.25


def _read_fo3_bsa_index(bsa_path: Path) -> tuple[dict[str, tuple[int, int, bool]], bool]:
    index: dict[str, tuple[int, int, bool]] = {}
    with bsa_path.open("rb") as fh:
        head = fh.read(36)
        magic, version, folder_offset, flags, folders, files, folder_names, file_names, _ff = struct.unpack(
            "<4sIIIIIIII", head
        )
        if magic != b"BSA\x00" or version not in (103, 104):
            return index, False
        compressed_default = bool(flags & 0x4)
        embedded_names = version == 104 and bool(flags & 0x100)
        fh.seek(folder_offset)
        folder_recs = [struct.unpack("<QII", fh.read(16))[1] for _ in range(folders)]
        block = fh.read(folders + folder_names + 16 * files)
        names = fh.read(file_names).split(b"\x00")
    pos, n = 0, 0
    for count in folder_recs:
        nlen = block[pos]
        folder = block[pos + 1 : pos + nlen].rstrip(b"\x00").decode("cp1252", "replace").lower()
        pos += 1 + nlen
        for _ in range(count):
            size, offset = struct.unpack_from("<II", block, pos + 8)
            pos += 16
            name = names[n].decode("cp1252", "replace").lower() if n < len(names) else ""
            n += 1
            compressed = compressed_default != bool(size & 0x40000000)
            index[f"{folder}\\{name}"] = (offset, size & 0x3FFFFFFF, compressed)
    return index, embedded_names


def _extract_bsa_entry(bsa_path: Path, offset: int, size: int, compressed: bool, embedded_names: bool) -> bytes:
    with bsa_path.open("rb") as fh:
        fh.seek(offset)
        raw = fh.read(size)
    if embedded_names and raw:
        nlen = raw[0]
        raw = raw[1 + nlen :]
    if compressed and len(raw) > 4:
        raw = zlib.decompress(raw[4:])
    return raw


def _prepare(mono: np.ndarray, sr: int) -> np.ndarray | None:
    if sr != OUT_SR and len(mono) > 1:
        from scipy.signal import resample_poly
        g = int(np.gcd(int(sr), OUT_SR))
        mono = resample_poly(mono, OUT_SR // g, int(sr) // g).astype(np.float32)
    level = np.abs(mono)
    if float(level.max()) < 0.02:
        return None
    voiced = np.where(level > float(level.max()) * 0.04)[0]
    if len(voiced) == 0:
        return None
    pad = int(OUT_SR * 0.05)
    return mono[max(0, int(voiced[0]) - pad) : int(voiced[-1]) + pad]


def _assemble(decoded: list[np.ndarray]) -> np.ndarray | None:
    clips = [a for a in decoded if 1.8 * OUT_SR <= len(a) <= 8.5 * OUT_SR]
    if not clips:
        clips = [a for a in decoded if len(a) >= 0.7 * OUT_SR]
    if not clips:
        return None
    clips.sort(key=len, reverse=True)
    gap = np.zeros(int(OUT_SR * GAP_SECONDS), dtype=np.float32)
    out: list[np.ndarray] = []
    total = 0.0
    for clip in clips:
        if total >= TARGET_SECONDS or total + len(clip) / OUT_SR > MAX_SECONDS:
            continue
        if out:
            out.append(gap)
            total += GAP_SECONDS
        out.append(clip)
        total += len(clip) / OUT_SR
    if not out:
        out = [clips[0][: int(OUT_SR * MAX_SECONDS)]]
    joined = np.concatenate(out)
    return joined / max(float(np.abs(joined).max()), 1e-6) * 0.89


def _write_wav(path: Path, audio: np.ndarray) -> None:
    pcm = (np.clip(np.nan_to_num(audio), -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(OUT_SR)
        wf.writeframes(pcm.tobytes())


def find_game_folder() -> Path | None:
    for cand in (HERE.parents[1], HERE.parents[1] / "Fallout 3", HERE.parents[2]):
        if (cand / "Data" / "Fallout - Voices.bsa").is_file() or (cand / "Fallout3.exe").is_file():
            return cand
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Fallout 3 XTTS speaker reference WAVs from local BSAs")
    found = find_game_folder()
    parser.add_argument("--game", default=str(found) if found else "", help="Fallout 3 root folder")
    parser.add_argument("--out", default=str(HERE / "speakers"))
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    data_dir = Path(args.game) / "Data"
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    bsas = [
        p for p in (
            data_dir / "Fallout - Voices.bsa",
            data_dir / "Fallout - MenuVoices.bsa",
            *sorted(data_dir.glob("* - Sounds.bsa")),
        )
        if p.is_file()
    ]
    if not bsas:
        print(f"No Fallout 3 voice BSAs found in {data_dir}")
        return 1

    by_voice: dict[str, list[tuple[Path, int, int, bool, bool]]] = {}
    for bsa_path in bsas:
        index, embedded = _read_fo3_bsa_index(bsa_path)
        for rel, loc in index.items():
            if not rel.endswith((".ogg", ".wav")):
                continue
            parts = rel.split("\\")
            if len(parts) >= 5 and parts[0] == "sound" and parts[1] == "voice":
                vtype = "".join(ch for ch in parts[3].lower() if ch.isalnum())
                if vtype:
                    by_voice.setdefault(vtype, []).append((bsa_path, *loc, embedded))

    made, kept, skipped = 0, 0, 0
    for vtype, refs in sorted(by_voice.items()):
        target = out_dir / f"fo3_{vtype}.wav"
        if target.exists() and not args.force:
            kept += 1
            continue
        decoded: list[np.ndarray] = []
        # Prefer medium-sized files likely to be full sentences (skip tiny grunts/attacks)
        candidates = sorted(refs, key=lambda r: r[2], reverse=True)
        for bsa_path, off, sz, comp, emb in candidates[:24]:
            if sz < 12_000:
                continue
            try:
                raw = _extract_bsa_entry(bsa_path, off, sz, comp, emb)
                data, sr = sf.read(io.BytesIO(raw), dtype="float32", always_2d=True)
                prep = _prepare(data.mean(axis=1), int(sr))
                if prep is not None:
                    decoded.append(prep)
                if len(decoded) >= 6:
                    break
            except Exception:
                continue
        audio = _assemble(decoded)
        if audio is None:
            skipped += 1
            continue
        _write_wav(target, audio)
        made += 1

    print(f"Made {made} Fallout 3 voice clips, kept {kept} existing, skipped {skipped}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
