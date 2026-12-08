"""Forced conversations in Fallout 3 (2026-12-07), the same as New Vegas ("do this for fallout 3 as well").

The user: "FORCE THE NPCS TO DO WHAT WE WANT", the time to start a conversation "as low as possible", "2-5 NPCs", and
"let the DM have NPCs speak twice or once or just listen". The engine's line of sight answers within the looker's view,
so someone with their back turned read as "behind a wall or floor" and nothing was ever said.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "Fallout3AIChat"
CONTROLLER = (SRC / "controller.cpp").read_text(encoding="utf-8")
GAME_STATE = (SRC / "game_state.cpp").read_text(encoding="utf-8")
PRESENTATION = (SRC / "presentation.cpp").read_text(encoding="utf-8")
PRESENTATION_H = (SRC / "presentation.h").read_text(encoding="utf-8")
PLUGIN_MAIN = (SRC / "plugin_main.cpp").read_text(encoding="utf-8")
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")


def _section(source: str, start: str, end: str) -> str:
    i = source.index(start)
    return source[i: source.index(end, i)]


def test_someone_facing_away_is_not_behind_a_wall() -> None:
    hears = _section(GAME_STATE, "Hearing PlayerHears(TESObjectREFR* who, float range) {", "\n}\n")
    los = hears.index("Eval(kEvalGetLineOfSight, who, player) != 0.0 || Eval(kEvalGetLineOfSight, player, who) != 0.0")
    assert los < hears.index("if (Faces(who, player) || Faces(player, who)) return Hearing::Blocked;")
    faces = _section(GAME_STATE, "bool Faces(TESObjectREFR* from, TESObjectREFR* to) {", "\n}\n")
    assert "std::cos(std::atan2(dx, dy) - from->rotZ) >= 0.5f" in faces


def test_listen_in_makes_a_conversation_when_nobody_is_talking() -> None:
    send = _section(CONTROLLER, "void SendScene(Pending kind, const char* command, bool isContinue, bool fromKey = false) {", "\n}\n")
    assert send.index("ForceConversation(NowMs())") < send.index("CollectGroup(kOverhearUnits, 1)")
    force = _section(CONTROLLER, "bool ForceConversation(std::uint64_t now) {", "\n}\n")
    assert "PlayerHears(a.ref, kOverhearUnits) == Hearing::Heard" in force
    assert "const int others = Rand(1, (std::min)(4, static_cast<int>(pool.size())));" in force
    seat = force.index("} else if (UsingFurniture(a.ref)) {")
    assert seat < force.index("pool.push_back({&a, apart, true});")
    # nobody walks unless the scene was really sent; the scene is sent at once, while they walk
    dispatch = force.index("if (!DispatchWorld(Pending::Listen,")
    assert dispatch < force.index('"StartConversation " + FormIdHex(anchor->refId) + " SentMeet"')
    assert force.index("g_forcedCast = std::move(forced);") < force.index("BindSceneCircle(g_sceneRequest, cast);")
    assert '\\"quick_start\\":true,\\"forced_cast\\":true' in force
    free = _section(CONTROLLER, "bool FreeToTalk(const ActorInfo& a, std::uint64_t now) {", "\n}\n")
    for rule in ("!IsPlayerTeammate(a.ref)", "!Resting(a.refId, now)", "!InCombat(a.ref)", "CanConverse(a)"):
        assert rule in free


def test_everyone_standing_is_held_until_the_conversation_ends() -> None:
    hold = _section(CONTROLLER, "void HoldMember(const ActorInfo& a) {", "\n}\n")
    for rule in ("UsingFurniture(a.ref)", "IsPlayerTeammate(a.ref)", "Restrained(a.ref)", "g_circle.coming.count(a.refId)"):
        assert rule in hold
    bind = _section(CONTROLLER, "                     const std::vector<std::vector<ActorInfo>>& offered) {", "\n}\n")
    assert bind.index("ReleaseHeldActors();") < bind.index("g_circle = SceneCircle{};") < bind.index("HoldCircle();")
    assert "ReleaseHeldActors();" in _section(CONTROLLER, "void EndSceneCircle(const std::string& why) {", "\n}\n")
    check = _section(CONTROLLER, "void CheckSceneCircle(std::uint64_t now) {", "\n}\n")
    over = check.index("if (!SceneStillRunning(g_circle.request) && !LinesPlaying()) {")
    assert "ReleaseHeldActors();" in check[over: over + 200]
    release = _section(CONTROLLER, "void ReleaseHeldActors() {", "\n}\n")
    assert '"SetRestrained 0"' in release and '"evp"' in release
    # someone the player is talking with stays where they are: Stage lets them go when that talk ends
    assert "if (id == g_targetRef && !g_directHold) {" in release
    cell = _section(CONTROLLER, "void OnCellChanged() {", "\n}\n")
    assert cell.index("ReleaseHeldActors();") < cell.index('AbandonWorldTalk("the player left");')


def test_a_save_made_mid_conversation_lets_them_go_after_loading() -> None:
    assert "constexpr UInt32 kRecordHeld = 'HELD';" in PLUGIN_MAIN
    save = _section(PLUGIN_MAIN, "void SaveCallback(void*) {", "\n}\n")
    assert "ControllerHeldActors()" in save and "kRecordHeld" in save
    load = _section(PLUGIN_MAIN, "void LoadCallback(void*) {", "\n}\n")
    assert "g_serial->ResolveRefID(id, &now)" in load
    assert load.index("ControllerOnLoad(checkpoint);") < load.index("ControllerReleaseAfterLoad(held);")
    tick = _section(CONTROLLER, "void ReleaseAfterLoadTick(std::uint64_t now) {", "\n}\n")
    assert "Restrained(a.ref)" in tick and '"SetRestrained 0"' in tick
    assert "ReleaseAfterLoadTick(NowMs());" in CONTROLLER
    assert "g_heldActors.clear();" in _section(CONTROLLER, "void ControllerOnLoad(const std::string& savedCheckpointId) {", "\n}\n")


def test_a_line_waits_for_someone_still_walking_over() -> None:
    assert "Waiting = 3" in PRESENTATION_H
    fate = _section(CONTROLLER, "LineFate SceneLineFate(", "\n}\n")
    assert "if (g_circle.coming.count(speakerRef)) return LineFate::Waiting;" in fate
    tick = _section(PRESENTATION, "void PresentationTick()", "\n}\n")
    assert tick.index("if (next.fate == LineFate::Waiting) {") < tick.index("Begin(line, ")
    coming = _section(CONTROLLER, "bool CheckComing(std::uint64_t now) {", "\n}\n")
    assert "HoldMember(w);" in coming and "now >= g_circle.comeBy" in coming
    assert 'EndSceneCircle("nobody came over");' in coming
    check = _section(CONTROLLER, "void CheckSceneCircle(std::uint64_t now) {", "\n}\n")
    assert check.index("if (g_circle.coming.count(id)) continue;") < check.index('" walked off"')


def test_a_conversation_starts_as_fast_as_it_can() -> None:
    tick = _section(CONTROLLER, "void SceneTick() {", "\n}\n")
    listen = _section(tick, "if (g_listenMode) {", "\n    }\n")
    assert "g_nextContinueAt = now + 800;" not in listen and "Secs(22, 35)" not in listen and "Secs(3, 6)" in listen
    assert "g_worldReady = true;\n        g_nextRadiantAt = now + 1500;" in CONTROLLER
    assert "g_nextRadiantAt = now + Secs(2, 4);" in _section(CONTROLLER, "void OnCellChanged() {", "\n}\n")
    assert "llm_call=_dm_llm_call if (has_dm_casting_context and not quick_start) else None," in MAIN
    assert "nearby_entities=[] if forced_cast else nearby_entities," in MAIN


def test_people_who_just_talked_get_on_with_their_business() -> None:
    groups = _section(CONTROLLER, "std::vector<std::vector<ActorInfo>> CollectCandidateGroups(float maxRadius) {", "\n}\n")
    assert "!(g_listenMode && Resting(a.refId, now))" in groups
    assert "RestCast();" in _section(CONTROLLER, "void EndSceneCircle(const std::string& why) {", "\n}\n")


def test_the_director_decides_who_speaks_not_a_turn_order() -> None:
    sys.path.insert(0, str(ROOT))
    from sentient_core import dialogue_context

    rules = " ".join(dialogue_context.LISTEN_MULTI_RULES)
    assert "not everyone has to talk" in rules
    assert "speak two or three times" in rules and "only listen and say nothing" in rules
    assert "Never go round the circle in turns" in rules
