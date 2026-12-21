"""Preflight the selected Windows interpreter without loading model weights."""
import sys
from pathlib import Path


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "synthesis" / "src"))
    import torch
    from novel_tts.config import settings
    from novel_tts.engines import default_engine_name
    from novel_tts.engines.qwen3tts import base_model_dir, custom_model_dir
    from novel_tts.platform.audio import find_ffmpeg

    for path in (custom_model_dir(), base_model_dir()):
        ready = all((path / name).is_file() for name in ("config.json", "model.safetensors"))
        print("OK" if ready else "Missing", path)
    if not torch.cuda.is_available():
        raise SystemExit("CUDA unavailable. Check the driver and CUDA-enabled PyTorch.")
    print("GPU:", torch.cuda.get_device_name(0), "batch:", settings.batch_size)
    if default_engine_name() != "qwen3tts":
        raise SystemExit("Qwen3-TTS unavailable. Check models and engine dependencies.")
    import qwen_tts
    from novel_tts.api.app import app

    print("API:", app.title, "engine:", qwen_tts.__name__)
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise SystemExit("Set NOVEL_TTS_FFMPEG to ffmpeg.exe for audio encoding.")
    print("FFmpeg:", ffmpeg)


if __name__ == "__main__":
    main()
