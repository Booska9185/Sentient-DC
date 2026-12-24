"""Pure, deterministic NPC action/item tag processing and regional cell rumors.

Replaces the legacy ``addon_manager.py`` immersion-addon
runtime hook registry without injecting prompt-bloating boilerplate into the
KV-cached system prompt.
"""
from __future__ import annotations

import re
from typing import Any

from .model_stream import parse_engine_action_tags


# --- LOCALIZED RUMORS ---
CELL_RUMORS: dict[str, list[str]] = {
    "megaton": [
        "Moira at Craterside Supply is looking for someone crazy enough to help with her Wasteland Survival Guide.",
        "There's a fella in a suit at Moriarty's, Mister Burke, asking strange questions about the bomb.",
        "Folks say Colin Moriarty knows something about a man from Vault 101 who came through a while back.",
    ],
    "rivet city": [
        "Doctor Li and her science team used to work on something big called Project Purity, before it fell apart.",
        "Someone's been asking about the Declaration of Independence. Abraham Washington at the Capitol Preservation Society wants it badly.",
        "Harkness runs security tight on the ship. Some say he isn't quite who he says he is.",
    ],
    "tenpenny tower": [
        "Mister Tenpenny doesn't let ghouls past the gate, and Roy Phillips is getting tired of asking nicely.",
        "Rich folks up in the tower pay good caps for anything that keeps the wasteland out of their lobby.",
        "Chief Gustavo keeps the security boys trigger-happy.",
    ],
    "underworld": [
        "Ahzrukhal at the Ninth Circle has a hired gun named Charon on contract. Buy the contract and he follows you anywhere.",
        "Carol runs Carol's Place, and she always keeps a warm bed for anyone, ghoul or smoothskin.",
        "Doctor Barrows thinks feral ghouls can tell him something about how ghouls go feral.",
    ],
    "canterbury commons": [
        "Two costumed weirdos, the AntAgonizer and the Mechanist, keep fighting in the streets and scaring off the caravans.",
        "The caravan merchants run their routes out of here: Crow, Crazy Wolfgang, Lucky Harith, and Doc Hoff.",
    ],
    "big town": [
        "Big Town keeps losing its kids to super mutants and slavers. They could use somebody who can shoot.",
        "Red and Shorty were taken to the police station up the road by super mutants.",
    ],
    "arefu": [
        "Somebody's been killing Arefu's brahmin at night, and folks blame a gang called the Family.",
        "Evan King's worried about his neighbor's son, Ian, who ran off with the Family.",
    ],
    "the citadel": [
        "Elder Lyons is fighting the super mutants out of the ruins with only a handful of Paladins.",
        "The Outcasts broke off from the Brotherhood because Lyons cared more about helping people than finding tech.",
    ],
}


def _load_protected_items() -> set[str]:
    """Editor IDs and form IDs of FO3 keys, quest items and unique artifacts (from sentient_data)."""
    import json
    from pathlib import Path

    protected: set[str] = set()
    for base in (Path(__file__).resolve().parent.parent / "sentient_data", Path.cwd() / "sentient_data"):
        path = base / "esm_quest_items.json"
        if path.is_file():
            try:
                for entry in json.loads(path.read_text(encoding="utf-8")):
                    protected.add(str(entry.get("edid", "")).lower())
                    protected.add(str(entry.get("formid", "")).lower())
            except (OSError, ValueError):
                pass
            break
    protected.discard("")
    return protected


QUEST_ITEM_BLACKLIST: set[str] = {
    # Main Quest Critical
    "mq08geck", "fissionbattery", "pipboy", "pipboyglove", "ms03guidemanuscript",
    # Capitol Preservation Society / Lincoln artifacts
    "ms15declarationrolled", "ms15magnacartarolled", "ms15billofrightsrolled", "ms06lincolnsrifle",
    "ms06lincolnshat", "ms06lincolndiary", "ms06pennies", "ms06poster", "ms06recording",
    # Unique weapons
    "weapuniquewazerwifle", "weapuniquemirv", "libertyprimelaser",
} | _load_protected_items()


