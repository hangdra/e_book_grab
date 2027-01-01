
"""Set compiler paths before tests that import torch directly."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "synthesis" / "src"))
try:
    import novel_tts
finally:
    sys.path.pop(0)
