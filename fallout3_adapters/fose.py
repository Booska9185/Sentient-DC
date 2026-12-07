"""Fallout 3 FOSE observation adapter.

The plugin sends player, target, and nearby-actor JSON on TCP. This adapter
normalizes that payload. It does not read another game's files.
"""
from __future__ import annotations

from .base import EngineAdapter
from .contracts import AdapterCapabilities


class FOSEAdapter(EngineAdapter):
    engine = "fose"
    adapter_name = "fallout3_adapters.fose"

    @property
    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine=self.engine,
            adapter=self.adapter_name,
            observation_features=(
                "player_state", "npc_creature_state", "inventory_equipment",
                "factions_ranks", "quests_journal", "combat_death", "locations",
                "dialogue", "nearby_entities", "line_of_sight", "detection", "environmental_events",
            ),
            event_types=(
                "observation", "dialogue", "journal", "location", "equipment", "inventory",
                "combat", "death", "environmental", "world",
            ),
            action_capabilities=(),
        )


__all__ = ["FOSEAdapter"]