_GIVE_TAG_PATTERN = r"GIVE_ITEM|GIVE|OFFER_ITEM"  # bounded before native transfer
_REQUEST_TAG_PATTERN = r"REQUEST_ITEM|REQUEST|TAKE_ITEM|DEMAND_ITEM"
_GIVE_TAG_RE = re.compile(r"\[\s*(?:" + _GIVE_TAG_PATTERN + r")\s*:\s*[^\]]*\]", re.IGNORECASE)
_REQUEST_TAG_RE = re.compile(r"\[\s*(?:" + _REQUEST_TAG_PATTERN + r")\s*:\s*[^\]]*\]", re.IGNORECASE)

# A single conversational exchange should never be able to mint or remove an
# unbounded amount of inventory.  Runtime validation below normally bounds the
# count to the current actor snapshot; this ceiling remains useful when a
# caller supplies an incomplete or stale snapshot and is mirrored in the
# native client as a second line of defence.
MAX_ITEM_TRANSFER_COUNT = 10_000


def is_protected_quest_item(item_id: str) -> bool:
    """Return True if *item_id* is a protected main-quest item or major artifact."""
    if not item_id:
        return False
    item_lower = str(item_id).lower().strip()
    if item_lower in QUEST_ITEM_BLACKLIST:
        return True
    # Pattern-based protections for Fallout 3 main/side quest prefixes
    if item_lower.startswith(("mq0", "mq1", "ms0", "ms1", "ms2")):
        return True
    return False


def _normalize_item_id(item_id: str) -> str:
    clean = str(item_id).strip().strip("\"'").lower()
    if clean in ("gold", "cap", "caps", "bottle cap", "bottle caps", "bottlecaps", "coin", "coins", "caps001", "0000000f", "f"):
        return "Caps001"
    return clean


def _item_aliases(value: Any) -> set[str]:
    clean = str(value or "").strip().strip("\"'").lower()
    if not clean:
        return set()
    vals = {clean}
    if clean.startswith("0x"):
        vals.add(clean[2:])
    return vals | {_normalize_item_id(v).lower() for v in vals}


def _positive_count(value: Any) -> int:
    if type(value) is int:
        return max(0, value)
    if isinstance(value, str) and len(value) <= 12 and value.isascii() and value.isdecimal():
        return int(value)
    return 0


def _inventory_count(inventory: Any, item_id: str) -> int | None:
    if not isinstance(inventory, list):
        return None
    wanted = _item_aliases(item_id)
    return sum(_positive_count(entry.get("count", entry.get("quantity")))
               for entry in inventory if isinstance(entry, dict)
               and any(wanted & _item_aliases(entry.get(k))
                       for k in ("id", "recordId", "formId", "name")))


