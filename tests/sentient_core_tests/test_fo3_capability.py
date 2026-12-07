"""Fallout 3 capability guards: hotkeys, prompts, and lip cache stay on this game."""
from __future__ import annotations

from pathlib import Path

import fo3_lip
import prompt_generator
from sentient_core.web_panel import DEFAULT_HOTKEYS, normalize_hotkey


def test_default_hotkeys_avoid_vats_and_keep_full_function_key_names() -> None:
    assert DEFAULT_HOTKEYS["HOTKEY_TALK"] == "F6"
    assert DEFAULT_HOTKEYS["MICROPHONE_HOTKEY"] == "F7"
    assert DEFAULT_HOTKEYS["HOTKEY_LISTEN"] == "F8"
    assert DEFAULT_HOTKEYS["HOTKEY_DESCRIBE"] == "F10"
    assert "V" not in DEFAULT_HOTKEYS.values()
    assert normalize_hotkey("V", "F7") == "F7"
    assert normalize_hotkey("vk_f7", "F6") == "F7"
    assert normalize_hotkey("F10", "F6") == "F10"
    assert normalize_hotkey("NUMPAD1", "F8") == "F8"
    assert normalize_hotkey("1", "F6") == "F6"
    assert normalize_hotkey("not-a-key", "F8") == "F8"


def test_narrator_prompt_uses_fallout3_quest_examples() -> None:
    text, title = prompt_generator.get_dynamic_dm_prompt(
        "world",
        {},
        ("Wanderer", "Caucasian", "male", "Survivor", ""),
        {},
    )
    assert title == "The Capital Wasteland Chronicler"
    assert "G.E.C.K." in text
    assert "Declaration of Independence" in text
    for leaked in ("Caius", "Dwemer", "Keening", "Sunder", "Vvardenfell", "Morrowind"):
        assert leaked not in text


def test_lip_cache_dirs_stay_inside_fallout3(tmp_path: Path) -> None:
    dirs = fo3_lip.default_lip_cache_dirs(tmp_path)
    rendered = [str(path).replace("/", "\\").lower() for path in dirs]
    assert any(r"data\fose\plugins\sentient\lip" in path for path in rendered)
    for path in rendered:
        assert "oblivion" not in path
        assert "obse" not in path
        assert "livingcyrodiil" not in path


