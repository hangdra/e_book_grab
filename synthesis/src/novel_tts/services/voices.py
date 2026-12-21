"""音色业务：录制/上传 → 质检 → 资产；候选 → 资产；预置池初始化。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..assets import store
from ..assets.model import VoiceAsset, VoiceAttributes
from ..engines import custom_available, default_engine_name, get_engine
from ..platform import audio, paths
from ..studio import attributes as attrs_mod
from ..studio import candidates, pool, validate
from . import synth

PREVIEW_TEXT = candidates.PREVIEW_TEXT


def list_voices(status: str | None = None) -> list[VoiceAsset]:
    return store.list_all(status=status)


def get(voice_id: str) -> VoiceAsset:
    return store.load(voice_id)


def delete(voice_id: str) -> None:
    store.delete(voice_id)


def resolve(voice_ref: str | None) -> VoiceAsset:
    """接受 voice_id、preset:名称、或空（取第一个 active）。"""
    voices = list_voices(status="active") or list_voices()
    if not voices:
        ensure_seed()
        voices = list_voices(status="active") or list_voices()
    if not voices:
        raise FileNotFoundError("没有任何可用音色")
    if not voice_ref:
        return voices[0]
    ref = voice_ref.strip()
    if ref.startswith("preset:"):
        wanted = ref.split(":", 1)[1]
        for v in voices:
            if v.name == wanted or v.voice_id == wanted:
                return v
        raise FileNotFoundError(f"找不到预置音色: {wanted}")
    if store.exists(ref):
        return store.load(ref)
    for v in voices:
        if v.name == ref:
            return v
    return voices[0]


def _build_asset(
    work_wav: Path,
    name: str,
    source: str,
    attributes: dict | None,
    ref_text: str,
    consent: dict | None,
    keep_original: bool,
    tags: list[str] | None = None,
    design: dict | None = None,
) -> tuple[VoiceAsset, dict[str, Any]]:
    report, extras = validate.analyze(work_wav)
    trimmed = False
    if report.duration_sec > validate.MAX_DURATION and extras.get("windows"):
        window = extras["windows"][0]
        audio.trim_wav(work_wav, work_wav, window["start"], window["end"])
        report, extras = validate.analyze(work_wav)
        trimmed = True

    # 参考文本必须与"最终参考音频"逐字对齐：录制脚本可能比切片长，
    # 上传音频则没有文本。两者都优先用最终音频的 ASR 结果。
    if source == "recorded" or trimmed or not ref_text:
        heard = None
        try:
            from ..studio import asr as asr_mod  # noqa: PLC0415

            if asr_mod.available():
                heard = asr_mod.transcribe(work_wav)
        except Exception:
            heard = None
        if heard and (source == "recorded" or trimmed or not ref_text):
            ref_text = heard
        elif trimmed:
            # 切片后原文本必然失配：ASR 不可用就置空，走 x_vector_only，绝不硬用长文本
            ref_text = ""

    estimate, measured_design = attrs_mod.estimate_from_audio(work_wav)
    if attributes:
        attrs = attrs_mod.normalize_attrs(attributes)
    else:
        attrs = VoiceAttributes(
            gender=estimate.gender,
            age="adult",
            pitch=estimate.pitch,
            pace="normal",
            timbre=[],
            use="narration",
        )
    final_design = dict(measured_design)
    if design:
        final_design.update(design)

    asset = VoiceAsset(
        voice_id=store.new_voice_id(),
        name=name.strip() or "未命名音色",
        source=source,
        engine_hint=default_engine_name(),
        ref_text=(ref_text or "").strip(),
        duration_sec=report.duration_sec,
        attributes=attrs,
        design=final_design,
        quality=report,
        tags=tags or [],
        consent=consent or {"type": "synthetic"},
        status="active" if report.passed else "draft",
    )
    store.save(asset, work_wav, keep_original=keep_original)
    return asset, {"quality": report.to_dict(), **extras}


def create_from_file(
    src: Path,
    name: str,
    source: str,
    attributes: dict | None = None,
    ref_text: str = "",
    consent: dict | None = None,
    keep_original: bool = False,
    tags: list[str] | None = None,
) -> tuple[VoiceAsset, dict[str, Any]]:
    paths.ensure_dirs()
    voice_id = store.new_voice_id()
    work = paths.sessions_dir() / f"{voice_id}.wav"
    audio.transcode_to_wav(Path(src), work, sample_rate=24000)
    try:
        return _build_asset(
            work,
            name=name,
            source=source,
            attributes=attributes,
            ref_text=ref_text,
            consent=consent,
            keep_original=keep_original,
            tags=tags,
        )
    finally:
        work.unlink(missing_ok=True)


def create_from_candidate(
    candidate_id: str,
    name: str,
    attributes: dict | None = None,
    consent: dict | None = None,
) -> tuple[VoiceAsset, dict[str, Any]]:
    meta = candidates.load(candidate_id)
    wav = candidates.wav_path(candidate_id)
    attrs = attributes or meta.get("attributes")
    asset, info = _build_asset(
        wav,
        name=name or meta.get("name", "随机音色"),
        source="random",
        attributes=attrs,
        ref_text=meta.get("sample_text", ""),
        consent=consent or {"type": "synthetic"},
        keep_original=True,
        tags=meta.get("tags"),
        design=meta.get("design"),
    )
    try:
        (paths.candidates_dir() / f"{candidate_id}.wav").unlink(missing_ok=True)
        (paths.candidates_dir() / f"{candidate_id}.json").unlink(missing_ok=True)
    except OSError:
        pass
    # 随机候选由当前默认引擎渲染；只有 mock 才标记为占位
    engine_hint = meta.get("engine") or "mock"
    asset.engine_hint = "qwen3tts" if engine_hint == "qwen3tts" else "mock"
    store.save(asset)
    return asset, info


def seed_presets(limit: int = 12) -> int:
    """首次启动把预置池写入 data/voices（参考音频由 mock 渲染，标注 placeholder）。"""
    if store.list_all():
        return 0
    created = 0
    for item in pool.pool_items()[:limit]:
        attrs = VoiceAttributes.from_dict(item.get("attributes"))
        design = attrs_mod.design_for(attrs, seed=abs(hash(item.get("preset_id") or item["name"])) % (1 << 30))
        design.update({k: v for k, v in (item.get("design") or {}).items() if k != "seed"})
        design["placeholder_ref"] = True
        voice = VoiceAsset(
            voice_id=store.new_voice_id(),
            name=item.get("name", "预置音色"),
            source="preset",
            engine_hint="mock",
            ref_text=PREVIEW_TEXT,
            attributes=attrs,
            design=design,
            tags=item.get("tags", []),
            consent={"type": "synthetic"},
            status="active",
        )
        data = get_engine("mock").synthesize(PREVIEW_TEXT, voice)
        work = paths.sessions_dir() / f"{voice.voice_id}.wav"
        audio.save_wav(work, data)
        asset, _info = _build_asset(
            work,
            name=voice.name,
            source="preset",
            attributes=attrs.to_dict(),
            ref_text=PREVIEW_TEXT,
            consent={"type": "synthetic"},
            keep_original=False,
            tags=item.get("tags"),
            design=design,
        )
        asset.design = design
        asset.status = "active"
        asset.engine_hint = "qwen3tts" if custom_available() else "mock"
        store.save(asset)
        work.unlink(missing_ok=True)
        created += 1
    return created


def ensure_seed() -> int:
    if store.list_all():
        return 0
    return seed_presets()


def sync_presets() -> int:
    """把已存在的预置音色对齐到 pool.json 的 speaker/instruct（模型就位后升级为真实音色）。"""
    if not custom_available():
        return 0
    pool_map = {item["name"]: item for item in pool.pool_items()}
    changed = 0
    for asset in store.list_all():
        if asset.source != "preset":
            continue
        item = pool_map.get(asset.name)
        if not item:
            continue
        design = item.get("design") or {}
        if not design.get("speaker"):
            continue
        merged = dict(asset.design or {})
        merged["speaker"] = design["speaker"]
        if design.get("instruct"):
            merged["instruct"] = design["instruct"]
        else:
            merged.pop("instruct", None)
        if asset.engine_hint == "qwen3tts" and asset.design == merged:
            continue
        asset.design = merged
        asset.engine_hint = "qwen3tts"
        store.save(asset)
        changed += 1
    return changed


def preview_bytes(voice: VoiceAsset, text: str | None = None) -> bytes:
    result = synth.synthesize(text or PREVIEW_TEXT, voice, use_cache=True)
    return audio.to_wav_bytes(result.audio, result.sample_rate)
