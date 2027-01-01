"""Pinned ERes2NetV2 common files and isolated CPU scoring for one run."""
from contextlib import contextmanager
from functools import lru_cache
import hashlib
from importlib.util import find_spec
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time

import numpy as np

from ..platform import paths

MODEL = "speech_eres2netv2_sv_zh-cn_16k-common"
REVISION = "v1.0.1"
WEIGHTS = "pretrained_eres2netv2.ckpt"
SHA256 = "0eb4057106b2573dd7b132cf0c36273ab29afd192c1610f80baa9c556dbb963c"
SIZE = 71768231
DIM = 192
SOURCE_HASHES = {
    "fusion.py": "b76cfbf8adb99336f10ea43953e90228bda85a56de97cda122d9c436a4c94c53",
    "pooling_layers.py": "46c6b480ffdd284af90da90ac1bbf9a0e00bd46229e567c0828d7ebe0e178a0a",
    "ERes2NetV2.py": "1f7713af4981efea38c70de11ae470a7b31fdd295204f10ca655abf4494eb821",
}


def locations():
    checkout = Path(os.getenv("ERES2NETV2_SOURCE_DIR") or paths.models_dir()/"eres2netv2"/"3D-Speaker")
    if os.name == "nt" and not checkout.exists() and not os.getenv("ERES2NETV2_SOURCE_DIR"):
        checkout = Path(paths.PROJECT_ROOT.anchor)/"迅雷下载"/"ERes2NetV2"/"3D-Speaker"
    explicit = os.getenv("ERES2NETV2_MODEL_DIR")
    cache = Path(os.getenv("MODELSCOPE_CACHE") or Path.home()/".cache"/"modelscope"/"hub")
    folders = [Path(explicit)] if explicit else [
        paths.models_dir()/"eres2netv2", cache/"models"/"iic"/MODEL, cache/"iic"/MODEL]
    weights = next((f/WEIGHTS for f in folders if (f/WEIGHTS).is_file()), folders[0]/WEIGHTS)
    return checkout/"speakerlab"/"models"/"eres2net", weights


@lru_cache(maxsize=4)
def _verified(path, modified, size):
    if size != SIZE:
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == SHA256


def source_bytes(folder, name):
    data = (folder/name).read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(data).hexdigest() != SOURCE_HASHES[name]:
        raise ValueError("3D-Speaker 源码版本未核验")
    return data


def probe():
    folder, weights = locations()
    code = all((folder/name).is_file() for name in SOURCE_HASHES)
    found = weights.is_file()
    missing = [p for p in ("torch", "torchaudio") if find_spec(p) is None]
    verified = source_ok = False
    try:
        if found:
            info = weights.stat()
            verified = _verified(weights, info.st_mtime_ns, info.st_size)
        if code:
            source_ok = all(source_bytes(folder, name) for name in SOURCE_HASHES)
    except (OSError, ValueError):
        pass
    errors = []
    if not verified:
        errors.append("权重摘要不匹配" if found else "缺少 common 权重")
    if not source_ok:
        errors.append("源码摘要不匹配" if code else "未定位 3D-Speaker 源码")
    if missing:
        errors.append("缺少 " + ", ".join(missing))
    return dict(source=code, weights=found, revision=REVISION, missing=missing,
                verified=verified, source_verified=source_ok, errors=errors, inference=False)


def features(pcm, rate):
    """Same mono 16 kHz FBank settings as speakerlab.process.processor.FBank."""
    import torch
    from torchaudio.compliance.kaldi import fbank
    from torchaudio.functional import resample

    x = torch.as_tensor(pcm, dtype=torch.float32)
    if x.ndim != 1 or rate <= 0 or len(x) < rate or not torch.isfinite(x).all() or x.abs().max() < .001:
        raise ValueError("声纹输入需要至少一秒有效单声道人声")
    if rate != 16000:
        x = resample(x, rate, 16000)
    fb = fbank(x.unsqueeze(0), num_mel_bins=80, sample_frequency=16000, dither=0)
    return fb - fb.mean(0, keepdim=True)


def unit(vector):
    norm = np.linalg.norm(vector)
    if vector.shape != (DIM,) or not np.isfinite(norm) or norm < 1e-8:
        raise ValueError("声纹向量不可用")
    return vector / norm


@contextmanager
def encoder():
    """One child per run. Only decoded mono PCM and embeddings travel over pipes."""
    script = Path(__file__).with_name("speaker_worker.py")
    with subprocess.Popen([sys.executable, "-I", "-B", str(script)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        def embed(rate, x):
            watchdog = threading.Timer(90, child.kill)
            watchdog.start()
            try:
                child.stdin.write(struct.pack("<II", rate, len(x)))
                child.stdin.write(np.asarray(x, dtype="<f4").tobytes())
                child.stdin.flush()
                raw = child.stdout.read(DIM * 4)
                if len(raw) != DIM * 4:
                    raise RuntimeError("声纹推理进程未完成")
                return unit(np.frombuffer(raw, dtype="<f4").astype(float))
            finally:
                watchdog.cancel()
        try:
            yield embed
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()


def validate_clip(rate, x):
    if len(x) < rate:
        raise ValueError("声纹对比每条至少一秒")
    n = rate // 50
    frames = x[:len(x)//n*n].reshape(-1, n)
    if np.count_nonzero(frames.std(axis=1) >= .001) < 25:
        raise ValueError("声纹输入有效电平不足半秒")


def score(embed, centroid, rate, x):
    start = time.perf_counter()
    vector = embed(rate, x)
    cosine = float(np.clip(vector @ centroid, -1, 1))
    return dict(cosine=round(cosine, 6), dimension=DIM, device="cpu",
                elapsed_ms=round((time.perf_counter()-start)*1000), duration=round(len(x)/rate, 3))
