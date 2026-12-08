"""Fallout 3 dialogue flow, 2026-12-07 (Children of Atom house, then Megaton):

1. After the first overheard scene no NPC conversation or bark ever played again. The live map's
   once-a-second player_pose and the open mic's listen_for_speech counted as "the player is talking",
   so the 45 s quiet window never ended. The game still walked NPCs together and froze them for each
   refused scene, and alongside the open mic it asked for every scene six times.
2. F7 (mic on) while Buck was talking cancelled the scene and threw his second line away.
3. O key: the line said to Buck was answered by Mother Maya with an unrelated welcome.
4. Mother Maya's sentence was cut at the last space into two clips ("...the word of Atom" / "with our flock").
5. Asked where Confessor Cromwell was, Jericho said "He ain't around here" in Megaton: no lore, no one else listed.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import game_memory
import main as daemon
from sentient_core.model_stream import stream_sentences

ROOT = Path(__file__).resolve().parents[2]
CONTROLLER = (ROOT / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
PRESENTATION = (ROOT / "src" / "Fallout3AIChat" / "presentation.cpp").read_text(encoding="utf-8")


def _sse(text: str) -> bytes:
    return f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}\n".encode("utf-8")


def _isolate_worlds(tmp_path: Path, monkeypatch) -> None:
    worlds_root = tmp_path / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"
    worlds_root.mkdir(parents=True, exist_ok=True)
    world_dir = lambda world_id: str(worlds_root / str(world_id or "default"))
    monkeypatch.setattr(daemon, "get_world_dir", world_dir)
    monkeypatch.setattr(game_memory, "get_world_dir", world_dir)
    monkeypatch.setattr(daemon, "check_and_import_game_database", lambda _world_id: None)
    monkeypatch.setattr(daemon, "check_and_import_custom_lore", lambda _world_id: None)
    monkeypatch.setitem(daemon.sentient_voice.VOICE_CONFIG, "enabled", False)


def _section(source: str, start: str, end: str) -> str:
    i = source.index(start)
    return source[i: source.index(end, i)]


# --- 1. background talk -------------------------------------------------------------------------------------

def test_the_live_map_and_the_open_mic_are_not_the_player_talking(monkeypatch) -> None:
    monkeypatch.setattr(daemon, "active_interactive_count", 0)
    monkeypatch.setattr(daemon, "last_interactive_end", 0.0)
    monkeypatch.setattr(daemon.sentient_voice, "listen_for_speech_auto_vad", lambda *_a, **_k: None)

    pose = {"command": "player_pose", "world_id": "world_flow", "pose": {"x": 0, "y": 0, "z": 0}, "actors": []}
    for _ in range(3):
        daemon.process_request("", "model", json.dumps(pose))
    assert daemon.background_should_wait() is False

    mic = json.loads(daemon.process_request("", "model", json.dumps(
        {"command": "listen_for_speech", "world_id": "world_flow", "timeout": 1})))
    assert mic["status"] == "no_speech"
    assert daemon.background_should_wait() is False

    # A real turn still holds background talk for the quiet window.
    daemon.begin_interactive_request()
    daemon.end_interactive_request()
    assert daemon.background_should_wait() is True


def test_a_refusal_says_when_to_ask_again(monkeypatch) -> None:
    monkeypatch.setattr(daemon, "active_interactive_count", 0)
    monkeypatch.setattr(daemon, "last_interactive_end", time.monotonic() - 30.0)
    busy = json.loads(daemon.player_busy_skip())
    assert busy["status"] == "skipped" and busy["reason"] == "player_busy"
    assert 13.0 <= busy["retry_after"] <= 15.5

    monkeypatch.setattr(daemon, "active_interactive_count", 1)
    assert json.loads(daemon.player_busy_skip())["retry_after"] == daemon.CONVERSATION_QUIET_SECONDS


def test_a_refused_scene_ends_in_the_game_and_is_not_asked_for_again() -> None:
    refused = _section(CONTROLLER, "void WorldTalkRefused(", "void HandleWorldFrame(")
    assert 'v["retry_after"]' in refused and "QuietWorldTalk(" in refused
    for step in ("g_sceneGroup.clear();", "g_radiantRounds = 0;", "ReleaseGather();"):
        assert step in refused

    side = _section(CONTROLLER, "void HandleWorldFrame(", "void HandleFrame(")
    assert side.index('v["status"].Str() == "skipped"') < side.index("QueueSentence(")
    assert "WorldTalkRefused(kind, v);" in side

    main_path = _section(CONTROLLER, "void HandleFrame(", "void TickGather(")
    assert "if (IsSceneKind(kind)) WorldTalkRefused(kind, v);" in main_path
    assert "if (f.last && IsPlayerTurn(kind)) QuietWorldTalk(kPlayerQuietMs);" in main_path

    # No bark and no walking NPCs together while the player is talking.
    scene_tick = _section(CONTROLLER, "void SceneTick()", "void ConversationWatch()")
    assert scene_tick.index("now < g_worldQuietUntil") < scene_tick.index("TryAmbientBark(false)")
    assert scene_tick.index("now < g_worldQuietUntil") < scene_tick.index("StartGather(group)")
    assert "NowMs() < g_worldQuietUntil" in _section(CONTROLLER, "void TickGather()", "void PollPendingWebChat()")


def test_the_player_speaking_drops_world_talk_in_flight() -> None:
    for start, end in (("void SendDialogue(", "void EndConversation("), ("void OnPlayerSpeak()", "void OnDescribe()")):
        body = _section(CONTROLLER, start, end)
        assert 'AbandonWorldTalk("the player spoke");' in body
        assert "QuietWorldTalk(kPlayerQuietMs);" in body


# --- 2. F7 during a scene ------------------------------------------------------------------------------------

def test_a_transcript_while_joining_a_scene_goes_to_whoever_spoke_last() -> None:
    mic = _section(CONTROLLER, "    if (kind == Pending::Mic) {\n        std::string said", "    if (v[\"status\"].Str() == \"skipped\")")
    assert "g_sideId != 0 || g_sceneGroup.size() >= 2" in mic
    assert mic.index("LastSpeakerRefId()") < mic.index("NearestActor(450.0f)")


# --- 3. O key: the person spoken to answers ------------------------------------------------------------------

_CHURCH = [
    {"id": "00000A70", "refId": "00003B49", "name": "Mother Maya", "gender": "female", "race": "Caucasian Old",
     "voice_type": "00019FD5", "distance": 171, "type": "NPC"},
    {"id": "FF001091", "refId": "00041720", "name": "Child of Atom", "gender": "male", "race": "Caucasian Old",
     "voice_type": "0000002D", "distance": 373, "type": "NPC"},
    {"id": "FF001092", "refId": "00041722", "name": "Child of Atom", "gender": "female", "race": "Asian",
     "voice_type": "00019FCB", "distance": 438, "type": "NPC"},
]


TURNS: dict[str, list] = {}


def _speak(monkeypatch, world_id: str, request: dict, reaction: str, player_line: str) -> tuple[dict, str]:
    prompts: list[str] = []

    def fake_model(_key, _model, prompt, history=None, *_args, **_kwargs):
        prompts.append(str(prompt))
        if "NPC Reaction System" in str(prompt):
            TURNS["reaction"] = list(history or [])
            return reaction
        if len(prompts) == 1:
            TURNS["player_line"] = list(history or [])
            return player_line
        return ""

    monkeypatch.setattr(daemon, "call_gemini_api", fake_model)
    response = json.loads(daemon.handle_player_speak("", "unused-model", world_id, request))
    return response, next(p for p in prompts if "NPC Reaction System" in p)


def test_the_o_key_answer_comes_from_the_person_spoken_to(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_o_key"
    response, prompt = _speak(monkeypatch, world_id, {
        "command": "player_speak",
        "prompt": "__AUTO_SPEAK__",
        "active_cell": "Children of Atom",
        "partner_id": "FF001091",
        "target_ref_id": "00041720",
        "player_data": {"name": "Main", "race": "Caucasian", "gender": "Male"},
        "nearby_entities": [dict(e) for e in _CHURCH],
    }, "RESPONDING_NPC: Mother Maya\nREPLY: Welcome to our humble home, traveler.",
        "You're right to be worried about the Brotherhood, Buck.")

    assert response["speaker_id"] == "00041720"  # Buck answers, not Mother Maya
    assert "is the one who answers; the others only listen" in prompt
    assert "actually said" in prompt and "Never just greet or welcome them" in prompt
    assert "output strictly: NONE" not in prompt
    # The model gets a real turn with the player's words. An empty history made the client send
    # "Greet the player.", the source of "Welcome to our humble home, traveler".
    reaction_turn = TURNS["reaction"]
    assert len(reaction_turn) == 1 and reaction_turn[0]["role"] == "user"
    assert "worried about the Brotherhood, Buck" in reaction_turn[0]["text"]
    assert TURNS["player_line"] and "Greet the player" not in json.dumps(TURNS["player_line"])


def test_the_answerer_is_told_what_they_already_said(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    world_id = "world_o_key_repeat"
    key, _name = daemon._resolve_actor_identity(world_id, "00000A70", "Mother Maya", instance_id="00003B49")
    mem = daemon.load_memory(world_id, key)
    mem["short_term"].append({"role": "model", "text": "Welcome to our humble home, traveler."})
    daemon.save_memory(world_id, key, mem)
    _response, prompt = _speak(monkeypatch, world_id, {
        "command": "player_speak",
        "prompt": "__AUTO_SPEAK__",
        "active_cell": "Children of Atom",
        "target_ref_id": "00003B49",
        "player_data": {"name": "Main", "race": "Caucasian", "gender": "Male"},
        "nearby_entities": [dict(e) for e in _CHURCH],
    }, "RESPONDING_NPC: Mother Maya\nREPLY: Sit, and tell me what brought you to Atom.",
        "I appreciate the hospitality, Maya.")

    assert "already said to Main" in prompt and "Welcome to our humble home, traveler." in prompt
    assert "Do not repeat or reword any of it" in prompt


# --- 5. what people know -------------------------------------------------------------------------------------

def test_jericho_knows_where_cromwell_is(tmp_path: Path, monkeypatch) -> None:
    _isolate_worlds(tmp_path, monkeypatch)
    megaton = [
        {"id": "00003B5E", "refId": "00003B5D", "name": "Jericho", "gender": "male", "race": "Caucasian",
         "distance": 210, "type": "NPC"},
        {"id": "000208F7", "refId": "000208F8", "name": "Confessor Cromwell", "gender": "male", "race": "Caucasian Old",
         "distance": 1400, "type": "NPC"},
    ]
    _response, prompt = _speak(monkeypatch, "world_megaton", {
        "command": "player_speak",
        "prompt": "__AUTO_SPEAK__",
        "active_cell": "Megaton",
        "target_ref_id": "00003B5D",
        "player_data": {"name": "Main", "race": "Caucasian", "gender": "Male"},
        "nearby_entities": megaton,
    }, "RESPONDING_NPC: Jericho\nREPLY: Down by the bomb, preaching. Can't miss him.",
        "You wouldn't happen to know where I can find Confessor Cromwell around here?")

    assert "Confessor Cromwell preaches to the Children of Atom around the live bomb" in prompt
    assert "Also here in Megaton right now: Confessor Cromwell (~1400 units away)" in prompt
    assert "Never claim someone listed as here is not around" in prompt


# --- 4. sentences stay whole ---------------------------------------------------------------------------------

def test_a_long_sentence_is_one_voice_clip() -> None:
    reply = ("That is a most noble desire, and it warms my heart to see such fire in your spirit. "
             "I'm Mother Maya, and while I must ensure the sanctity of our traditions, I would be honored to have "
             "you share the word of Atom with our flock one Sunday.")
    words = reply.split(" ")
    emitted: list[str] = []
    stream_sentences([_sse(w + " ") for w in words] + [b"data: [DONE]\n"], emitted.append)
    assert emitted == [
        "That is a most noble desire, and it warms my heart to see such fire in your spirit.",
        "I'm Mother Maya, and while I must ensure the sanctity of our traditions, I would be honored to have "
        "you share the word of Atom with our flock one Sunday.",
    ]


def test_a_run_on_sentence_splits_at_a_clause_not_mid_phrase() -> None:
    run_on = ("We walked the long road past the ruins of the old capital and the burned out towns along the river, "
              "and we never once saw another living soul out there in all that dust and silence and ash "
              "until the night the caravan lights came over the ridge and we finally knew we were not alone")
    assert len(run_on) > 260
    emitted: list[str] = []
    stream_sentences([_sse(w + " ") for w in run_on.split(" ")] + [_sse("."), b"data: [DONE]\n"], emitted.append,
                     max_chars=260)
    assert len(emitted) == 2
    assert emitted[0].endswith("along the river,")
    assert emitted[1].startswith("and we never once")


# --- 6. Jenny Stahl through the desktop (Megaton, 13:50) ------------------------------------------------------
# The game held two settlers; the AI's scene director cast Ken Tucker and Jenny Stahl instead. Lines were matched
# only against the held group plus actors within 2200 units of the player. As the player walked off, Jenny's last
# line found nobody (played through the desktop WAV), and Ken's went to another settler via "Megaton Settler".

def test_a_cast_speaker_is_found_by_ref_even_outside_the_pool() -> None:
    who = _section(CONTROLLER, "const ActorInfo* SpeakerFor(", "std::uint32_t QueueSentence(")
    assert "ActorInfo* outside = nullptr" in who
    by_ref = who.index("if (ref && FindActor(ref, *outside) && !outside->dead) return outside;")
    assert by_ref < who.index("std::string nameLow = Lower(name);")
    queue = _section(CONTROLLER, "std::uint32_t QueueSentence(", "void AdoptSceneSpeaker(")
    assert 'SpeakerFor(line.speaker, s["speaker_id"].Str(), pool, &outside)' in queue
    assert "return line.speakerRefId;" in queue


def test_a_generic_name_never_hands_a_line_to_a_different_person() -> None:
    who = _section(CONTROLLER, "const ActorInfo* SpeakerFor(", "std::uint32_t QueueSentence(")
    assert "if (!sid.empty() && disp == raw) continue;" in who
    assert "(sid.empty() && !raw.empty() && (nameLow.find(raw)" in who


def test_the_ai_cast_joins_the_scene_without_a_movement_hold() -> None:
    adopt = _section(CONTROLLER, "void AdoptSceneSpeaker(", "void ApplyListenDirectorResult(")
    assert "!IsGroupScene(kind)" in adopt and "g_sceneGroup = std::move(cast);" in adopt
    assert "HoldForScene(" not in CONTROLLER
    assert CONTROLLER.count("AdoptSceneSpeaker(kind, QueueSentence(") == 4  # streamed + final list, both slots
    send = _section(CONTROLLER, "void SendScene(", "void OnTalk() {")
    assert "g_sceneHeard.clear();" in send
    radiant = _section(CONTROLLER, "    g_sceneGroup = cast;\n", "DispatchWorld(Pending::Radiant")
    assert "g_sceneHeard.clear();" in radiant


# --- Megaton 14:20: Jenny Stahl's bark, asked for outside, played in The Brass Lantern through the desktop -----

def test_a_cell_change_drops_world_talk_on_the_main_slot_and_keeps_listen_in() -> None:
    cell = _section(CONTROLLER, "void OnCellChanged() {", "\n}\n")
    assert "const bool worldTalkPending = IsSceneKind(g_pending);" in cell
    assert "|| worldTalkPending) EndConversation(true);" in cell
    assert "g_listenMode = g_listenWanted;" in cell and "keepListen" not in cell


def test_world_talk_from_someone_who_is_not_here_is_dropped_not_played_on_the_desktop() -> None:
    queue = _section(CONTROLLER, "std::uint32_t QueueSentence(", "void AdoptSceneSpeaker(")
    drop = queue.index("if (worldTalk && !line.speaker.empty() && !line.speakerRefId) {")
    assert drop < queue.index("QueueLine(line);")
    assert "return 0;" in queue[drop: drop + 300]
    assert CONTROLLER.count("conversation, IsSceneKind(kind)") == 3
    assert CONTROLLER.count("false, IsSceneKind(kind)") == 3  # the open-mic side slot too
    assert "ReportLine(line.lineKey, LineFate::Dropped);" in queue[drop: drop + 300]  # never recorded as heard


# --- Megaton 17:05: the AI cast Jericho, Cromwell and two settlers spread across town --------------------------
# Candidate groups reached 2200 units from the player and only had to be within 550 of the anchor, so a "group"
# could be scattered across Megaton. Overheard scenes are now between people standing together near the player.

def test_overheard_scenes_are_only_offered_within_earshot() -> None:
    assert "constexpr float kOverhearUnits = 1000.0f;" in CONTROLLER
    send = _section(CONTROLLER, "void SendScene(", "\n}\n")
    assert "CollectCandidateGroups(kOverhearUnits)" in send and "CollectGroup(kOverhearUnits, 1)" in send
    assert "CollectCandidateGroups(2200.0f)" not in CONTROLLER


def test_everyone_in_a_group_stands_together_not_only_near_the_anchor() -> None:
    groups = _section(CONTROLLER, "std::vector<std::vector<ActorInfo>> CollectCandidateGroups(float maxRadius) {", "\n}\n")
    link = groups.index("bool together = true;")
    assert "apart = ActorDistance(cl.actors[k].ref, nb.actor->ref);" in groups[link: link + 400]
    assert groups.index("if (!together) continue;") < groups.index("used.insert(nb.actor->refId);")


def test_a_line_the_player_cannot_hear_is_not_played() -> None:
    queue = _section(CONTROLLER, "std::uint32_t QueueSentence(", "void AdoptSceneSpeaker(")
    gate = queue.index("if (SceneLineFate(line.speakerRefId, line.sceneRequest, why) == LineFate::Dropped) {")
    assert gate < queue.index("QueueLine(line);") and "return 0;" in queue[gate: gate + 400]
    tick = _section(PRESENTATION, "void PresentationTick()", "\n}\n")
    fate = tick.index("next.fate = WorldLineFate(next.spec.speakerRefId, next.spec.sceneRequest);")
    assert fate < tick.index("Begin(line, ")
    assert "ReportLine(next.spec, LineFate::Dropped);" in tick[fate: tick.index("Begin(line, ")]


def test_group_gaze_is_scoped_to_native_playback_and_leaves_furniture_alone() -> None:
    gather = _section(CONTROLLER, "void StartGather(", "void ShowPrivacyOnce()")
    assert gather.index("if (d <= kEarshotUnits)") < gather.index("!UsingFurniture(cast[i].ref)")
    assert gather.index("!UsingFurniture(cast[i].ref)") < gather.index('"StartConversation "')
    partner = _section(CONTROLLER, "bool CanTrackPartner(", "\n}\n")
    assert "SameInteriorCell" in partner and partner.count("WithinHeadTurn(") == partner.count("HasLineOfSight(") == 2
    begin = _section(PRESENTATION, "void Begin(const Line& line, LineFate fate)", "\n}\n")
    assert "if (fromNpc) BeginLineLook(" in begin
    end = _section(CONTROLLER, "void EndConversation(", "void StartMicListen(")
    assert "StopAllLines(touchWorld);" in end


# --- "Walls and floors must be considered" (2026-12-07) -----------------------------------------------------------

GAME_STATE = (ROOT / "src" / "Fallout3AIChat" / "game_state.cpp").read_text(encoding="utf-8")


def test_hearing_stops_at_doors_walls_and_floors() -> None:
    hears = _section(GAME_STATE, "Hearing PlayerHears(TESObjectREFR* who, float range) {", "\n}\n")
    # another cell (through a door) is never heard
    assert "cw->worldSpace != cp->worldSpace)) return Hearing::OtherPlace;" in hears
    assert "if (d > range) return Hearing::TooFar;" in hears
    assert "if (d <= kThroughWallUnits) return Hearing::Heard;" in hears  # right beside a door or thin wall
    assert "return Hearing::Blocked;" in hears
    floor = _section(GAME_STATE, "bool FloorBetween(", "\n}\n")
    assert "return up > kStoryUnits && across < 2.0f * up;" in floor
    # indoors the engine's own line of sight, either way round
    assert "Eval(kEvalGetLineOfSight, who, player) != 0.0 || Eval(kEvalGetLineOfSight, player, who) != 0.0" in hears


def test_a_conversation_is_heard_where_it_happens() -> None:
    heard = _section(CONTROLLER, "bool LineHeard(std::uint32_t speakerRef, Hearing& why) {", "bool GroupHeard(")
    assert "if (why != Hearing::Blocked) return false;" in heard
    assert "apart <= kTogetherUnits && PlayerHears(cur.ref, kOutOfHearingUnits) == Hearing::Heard" in heard


def test_only_conversations_the_player_can_hear_are_offered() -> None:
    send = _section(CONTROLLER, "void SendScene(Pending kind, const char* command, bool isContinue, bool fromKey = false) {", "\n}\n")
    assert "return !GroupHeard(g);" in send
    assert "if (!group.empty() && !GroupHeard(group)) group.clear();" in send


def test_nobody_in_earshot_never_switches_listen_in_off() -> None:
    send = _section(CONTROLLER, "void SendScene(Pending kind, const char* command, bool isContinue, bool fromKey = false) {", "\n}\n")
    assert "g_listenMode = false;" not in send
    assert 'if (kind == Pending::Listen && fromKey) HudMessage("Nobody in earshot yet.", 2.0f);' in send
    listen = _section(CONTROLLER, "void OnListen() {", "void OnPlayerSpeak() {")
    assert 'SendScene(Pending::Listen, "listen_to_conversation", false, true);' in listen


# --- "It should almost never do ambient barks when NPCs are in groups" (2026-12-07, both Fallouts) -----------------


def test_listen_requests_offer_only_people_the_player_hears() -> None:
    send = _section(CONTROLLER, "void SendScene(Pending kind, const char* command, bool isContinue, bool fromKey = false) {", "\n}\n")
    assert '",\\"nearby_entities\\":" + HeardNearbyJson(kOverhearUnits) +' in send
    assert "NearbyJson(" not in send.replace("HeardNearbyJson(", "")
    heard = _section(GAME_STATE, "std::string HeardNearbyJson(float range) {", "\n}\n")
    assert "if (!a.ref || PlayerHears(a.ref, range) != Hearing::Heard) continue;" in heard


def _bark_actor(i: int, name: str, dist: float) -> dict:
    return {"id": f"0001{i:04X}", "refId": f"00AB{i:04X}", "name": name, "entityType": "npc", "class": "Settler",
            "distance": dist}


def _bark_scene(monkeypatch, reply: dict, *, groups: bool = True, since_bark: int = 0):
    from sentient_core import dm_director

    empty = dm_director.load_dm_snapshot("")  # no world: the default campaign state, no database
    monkeypatch.setattr(dm_director, "load_dm_snapshot", lambda *_a, **_k: empty)
    world = "world_groups_before_barks"
    dm_director.reset_listen_scene_history(world)
    if since_bark:
        dm_director._LISTEN_SCENE_STATE[dm_director._world_key(world)] = {
            **dm_director._default_listen_state(), "conversations_since_last_bark": since_bark}
    ann, bob = _bark_actor(1, "Ann", 300.0), _bark_actor(2, "Bob", 350.0)
    cal, far = _bark_actor(3, "Cal", 500.0), _bark_actor(4, "Far Fred", 1900.0)
    prompts: list[str] = []

    def llm(system: str, prompt: str) -> str:
        prompts.append(system + "\n" + prompt)
        return json.dumps(reply)

    result = dm_director.direct_listen_scene(
        world, [ann, bob] if groups else [cal], llm_call=llm,
        candidate_groups=[[ann, bob]] if groups else [], nearby_entities=[ann, bob, cal, far])
    return result, prompts[0]


def test_a_group_in_earshot_talks_instead_of_barking(monkeypatch) -> None:
    result, prompt = _bark_scene(monkeypatch, {"action": "bark", "npc_id": "00010001", "direction": "Ann mutters about her knees."})
    assert result["mode"] == "conversation" and result["bark_actor"] is None
    assert [p["name"] for p in result["participants"]] == ["Ann", "Bob"]
    assert "knees" not in result["dm_beat"]
    assert "Eligible for Ambient Bark" not in prompt and '"action":"continue|switch_group"' in prompt


def test_a_rare_breather_goes_to_a_bystander_never_a_group_member_or_someone_far(monkeypatch) -> None:
    result, prompt = _bark_scene(monkeypatch, {"action": "bark", "npc_id": "00010001", "direction": "A remark."}, since_bark=6)
    assert result["mode"] == "bark" and result["bark_actor"]["name"] == "Cal"
    assert "Far Fred" not in prompt and 'npc_id="00010001"' not in prompt


def test_with_nobody_in_a_group_a_solo_remark_still_plays(monkeypatch) -> None:
    result, _ = _bark_scene(monkeypatch, {"action": "bark", "npc_id": "00010003", "direction": "Cal grumbles."}, groups=False)
    assert result["mode"] == "bark" and result["bark_actor"]["name"] == "Cal"


# --- "They are talking from so far away ... look at this from the whole project" (2026-12-07, both Fallouts) -------
# Primm/Megaton retests: the cast of a scene stood 1300-3200 units apart (people walking past each other), the scene
# kept going after they split up, and lines played one by one through doubtful hearing, so a conversation came in
# pieces from across the map. A scene is now held by a real conversation circle, and it ends when the circle does.


def test_a_scene_is_offered_only_to_people_really_standing_together() -> None:
    assert "constexpr float kCircleUnits = 300.0f;" in CONTROLLER
    assert "constexpr float kCircleFloorUnits = 120.0f;" in CONTROLLER
    assert "constexpr std::uint64_t kSettledMs = 2500;" in CONTROLLER
    groups = _section(CONTROLLER, "std::vector<std::vector<ActorInfo>> CollectCandidateGroups(float maxRadius) {", "\n}\n")
    assert "Settled(a, now)" in groups[: groups.index("candidates.push_back(a);")]  # passers-by are no conversation
    assert "const float kPairDist = kCircleUnits;" in groups
    assert "if (d <= kPairDist && Together(anchor, other))" in groups
    assert "together = apart <= kPairDist && Together(cl.actors[k], *nb.actor);" in groups
    # The last cast is offered again only while all of them still stand together, not while each is near the player.
    assert "stillACircle = Together(activeValid[i], activeValid[k], 60.0f);" in groups
    assert "1400.0f" not in groups
    settled = _section(CONTROLLER, "bool Settled(const ActorInfo& a, std::uint64_t now) {", "\n}\n")
    assert "UsingFurniture(a.ref)" in settled and "kSettledMs" in settled
    together = _section(CONTROLLER, "bool Together(const ActorInfo& a, const ActorInfo& b, float slack", "\n}\n")
    assert "<= kCircleFloorUnits" in together and "<= kCircleUnits + slack" in together


def test_a_scene_stays_with_its_circle_and_only_its_people_end_it() -> None:
    assert "BindSceneCircle(" in _section(CONTROLLER, "void SendScene(", "\n}\n")
    check = _section(CONTROLLER, "void CheckSceneCircle(std::uint64_t now) {", "\n}\n")
    for why in ('" is dead"', '" has other things to do"', '" walked off"', '" is no longer with the others"'):
        assert why in check
    # "If I walk away a conversation shouldn't stop": the player's hearing ends nothing; a door does.
    assert "PlayerHears(" not in check and "hear them" not in check
    assert 'return EndSceneCircle("the player left");' in check
    assert "if (!FindActor(id, cur) || !cur.ref) continue;" in check  # too far from the player to look at: still talking
    end = _section(CONTROLLER, "void EndSceneCircle(const std::string& why) {", "\n}\n")
    assert "CancelActive();" in end and "DropSceneLines(g_circle.request);" in end
    frame = _section(CONTROLLER, "void ControllerFrame() {", "\n}\n")
    assert frame.index("SceneCircleTick();") < frame.index("SceneTick();")
    drop = _section(PRESENTATION, "void DropSceneLines(std::uint32_t sceneRequest) {", "\n}\n")
    assert "ReportLine(it->spec, LineFate::Dropped);" in drop and "it = g_lines.erase(it);" in drop


# "If I get too far away it slowly goes quiet and if I come back I can hear them again" (2026-12-07): every line of a
# scene under way is said by its NPC in the world, so the game's own 3D sound fades it; only the words need hearing.
def test_a_conversation_the_player_walks_away_from_goes_on_and_fades_like_normal() -> None:
    fate = _section(CONTROLLER, "LineFate SceneLineFate(", "\n}\n")
    assert "return heard ? LineFate::Heard : LineFate::Dropped;" in fate  # a remark keeps the hearing rule
    assert "return heard ? LineFate::Heard : LineFate::OutOfEarshot;" in fate  # a scene line is said all the same
    assert "if (g_circle.ended) return LineFate::Dropped;" in fate
    begin = _section(PRESENTATION, "void Begin(const Line& line, LineFate fate) {", "\n}\n")
    assert "ReportLine(s, fate);" in begin
    assert "if (!fromNpc && s.worldTalk)" in begin  # world talk is never played flat through the desktop speakers
    assert "else if (!fromNpc) PlayFromSpeakers(s.audioFile);" in begin
    tick = _section(PRESENTATION, "void PresentationTick()", "\n}\n")
    assert "!next.subtitleShown && next.fate == LineFate::Heard" in tick  # the words show only while it is heard
    assert "Begin(line, line.subtitleShown ? LineFate::Heard : line.fate);" in tick
    report = _section(CONTROLLER, "void FlushLineReports() {", "\n}\n")
    assert '",\\"unheard\\":" + KeyList(g_unheardLineKeys)' in report
    assert "fate == LineFate::OutOfEarshot ? g_unheardLineKeys" in _section(CONTROLLER, "void ReportLine(const std::string& lineKey, LineFate fate) {", "\n}\n")
    place = _section(GAME_STATE, "const void* PlayerPlacePtr() {", "\n}\n")
    assert "if (cell->worldSpace) return cell->worldSpace;" in place  # the open world is one place


def test_fallout3_ends_a_scene_in_the_slot_it_was_written_in() -> None:
    end = _section(CONTROLLER, "void EndSceneCircle(const std::string& why) {", "\n}\n")
    assert 'AbandonWorldTalk("the scene ended");' in end  # the side slot tells the AI too (scene_cancelled)
    radiant = _section(CONTROLLER, "void BeginRadiant(const std::vector<ActorInfo>& cast, bool cont) {", "\n}\n")
    assert "BindSceneCircle(g_sceneRequest, cast);" in radiant


def test_fallout3_walking_into_a_named_part_of_the_open_world_is_not_leaving() -> None:
    cell = _section(CONTROLLER, "void OnCellChanged() {", "\n}\n")
    assert cell.index("if (place && g_place && place == g_place) {") < cell.index('AbandonWorldTalk("the player left");')
    frame = _section(CONTROLLER, "void ControllerFrame() {", "\n}\n")
    assert frame.index("WorldEventsPollCell(menu);") < frame.index("if (const void* place = PlayerPlacePtr()) g_place = place;")
