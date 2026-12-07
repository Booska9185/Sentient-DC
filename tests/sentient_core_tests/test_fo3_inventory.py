"""Fallout 3, 2026-12-07. The web panel did not show all the player's items. The plugin cut the inventory at 48
items (32 for an NPC), and the panel guessed each item's shelf from its name, so ".44 Round, Magnum" went on the
Weapons shelf because of "Magnum". The plugin now sends every item with its real category (from the form type),
and the panel shelves by that category."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import main as daemon

ROOT = Path(__file__).resolve().parents[2]
GAME_STATE = ROOT / "src" / "Fallout3AIChat" / "game_state.cpp"
PANEL = ROOT / "sentient_core" / "panel.html"


def test_plugin_sends_every_item_with_its_category() -> None:
    src = GAME_STATE.read_text(encoding="utf-8")
    body = src[src.index("std::string InventoryJson("):]
    body = body[: body.index("\n}\n")]
    assert "std::string InventoryJson(const std::vector<InvItem>& items)" in src, "InventoryJson must take no cap"
    assert "break" not in body and "cap" not in body.split(")", 1)[0]
    assert '\\"type\\":" + JsonStr(it.type)' in body
    assert "InventoryJson(items, " not in src
    assert "item.type = ItemCategory(form->typeID);" in src
    # Engine list walks have only a hang guard, far above any real inventory.
    actor_items = src[src.index("std::vector<InvItem> ActorItems("):]
    actor_items = actor_items[: actor_items.index("\n}\n")]
    assert not re.search(r"[nk] < \d", actor_items), "no small numeric limit on the inventory walk"
    guard = re.search(r"constexpr int kListWalkGuard = 1 << (\d+);", src)
    assert guard and int(guard.group(1)) >= 16


def test_every_form_type_maps_to_a_panel_shelf() -> None:
    src = GAME_STATE.read_text(encoding="utf-8")
    fn = src[src.index("const char* ItemCategory("):]
    fn = fn[: fn.index("\n}\n")]
    categories = set(re.findall(r'return "([a-z]+)";', fn))
    assert categories == {"weapon", "apparel", "aid", "ammo", "book", "note", "key", "misc"}
    html = PANEL.read_text(encoding="utf-8")
    table = re.search(r"const SHELF_OF_TYPE = \{([^}]*)\}", html).group(1)
    mapped = set(re.findall(r"(\w+):", table))
    assert categories - {"misc"} <= mapped


def _shelve(items: list[dict]) -> list[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = PANEL.read_text(encoding="utf-8")
    start = html.index("const SHELVES = [")
    end = html.index("async function loadInventory()")
    code = html[start:end] + "\nconsole.log(JSON.stringify(" + json.dumps(items) + ".map(shelfOf)));\n"
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_panel_shelves_by_the_category_the_game_sends() -> None:
    items = [
        {"name": ".44  Round, Magnum", "type": "ammo"},
        {"name": "10mm Round", "type": "ammo"},
        {"name": "Shotgun Shell", "type": "ammo"},
        {"name": "Railway Spike", "type": "ammo"},
        {"name": "Flamer Fuel", "type": "ammo"},
        {"name": "Missile", "type": "ammo"},
        {"name": "Scoped .44 Magnum", "type": "weapon"},
        {"name": "Missile Launcher", "type": "weapon"},
        {"name": "Frag Grenade", "type": "weapon"},
        {"name": "Medical Brace", "type": "apparel"},
        {"name": "Stimpak", "type": "aid"},
        {"name": "Tumblers Today", "type": "book"},
        {"name": "Agatha's Holotape", "type": "note"},
        {"name": "Megaton House Key", "type": "key"},
        {"name": "Bobby Pin", "type": "misc"},
        {"name": "Pre-War Book", "type": "misc"},
        {"name": "Empty Nuka-Cola Bottle", "type": "misc"},
        {"name": "Baseball", "type": "misc"},
    ]
    assert _shelve(items) == [
        "Ammo", "Ammo", "Ammo", "Ammo", "Ammo", "Ammo",
        "Weapons", "Weapons", "Weapons",
        "Apparel", "Aid", "Books & holotapes", "Books & holotapes", "Keys",
        "Keys", "Books & holotapes", "Misc", "Misc",
    ]


def test_panel_files_ammo_right_for_data_from_an_older_plugin() -> None:
    # Items without a "type" (the plugin running before the update): ammo names must not go to Weapons.
    names = [".44  Round, Magnum", "10mm Round", "Shotgun Shell", ".32 Caliber Round", "Microfusion Cell",
             "Mini Nuke", "Lincoln Repeater Ammo", "Electron Charge Pack",
             "Scoped .44 Magnum", "10mm Pistol", "Combat Shotgun", "Missile Launcher", "BB Gun", "Dart Gun"]
    assert _shelve([{"name": n} for n in names]) == ["Ammo"] * 8 + ["Weapons"] * 6


def test_quitting_the_game_does_not_abort_in_the_plugin() -> None:
    # 2026-12-07: five Fallout 3 crashes (0xC0000409, subcode 7 = abort) in Fallout3AIChat.dll, all on quit. The IPC
    # and voice workers sat in global std::thread objects that nothing joined; the DLL's global destructors then
    # destroyed running threads, and that calls std::terminate. The workers are detached now.
    for name in ("ipc_client.cpp", "npc_voice.cpp", "controller.cpp", "presentation.cpp", "world_events.cpp",
                 "game_state.cpp", "plugin_main.cpp", "json_lite.cpp"):
        src = (ROOT / "src" / "Fallout3AIChat" / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(static\s+)?std::thread\s+\w+\s*;", src, re.M), f"{name}: a global std::thread aborts the game on quit"
        for start in re.findall(r"std::thread\([^)]*\)[^;]*;", src):
            assert start.endswith(".detach();"), f"{name}: {start}"


def test_prompt_names_every_item_without_growing_much() -> None:
    items = [{"name": f"Item {i}", "id": f"Item{i}", "count": i + 1} for i in range(60)]
    lines = daemon._inventory_prompt_lines(items, 48)
    assert len(lines) == 49
    assert lines[0] == "- Item 0 x1 (ID: Item0)"
    assert lines[47] == "- Item 47 x48 (ID: Item47)"
    assert lines[48].startswith("- Also carrying: Item 48 x49, ")
    assert lines[48].endswith("Item 59 x60")
    assert daemon._inventory_prompt_lines([], 48) == ["- Empty"]
    assert daemon._inventory_prompt_lines(None, 48) == ["- Empty"]
    # Up to the listed count the prompt is exactly what it was before.
    assert daemon._inventory_prompt_lines(items[:3], 48) == [
        "- Item 0 x1 (ID: Item0)", "- Item 1 x2 (ID: Item1)", "- Item 2 x3 (ID: Item2)"]
