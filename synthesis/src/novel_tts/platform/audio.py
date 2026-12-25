"""音频工具：ffmpeg 探测/转码、WAV 读写、拼接、响度与重采样。

约定：项目内所有音频 I/O 走 soundfile + ffmpeg，不依赖 torchaudio
（torchaudio 2.11 的 load/save 需要 torchcodec，见 PLAN.md §15.5）。
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path

import numpy as np

TARGET_SR = 24000

MEDIA_TYPES = {
    "wav": "audio/wav",
    "pcm": "audio/L16",
    "mp3": "audio/mpeg",
    "opus": "audio/ogg",
    "aac": "audio/aac",
    "m4a": "audio/mp4",
    "flac": "audio/flac",
}

#: 可落盘的编码格式 → 扩展名。`opus` 装进 `.ogg`，浏览器按 content-type 解码。
#: 体积参考（24kHz 单声道 TTS，实测 76s 素材）：wav 3582KB、flac 1985KB、
#: mp3 48k 448KB、m4a 48k 463KB、opus 24k 212KB —— 语音是有损编码的甜区。
FORMAT_EXT = {"wav": "wav", "flac": "flac", "opus": "ogg", "mp3": "mp3", "m4a": "m4a"}

#: 扩展名 → 格式（读旧数据用）。`.ogg` 一律当 opus：本项目只写 opus。
EXT_FORMAT = {
    "wav": "wav",
    "flac": "flac",
    "ogg": "opus",
    "opus": "opus",
    "mp3": "mp3",
    "m4a": "m4a",
    "mp4": "m4a",
    "aac": "m4a",
}

#: 各格式默认码率（bps）；0 表示无损/不适用。
DEFAULT_BITRATE = {"wav": 0, "flac": 0, "opus": 24000, "mp3": 48000, "m4a": 48000}

_FORMAT_ALIAS = {"ogg": "opus", "oga": "opus", "mp4": "m4a", "aac": "m4a"}

#: 24kHz 单声道 16-bit PCM 的原始码率，压缩率都以它为基准。
PCM_BITRATE = TARGET_SR * 16

#: FLAC 对 24kHz TTS 语音的实测压缩率（见 README/docs：76s 素材 1985KB / 3582KB）。
_FLAC_SIZE_RATIO = 0.554

#: 朗读数据“生成类型”预设。按压缩率从高到低（体积从小到大）排列，
#: `supports_*` 表示该类型在对应平台上的**常见播放器/浏览器**是否能直接播放。
#: 编码端 Windows / macOS 都用同一套 ffmpeg，码率相同、文件可互拷。
_READER_PROFILES: tuple[dict, ...] = (
    {
        "id": "opus-16",
        "format": "opus",
        "bitrate": 16000,
        "label": "Opus 16 kbps · 极致压缩",
        "supports_windows": True,
        "supports_macos": False,
        "windows_note": "Windows 10/11 的 Edge / Chrome / Firefox 可直接播放",
        "macos_note": "Safari / QuickTime 不支持 Ogg Opus；macOS 请用 Chrome / Firefox，或改选 M4A",
    },
    {
        "id": "opus-24",
        "format": "opus",
        "bitrate": 24000,
        "label": "Opus 24 kbps · 推荐（默认）",
        "supports_windows": True,
        "supports_macos": False,
        "windows_note": "Windows 10/11 的 Edge / Chrome / Firefox 可直接播放",
        "macos_note": "Safari / QuickTime 不支持 Ogg Opus；macOS 请用 Chrome / Firefox，或改选 M4A",
    },
    {
        "id": "opus-32",
        "format": "opus",
        "bitrate": 32000,
        "label": "Opus 32 kbps · 高音质",
        "supports_windows": True,
        "supports_macos": False,
        "windows_note": "Windows 10/11 的 Edge / Chrome / Firefox 可直接播放",
        "macos_note": "Safari / QuickTime 不支持 Ogg Opus；macOS 请用 Chrome / Firefox，或改选 M4A",
    },
    {
        "id": "m4a-32",
        "format": "m4a",
        "bitrate": 32000,
        "label": "AAC / M4A 32 kbps · Windows + macOS 通用",
        "supports_windows": True,
        "supports_macos": True,
        "windows_note": "Windows 10/11 Edge / Chrome / Firefox 及系统媒体播放器均可播放",
        "macos_note": "macOS Safari / QuickTime 可直接播放，iOS 兼容",
    },
    {
        "id": "m4a-48",
        "format": "m4a",
        "bitrate": 48000,
        "label": "AAC / M4A 48 kbps · Windows + macOS 通用",
        "supports_windows": True,
        "supports_macos": True,
        "windows_note": "Windows 10/11 Edge / Chrome / Firefox 及系统媒体播放器均可播放",
        "macos_note": "macOS Safari / QuickTime 可直接播放，iOS 兼容",
    },
    {
        "id": "mp3-48",
        "format": "mp3",
        "bitrate": 48000,
        "label": "MP3 48 kbps · 老设备兼容",
        "supports_windows": True,
        "supports_macos": True,
        "windows_note": "Windows 各版本、各播放器均支持",
        "macos_note": "macOS Safari / QuickTime 均支持",
    },
    {
        "id": "flac",
        "format": "flac",
        "bitrate": 0,
        "label": "FLAC 无损",
        "supports_windows": True,
        "supports_macos": True,
        "windows_note": "Windows 10/11 浏览器/系统播放器支持",
        "macos_note": "macOS Safari / QuickTime 支持",
    },
    {
        "id": "wav",
        "format": "wav",
        "bitrate": 0,
        "label": "WAV PCM 无损（最大）",
        "supports_windows": True,
        "supports_macos": True,
        "windows_note": "Windows 全平台原生支持",
        "macos_note": "macOS 全平台原生支持",
    },
)

DEFAULT_READER_PROFILE = "opus-24"

#: 编码器名称（给页面/说明用）。
FORMAT_CODEC = {
    "wav": "PCM16",
    "flac": "FLAC",
    "opus": "Opus (libopus)",
    "mp3": "MP3 (libmp3lame)",
    "m4a": "AAC (m4a)",
}


def reader_profiles() -> list[dict]:
    """朗读数据可选的生成类型，按压缩率从高到低（占用从少到多）排序。"""
    out: list[dict] = []
    for item in _READER_PROFILES:
        fmt = str(item["format"])
        bitrate = int(item.get("bitrate") or 0)
        if fmt == "wav":
            ratio = 1.0
        elif fmt == "flac":
            ratio = _FLAC_SIZE_RATIO
        else:
            ratio = (bitrate or int(DEFAULT_BITRATE.get(fmt, 0))) / float(PCM_BITRATE)
        ratio = max(ratio, 0.0001)
        seconds_per_hour = 3600.0
        bytes_per_hour = int(seconds_per_hour * PCM_BITRATE / 8.0 * ratio)
        profile = dict(item)
        profile.update(
            {
                "ext": FORMAT_EXT.get(fmt, fmt),
                "codec": FORMAT_CODEC.get(fmt, fmt),
                "size_ratio": round(ratio, 6),
                "percent_of_pcm": round(ratio * 100.0, 1),
                "compression_ratio": round(1.0 / ratio, 1),
                "bytes_per_hour": bytes_per_hour,
                "mb_per_hour": round(bytes_per_hour / 1024 / 1024, 1),
                "default": item.get("id") == DEFAULT_READER_PROFILE,
                # 编码端：Windows / macOS 都是同一套 ffmpeg，可跨平台生成/互拷。
                "encode_windows": True,
                "encode_macos": True,
            }
        )
        out.append(profile)
    out.sort(key=lambda p: (p["size_ratio"], p["id"]))
    return out


def reader_profile(profile_id: str | None) -> dict | None:
    """按预设 ID 找生成类型。"""
    if not profile_id:
        return None
    wanted = str(profile_id).strip().lower()
    for item in reader_profiles():
        if item["id"] == wanted:
            return item
    return None


def resolve_profile(
    fmt: str | None = None,
    bitrate: int | None = None,
    profile_id: str | None = None,
    *,
    default: str = DEFAULT_READER_PROFILE,
) -> dict:
    """把 format/bitrate 或预设 ID 收敛成一个生成类型描述。

    不传参数时用默认预设（Opus 24 kbps）。无损格式的 bitrate 固定为 0；
    有损格式若码率不在预设里，也允许自定义（id 形如 `opus-20`）。
    """
    if profile_id:
        found = reader_profile(profile_id)
        if found is None:
            raise ValueError(f"不支持的生成类型: {profile_id}")
        return found
    if not fmt:
        found = reader_profile(default)
        if found is None:
            raise ValueError(f"默认生成类型无效: {default}")
        return found
    fmt = normalize_format(fmt)
    default_rate = int(DEFAULT_BITRATE.get(fmt, 0) or 0)
    rate = int(bitrate) if bitrate is not None else default_rate
    if default_rate == 0:
        rate = 0
    elif rate <= 0:
        rate = default_rate
    for item in reader_profiles():
        if item["format"] == fmt and int(item["bitrate"] or 0) == rate:
            return item
    if fmt == "wav":
        ratio = 1.0
    elif fmt == "flac":
        ratio = _FLAC_SIZE_RATIO
    else:
        ratio = max(rate / float(PCM_BITRATE), 0.0001)
    bytes_per_hour = int(3600.0 * PCM_BITRATE / 8.0 * ratio)
    return {
        "id": f"{fmt}-{round(rate / 1000)}" if rate else fmt,
        "format": fmt,
        "bitrate": rate,
        "label": f"{fmt.upper()} {round(rate / 1000)} kbps" if rate else fmt.upper(),
        "supports_windows": True,
        "supports_macos": fmt != "opus",
        "windows_note": "Windows 10/11 Edge / Chrome / Firefox 可直接播放",
        "macos_note": (
            "Safari / QuickTime 不支持 Ogg Opus；macOS 请用 Chrome / Firefox，或改选 M4A"
            if fmt == "opus"
            else "macOS Safari / QuickTime 支持"
        ),
        "ext": FORMAT_EXT[fmt],
        "codec": FORMAT_CODEC.get(fmt, fmt),
        "size_ratio": round(ratio, 6),
        "percent_of_pcm": round(ratio * 100.0, 1),
        "compression_ratio": round(1.0 / ratio, 1),
        "bytes_per_hour": bytes_per_hour,
        "mb_per_hour": round(bytes_per_hour / 1024 / 1024, 1),
        "default": False,
        "encode_windows": True,
        "encode_macos": True,
    }


def normalize_format(fmt: str | None, default: str = "wav") -> str:
    """把外部传来的格式名收敛到 FORMAT_EXT 里的键（ogg→opus、aac→m4a…）。"""
    value = (fmt or default).strip().lower().lstrip(".")
    value = _FORMAT_ALIAS.get(value, value)
    if value not in FORMAT_EXT:
        raise ValueError(f"不支持的音频格式: {fmt}（可选 {'/'.join(FORMAT_EXT)}）")
    return value


def storage_ext(fmt: str | None) -> str:
    return FORMAT_EXT[normalize_format(fmt)]


def media_type_for(fmt: str | None) -> str:
    return MEDIA_TYPES[normalize_format(fmt)]


def _bitrate_arg(bps: int | None, fmt: str) -> str:
    value = int(bps or 0) or int(DEFAULT_BITRATE.get(fmt, 0))
    return f"{max(6, round(value / 1000))}k" if value > 0 else ""


def encode_args(fmt: str, bitrate: int | None = None) -> list[str]:
    """ffmpeg 编码参数（输出格式由 ffmpeg 按扩展名决定，m4a 额外指定 mp4）。"""
    fmt = normalize_format(fmt)
    if fmt == "flac":
        return ["-c:a", "flac", "-compression_level", "5"]
    if fmt == "mp3":
        return ["-c:a", "libmp3lame", "-b:a", _bitrate_arg(bitrate, fmt)]
    if fmt == "m4a":
        return [
            "-c:a", "aac", "-b:a", _bitrate_arg(bitrate, fmt),
            "-f", "mp4", "-movflags", "+faststart",
        ]
    if fmt == "opus":
        return ["-c:a", "libopus", "-b:a", _bitrate_arg(bitrate, fmt), "-vbr", "on"]
    raise ValueError(f"{fmt} 不需要 ffmpeg 编码")


def find_ffmpeg() -> str | None:
    env = os.environ.get("NOVEL_TTS_FFMPEG")
    if env and Path(env).exists():
        return env
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for pattern in ("F:/code/ffmpeg*/bin/ffmpeg.exe", "F:/code/ffmpeg*/*/bin/ffmpeg.exe"):
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[-1]
    try:
        import imageio_ffmpeg
        exe=imageio_ffmpeg.get_ffmpeg_exe()
        if Path(exe).is_file():return exe
    except (ImportError,OSError,RuntimeError):pass
    return None


def ffmpeg_available() -> bool:
    return find_ffmpeg() is not None


def transcode_to_wav(src: Path, dst: Path, sample_rate: int = TARGET_SR) -> Path:
    """任意格式 → 单声道 16-bit PCM WAV。"""
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("找不到 ffmpeg：请安装 ffmpeg 或设置 NOVEL_TTS_FFMPEG")
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ff,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-c:a",
        "pcm_s16le",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 转码失败：{proc.stderr.strip()[:400]}")
    return dst


def load_wav(path: Path) -> tuple[np.ndarray, int]:
    import soundfile as sf  # noqa: PLC0415

    data, sr = sf.read(str(path), dtype="float32", always_2d=False)
    if isinstance(data, np.ndarray) and data.ndim > 1:
        data = data.mean(axis=1)
    return np.asarray(data, dtype=np.float32), int(sr)


def save_wav(path: Path, data: np.ndarray, sample_rate: int = TARGET_SR) -> Path:
    import soundfile as sf  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.clip(np.asarray(data, dtype=np.float32), -1.0, 1.0), sample_rate, subtype="PCM_16")
    return path


def trim_wav(src: Path, dst: Path, start_sec: float, end_sec: float) -> Path:
    data, sr = load_wav(src)
    start = max(0, int(round(start_sec * sr)))
    end = min(len(data), int(round(end_sec * sr)))
    if end <= start:
        raise ValueError(f"非法切片: {start_sec} ~ {end_sec}")
    return save_wav(dst, data[start:end], sr)


def to_wav_bytes(data: np.ndarray, sample_rate: int = TARGET_SR) -> bytes:
    import soundfile as sf  # noqa: PLC0415

    buf = BytesIO()
    sf.write(buf, np.clip(np.asarray(data, dtype=np.float32), -1.0, 1.0), sample_rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def to_pcm16_bytes(data: np.ndarray) -> bytes:
    clipped = np.clip(np.asarray(data, dtype=np.float32), -1.0, 1.0)
    return (clipped * 32767.0).astype("<i2").tobytes()


def _require_ffmpeg(fmt: str) -> str:
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError(f"编码 {fmt} 需要 ffmpeg：请安装或设置 NOVEL_TTS_FFMPEG")
    return ff


def encode_bytes(
    data: np.ndarray, sample_rate: int, fmt: str, bitrate: int | None = None
) -> tuple[bytes, str]:
    """按请求格式编码；返回 (bytes, media_type)。除 wav/pcm 外都用 ffmpeg。"""
    raw = (fmt or "wav").strip().lower()
    if raw == "wav":
        return to_wav_bytes(data, sample_rate), MEDIA_TYPES["wav"]
    if raw == "pcm":
        return to_pcm16_bytes(data), MEDIA_TYPES["pcm"]
    fmt = normalize_format(raw)
    ff = _require_ffmpeg(fmt)
    from . import paths  # noqa: PLC0415  (避免循环导入)

    paths.tmp_dir().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(paths.tmp_dir())) as td:
        src = Path(td) / "in.wav"
        dst = Path(td) / f"out.{FORMAT_EXT[fmt]}"
        save_wav(src, data, sample_rate)
        proc = subprocess.run(
            [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
             *encode_args(fmt, bitrate), str(dst)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0 or not dst.exists():
            raise RuntimeError(f"ffmpeg 编码 {fmt} 失败：{proc.stderr.strip()[:300]}")
        return dst.read_bytes(), MEDIA_TYPES[fmt]


def save_encoded(
    path: Path,
    data: np.ndarray,
    sample_rate: int = TARGET_SR,
    fmt: str = "opus",
    bitrate: int | None = None,
) -> Path:
    """按格式落盘（opus/mp3/m4a/flac/wav），先写临时文件再原子替换。

    临时目录建在目标同级，保证 `os.replace` 不跨盘；中途崩溃不会留下半个文件。
    """
    fmt = normalize_format(fmt)
    if fmt == "wav":
        return save_wav(path, data, sample_rate)
    ff = _require_ffmpeg(fmt)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(path.parent)) as td:
        src = Path(td) / "in.wav"
        dst = Path(td) / f"out.{FORMAT_EXT[fmt]}"
        save_wav(src, data, sample_rate)
        proc = subprocess.run(
            [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
             *encode_args(fmt, bitrate), str(dst)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0 or not dst.exists():
            raise RuntimeError(f"ffmpeg 编码 {fmt} 失败：{proc.stderr.strip()[:300]}")
        os.replace(dst, path)
    return path



def encode_verify_opus_batch(pieces, sample_rate: int, bitrate: int, temp_root: Path):
    """Encode 2–8 independent PCM streams, then verify each with the same FFmpeg PCM path.

    Inputs, encoder states and Opus containers are all independent. Only process
    startup is shared; this is not concatenation or time-based slicing.
    Returns ([(blob, decoded_pcm)], encode_wall_ms, decode_verify_wall_ms).
    The caller publishes nothing until all results pass exact geometry checks.
    """
    import time
    if not 2 <= len(pieces) <= 8:
        raise ValueError("Opus codec batch must contain 2–8 independent streams")
    ff = _require_ffmpeg("opus")
    rate = int(sample_rate)
    if rate <= 0:
        raise ValueError("invalid Opus sample rate")
    def run(args):
        try:
            proc = subprocess.run(args, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=120,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("独立 Opus 批处理超时") from exc
        if proc.returncode:
            raise RuntimeError(f"独立 Opus 批处理失败：{proc.stderr.strip()[:400]}")
    with tempfile.TemporaryDirectory(dir=str(temp_root)) as td:
        root = Path(td)
        src = [root / f"in-{i}.wav" for i in range(len(pieces))]
        encoded = [root / f"asset-{i}.ogg" for i in range(len(pieces))]
        decoded = [root / f"verify-{i}.wav" for i in range(len(pieces))]
        tick = time.perf_counter()
        for path, pcm in zip(src, pieces):
            save_wav(path, pcm, rate)
        args = [ff, "-y", "-hide_banner", "-loglevel", "error", "-filter_threads", "1"]
        for path in src:
            args += ["-threads", "1", "-i", str(path)]
        for i, path in enumerate(encoded):
            args += ["-map", f"{i}:a:0", "-threads", "1",
                     *encode_args("opus", bitrate), str(path)]
        run(args)
        if not all(path.is_file() for path in encoded):
            raise RuntimeError("Opus 批压缩输出不完整")
        encode_ms = (time.perf_counter() - tick) * 1000
        tick = time.perf_counter()
        args = [ff, "-y", "-hide_banner", "-loglevel", "error", "-filter_threads", "1"]
        for path in encoded:
            args += ["-threads", "1", "-i", str(path)]
        for i, path in enumerate(decoded):
            args += ["-map", f"{i}:a:0", "-threads", "1", "-ac", "1",
                     "-ar", str(rate), "-c:a", "pcm_s16le", str(path)]
        run(args)
        output = []
        for original, source, target in zip(pieces, encoded, decoded):
            samples, actual_rate = load_wav(target)
            if actual_rate != rate or samples.ndim != 1 or len(samples) != len(original) or not np.isfinite(samples).all():
                raise ValueError("独立 Opus 批校验采样数/采样率不符")
            output.append((source.read_bytes(), np.asarray(samples, dtype=np.float32)))
        verify_ms = (time.perf_counter() - tick) * 1000
        return output, encode_ms, verify_ms

def transcode_file(
    src: Path, dst: Path, fmt: str = "opus", bitrate: int | None = None
) -> Path:
    """任意音频文件 → 指定格式（`save_encoded` 的"已有文件"版本）。"""
    fmt = normalize_format(fmt)
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        return dst
    if fmt == "wav":
        # 兜底转 WAV：统一成单声道 24kHz PCM16，和本项目其它 WAV 一致。
        return transcode_to_wav(src, dst, TARGET_SR)
    ff = _require_ffmpeg(fmt)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(dst.parent)) as td:
        tmp = Path(td) / f"out.{FORMAT_EXT[fmt]}"
        proc = subprocess.run(
            [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
             *encode_args(fmt, bitrate), str(tmp)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0 or not tmp.exists():
            raise RuntimeError(f"ffmpeg 转码失败：{proc.stderr.strip()[:300]}")
        os.replace(tmp, dst)
    return dst


def time_stretch(data: np.ndarray, sample_rate: int, factor: float) -> np.ndarray:
    """变速不变调（ffmpeg atempo）；失败时原样返回。"""
    if data.size == 0 or abs(factor - 1.0) < 0.01:
        return data
    ff = find_ffmpeg()
    if not ff:
        return data
    factor = max(0.25, min(4.0, float(factor)))
    parts: list[float] = []
    remaining = factor
    while remaining > 2.0:
        parts.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        parts.append(0.5)
        remaining /= 0.5
    parts.append(remaining)
    chain = ",".join(f"atempo={p:.4f}" for p in parts)
    from . import paths  # noqa: PLC0415

    paths.tmp_dir().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(paths.tmp_dir())) as td:
        src = Path(td) / "in.wav"
        dst = Path(td) / "out.wav"
        save_wav(src, data, sample_rate)
        proc = subprocess.run(
            [
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src), "-filter:a", chain, "-ar", str(sample_rate), "-ac", "1", str(dst),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0 or not dst.exists():
            return data
        out, _ = load_wav(dst)
        return out


def probe(path: Path) -> dict:
    """返回 duration/sec、sample_rate、channels；失败时抛错。"""
    import soundfile as sf  # noqa: PLC0415

    info = sf.info(str(path))
    return {
        "duration_sec": round(float(info.frames) / float(info.samplerate), 3),
        "sample_rate": int(info.samplerate),
        "channels": int(info.channels),
    }


def silence(seconds: float, sample_rate: int = TARGET_SR) -> np.ndarray:
    return np.zeros(max(0, int(round(seconds * sample_rate))), dtype=np.float32)


def concat(chunks: list[np.ndarray]) -> np.ndarray:
    chunks = [c for c in chunks if c is not None and len(c) > 0]
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32, copy=False)


def peak_dbfs(data: np.ndarray) -> float:
    peak = float(np.max(np.abs(data))) if data.size else 0.0
    if peak <= 1e-9:
        return -120.0
    return round(20.0 * float(np.log10(peak)), 2)


def normalize_peak(data: np.ndarray, target_dbfs: float = -3.0) -> np.ndarray:
    peak = float(np.max(np.abs(data))) if data.size else 0.0
    if peak <= 1e-9:
        return data
    target = 10.0 ** (target_dbfs / 20.0)
    return (data * (target / peak)).astype(np.float32)


def resample_linear(data: np.ndarray, sr_from: int, sr_to: int) -> np.ndarray:
    if sr_from == sr_to or data.size == 0:
        return data.astype(np.float32, copy=False)
    n_out = int(round(len(data) * sr_to / sr_from))
    if n_out <= 1:
        return np.zeros(0, dtype=np.float32)
    x_old = np.linspace(0.0, 1.0, num=len(data), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, data).astype(np.float32)
