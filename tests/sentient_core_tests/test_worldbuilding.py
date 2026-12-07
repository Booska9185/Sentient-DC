import re
import unittest

from sentient_core import FactionSeed, NameRegistry, QuestSeed, ValidationError


class WorldbuildingTests(unittest.TestCase):
    def test_generic_names_are_stable_and_unique(self) -> None:
        registry = NameRegistry()
        first = registry.assign("guard-1", race="dunmer", role="guard", seed="seyda-neen")
        self.assertEqual(registry.assign("guard-1", race="nord"), first)
        second = registry.assign("guard-2", race="dunmer", role="guard", seed="seyda-neen")
        self.assertNotEqual(first.casefold(), second.casefold())

    def test_registry_assigns_100_unique_bosmer_and_dunmer_names_without_canon_or_numeric_suffixes(self) -> None:
        registry = NameRegistry()
        assigned: list[str] = []
        for idx in range(50):
            assigned.append(
                registry.assign(f"bosmer-{idx}", race="bosmer", role="scout", seed="seyda-neen")
            )
        for idx in range(50):
            assigned.append(
                registry.assign(f"dunmer-{idx}", race="dunmer", role="guard", seed="balmora")
            )

        self.assertEqual(len(assigned), 100)
        self.assertEqual(len({name.casefold() for name in assigned}), 100)
        for name in assigned:
            self.assertNotEqual(name.casefold(), "fargoth")
            self.assertIsNone(re.search(r"\s\d+$", name), f"Unexpected numeric suffix in {name!r}")

    def test_faction_and_quest_seeds_validate(self) -> None:
        faction = FactionSeed("faction-1", "Ashbound Circle", ("duty",), ("Protect the road",))
        quest = QuestSeed("quest-1", "A Quiet Road", "guard-1", ("Find the missing courier",), faction.faction_id)
        self.assertEqual(quest.faction_id, faction.faction_id)
        with self.assertRaises(ValidationError):
            QuestSeed("", "", "", ())


if __name__ == "__main__":
    unittest.main()
