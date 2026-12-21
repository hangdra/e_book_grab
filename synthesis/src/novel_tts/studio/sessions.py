"""录制/上传的临时会话：转码 → 质检 → 供用户试听与决定是否保存。"""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

from ..platform import audio, paths
from . import validate

_ID_RE = re.compile(r"^s_[0-9a-f]{8,32}$")


def new_id() -> str:
    return "s_" + secrets.token_hex(6)


def valid_id(sid: str) -> bool:
    return bool(_ID_RE.match(sid or ""))


def _dir() -> Path:
    return paths.sessions_dir()


def create(src: Path, prompt_text: str = "", consent: str = "self") -> dict:
    sid = new_id()
    wav = _dir() / f"{sid}.wav"
    audio.transcode_to_wav(Path(src), wav, sample_rate=24000)
    report, extras = validate.analyze(wav)
    if report.duration_sec > validate.MAX_DURATION and extras.get("windows"):
        window = extras["windows"][0]
        audio.trim_wav(wav, wav, window["start"], window["end"])
        report, extras = validate.analyze(wav)
    meta = {
        "session_id": sid,
        "prompt_text": prompt_text,
        "consent": consent,
        "quality": report.to_dict(),
        "extras": extras,
        "waveform": validate.waveform(wav, buckets=240),
        "preview_url": f"/api/v1/studio/sessions/{sid}",
        "duration_sec": report.duration_sec,
    }
    (_dir() / f"{sid}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def load(sid: str) -> dict:
    if not valid_id(sid):
        raise ValueError("非法 session_id")
    meta = _dir() / f"{sid}.json"
    if not meta.exists():
        raise FileNotFoundError(f"会话不存在或已过期: {sid}")
    return json.loads(meta.read_text(encoding="utf-8"))


def wav_path(sid: str) -> Path:
    load(sid)
    return _dir() / f"{sid}.wav"


def consume(sid: str) -> dict:
    """保存成音色后清理临时文件。返回 meta。"""
    meta = load(sid)
    ( _dir() / f"{sid}.wav").unlink(missing_ok=True)
    ( _dir() / f"{sid}.json").unlink(missing_ok=True)
    return meta