def bound_item_transfers(items: list[dict[str, Any]], inventory: Any, *,
                         npc_name: str = "NPC", direction: str = "requested") -> tuple[list[dict[str, Any]], list[str]]:
    """Bound proposals by one finite, identity-resolved source inventory ledger.

    This is proposal-time evidence only; it is not an engine execution receipt.
    """
    kept: list[dict[str, Any]] = []
    reasons: list[str] = []
    label = "player inventory" if direction == "requested" else "NPC inventory"
    ledger: dict[str, dict[str, Any]] = {}
    for entry in inventory if isinstance(inventory, list) else []:
        if not isinstance(entry, dict):
            continue
        fields = {k: str(entry.get(k) or "").strip() for k in ("id", "recordId", "formId", "name")}
        record = fields["recordId"] or fields["id"] or fields["formId"]
        if not record:
            continue
        key = str(fields["formId"] or record).lower().removeprefix("0x")
        if "caps001" in _item_aliases(key):
            key = "caps001"
        aliases = set().union(*(_item_aliases(v) for v in fields.values()))
        row = ledger.setdefault(key, {"aliases": set(), "remaining": 0, "record": record, "name": fields["name"]})
        row["aliases"].update(aliases)
        row["remaining"] += _positive_count(entry.get("count", entry.get("quantity")))
    accepted: dict[str, dict[str, Any]] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        wanted = _item_aliases(item_id)
        count = _positive_count(item.get("count", 1))
        if not wanted or count <= 0:
            reasons.append(f"{item_id}: non-positive count")
            continue
        if not isinstance(inventory, list):
            reasons.append(f"{item_id}: {label} snapshot unavailable")
            continue
        matches = [key for key, row in ledger.items() if wanted & row["aliases"]]
        if len(matches) != 1:
            reasons.append(f"{item_id}: ambiguous inventory identity" if matches else f"{item_id}: not present in {label}")
            continue
        key = matches[0]
        row = ledger[key]
        if any(is_protected_quest_item(alias) for alias in row["aliases"]):
            reasons.append(f"{item_id}: protected inventory identity")
            continue
        prior = accepted.get(key, {}).get("count", 0)
        bounded = min(count, row["remaining"], MAX_ITEM_TRANSFER_COUNT - prior)
        if bounded <= 0:
            reasons.append(f"{item_id}: not present in {label} or proposal budget exhausted")
            continue
        if bounded != count:
            reasons.append(f"{item_id}: bounded {count} to {bounded}")
        row["remaining"] -= bounded
        if key not in accepted:
            result = dict(item)
            result.update(id=_normalize_item_id(row["record"]), count=bounded)
            if row["name"]:
                result["name"] = row["name"]
            accepted[key] = result
            kept.append(result)
        else:
            accepted[key]["count"] += bounded
    if reasons:
        print(f"[AI CORE SECURITY] Bounded {direction} item transfer for {npc_name}: {reasons}")
    return kept, reasons


def explicit_trade_tag_count(reply: str) -> int:
    """Count raw trade tags before the legacy parser drops duplicates/protected tags."""
    return len(re.findall(r"\[\s*(?:" + _GIVE_TAG_PATTERN + "|" + _REQUEST_TAG_PATTERN + r")\s*:", reply, re.IGNORECASE))


def validate_trade_proposals(requested_items, offered_items, request_data, *, explicit_count=0):
    """Reject the complete proposal unless the native snapshot proves its exact stock.

    Dialogue proposals are not execution receipts. Native acceptance must still
    revalidate the live actor and quantities. Display names are not identities.
    """
    if explicit_count and explicit_count != len(requested_items) + len(offered_items):
        return [], [], ["malformed, duplicate, or protected explicit trade tag"]
    if requested_items and offered_items:
        return [], [], ["mixed transfer directions cannot be represented by the native accept UI"]
    if not requested_items and not offered_items:
        return [], [], []
    direction = "player_data" if requested_items else "target_data"
    source = request_data.get(direction) if isinstance(request_data, dict) else None
    inventory = source.get("inventory") if isinstance(source, dict) else None
    if not isinstance(inventory, list):
        return [], [], [f"{direction} inventory unavailable"]
    proposals = requested_items or offered_items
    stock = []
    for row in inventory:
        if not isinstance(row, dict):
            continue
        form = str(row.get("formId") or "").strip().lower().removeprefix("0x")
        count = row.get("count", row.get("quantity"))
        if not re.fullmatch(r"[0-9a-f]{8}", form) or form == "00000000":
            continue
        aliases = set().union(*(_item_aliases(row.get(k)) for k in ("id", "recordId", "formId")))
        if type(count) is not int or count <= 0:
            continue
        protected = any(is_protected_quest_item(v) or is_protected_quest_item("0x" + v) for v in aliases) or bool(row.get("questItem") or row.get("quest_item") or row.get("protected"))
        stock.append((form, aliases, count, str(row.get("name") or ""), protected))
    valid, used = [], set()
    for item in proposals:
        if not isinstance(item, dict):
            return [], [], ["malformed item proposal"]
        identity = str(item.get("id") or "").strip()
        count = item.get("count")
        if not identity or type(count) is not int or not 0 < count <= MAX_ITEM_TRANSFER_COUNT:
            return [], [], ["invalid item identity or count"]
        wanted = _item_aliases(identity)
        matches = [row for row in stock if wanted & row[1]]
        if len(matches) != 1:
            return [], [], [f"{direction}: absent or ambiguous exact stock for {identity}"]
        form, _, available, name, protected = matches[0]
        if protected or form in used or count > available:
            return [], [], [f"{direction}: protected, duplicate, or insufficient stock for {identity}"]
        used.add(form)
        # Caps001 is the native special case for exactly 0000000F. Every other
        # proposal carries the complete load-order resolved FormID, not an EDID.
        result = {"id": "Caps001" if form == "0000000f" else "0x" + form.upper(), "count": count}
        if name:
            result["name"] = name
        valid.append(result)
    return (valid, [], []) if requested_items else ([], valid, [])


