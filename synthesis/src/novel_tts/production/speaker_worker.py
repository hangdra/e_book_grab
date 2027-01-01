"""Private CPU worker for the verified common model. No downloads or file output."""
import hashlib
import io
from pathlib import Path
import struct
import sys
from types import ModuleType

import numpy as np
import torch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from novel_tts.production import speaker


def load_model():
    folder, weights = speaker.locations()
    if weights.stat().st_size != speaker.SIZE:
        raise ValueError("Unexpected checkpoint size")
    raw = weights.read_bytes()
    if hashlib.sha256(raw).hexdigest() != speaker.SHA256:
        raise ValueError("Unexpected checkpoint digest")

    # Bind only the three pinned upstream modules, never the repo or its __init__ files.
    prefix = "speakerlab.models.eres2net"
    for name in ("speakerlab", "speakerlab.models", prefix):
        module = sys.modules[name] = ModuleType(name)
        module.__path__ = []
        if "." in name:
            parent, attr = name.rsplit(".", 1)
            setattr(sys.modules[parent], attr, module)
    for filename in speaker.SOURCE_HASHES:
        key = Path(filename).stem
        name = prefix + "." + key
        module = sys.modules[name] = ModuleType(name)
        setattr(sys.modules[prefix], key, module)
        source = speaker.source_bytes(folder, filename)
        exec(compile(source, filename, "exec"), module.__dict__)

    network = sys.modules[prefix + ".ERes2NetV2"].ERes2NetV2(
        feat_dim=80, embedding_size=192, baseWidth=26, scale=2, expansion=2)
    state = torch.load(io.BytesIO(raw), map_location="cpu", weights_only=True)
    network.load_state_dict(state, strict=True)
    return network.eval()


@torch.inference_mode()
def main():
    torch.set_num_threads(min(torch.get_num_threads(), 4))
    model = load_model()
    while header := sys.stdin.buffer.read(8):
        rate, count = struct.unpack("<II", header)
        if not 16000 <= rate <= 96000 or not rate <= count <= 45*rate:
            raise ValueError("Invalid audio dimensions")
        x = np.frombuffer(sys.stdin.buffer.read(count * 4), dtype="<f4").copy()
        fb = speaker.features(x, rate)
        vector = model(fb.unsqueeze(0)).squeeze(0)
        if tuple(vector.shape) != (speaker.DIM,) or not torch.isfinite(vector).all():
            raise ValueError("Invalid speaker embedding")
        sys.stdout.buffer.write(vector.numpy().astype("<f4").tobytes())
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
