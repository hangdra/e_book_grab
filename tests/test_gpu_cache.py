import os
from pathlib import Path
import unittest
from unittest.mock import patch

import novel_tts


class GPUCacheTests(unittest.TestCase):
    @patch.dict(os.environ, EBOOK_TTS_GPU_CACHE="custom-gpu")
    def test_custom_root(self):
        root = Path("custom-gpu").resolve()
        self.assertEqual(novel_tts.configure_gpu_cache(), root)
        for key in ("CUDA_CACHE_PATH", "TORCHINDUCTOR_CACHE_DIR", "TORCH_EXTENSIONS_DIR",
                    "TRITON_CACHE_DIR", "TRITON_HOME", "PYTORCH_KERNEL_CACHE_PATH",
                    "NUMBA_CACHE_DIR"):
            self.assertEqual(Path(os.environ[key]).parent, root)

    @unittest.skipUnless(os.name == "nt", "Windows drive paths")
    @patch.dict(os.environ, EBOOK_TTS_GPU_CACHE=r"C:\old", CUDA_CACHE_PATH=r"C:\old\cuda")
    def test_reject_c_drive(self):
        root = novel_tts.configure_gpu_cache()
        self.assertNotEqual(root.drive.upper(), "C:")
        self.assertEqual(Path(os.environ["CUDA_CACHE_PATH"]), root / "cuda")