def _parse_item_tags(tag_pattern: str, reply_text: str) -> list[tuple[str, int]]:
    """Parse ``[TAG: count item]``, ``[TAG: item, count]``, or ``[TAG: item]`` tags."""
    items: list[tuple[str, int]] = []
    raw_matches = re.findall(
        r"\[\s*(?:" + tag_pattern + r")\s*:\s*([^\]]+?)\s*\]",
        reply_text,
        re.IGNORECASE,
    )
    for raw_arg in raw_matches:
        arg = raw_arg.strip()
        if not arg:
            continue
        # Pattern 1: Count first: [TAG: 10 Caps001] or [TAG: 10, Caps001]
        m_count_first = re.match(r"^(\d+)[\s,:]+(.+)$", arg)
        if m_count_first:
            count = int(m_count_first.group(1))
            item_name = m_count_first.group(2)
        else:
            # Pattern 2: Item first: [TAG: item_id, count] / [TAG: item_id: count] / [TAG: item_id count] / [TAG: item_id]
            m_item_count = re.match(r"^(.+?)(?:\s*[,:]\s*|\s+)(\d+)$", arg)
            if m_item_count:
                item_name = m_item_count.group(1)
                count = int(m_item_count.group(2))
            else:
                item_name = arg
                count = 1
        norm_id = _normalize_item_id(item_name)
        if norm_id and count > 0 and not any(it[0] == norm_id for it in items):
            items.append((norm_id, count))
    return items


