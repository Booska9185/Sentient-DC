import json
import unittest

from sentient_core import (
    BatchScheduler,
    BioBatchJob,
    ConversationScene,
    EntityState,
    EventEnvelope,
    FakeProvider,
    GameSnapshot,
    IdempotencyConflictError,
    MemoryStore,
    PerceptionState,
    ValidationError,
)
from sentient_core.perception import build_scene


class ReimaginedCoreTests(unittest.TestCase):
  def test_models_validate_and_serialize_round_trip(self):
    event = EventEnvelope(
        event_id="event-1",
        timeline_id="main",
        event_type="entity.upsert",
        payload={"entity_id": "npcs.almalexia", "active": True},
        sequence=1,
        occurred_at="2026-11-19T12:00:00+00:00",
    )
    self.assertEqual(EventEnvelope.from_json(event.to_json()), event)

    snapshot = GameSnapshot(
        timeline_id="main",
        entities=(EntityState("npcs.almalexia", "Almalexia", "npc", {"faction": "Tribunal"}, 2),),
        world_state={"weather": "clear"},
        event_sequence=1,
    )
    self.assertEqual(GameSnapshot.from_dict(snapshot.to_dict()), snapshot)
    self.assertIs(json.loads(event.to_json())["payload"]["active"], True)

    scene = ConversationScene("scene-1", "player", ("npc-a",), False)
    self.assertEqual(scene.mode, "eavesdrop")
    self.assertEqual(scene.participant_ids, ("npc-a",))
    self.assertEqual(scene.to_dict()["participant_ids"], ["npc-a"])

    with self.assertRaises(ValidationError):
        EventEnvelope("bad", "main", "event", {"not": object()})


  def test_save_load_and_quicksave_quickload_switch_timeline_position(self):
    with MemoryStore() as store:
        first = store.append("memory.added", {"text": "first"}, event_id="first")
        saved = store.save("before-second", metadata={"slot": 1})
        second = store.append("memory.added", {"text": "second"}, event_id="second")
        quick = store.quicksave()
        third = store.append("memory.added", {"text": "third"}, event_id="third")

        self.assertEqual([event.event_id for event in store.events()], ["first", "second", "third"])
        self.assertEqual(store.load("before-second").sequence, first.sequence)
        self.assertEqual([event.event_id for event in store.events()], ["first"])

        self.assertEqual(store.quickload().sequence, quick.sequence)
        self.assertEqual([event.event_id for event in store.events()], ["first", "second"])
        self.assertGreater(third.sequence, second.sequence)
        self.assertEqual(saved.metadata["slot"], 1)


  def test_child_branch_isolated_from_siblings_and_parent_future_events(self):
    with MemoryStore() as store:
        store.append("world.changed", {"value": "root-before"}, event_id="root-before")
        store.save("root-start")
        child = store.create_branch("child")
        store.append("world.changed", {"value": "child-only"}, event_id="child-only")

        store.load("root-start", timeline_id="main")
        store.append("world.changed", {"value": "root-after"}, event_id="root-after")

        self.assertEqual([event.event_id for event in store.events()], ["root-before", "root-after"])
        self.assertEqual([event.event_id for event in store.events(child)], ["root-before", "child-only"])
        self.assertEqual(store.active_timeline_id, "main")


  def test_restore_branch_does_not_append_loaded_future_to_saved_timeline(self):
    with MemoryStore() as store:
        store.append("world.changed", {"value": "before"}, event_id="before")
        store.save("save-1")
        store.append("world.changed", {"value": "after"}, event_id="after")

        store.restore_branch("save-1", branch_id="loaded-session")
        store.append("world.changed", {"value": "loaded"}, event_id="loaded")

        self.assertEqual(store.active_timeline_id, "loaded-session")
        self.assertEqual([event.event_id for event in store.events()], ["before", "loaded"])
        self.assertEqual([event.event_id for event in store.events("main")], ["before", "after"])


  def test_idempotency_and_append_many_are_atomic(self):
    with MemoryStore() as store:
        original = store.append("memory.added", {"value": 1}, event_id="same-id")
        duplicate = store.append("memory.added", {"value": 1}, event_id="same-id")
        self.assertEqual(duplicate, original)

        with self.assertRaises(IdempotencyConflictError):
            store.append("memory.added", {"value": 2}, event_id="same-id")

        first = EventEnvelope("atomic-1", "main", "test", {"n": 1})
        conflicting = EventEnvelope("atomic-1", "main", "test", {"n": 2})
        with self.assertRaises(IdempotencyConflictError):
            store.append_many((first, conflicting))
        self.assertEqual([event.event_id for event in store.events()], ["same-id"])


  def test_scheduler_batches_ten_entities_and_deduplicates_entity_version(self):
    provider = FakeProvider()
    scheduler = BatchScheduler(provider, start=False)
    try:
        jobs = [
            BioBatchJob("job-%d" % index, "npc-%d" % index, 1, "bio")
            for index in range(25)
        ]
        futures = [scheduler.submit(job) for job in jobs]
        duplicate = scheduler.submit(jobs[0])
        self.assertIs(duplicate, futures[0])
        scheduler.start()
        scheduler.flush()
        self.assertEqual([future.result().status for future in futures], ["ok"] * 25)
        self.assertEqual(provider.batch_sizes, [10, 10, 5])
        self.assertLessEqual(max(provider.batch_sizes), 10)
    finally:
        scheduler.stop()


  def test_scheduler_reserves_interactive_priority(self):
    provider = FakeProvider()
    scheduler = BatchScheduler(provider, start=False)
    try:
        scheduler.submit(BioBatchJob("background", "npc-background", 1, "memory", "background"))
        interactive = BioBatchJob("interactive", "npc-interactive", 1, "relationship", "interactive")
        future = scheduler.submit(interactive)
        scheduler.start()
        scheduler.flush()
        self.assertEqual(future.result().items[0].entity_id, "npc-interactive")
        self.assertEqual(provider.batch_sizes, [1, 1])
    finally:
        scheduler.stop()


  def test_scheduler_coalesces_bio_relationship_and_memory_jobs(self):
    provider = FakeProvider()
    scheduler = BatchScheduler(provider, start=False)
    try:
        jobs = (
            BioBatchJob("bio", "npc", 4, "bio"),
            BioBatchJob("relationship", "npc", 4, "relationship"),
            BioBatchJob("memory", "npc", 4, "memory"),
        )
        futures = [scheduler.submit(job) for job in jobs]
        scheduler.start()
        scheduler.flush()
        self.assertEqual(provider.batch_sizes, [3])
        self.assertEqual({item.job_type for item in provider.batch_jobs[0]}, {"bio", "relationship", "memory"})
        self.assertTrue(all(future.result().status == "ok" for future in futures))
    finally:
        scheduler.stop()


  def test_scheduler_supersedes_older_pending_entity_version(self):
    provider = FakeProvider()
    scheduler = BatchScheduler(provider, start=False)
    try:
        old = scheduler.submit(BioBatchJob("old", "npc", 1, "bio"))
        new = scheduler.submit(BioBatchJob("new", "npc", 2, "bio"))
        scheduler.start()
        scheduler.flush()
        with self.assertRaises(Exception):
            old.result()
        self.assertEqual(new.result().items[0].entity_version, 2)
    finally:
        scheduler.stop()


  def test_scene_limit_and_detection_eavesdropping_rules(self):
    perception = PerceptionState("player", visible_entity_ids=("npc-1",), detected_entity_ids=())
    self.assertFalse(perception.detects("player"))
    overheard = ConversationScene("overheard", "player", tuple("npc-%d" % i for i in range(5)), False)
    direct = ConversationScene("direct", "player", ("npc-1",), True)
    self.assertFalse(overheard.player_is_participant)
    self.assertTrue(direct.player_is_participant)
    self.assertEqual(direct.participant_ids[-1], "player")
    with self.assertRaises(ValidationError):
        ConversationScene("too-many", "player", tuple("npc-%d" % i for i in range(6)), True)


  def test_structured_perception_does_not_treat_false_or_unknown_as_detected(self):
    snapshot = GameSnapshot(
        timeline_id="main",
        entities=(
            EntityState("npc-visible", "Visible", "npc", {
                "line_of_sight": {"available": True, "visible": True},
                "detection": {"available": False, "detected": None},
                "distance": 10,
            }),
            EntityState("npc-hidden", "Hidden", "npc", {
                "line_of_sight": {"available": True, "visible": False},
                "detection": {"available": True, "detected": False},
                "distance": 5,
            }),
        ),
        world_state={"cell": "Seyda Neen"},
    )
    scene = build_scene(snapshot)
    self.assertEqual(scene.npc_ids, ("npc-visible",))
    self.assertFalse(scene.detected_player)


  def test_fake_provider_is_deterministic_and_has_no_actions(self):
    provider = FakeProvider()
    scene = ConversationScene("scene", "player", ("npc",), True)
    first = provider.generate_dialogue(scene)
    second = provider.generate_dialogue(scene)
    self.assertEqual(first, second)
    self.assertEqual(first.actions, ())
    self.assertEqual(first.to_structured().kind, "dialogue")


if __name__ == "__main__":
  unittest.main()

