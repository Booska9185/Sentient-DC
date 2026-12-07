"""Explicit prompt identity for the Fallout 3 Sentient port.

This is prompt/data metadata only. It gives shared Sentient prompt builders one
authoritative game and setting label without changing engine, adapter, or
control behavior.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PromptIdentity:
    """Labels shared by generic prompt features for one game port."""

    game_title: str
    setting_name: str
    setting_label: str
    chronicler_title: str


FO3_PROMPT_IDENTITY = PromptIdentity(
    game_title="Fallout 3",
    setting_name="Capital Wasteland",
    setting_label="the Capital Wasteland",
    chronicler_title="The Capital Wasteland Chronicler",
)

