import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "synthesis/src"))
from novel_tts.engines.vram_budget import MIB, reserve_bytes, warn_bytes, official_batch_limit

class VramBudgetTests(unittest.TestCase):
    def test_percentage_and_absolute_floor(self):
        total = 16275*MIB
        with patch.dict(os.environ, NOVEL_TTS_VRAM_RESERVE_PERCENT="15", NOVEL_TTS_VRAM_FLOOR_MB="1536"):
            self.assertEqual(reserve_bytes(total), 2442*MIB)
            self.assertEqual(warn_bytes(total), 2698*MIB)
        with patch.dict(os.environ, NOVEL_TTS_VRAM_RESERVE_PERCENT="10", NOVEL_TTS_VRAM_FLOOR_MB="1536"):
            self.assertEqual(reserve_bytes(total), 1628*MIB)
        with patch.dict(os.environ, NOVEL_TTS_VRAM_RESERVE_PERCENT="10", NOVEL_TTS_VRAM_FLOOR_MB="2048"):
            self.assertEqual(reserve_bytes(total), 2048*MIB)

    def test_dynamic_fallback_does_not_pad_back(self):
        total = 16275*MIB
        with patch.dict(os.environ, NOVEL_TTS_VRAM_RESERVE_PERCENT="15", NOVEL_TTS_VRAM_FLOOR_MB="1536"):
            self.assertEqual(official_batch_limit(12000*MIB,total,120*MIB,32),32)
            self.assertLess(official_batch_limit(5000*MIB,total,120*MIB,32),32)
            self.assertEqual(official_batch_limit(3000*MIB,total,120*MIB,32),0)
            self.assertEqual(official_batch_limit(3000*MIB,total,120*MIB,1),0)
