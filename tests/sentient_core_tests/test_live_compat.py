from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sentient_core import MemoryStore
from sentient_core.compat import LegacyRuntimeBridge
import game_memory


class LiveCompatibilityTests(unittest.TestCase):
    def test_openmw_dialogue_is_recorded_without_changing_legacy_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = LegacyRuntimeBridge(tmp)
            result = bridge.ingest(
                {
                    "command": "dialogue",
                    "world_id": "save_a",
                    "request_id": "dialogue-1",
                    "npc": "Fargoth",
                    "npc_id": "fargoth",
                    "prompt": "Hello",
                    "player_data": {"name": "Traveler", "cell": "Seyda Neen"},
                },
                "openmw",
            )
            self.assertEqual(result["event_id"], "dialogue-1")
            bridge.close()
            db_path = Path(tmp) / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / "save_a" / "sentient_core.db"
            with MemoryStore(db_path, timeline_id="save_a") as store:
                events = store.events()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].event_type, "dialogue")

    def test_save_and_quicksave_create_core_checkpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = LegacyRuntimeBridge(tmp)
            bridge.ingest({"command": "save_game", "world_id": "save_a", "request_id": "save-1"}, "mwse")
            bridge.ingest({"command": "save_checkpoint", "world_id": "save_a", "request_id": "quick-1"}, "mwse")
            bridge.close()
            db_path = Path(tmp) / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / "save_a" / "sentient_core.db"
            with MemoryStore(db_path, timeline_id="save_a") as store:
                names = {checkpoint.name for checkpoint in store.checkpoints()}
                self.assertEqual(names, {"save_a", "save_checkpoint"})
                self.assertEqual(store.load("save_a").kind, "save")
                self.assertEqual(store.quickload(name="save_checkpoint").kind, "quicksave")

    def test_canonical_event_db_is_carried_across_world_fork(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worlds_root = Path(tmp) / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds"

            def _world_dir(world_id: str) -> str:
                return str(worlds_root / str(world_id or "default"))

            source_path = worlds_root / "world_a" / "sentient_core.db"
            source_path.parent.mkdir(parents=True, exist_ok=True)
            with MemoryStore(source_path, timeline_id="world_a") as source:
                source.append("world.changed", {"value": "before"}, event_id="fork-event")
            with patch.object(game_memory, "get_world_dir", side_effect=_world_dir):
                game_memory.fork_world_memories("world_a", "world_b")
            target_path = worlds_root / "world_b" / "sentient_core.db"
            with MemoryStore(target_path, timeline_id="world_a") as target:
                self.assertEqual([event.event_id for event in target.events()], ["fork-event"])

    def test_compat_fork_creates_a_new_canonical_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = LegacyRuntimeBridge(tmp)
            bridge.ingest(
                {"command": "record_event", "world_id": "session_a", "event": "before", "request_id": "before-1"},
                "mwse",
            )
            bridge.ingest(
                {"command": "fork", "old_world_id": "session_a", "new_world_id": "save_a", "request_id": "fork-1"},
                "mwse",
            )
            bridge.ingest(
                {"command": "record_event", "world_id": "save_a", "event": "after", "request_id": "after-1"},
                "mwse",
            )
            bridge.close()
            db_path = Path(tmp) / "Data" / "FOSE" / "Plugins" / "Sentient" / "worlds" / "save_a" / "sentient_core.db"
            with MemoryStore(db_path, timeline_id="save_a") as store:
                self.assertEqual([event.event_id for event in store.events()], ["before-1", "fork-1", "after-1"])


if __name__ == "__main__":
    unittest.main()
