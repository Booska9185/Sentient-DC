"""0-token Capital Wasteland lore & ESM index loader (Oblivion lore.py parity).

Reads structured TOML knowledge under ``Data/wasteland_knowledge/`` plus
``sentient_data/esm_qust.csv`` and ``sentient_data/esm_map_markers.json`` using
Python 3.11 standard-library ``tomllib``.
"""
from __future__ import annotations

import csv
import json
import re
import threading
import tomllib
from pathlib import Path
from typing import Any, Iterable, Sequence

_LOCK = threading.RLock()
_CACHE_KEY: tuple[str, float] | None = None
_CACHE_DATA: dict[str, Any] = {}


def _find_root(root: str | Path | None = None) -> Path:
    if root:
        return Path(root).resolve()
    return Path(__file__).resolve().parent.parent


def _latest_mtime(paths: Iterable[Path]) -> float:
    latest = 0.0
    for p in paths:
        try:
            if p.exists():
                latest = max(latest, p.stat().st_mtime)
        except OSError:
            pass
    return latest


def load_wasteland_knowledge(root: str | Path | None = None) -> dict[str, Any]:
    """Load setting facts, lore entries, notable bios, quest events, quests, and locations."""
    global _CACHE_KEY, _CACHE_DATA
    base = _find_root(root)
    wk_dir = base / "Data" / "wasteland_knowledge"
    data_dir = base / "sentient_data"
    toml_files = sorted(wk_dir.rglob("*.toml")) if wk_dir.is_dir() else []
    extra_files = [data_dir / "esm_qust.csv", data_dir / "esm_map_markers.json", data_dir / "esm_perks.json"]
    sig = (str(base), _latest_mtime([*toml_files, *extra_files]))

    with _LOCK:
        if _CACHE_KEY == sig and _CACHE_DATA:
            return _CACHE_DATA

        setting: dict[str, Any] = {}
        entries: list[dict[str, Any]] = []
        bios: dict[str, dict[str, Any]] = {}
        events: list[dict[str, Any]] = []

        for tf in toml_files:
            try:
                parsed = tomllib.loads(tf.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            rel = tf.relative_to(wk_dir).as_posix()
            if tf.name == "setting_vanilla.toml":
                setting = parsed
            for item in parsed.get("entry") or []:
                if isinstance(item, dict) and item.get("text"):
                    rec = dict(item)
                    rec.setdefault("source", rel)
                    entries.append(rec)
            for bio in parsed.get("bio") or []:
                if isinstance(bio, dict) and bio.get("name") and bio.get("text"):
                    rec = dict(bio)
                    rec.setdefault("source", rel)
                    bios[str(bio["name"]).strip().casefold()] = rec
            for ev in parsed.get("event") or []:
                if isinstance(ev, dict) and ev.get("fact"):
                    rec = dict(ev)
                    rec.setdefault("source", rel)
                    events.append(rec)

        quests: list[dict[str, str]] = []
        qcsv = data_dir / "esm_qust.csv"
        if qcsv.is_file():
            try:
                with qcsv.open("r", encoding="utf-8", errors="ignore", newline="") as fh:
                    for row in csv.DictReader(fh):
                        if row.get("form_id"):
                            quests.append({
                                "form_id": str(row.get("form_id") or "").strip(),
                                "editor_id": str(row.get("editor_id") or "").strip(),
                                "name": str(row.get("name") or "").strip(),
                                "plugin": str(row.get("plugin") or "Fallout3.esm").strip(),
                            })
            except OSError:
                pass

        locations: list[dict[str, Any]] = []
        mjson = data_dir / "esm_map_markers.json"
        if mjson.is_file():
            try:
                payload = json.loads(mjson.read_text(encoding="utf-8"))
                locations = list(payload.get("locations") or [])
            except (OSError, ValueError):
                pass

        result = {
            "setting": setting,
            "entries": entries,
            "bios": bios,
            "events": events,
            "quests": quests,
            "locations": locations,
        }
        _CACHE_KEY = sig
        _CACHE_DATA = result
        return result


def lookup_notable_bio(name: str, *, root: str | Path | None = None) -> str:
    """Return a curated 2nd-person Capital Wasteland bio for *name* if present."""
    clean = " ".join(str(name or "").split()).strip().casefold()
    if not clean:
        return ""
    bios = load_wasteland_knowledge(root).get("bios") or {}
    rec = bios.get(clean)
    if rec:
        return str(rec.get("text") or "")
    for title in ("sheriff ", "elder ", "sentinel ", "doctor ", "doc ", "confessor ", "president ", "colonel ", "overseer ", "protector "):
        if clean.startswith(title):
            rec = bios.get(clean[len(title):])
            if rec:
                return str(rec.get("text") or "")
    return ""


def _terms(text: str) -> set[str]:
    return {t.casefold() for t in re.findall(r"[A-Za-z0-9']+", str(text or "")) if len(t) > 2}


def select_lore_snippets(
    *,
    cell: str = "",
    speaker_name: str = "",
    prompt_text: str = "",
    factions: Sequence[Any] = (),
    max_entries: int = 4,
    max_chars: int = 1100,
    root: str | Path | None = None,
) -> list[str]:
    """Select relevant 0-token Capital Wasteland lore lines for the current speaker & scene."""
    kb = load_wasteland_knowledge(root)
    cell_low = str(cell or "").casefold()
    fac_low = " ".join(
        str(f.get("name") if isinstance(f, dict) else f or "") for f in (factions or ())
    ).casefold()
    query_terms = _terms(f"{cell} {speaker_name} {prompt_text} {fac_low}")

    scored: list[tuple[int, str]] = []
    bio = lookup_notable_bio(speaker_name, root=root)
    if bio:
        scored.append((100, bio))

    for entry in kb.get("entries") or []:
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        known_by = str(entry.get("known_by") or "everyone").strip()
        score = 0
        if known_by.lower().startswith("locals:"):
            place = known_by.split(":", 1)[1].strip().casefold()
            if place and place in cell_low:
                score += 12 if entry.get("always") else 8
            elif place not in " ".join(query_terms):
                continue
        elif known_by.lower().startswith("faction:"):
            fac = known_by.split(":", 1)[1].strip().casefold()
            if fac and fac in fac_low:
                score += 10
            elif fac not in " ".join(query_terms):
                continue

        kws = [str(k).casefold() for k in (entry.get("keywords") or [])]
        hits = sum(1 for kw in kws if kw in cell_low or kw in query_terms or any(t in kw for t in query_terms if len(t) >= 4))
        score += hits * 3
        if score > 0:
            scored.append((score, text))

    scored.sort(key=lambda item: item[0], reverse=True)
    picked: list[str] = []
    used_chars = 0
    seen: set[str] = set()
    for _, line in scored:
        if line in seen:
            continue
        if len(picked) >= max_entries or (used_chars + len(line) > max_chars and picked):
            break
        seen.add(line)
        picked.append(line)
        used_chars += len(line)
    return picked


def list_knowledge_entries(
    query: str = "",
    *,
    limit: int = 80,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """Return structured knowledge entries, bios, and world facts for the Web Control Panel."""
    kb = load_wasteland_knowledge(root)
    q = str(query or "").strip().casefold()
    entries = []
    for e in kb.get("entries") or []:
        hay = f"{e.get('id', '')} {e.get('text', '')} {' '.join(e.get('keywords') or [])}".casefold()
        if not q or q in hay:
            entries.append(e)
    bios = []
    for b in (kb.get("bios") or {}).values():
        hay = f"{b.get('name', '')} {b.get('text', '')}".casefold()
        if not q or q in hay:
            bios.append(b)
    return {
        "setting_name": (kb.get("setting") or {}).get("name", "Capital Wasteland (2277)"),
        "world_facts": list((kb.get("setting") or {}).get("world_facts") or []),
        "entries": entries[:limit],
        "bios": bios[:limit],
        "counts": {
            "entries": len(kb.get("entries") or []),
            "bios": len(kb.get("bios") or {}),
            "events": len(kb.get("events") or []),
            "quests": len(kb.get("quests") or []),
            "locations": len(kb.get("locations") or []),
        },
    }
