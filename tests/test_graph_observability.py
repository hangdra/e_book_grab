"""CPU-only tests of graph metrics math; no model or GPU is executed."""
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(find_spec("qwen_tts"), "optional Qwen environment")
class GraphObservabilityTests(unittest.TestCase):
    def estimate(self, lengths, prompts, tiers, batch, real_count):
        src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        with patch.object(sys, "path", [src, *sys.path]):
            from novel_tts.engines.qwen3tts_graph import _kv_estimate
        return _kv_estimate(lengths, prompts, tiers, batch, real_count)

    def test_capacity_steps_and_real_count(self):
        # One padded duplicate lane is excluded from useful work.
        actual = self.estimate([3, 2], [5, 5], {256: 1, 512: 2}, 2, 1)
        self.assertEqual(actual, dict(kv_context_tokens=3*5 + 1+2+3,
                                     kv_capacity_tokens=2*(256+2*512),
                                     kv_valid_audio_frames=3, kv_slot_frames=6))

    def test_refill_uses_all_logical_sentences(self):
        # Two physical lanes process four logical sentences, different prompt masks.
        actual = self.estimate([2, 3, 1, 1], [7, 8, 1, 9], {256: 4}, 2, 4)
        self.assertEqual(actual, dict(kv_context_tokens=2*7+3 + 3*8+6 + 1+1 + 9+1,
                                     kv_capacity_tokens=2*256*4,
                                     kv_valid_audio_frames=7, kv_slot_frames=8))

    def test_non_graph_route_has_no_capacity_estimate(self):
        self.assertTrue(all(v == 0 for v in self.estimate([4], [7], {}, 1, 1).values()))


if __name__ == "__main__":
    unittest.main()
