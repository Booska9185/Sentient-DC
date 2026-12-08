"""Heads in a conversation in Fallout 3 (2026-12-07), the same fix as New Vegas.

The user: "their heads keep going sideways when talking", "in both games". A standing NPC a conversation held
(SetRestrained 1) was frozen facing wherever they happened to face, and the engine's head tracking then twisted the
neck up to 120-180 degrees toward the one they talked with, the player or a passer-by: our own Look is only sent within
35 degrees, so the engine's default head-track slot picked the target instead. Standing NPCs the plugin holds now turn
their body toward the people they talk with, and the head of everyone in a conversation stays within 35 degrees.
"""
from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "Fallout3AIChat"
CONTROLLER = (SRC / "controller.cpp").read_text(encoding="utf-8")
GAME_STATE = (SRC / "game_state.cpp").read_text(encoding="utf-8")
GAME_STATE_H = (SRC / "game_state.h").read_text(encoding="utf-8")
RTTI_VFUNCS = ROOT / "decompiled" / "rtti_vfuncs.csv"


def _section(source: str, start: str, end: str) -> str:
    i = source.index(start)
    return source[i: source.index(end, i)]


def test_the_head_clamp_calls_the_real_highprocess_virtuals() -> None:
    clamp = _section(GAME_STATE, "bool ClampActorHeadTrack(TESObjectREFR* ref, bool letGo) {", "\n}\n")
    assert "!= 0x00E15224u) return false;" in clamp  # only a HighProcess (RTTI vtable of HighProcess)
    assert "+ 0x60);" in clamp  # MobileObject's process (FOSE GameObjects.h: HighProcess* unk60)
    slots = {}
    with RTTI_VFUNCS.open(encoding="utf-8", newline="") as fh:
        for row in csv.reader(fh):
            if row[:2] == ["HighProcess", "0x00E15224"] and row[2] == "0x0":
                slots[int(row[4], 16)] = int(row[5], 16)
    # hold timer setter, clear all head-track targets, active head-track target
    assert slots[0x264] == 0x0073BB70 and "vtable[0x264 / sizeof(std::uintptr_t)]" in clamp
    assert slots[0x658] == 0x00739A50 and "vtable[0x658 / sizeof(std::uintptr_t)]" in clamp
    assert slots[0x670] == 0x00730940 and "vtable[0x670 / sizeof(std::uintptr_t)]" in clamp
    assert "(procPtr, 2.0f);" in clamp
    # a target outside the 35 degree cone (WithinHeadTurn, the gaze code's own test) is let go
    assert "SamePlace(ref, target) && WithinHeadTurn(ref, target)" in clamp


def test_actors_are_found_without_reading_the_whole_cell() -> None:
    assert "TESObjectREFR* LoadedActorRef(std::uint32_t refId);" in GAME_STATE_H
    find = _section(GAME_STATE, "TESObjectREFR* LoadedActorRef(std::uint32_t refId) {", "\n}\n")
    assert "reinterpret_cast<LookupFormByIdFn>(0x00455190)(refId)" in find  # FOSE GameAPI.cpp, FALLOUT_VERSION_1_7
    assert "kFormType_ACHR" in find and "kFormType_ACRE" in find and "refId == 0x14" in find
    heading = _section(GAME_STATE, "bool RefHeadingDegrees(TESObjectREFR* ref, float& degrees) {", "\n}\n")
    assert "ref->rotZ * 57.2957795f" in heading


def test_a_standing_npc_talking_with_the_player_turns_to_face_them() -> None:
    stage = _section(CONTROLLER, "void Stage(std::uint32_t refId, bool on) {", "\n}\n")
    held = stage.index('if (Run(Ref(refId) + "SetRestrained 1")) {')
    assert held < stage.index("if (RefPosition(Player(), px, py, pz)) TurnToward(refId, actor.ref, px, py);")
    assert "UsingFurniture(actor.ref) || Restrained(actor.ref)) return;" in stage  # a seated NPC keeps their seat
    assert "g_turnTo.erase(refId);" in stage[stage.index("} else if (g_directHold == refId) {"):]


