"""Focused checks for the Fallout 3 prompt identity seam."""

from __future__ import annotations

import prompt_generator
from sentient_core import dialogue_context
from sentient_core.prompt_identity import FO3_PROMPT_IDENTITY


def test_fo3_prompt_identity_is_explicit_and_shared() -> None:
    identity = FO3_PROMPT_IDENTITY

    assert identity.game_title == "Fallout 3"
    assert identity.setting_name == "Capital Wasteland"
    assert identity.setting_label == "the Capital Wasteland"
    assert identity.chronicler_title == "The Capital Wasteland Chronicler"
    assert identity.setting_name in dialogue_context.OPENING
    assert identity.game_title in dialogue_context.OPENING
    assert identity.setting_label in dialogue_context.LISTEN_MULTI_RULES[0]
    assert identity.game_title in dialogue_context.SCENE_DESCRIPTION_RULES[0]


def test_generic_prompt_builders_render_fo3_identity() -> None:
    identity = FO3_PROMPT_IDENTITY
    listen_prompt = dialogue_context.build_listen_scene_prompt(
        npc_names=["Moira Brown"],
        participant_sheets=[],
    )
    scene_prompt = dialogue_context.build_scene_description_prompt()
    dm_prompt, title = prompt_generator.get_dynamic_dm_prompt(
        "world",
        {},
        ("Wanderer", "Caucasian", "male", "Survivor", ""),
        {},
    )

    assert identity.setting_label in listen_prompt
    assert identity.setting_label in scene_prompt
    assert identity.chronicler_title == title
    assert identity.setting_label in dm_prompt

