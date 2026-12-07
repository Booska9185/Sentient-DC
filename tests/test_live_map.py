"""Live map: load order from MO2, terrain decoding, place names (synthetic data, no game files needed)."""

import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sentient_core import live_map as lm  # noqa: E402


def test_vhgt_decodes_rows_and_columns():
    # offset 1.0, every delta 1: row r column c = (1 + (r + 1) + c) * 8
    data = struct.pack("<f", 1.0) + bytes([1] * (33 * 33)) + b"\0\0\0"
    rows = lm._decode_vhgt(data)
    assert rows[0][0] == (1 + 1) * 8
    assert rows[0][32] == (1 + 1 + 32) * 8
    assert rows[32][0] == (1 + 33) * 8


def test_character_key_from_world_id():
    assert lm.character_key("world_Booska_2026_11_24_21_47_48_session_2026_11_24_21_47_48_1") == "Booska"
    assert lm.character_key("default") == "default"


def test_load_order_resolves_through_mo2_mods(tmp_path, monkeypatch):
    game = tmp_path / "Game"
    (game / "Data").mkdir(parents=True)
    (game / "Data" / "Fallout3.esm").write_bytes(b"x")
    inst = tmp_path / "local" / "ModOrganizer" / "Fallout 3"
    (inst / "profiles" / "Default").mkdir(parents=True)
    (inst / "mods" / "Low").mkdir(parents=True)
    (inst / "mods" / "High").mkdir(parents=True)
    (inst / "overwrite").mkdir()
    (inst / "mods" / "Low" / "NewLands.esp").write_bytes(b"low")
    (inst / "mods" / "High" / "NewLands.esp").write_bytes(b"high")
    (inst / "ModOrganizer.ini").write_text("[General]\ngamePath=@ByteArray(" + str(game).replace("\\", "\\\\") + ")\nselected_profile=@ByteArray(Default)\n")
    (inst / "profiles" / "Default" / "plugins.txt").write_text("# MO2\nFallout3.esm\nNewLands.esp\nMissing.esp\n")
    (inst / "profiles" / "Default" / "modlist.txt").write_text("+High\n+Low\n-Disabled\n")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    order, source = lm.resolve_load_order(game)
    assert [n for n, _ in order] == ["Fallout3.esm", "NewLands.esp"]
    assert order[1][1].read_bytes() == b"high"  # top of modlist.txt wins
    assert source.startswith("MO2")


def _index_with_marker():
    idx = lm.MapIndex()
    idx.worlds[0x3C] = {"id": 0x3C, "edid": "Wasteland", "name": "Capital Wasteland", "bounds": [-35, -25, 25, 35]}
    idx.world_persist[0x3C] = {
        0x11: {"base": lm.MARKER_BASE, "marker": True, "name": "Megaton", "mtype": 3, "x": -70992.0, "y": 2560.0, "z": 0.0, "rz": 0.0, "s": 1.0},
    }
    m = lm.LiveMap(Path("."))
    m._index = idx
    m.state = "ready"
    return m


def test_place_name_from_nearest_marker():
    m = _index_with_marker()
    pose = {"x": -70500.0, "y": 2900.0, "world_id": "0000003C", "world_name": "Capital Wasteland", "cell_name": "", "interior": False}
    assert m.place_name(pose) == "Megaton"
    assert m.place_name(dict(pose, x=-60000.0)) == "Capital Wasteland, near Megaton"
    assert m.place_name(dict(pose, x=40000.0)) is None
    assert m.place_name(dict(pose, cell_name="Craterside Supply")) is None  # named cells keep their own name
    assert m.place_name(dict(pose, interior=True)) is None


def test_found_places_are_kept_per_character(tmp_path):
    m = _index_with_marker()
    pose = {"x": -70000.0, "y": 3000.0, "world_id": "0000003C", "world_name": "Capital Wasteland", "interior": False}
    seen = tmp_path / ".map_seen.json"
    m.note_pose(pose, "Booska", seen)
    marks = m.world_view(pose, "Booska")["markers"]
    assert marks[0]["seen"] is True
    assert m.world_view(pose, "Someone")["markers"][0]["seen"] is False


def test_model_path_normalises_like_the_archives():
    assert lm.model_path("Architecture/Megaton/Wall01.NIF") == r"meshes\architecture\megaton\wall01.nif"
    assert lm.model_path(r"meshes\clutter\cup.nif") == r"meshes\clutter\cup.nif"
    assert lm.model_path("") == ""


def test_outline_keeps_floors_walls_and_their_heights():
    import base64
    floor = [(0, 0, 0, 512, 0, 0, 512, 512, 0), (0, 0, 0, 512, 512, 0, 0, 512, 0)]
    wall = [(0, 0, 0, 512, 0, 0, 512, 0, 300), (0, 0, 0, 512, 0, 300, 0, 0, 300)]   # along y = 0, up to z = 300
    out = lm._outline(floor + wall)
    x0, y0, cs, gw, gh, z0, zq = out["b"]
    assert (x0, y0, z0) == (0, 0, 0) and gw * cs >= 512
    fz, wz = base64.b64decode(out["fz"]), base64.b64decode(out["wz"])
    assert len(fz) > gw * gh * 0.8                  # the whole square floor
    assert all(b >> 4 == 0 and b & 15 == 0 for b in fz)   # all at floor height
    assert 0 < len(wz) <= gw + 2                    # one row of wall cells
    assert max(b & 15 for b in wz) == 15 and min(b >> 4 for b in wz) == 0   # floor to top


def test_real_mesh_outline_when_the_game_is_installed():
    import pytest
    lib = lm.MeshLibrary(Path(__file__).resolve().parents[1], [])
    for model in (r"meshes\architecture\megaton\debris\groundlitterpile01.nif",):
        where, src = lib.locate(model)
        if not where:
            pytest.skip("game meshes not installed")
        shape = lib.outline(lib.read(where, src, model))
        assert shape and (shape["fz"] or shape["wz"])