def test_a_held_circle_faces_the_middle_of_the_others() -> None:
    face = _section(CONTROLLER, "void FaceCircle() {", "\n}\n")
    assert "if (g_circle.coming.count(id)) continue;" in face
    assert "if (!HeldByUs(m.first) || UsingFurniture(m.second)) continue;" in face
    assert "!SamePlace(m.second, o.second) || !RefPosition(o.second, x, y, z)" in face
    assert "TurnToward(m.first, m.second, sx / static_cast<float>(n), sy / static_cast<float>(n));" in face
    assert "FaceCircle();" in _section(CONTROLLER, "void HoldCircle() {", "\n}\n")
    admit = _section(CONTROLLER, "bool AdmitToCircle(std::uint32_t refId) {", "\n}\n")
    assert admit.index("HoldMember(who);") < admit.index("FaceCircle();")
    coming = _section(CONTROLLER, "bool CheckComing(std::uint64_t now) {", "\n}\n")
    assert coming.index("HoldMember(w);") < coming.index("FaceCircle();")
    held = _section(CONTROLLER, "bool HeldByUs(std::uint32_t id) {", "\n}\n")
    assert "id == g_directHold" in held and "g_heldActors" in held


def test_the_turn_is_a_few_quick_steps_that_give_up_if_refused() -> None:
    assert "constexpr float kFaceTurnCos = 0.9063f;" in CONTROLLER  # more than 25 degrees off
    assert "constexpr float kTurnStepDegrees = 15.0f;" in CONTROLLER
    assert "constexpr std::uint64_t kTurnStepMs = 40;" in CONTROLLER
    toward = _section(CONTROLLER, "void TurnToward(std::uint32_t refId, TESObjectREFR* ref, float x, float y) {", "\n}\n")
    assert "FacePointAngleDegrees(ref, x, y, kFaceTurnCos, heading)" in toward
    assert "static_cast<int>(180.0f / kTurnStepDegrees) + 3" in toward
    tick = _section(CONTROLLER, "void ConversationHeadsTick(std::uint64_t now) {", "\n}\n")
    assert "HeldByUs(it->first) ? LoadedActorRef(it->first) : nullptr" in tick
    assert "--it->second.stepsLeft < 0 || !RefHeadingDegrees(ref, current)" in tick
    assert "std::remainder(it->second.heading - current, 360.0f)" in tick
    assert 'Run(Ref(it->first) + "SetAngle Z " + angle);' in tick


def test_everyone_in_a_conversation_keeps_their_head_within_35_degrees() -> None:
    tick = _section(CONTROLLER, "void ConversationHeadsTick(std::uint64_t now) {", "\n}\n")
    assert "g_nextHeadClamp = now + 50;" in tick
    assert "std::set<std::uint32_t> ids(g_heldActors.begin(), g_heldActors.end());" in tick
    assert "if (g_circle.request && !g_circle.ended) ids.insert(g_circle.cast.begin(), g_circle.cast.end());" in tick
    assert "{g_directHold, g_targetRef, g_lineLook.speaker, g_lineLook.partner}" in tick and "id != 0x14" in tick
    assert "ClampActorHeadTrack(ref) && now >= g_clampLogAt[id]" in tick
    frame = _section(CONTROLLER, "        SceneTick();\n", "\n    }\n")
    assert "ConversationHeadsTick(NowMs());" in frame


def test_no_turning_survives_a_load_or_a_release() -> None:
    load = _section(CONTROLLER, "void ControllerOnLoad(const std::string& savedCheckpointId) {", "\n}\n")
    assert "g_turnTo.clear();" in load
    assert "g_turnTo.clear();" in _section(CONTROLLER, "void ControllerOnNewGame() {", "\n}\n")
    release = _section(CONTROLLER, "void ReleaseHeldActors() {", "\n}\n")
    assert release.index("continue;") < release.index("g_turnTo.erase(id);")  # still talking with the player