def process_npc_action_tags(
    reply_text: str,
    npc_name: str = "",
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract item transfer tags and single-pass engine action tags from *reply_text*.

    Returns ``(cleaned_reply, engine_actions, requested_items, offered_items)``.
    Protected quest items and major artifacts are blocked and logged.
    """
    if not reply_text:
        return "", [], [], []

    cleaned = str(reply_text)
    speaker = npc_name or "NPC"

    offered_items: list[dict[str, Any]] = []
    parsed_give = _parse_item_tags(_GIVE_TAG_PATTERN, cleaned)
    for item_id, count in parsed_give:
        if is_protected_quest_item(item_id):
            print(
                f"[AI CORE SECURITY] Blocked attempt by {speaker} to give "
                f"protected quest item/artifact: {item_id}"
            )
            continue
        offered_items.append({"id": item_id, "count": count})
    cleaned = _GIVE_TAG_RE.sub("", cleaned).strip()

    requested_items: list[dict[str, Any]] = []
    parsed_request = _parse_item_tags(_REQUEST_TAG_PATTERN, cleaned)
    for item_id, count in parsed_request:
        if is_protected_quest_item(item_id):
            print(
                f"[AI CORE SECURITY] Blocked attempt by {speaker} to request "
                f"protected quest item/artifact: {item_id}"
            )
            continue
        requested_items.append({"id": item_id, "count": count})
    cleaned = _REQUEST_TAG_RE.sub("", cleaned).strip()

    cleaned, engine_actions = parse_engine_action_tags(cleaned)
    if engine_actions:
        print(f"[AI CORE ACTION TAGS] Extracted single-pass engine actions for {speaker}: {engine_actions}")

    return cleaned, engine_actions, requested_items, offered_items


SERVICE_ACTIONS: tuple[str, ...] = ("heal", "train_skill", "repair")
# ModPCSkill/ModPCS [Actor Value, Amount, no ref] and these skill names are in the exe (2026-11-30).
SKILL_AVS: dict[str, str] = {'barter': 'Barter', 'big guns': 'BigGuns', 'bigguns': 'BigGuns', 'energy weapons': 'EnergyWeapons', 'energyweapons': 'EnergyWeapons', 'explosives': 'Explosives', 'lockpick': 'Lockpick', 'lockpicking': 'Lockpick', 'medicine': 'Medicine', 'melee weapons': 'MeleeWeapons', 'melee': 'MeleeWeapons', 'meleeweapons': 'MeleeWeapons', 'repair': 'Repair', 'science': 'Science', 'small guns': 'SmallGuns', 'smallguns': 'SmallGuns', 'sneak': 'Sneak', 'speech': 'Speech', 'unarmed': 'Unarmed'}  # heal: Cmd_RestoreActorValue_Execute, fallout3-1.7.0.3 0x00521E30 (high, reviewed)

# Services a speaker may perform with a tag (Morrowind parity). Only what this game's plugin can
# actually do is kept; the rest is dropped with a logged reason so the game never claims a fake service.
_HEALER_HINTS = ("healer", "priest", "priestess", "doctor", "medic", "physician", "apothecary", "alchemist",
                 "temple", "church", "chaplain", "monk", "surgeon", "nurse", "sawbones")
_LAW_HINTS = ("guard", "sheriff", "security", "captain", "jarl", "steward", "legion", "watch", "magistrate",
              "thieves guild")
_MECHANIC_HINTS = ("mechanic", "repair", "armorer", "smith", "merchant", "trader", "caravan", "vendor",
                   "shopkeep", "technician", "engineer", "scribe", "brotherhood", "outcast", "moira",
                   "wolfgang", "crow", "haley", "flak", "shrapnel", "casdin", "durga", "knuckles", "somah")


def _speaker_traits(speaker: dict[str, Any] | None) -> str:
    if not isinstance(speaker, dict):
        return ""
    parts: list[Any] = [speaker.get("class"), speaker.get("name"), speaker.get("race")]
    for fac in speaker.get("factions") or []:
        parts.append(fac.get("name") if isinstance(fac, dict) else fac)
    return " ".join(str(p or "") for p in parts).lower()


def resolve_skill(name: Any) -> str | None:
    """Map a spoken skill name to this game's actor-value name (verified against the game exe)."""
    key = " ".join(str(name or "").replace("_", " ").split()).lower().strip(" .!'\"")
    if not key:
        return None
    if key in SKILL_AVS:
        return SKILL_AVS[key]
    flat = key.replace(" ", "").replace("-", "")
    for alias, av in SKILL_AVS.items():
        if alias.replace(" ", "").replace("-", "") == flat or av.lower() == flat:
            return av
    return None


def validate_engine_actions(
    actions: list[dict[str, Any]],
    speaker: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Drop service actions this game cannot perform or this speaker cannot honestly offer.

    Returns ``(kept_actions, reasons_for_dropped)``.
    """
    kept: list[dict[str, Any]] = []
    dropped: list[str] = []
    traits = _speaker_traits(speaker)
    for act in actions or []:
        if not isinstance(act, dict):
            continue
        kind = str(act.get("action") or "").lower()
        if kind in ("heal", "pardon", "train_skill", "repair"):
            if kind not in SERVICE_ACTIONS:
                dropped.append(f"{kind}: not part of this game")
                continue
            if kind == "heal" and speaker is not None and traits and not any(h in traits for h in _HEALER_HINTS):
                dropped.append("heal: the speaker is not a healer")
                continue
            if kind == "repair" and speaker is not None and traits and not any(h in traits for h in _MECHANIC_HINTS):
                dropped.append("repair: the speaker is not a mechanic or trader")
                continue
            if kind == "pardon" and speaker is not None and not any(h in traits for h in _LAW_HINTS):
                dropped.append("pardon: only the law can clear a bounty")
                continue
            if kind == "train_skill":
                av = resolve_skill(act.get("skill"))
                if not av:
                    dropped.append(f"train_skill: no skill '{act.get('skill')}' in this game")
                    continue
                act = dict(act, skill_av=av)
        kept.append(dict(act))
    return kept, dropped
