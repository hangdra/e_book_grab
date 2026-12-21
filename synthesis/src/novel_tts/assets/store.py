"""音色资产的落盘存储（文件系统，不需要数据库）。"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import secrets
import zipfile
from datetime import datetime
from pathlib import Path

from ..platform import paths
from .model import VoiceAsset, utc_now


def new_voice_id() -> str:
    stamp = datetime.now().strftime("%Y%m%d")
    return f"v_{stamp}_{secrets.token_hex(2)}"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def _dir(voice_id: str) -> Path:
    if not voice_id or "/" in voice_id or "\\" in voice_id or voice_id in {".", ".."}:
        raise ValueError(f"非法 voice_id: {voice_id!r}")
    return paths.voices_dir() / voice_id


def save(asset: VoiceAsset, wav_path: Path | None = None, keep_original: bool = False) -> VoiceAsset:
    """写 meta.json + ref_norm.wav（+ 可选的原始 ref.wav）。"""
    target = _dir(asset.voice_id)
    target.mkdir(parents=True, exist_ok=True)
    if wav_path is not None:
        wav_path = Path(wav_path)
        if keep_original:
            shutil.copyfile(wav_path, target / "ref.wav")
        shutil.copyfile(wav_path, target / "ref_norm.wav")
        asset.content_hash = sha256_file(target / "ref_norm.wav")
    elif (target / "ref_norm.wav").exists():
        asset.content_hash = asset.content_hash or sha256_file(target / "ref_norm.wav")

    (target / asset.ref_audio).parent.mkdir(parents=True, exist_ok=True)
    (target / "ref_text.txt").write_text(asset.ref_text or "", encoding="utf-8")
    (target / "meta.json").write_text(
        json.dumps(asset.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return asset


def load(voice_id: str) -> VoiceAsset:
    meta = _dir(voice_id) / "meta.json"
    if not meta.exists():
        raise FileNotFoundError(f"音色不存在: {voice_id}")
    return VoiceAsset.from_dict(json.loads(meta.read_text(encoding="utf-8")))


def exists(voice_id: str) -> bool:
    try:
        return (_dir(voice_id) / "meta.json").exists()
    except ValueError:
        return False


def list_all(status: str | None = None) -> list[VoiceAsset]:
    root = paths.voices_dir()
    if not root.exists():
        return []
    out: list[VoiceAsset] = []
    for meta in sorted(root.glob("*/meta.json")):
        try:
            asset = VoiceAsset.from_dict(json.loads(meta.read_text(encoding="utf-8")))
        except Exception:
            continue
        if status and asset.status != status:
            continue
        out.append(asset)
    out.sort(key=lambda a: (a.created_at, a.voice_id), reverse=True)
    return out


def delete(voice_id: str) -> None:
    target = _dir(voice_id)
    if not target.exists():
        raise FileNotFoundError(f"音色不存在: {voice_id}")
    shutil.rmtree(target)


def touch(voice_id: str) -> None:
    try:
        asset = load(voice_id)
    except FileNotFoundError:
        return
    asset.use_count += 1
    asset.last_used_at = utc_now()
    ( _dir(voice_id) / "meta.json").write_text(
        json.dumps(asset.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def ref_wav_path(asset: VoiceAsset) -> Path:
    return _dir(asset.voice_id) / asset.ref_audio


def export_zip(voice_id: str) -> bytes:
    asset = load(voice_id)
    target = _dir(voice_id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in ("meta.json", "ref_text.txt", asset.ref_audio):
            p = target / name
            if p.exists():
                zf.write(p, arcname=name)
    return buf.getvalue()


def import_zip(data: bytes) -> VoiceAsset:
    """导入他人导出的音色包；重新分配 voice_id，避免覆盖。"""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        if "meta.json" not in names:
            raise ValueError("不是合法的音色包（缺 meta.json）")
        meta = VoiceAsset.from_dict(json.loads(zf.read("meta.json").decode("utf-8")))
        ref_name = meta.ref_audio if meta.ref_audio in names else "ref_norm.wav"
        if ref_name not in names:
            raise ValueError("音色包缺少参考音频")
        meta.voice_id = new_voice_id()
        meta.created_at = utc_now()
        meta.use_count = 0
        meta.last_used_at = None
        target = _dir(meta.voice_id)
        target.mkdir(parents=True, exist_ok=True)
        (target / "ref_norm.wav").write_bytes(zf.read(ref_name))
        (target / "ref_text.txt").write_text(meta.ref_text or "", encoding="utf-8")
        meta.ref_audio = "ref_norm.wav"
        meta.content_hash = sha256_file(target / "ref_norm.wav")
        (target / "meta.json").write_text(
            json.dumps(meta.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return meta