def test_plugin_hotkeys_and_voice_fail_closed() -> None:
    root = Path(__file__).resolve().parents[2]
    controller = (root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    voice = (root / "src" / "Fallout3AIChat" / "npc_voice.cpp").read_text(encoding="utf-8")
    presentation = (root / "src" / "Fallout3AIChat" / "presentation.cpp").read_text(encoding="utf-8")
    assert 'ParseVirtualKey("F6")' in controller
    assert 'ParseVirtualKey("F7")' in controller
    assert "vk == 'V'" in controller
    assert 's.rfind("NUMPAD", 0) == 0) return 0' in controller
    assert "not copying" in voice
    assert "0x00FFFFFF" in voice
    assert "modIndex << 24" in voice
    assert "NativeSpeechLoadFn" in voice
    assert "kActorSpeechLoadVtableSlot" in voice
    assert "SlotState::Failed" in voice
    assert "kHUDMainMenuPtr" in presentation
    assert "ShowChunked" not in presentation
    assert "kUseVerifiedSpeakerFallback = false" in presentation
    assert "kBridgeNativeLipWithVerifiedWav = false" in presentation
    assert "kSpeechMode3D" in voice
    assert "using verified WAV audio bridge" in presentation
    assert "kHudStatusYOffset" in presentation
    assert '"template_justify_center_text"' in presentation
    assert "g_statusTile" in presentation
    assert "HUD status:" in presentation
    assert "g_lastOverlayWriteMs" in presentation
    assert "g_activeSubtitle" in presentation
    assert "SetHudSubtitle(" in presentation
    assert "QueueUIMessage failed" in presentation


def test_player_dialogue_interrupts_ambient_presentation() -> None:
    root = Path(__file__).resolve().parents[2]
    controller = (root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    start = controller.index("void SendDialogue(")
    end = controller.index("void EndConversation(", start)
    send_dialogue = controller[start:end]

    # F6 must take over immediately even when a bark or scene line is already
    # active/queued; cancelling IPC does not clear the presentation queue.
    assert "if (LinesPlaying()) StopAllLines();" in send_dialogue
    assert send_dialogue.index("StopAllLines();") < send_dialogue.index("Begin(Pending::Dialogue")


def test_microphone_ipc_error_returns_to_an_explicit_f7_retry() -> None:
    root = Path(__file__).resolve().parents[2]
    controller = (root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    error_start = controller.index('if (!f.error.empty())')
    error_end = controller.index('if (f.json.empty())', error_start)
    error_path = controller[error_start:error_end]

    # A rejected listen must not leave the player staring at a false
    # hands-free state. F7 is the deliberate recovery action.
    assert "if (kind == Pending::Mic)" in error_path
    assert "g_micMode = false;" in error_path
    assert "g_listenAfterReply = false;" in error_path
    assert 'press F7 to retry' in error_path


def test_malformed_ipc_frame_cannot_leave_the_hud_request_stuck() -> None:
    root = Path(__file__).resolve().parents[2]
    controller = (root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    # The main request path (HandleFrame); world talk alongside the open mic has its own handler above it.
    parse_start = controller.index("if (!ParseJson(f.json, v))", controller.index("void HandleFrame("))
    parse_end = controller.index('if (v["status"].Str() == "skipped")', parse_start)
    parse_path = controller[parse_start:parse_end]

    assert "g_pending = Pending::None;" in parse_path
    assert "g_listenMode = false;" in parse_path
    assert 'Microphone response invalid; press F7 to retry.' in parse_path
    assert 'AI returned an invalid response; try again.' in parse_path


def test_stopping_f8_listen_cancels_late_scene_output() -> None:
    root = Path(__file__).resolve().parents[2]
    controller = (root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    start = controller.index("void OnListen()")
    end = controller.index("// O: speak to NPCs", start)
    on_listen = controller[start:end]
    stop_branch = on_listen[on_listen.index("if (g_listenMode)"):on_listen.index("g_listenMode = true;")]

    assert "if (g_pending == Pending::Listen)" in stop_branch
    assert "CancelActive();" in stop_branch  # IpcCancel, and the AI is told the scene was dropped (2026-12-07)
    assert "g_pending = Pending::None;" in stop_branch
    assert "g_sceneGroup.clear();" in stop_branch
    assert "StopAllLines();" in stop_branch


def test_player_speak_interrupts_ambient_presentation() -> None:
    root = Path(__file__).resolve().parents[2]
    controller = (root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    start = controller.index("void OnPlayerSpeak()")
    end = controller.index("void OnDescribe()", start)
    on_player_speak = controller[start:end]

    assert "if (LinesPlaying()) StopAllLines();" in on_player_speak
    assert "g_listenMode = false;" in on_player_speak
    assert "g_sceneGroup.clear();" in on_player_speak
    assert on_player_speak.index("StopAllLines();") < on_player_speak.index("Begin(Pending::PlayerSpeak")


def test_microphone_on_never_cuts_off_a_scene_and_opens_after_it() -> None:
    """2026-12-07: F7 while Buck was talking cancelled the overheard scene and threw his second line away.
    Turning the mic on now lets a running scene finish; the mic opens right after it."""
    root = Path(__file__).resolve().parents[2]
    controller = (root / "src" / "Fallout3AIChat" / "controller.cpp").read_text(encoding="utf-8")
    start = controller.index("void OnMic()")
    end = controller.index("void OnListen()", start)
    on_mic = controller[start:end]
    turning_on = on_mic[on_mic.index("    // Turning the mic on never cuts anyone off."):]

    scene_guard = turning_on[: turning_on.index("    ActorInfo front;")]
    assert "IsSceneKind(g_pending) || (!g_targetRef && LinesPlaying())" in scene_guard
    assert "g_listenAfterReply = true;" in scene_guard and "return;" in scene_guard
    # Nothing in the turn-on path drops a scene, its lines or listen-in.
    assert "CancelActive();" not in turning_on
    assert "StopAllLines();" not in scene_guard
    assert "g_listenMode = false;" not in scene_guard
    assert "Pending::Dialogue" not in on_mic
    assert "Pending::PlayerSpeak" not in on_mic
