import unittest

from sentient_core import BackgroundVisionGate, BackgroundVisionObservation


class VisionGateTests(unittest.TestCase):
    def test_completed_background_result_is_blocked_during_chat(self) -> None:
        gate = BackgroundVisionGate()
        observation = BackgroundVisionObservation("v1", "2026-11-19T00:00:00Z", "Seyda Neen", "Two actors near the road", ("npc-1",), 0.8)
        self.assertTrue(gate.complete_background_probe(observation))
        gate.begin_chat()
        self.assertFalse(gate.can_start_background_probe())
        self.assertIsNone(gate.context_for_chat())
        self.assertFalse(gate.complete_background_probe(observation))
        gate.end_chat()
        self.assertIsNotNone(gate.context_for_chat())


if __name__ == "__main__":
    unittest.main()
