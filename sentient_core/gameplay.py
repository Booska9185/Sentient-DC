"""Player-facing gameplay switches shared by the daemon, the Web Control Panel, and the FOSE plugin.

Every switch lives in `.env` (editable from the Web Control Panel). The daemon reads them live on each
request; the FOSE plugin reads the copy written to `Data/FOSE/Plugins/Sentient/config/gameplay.json`, which
is refreshed when the daemon starts and whenever settings are saved from the panel.

Defaults keep Sentient Fallout 3 safe and restrained out of the box.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from . import name_generator
from .settings import ENV_FILE, read_setting

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

# key -> metadata used by the daemon (default), the panel (label/help/kind/options), and the FOSE config.
GAMEPLAY_SETTINGS: dict[str, dict[str, Any]] = {
    "MIC_TARGET_MODE": {
        "default": "open",
        "kind": "choice",
        "options": ["open", "look"],
        "label": "Microphone: who hears you",
        "help": "open = keep talking to your current partner (or whoever is nearest in front of you). "
                "look = whoever is under your crosshair when you speak becomes your partner.",
    },
    "TEXT_INPUT_ENABLED": {
        "default": "true",
        "kind": "bool",
        "label": "Panel Quick-Chat typing box",
        "help": "Allow typing messages directly to nearby NPCs from the Control Panel (works alongside the mic).",
    },
    "MIC_READY_ICON": {
        "default": "true",
        "kind": "bool",
        "label": "Mic-ready HUD indicator",
        "help": "Show the persistent [F7 MIC] listening indicator on the HUD while your mic is active.",
    },
    "SHOW_ACTIVE_NPC_NAME": {
        "default": "true",
        "kind": "bool",
        "label": "Show who you're talking to",
        "help": "Show the name of your current conversation partner in the HUD status line.",
    },
    "GENERATED_NAMES_ENABLED": {
        "default": "true",
        "kind": "bool",
        "label": "Generated NPC names",
        "help": "Give generic settlers, raiders, guards, robots, and creatures unique lore-friendly names. "
                "Turn off to keep original Fallout 3 names (e.g. 'Megaton Settler').",
    },
    "CREATURE_SPEECH": {
        "default": "all",
        "kind": "choice",
        "options": ["all", "sentient", "none"],
        "label": "Creature speech",
        "help": "Default all is ON: dogs, radroaches, bighorners, robots, and every other creature speak English. "
                "sentient = robots and intelligent creatures only. none = turn creature speech off.",
    },
    "VOICE_SPEED": {
        "default": "1.15",
        "kind": "choice",
        "options": ["0.9", "1.0", "1.1", "1.15", "1.2", "1.3", "1.4"],
        "label": "Voice speed",
        "help": "How fast NPCs speak. 1.15 is natural conversation; 1.0 matches vanilla Fallout 3 pacing.",
    },
    "AI_REPLY_LANGUAGE": {
        "default": "English",
        "kind": "text",
        "label": "Language NPCs speak",
        "help": "The language NPCs answer in, e.g. English, Russian, German, French, Spanish, Polish.",
    },
    "AUTO_LAUNCH_DAEMON": {
        "default": "true",
        "kind": "bool",
        "label": "Auto-start AI daemon from FOSE",
        "help": "When launching Fallout 3 via fose_loader.exe directly (without the .pyw launcher), "
                "automatically start the Sentient Python daemon if it isn't already running.",
    },
    "PIPBOY_THEME": {
        "default": "green",
        "kind": "choice",
        "options": ["amber", "green"],
        "label": "Pip-Boy Control Panel phosphor",
        "help": "Choose Fallout 3 Vault Green phosphor (default) or optional Amber styling in the Web Control Panel.",
    },
}

ENGINE_CONFIG_FILENAME = "gameplay.json"


def _raw(key: str, env_path: Union[str, Path, None]) -> Optional[str]:
    return read_setting(key, env_path=ENV_FILE if env_path is None else env_path)


def get(key: str, *, env_path: Union[str, Path, None] = None) -> str:
    """Normalized value of a gameplay setting, falling back to its default for missing or invalid values."""
    meta = GAMEPLAY_SETTINGS[key]
    default = str(meta["default"])
    raw = _raw(key, env_path)
    if raw is None or str(raw).strip() == "":
        return default
    value = str(raw).strip()
    if meta["kind"] == "bool":
        low = value.lower()
        if low in _TRUE_VALUES:
            return "true"
        if low in _FALSE_VALUES:
            return "false"
        return default
    if meta["kind"] == "choice":
        low = value.lower()
        return low if low in meta["options"] else default
    return value


def is_on(key: str, *, env_path: Union[str, Path, None] = None) -> bool:
    return get(key, env_path=env_path) == "true"


def all_values(*, env_path: Union[str, Path, None] = None) -> dict[str, str]:
    return {key: get(key, env_path=env_path) for key in GAMEPLAY_SETTINGS}


def engine_config(*, env_path: Union[str, Path, None] = None) -> dict[str, Any]:
    """The subset of switches the FOSE plugin needs, as plain JSON types."""
    return {
        "mic_target_mode": get("MIC_TARGET_MODE", env_path=env_path),
        "text_input_enabled": is_on("TEXT_INPUT_ENABLED", env_path=env_path),
        "mic_ready_icon": is_on("MIC_READY_ICON", env_path=env_path),
        "show_active_npc_name": is_on("SHOW_ACTIVE_NPC_NAME", env_path=env_path),
        "generated_names_enabled": is_on("GENERATED_NAMES_ENABLED", env_path=env_path),
        "creature_speech": get("CREATURE_SPEECH", env_path=env_path),
        "auto_launch_daemon": is_on("AUTO_LAUNCH_DAEMON", env_path=env_path),
    }


def write_engine_config(config_dir: Union[str, Path], *, env_path: Union[str, Path, None] = None) -> Path:
    """Atomically write ``gameplay.json`` with Windows retry protection against concurrent readers."""
    target_dir = Path(config_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / ENGINE_CONFIG_FILENAME
    payload = json.dumps(engine_config(env_path=env_path), indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=".gameplay_", suffix=".tmp", dir=str(target_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
        for attempt in range(5):
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
    return target


# ── Fallout 3 Creature Speech Tiers ──────────────────────────────────────────
# Sentient Wasteland non-humanoids: Super Mutants, intelligent Ghouls, Harold, and talking Robots.
_SPEAKING_ROBOT_HINTS = (
    "eyebot", "ed-e", "ede", "mr handy", "mister handy", "mister gutsy", "mr gutsy", "protectron", "robobrain",
    "sentry bot", "sentrybot", "liberty prime", "president", "eden", "zax",
    "wadsworth", "godfrey", "andy", "cerberus", "sergeant rl-3", "rl-3", "deputy weld",
    "button gwinnett", "gwinnett", "bannon", "butler",
)
_SPEAKING_MUTANT_HINTS = ("super mutant", "supermutant", "fawkes", "uncle leo", "overlord", "brute", "behemoth")
_NON_SPEAKING_HINTS = (
    "feral", "glowing one", "reaver", "roamer", "centaur", "giant ant", "fire ant", "soldier ant",
    "worker ant", "radroach", "mole rat", "molerat", "bloatfly", "radscorpion", "yao guai",
    "deathclaw", "mirelurk", "swamplurk", "brahmin", "dog", "dogmeat", "mongrel",
    "turret", "trog",
)
_TALKING_CREATURE_IDS = {"fawkes", "uncleleo", "harold", "libertyprime", "wadsworth", "sergeantrl3", "presidenteden"}
_TALKING_CREATURE_NAMES = {"fawkes", "uncle leo", "harold", "liberty prime", "wadsworth", "sergeant rl-3", "rl-3", "andy", "deputy weld", "cerberus", "button gwinnett"}


def _is_creature(entity_type: str) -> bool:
    low = str(entity_type or "").strip().lower()
    return "creature" in low and "dead" not in low


def creature_can_talk(
    *,
    entity_type: str = "NPC",
    record_id: str = "",
    name: str = "",
    creature_type: str = "",
    voice_type: str = "",
    mode: Optional[str] = None,
    env_path: Union[str, Path, None] = None,
) -> bool:
    """Whether an actor may speak under the CREATURE_SPEECH setting. Human/Ghoul NPCs always may."""
    if not _is_creature(entity_type):
        return True
    mode = (mode or get("CREATURE_SPEECH", env_path=env_path)).lower()
    if mode == "all":
        return True
    if mode == "none":
        return False

    rid = str(record_id or "").strip().lower()
    base_rid = rid.split("#", 1)[0]
    clean_name = name_generator.strip_instance_number(str(name or "")).strip().lower()
    clean_base = name_generator._strip_role_suffix(clean_name).strip().lower() if hasattr(name_generator, "_strip_role_suffix") else clean_name
    probe = f"{clean_name} {clean_base} {base_rid.replace('_', ' ')} {creature_type} {voice_type}".lower()

    if base_rid in _TALKING_CREATURE_IDS or clean_name in _TALKING_CREATURE_NAMES or clean_base in _TALKING_CREATURE_NAMES:
        return True
    if name_generator.is_unique_canon_creature(clean_name) and "dogmeat" not in clean_name:
        return True
    if any(word in probe for word in _NON_SPEAKING_HINTS):
        return False
    if any(word in probe for word in _SPEAKING_ROBOT_HINTS):
        return True
    if any(word in probe for word in _SPEAKING_MUTANT_HINTS):
        return True

    category = name_generator.classify_creature_category(probe, creature_type)
    if category == "robot":
        return "turret" not in probe
    if category == "mutant":
        return "centaur" not in probe
    if category == "feral":
        return False
    return False


def filter_speaking_actors(actors: Any, *, env_path: Union[str, Path, None] = None) -> list:
    """Drop creatures that may not talk from a list of actor dicts (participants, candidates...)."""
    mode = get("CREATURE_SPEECH", env_path=env_path)
    if not isinstance(actors, list):
        return []
    if mode == "all":
        return list(actors)
    kept = []
    for actor in actors:
        if not isinstance(actor, Mapping):
            continue
        stats = actor.get("stats") if isinstance(actor.get("stats"), Mapping) else {}
        entity_type = str(actor.get("entity_type") or actor.get("entityType") or actor.get("type") or stats.get("entity_type") or "NPC")
        if creature_can_talk(
            entity_type=entity_type,
            record_id=str(actor.get("id") or actor.get("record_id") or ""),
            name=str(actor.get("name") or ""),
            creature_type=str(actor.get("creature_type") or stats.get("creature_type") or ""),
            voice_type=str(actor.get("voice_type") or actor.get("voiceType") or ""),
            mode=mode,
        ):
            kept.append(actor)
    return kept


def voice_speed(*, env_path: Union[str, Path, None] = None) -> float:
    """XTTS speaking speed for every voiced line (VOICE_SPEED)."""
    try:
        return min(max(float(get("VOICE_SPEED", env_path=env_path)), 0.5), 2.0)
    except ValueError:
        return float(GAMEPLAY_SETTINGS["VOICE_SPEED"]["default"])


# ── Language ──────────────────────────────────────────────────────────────────

_LANG_TO_ISO: dict[str, str] = {
    "english": "en", "en": "en", "en-us": "en", "en-gb": "en",
    "russian": "ru", "ru": "ru",
    "german": "de", "deutsch": "de", "de": "de",
    "french": "fr", "français": "fr", "francais": "fr", "fr": "fr",
    "spanish": "es", "español": "es", "espanol": "es", "es": "es",
    "polish": "pl", "polski": "pl", "pl": "pl",
    "italian": "it", "italiano": "it", "it": "it",
    "portuguese": "pt", "português": "pt", "pt": "pt",
    "chinese": "zh-cn", "zh": "zh-cn", "zh-cn": "zh-cn",
    "japanese": "ja", "ja": "ja",
    "korean": "ko", "ko": "ko",
}


def reply_language(*, env_path: Union[str, Path, None] = None) -> str:
    return get("AI_REPLY_LANGUAGE", env_path=env_path).strip() or "English"


def voice_language_code(*, env_path: Union[str, Path, None] = None) -> str:
    lang = reply_language(env_path=env_path).strip().lower()
    return _LANG_TO_ISO.get(lang, "en")


def is_english(*, env_path: Union[str, Path, None] = None) -> bool:
    return reply_language(env_path=env_path).strip().lower() in {"english", "en", "en-us", "en-gb"}


def language_instruction(*, env_path: Union[str, Path, None] = None) -> str:
    """A prompt line asking for spoken text in the configured language, or '' for English."""
    if is_english(env_path=env_path):
        return ""
    lang = reply_language(env_path=env_path)
    return (
        f"\n\nLANGUAGE: Write every spoken line, reply and description in {lang}. Keep character names, "
        f"place names, and any required tags, labels or format keywords (such as [GIVE_ITEM: ...], "
        f"[KARMA: ...], RESPONDING_NPC:, NONE, or JSON keys) exactly as instructed, untranslated."
    )


# ── Empty / sparse prop anti-hallucination (used by dialogue_context) ───────────
PROP_SPARSE_MAX = 2  # at or below this count, force the sparse lock


def prop_grounding_lines(allowed: list[str] | tuple[str, ...] | None = None) -> list[str]:
    """Structured allowed-props lock for prompts. Never invents telemetry entries.

    Empty or sparse nearby/cell object lists must refuse invented named props/furniture
    and push the model toward actors, combat, weather, work, and feeling instead.
    """
    props = [str(p).strip() for p in (allowed or ()) if str(p).strip()]
    if not props:
        return [
            "- Allowed props: (none)",
            "- EMPTY PROP LOCK: Do not invent named props, furniture, notes, holotapes, bottles, food, "
            "weapons, keys, scrap, containers, counters, or anything 'on the table/floor'. "
            "Prefer people present, combat, weather, work, and feelings only. Do not invent telemetry.",
        ]
    listed = "; ".join(props)
    lines = [
        f"- Allowed props: {listed}",
        "- PROP LOCK: Name a physical prop only if it appears in Allowed props above. "
        "Do not invent extra furniture, notes, holotapes, bottles, or clutter. Do not invent telemetry.",
    ]
    if len(props) <= PROP_SPARSE_MAX:
        lines.append(
            "- SPARSE PROP LOCK: Prop telemetry is thin. Prefer actors, combat, weather, and work over "
            "object talk; refuse any named prop or furniture not listed in Allowed props."
        )
    return lines
