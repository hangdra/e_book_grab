"""OpenAI 兼容 /v1/audio/speech + 自定义 /api/v1/tts。"""

from __future__ import annotations

import json
import hashlib
from dataclasses import replace
import logging
import re
import time
import threading

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ..assets import store
from ..config import settings
from ..platform import audio
from ..services import synth as synth_service
from ..services import voices as voice_service
from ..services import quality, tts_cache, library, live_prefetch, pool_corpus, corpus_activity
from ..services.sampling import SamplingParams

router = APIRouter(tags=["speech"])
logger = logging.getLogger(__name__)


class SamplingOverride(BaseModel):
    temperature: float | None = None
    top_k: int | None = None
    top_p: float | None = None
    repetition_penalty: float | None = None
    repetition_window: int | None = None
    seed: int | None = None


class OpenAISpeechRequest(BaseModel):
    model: str = "novel-tts"
    input: str
    voice: str | None = None
    response_format: str = Field(default="wav", pattern="^(wav|pcm|mp3|opus|flac|aac)$")
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    sampling_params: SamplingOverride | None = None
    greedy: bool = False
    auto_markup: bool = Field(
        default=True,
        description="自动分析双引号对白并写入内联情绪标记；false 时只解析文本里已有的标记",
    )


class TTSRequest(BaseModel):
    text: str
    voice_id: str | None = None
    voice: str | None = None
    engine: str | None = None
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    format: str = Field(default="wav", pattern="^(wav|pcm)$")
    # 调试/基准用：False 时既不读也不写缓存，保证每次都真合成
    cache: bool = True
    sampling_params: SamplingOverride | None = None
    greedy: bool = False
    auto_markup: bool = Field(
        default=True,
        description="自动分析双引号对白并写入内联情绪标记；false 时只解析文本里已有的标记",
    )


class RegenerateRequest(BaseModel):
    sentence_md5: str | None = Field(default=None, description="L1 句子摘要（规范化文本 MD5）")
    text: str | None = Field(default=None, description="原始句子；和 sentence_md5 至少给一个")
    voice_id: str = Field(description="音色标识")
    model_name: str | None = Field(default=None, description="可选：qwen3tts / mock / mlx，或 qwen3tts-0.6b-*")
    sampling_params: SamplingOverride | None = None
    force: bool = Field(default=True, description="true：即使命中缓存也强制重做")
    auto_markup: bool = True


class CacheRollbackRequest(BaseModel):
    cache_key: str
    version: int | None = Field(default=None, description="不传则回滚到上一版本")


def _sampling_from_request(req: OpenAISpeechRequest | TTSRequest) -> SamplingParams:
    """请求覆盖 → 部署默认值（环境变量）→ 官方推荐值，全部显式规范。"""
    override = (
        req.sampling_params.model_dump(exclude_unset=True)
        if req.sampling_params is not None
        else {}
    )
    params = SamplingParams.coerce(override, base=SamplingParams.defaults())
    if req.greedy:
        params = SamplingParams.coerce({"top_k": 1}, base=params)
    return params


def _check_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="input/text 不能为空")
    if len(text) > settings.max_chars:
        raise HTTPException(status_code=413, detail=f"文本超过 {settings.max_chars} 字，请分段请求")
    return text


def _audio_response(
    result: synth_service.SynthResult,
    voice_id: str,
    fmt: str,
    elapsed_ms: int = 0,
    started: float | None = None,
) -> Response:
    t_encode = time.perf_counter()
    try:
        body, media = audio.encode_bytes(result.audio, result.sample_rate, fmt)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timing = dict(result.timing or {})
    timing["encode_ms"] = int(round((time.perf_counter() - t_encode) * 1000))
    if started is not None:
        timing["http_ms"] = int(round((time.perf_counter() - started) * 1000))
    headers = {
        "x-tts-engine": result.engine,
        "x-tts-voice": voice_id,
        "x-tts-cache": "HIT" if result.cached else "MISS",
        "x-tts-cache-key": result.cache_key,
        "x-tts-sentence-md5": result.sentence_md5,
        "x-tts-duration": f"{result.duration_sec:.3f}",
        "x-tts-elapsed-ms": str(max(0, elapsed_ms)),
        "x-tts-timing": json.dumps(timing, ensure_ascii=False, separators=(",", ":")),
        "x-tts-sampling": json.dumps(
            result.sampling, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ),
        "x-tts-seed": "" if result.sampling.get("seed") is None else str(result.sampling.get("seed")),
        "x-tts-inline-markup": json.dumps(
            result.markup or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ),
        "x-audio-sample-rate": str(result.sample_rate),
        "x-audio-channels": "1",
        "x-ai-generated": "true",
        "cache-control": "no-store",
    }
    return Response(content=body, media_type=media, headers=headers)


def _engine_from_model_name(value: str | None) -> str | None:
    raw = (value or "").strip().lower()
    if not raw:
        return None
    if raw in {"qwen3tts", "mock", "mlx"}:
        return raw
    if raw.startswith("qwen3tts"):
        return "qwen3tts"
    if raw.startswith("mlx"):
        return "mlx"
    if raw.startswith("mock"):
        return "mock"
    return None


def _find_existing(
    store: tts_cache.TtsCache,
    *,
    sentence_md5_value: str,
    voice_id: str,
    model_name: str | None = None,
) -> dict | None:
    rows = store.find(
        sentence_md5_value=sentence_md5_value,
        voice_id=voice_id,
        limit=50,
    )
    if not rows:
        return None
    if model_name:
        engine = _engine_from_model_name(model_name)
        for row in rows:
            if row.get("model_name") == model_name:
                return row
            if engine and (row.get("voice_config") or {}).get("engine") == engine:
                return row
    return rows[0]


def _regenerate_response(
    *,
    store: tts_cache.TtsCache,
    text: str,
    voice_id: str,
    voice_config: dict,
    params: SamplingParams,
    result,
) -> dict:
    audio_bytes = audio.to_wav_bytes(result.audio, result.sample_rate)
    segments = synth_service._segments_payload(result.segments)
    public = store.put(
        text,
        voice_config,
        audio_bytes,
        metadata={
            "duration_ms": int(round(len(result.audio) / result.sample_rate * 1000)),
            "segments": segments,
            "sampling": params.canonical(),
            "engine": result.engine,
            "source": "regenerate",
        },
    )
    entry = store.entry_by_key(public["cacheKey"]) or {}
    return {
        "cache_key": public["cacheKey"],
        "sentence_md5": public["sentenceMd5"],
        "voice_id": voice_id,
        "status": "replaced" if public.get("replaced") else "created",
        "old_version": int(public.get("oldVersion") or 0),
        "new_version": int(public.get("version") or 1),
        "audio_path": entry.get("audio_path") or public.get("audioPath"),
        "audioPath": public.get("audioPath"),
        "duration_ms": public.get("durationMs"),
        "created_at": public.get("createdAt"),
        "updated_at": public.get("updatedAt"),
        "sampling_params": params.canonical(),
        "text_normalized": public.get("textNormalized"),
        "engine": result.engine,
        "segments": segments,
    }


@router.post("/api/tts/regenerate")
@router.post("/api/v1/tts/regenerate")
def regenerate(req: RegenerateRequest) -> dict:
    """强制重新合成一句并原子替换；质检失败时不触碰旧条目。"""
    store = tts_cache.get_cache()
    text = (req.text or "").strip()
    md5_value = (req.sentence_md5 or "").strip().lower()
    if md5_value and not re.fullmatch(r"[0-9a-f]{32}", md5_value):
        raise HTTPException(status_code=400, detail="sentence_md5 必须是 32 位十六进制 MD5")
    if text:
        md5_value = tts_cache.sentence_md5(text)
    elif not md5_value:
        raise HTTPException(status_code=400, detail="sentence_md5 / text 至少给一个")

    existing = _find_existing(
        store,
        sentence_md5_value=md5_value,
        voice_id=req.voice_id,
        model_name=req.model_name,
    )
    if not text:
        if existing is None:
            raise HTTPException(
                status_code=404,
                detail="没有找到这个 sentence_md5 + voice_id 的缓存条目；请同时传 text 以便合成",
            )
        text = str(existing.get("text_normalized") or "")
    if not text:
        raise HTTPException(status_code=400, detail="句子文本为空")

    try:
        voice = voice_service.resolve(req.voice_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    old_extra = dict((existing or {}).get("voice_config") or {})
    try:
        speed = float(old_extra.get("speed") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    try:
        sample_rate = int(old_extra.get("sample_rate") or settings.sample_rate)
    except (TypeError, ValueError):
        sample_rate = settings.sample_rate
    engine_name = _engine_from_model_name(req.model_name) or old_extra.get("engine") or None

    old_sampling = (existing or {}).get("sampling_params")
    base_params = SamplingParams.coerce(
        old_sampling if old_sampling else None, base=SamplingParams.defaults()
    )
    override = (
        req.sampling_params.model_dump(exclude_unset=True)
        if req.sampling_params is not None
        else {}
    )
    try:
        params = SamplingParams.coerce(override, base=base_params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    voice_config = synth_service.voice_cache_config(
        voice,
        engine_name=engine_name,
        speed=speed,
        sample_rate=sample_rate,
        sampling=params,
        text=text,
        auto_markup=req.auto_markup,
    )
    key_info = tts_cache.key_for_text(text, voice_config)
    target_key = key_info["cache_key"]
    target = store.get_by_key(target_key)
    if target.hit and not req.force:
        entry = store.entry_by_key(target_key) or {}
        return {
            "cache_key": target_key,
            "sentence_md5": key_info["sentence_md5"],
            "voice_id": req.voice_id,
            "status": "hit",
            "version": target.version,
            "audio_path": entry.get("audio_path"),
            "audioPath": target.audio_path,
            "duration_ms": target.duration_ms,
            "sampling_params": params.canonical(),
        }

    try:
        existing_segments = [
            str(seg.get("text"))
            for seg in ((existing or {}).get("segments") or [])
            if isinstance(seg, dict) and str(seg.get("text") or "").strip()
        ]
        if existing_segments:
            # 复用原条目的分句，保证替换前后时间轴与韵律单元不变
            result = synth_service.synthesize_sentences(
                existing_segments,
                voice,
                speed=speed,
                engine_name=engine_name,
                sample_rate=sample_rate,
                use_cache=False,
                sampling=params,
                auto_markup=req.auto_markup,
            )
        else:
            result = synth_service.synthesize(
                text,
                voice,
                speed=speed,
                engine_name=engine_name,
                sample_rate=sample_rate,
                use_cache=False,
                sampling=params,
                auto_markup=req.auto_markup,
            )
    except quality.QualityError as exc:
        # 质量失败：不写 ready，旧条目原封不动
        old_version = int(target.version or (existing or {}).get("version") or 0)
        return {
            "cache_key": target_key,
            "sentence_md5": md5_value,
            "voice_id": req.voice_id,
            "status": "failed",
            "reason": str(exc),
            "issues": exc.report.issues,
            "metrics": exc.report.metrics,
            "old_version": old_version,
            "old_entry_preserved": bool(existing or target.hit),
            "sampling_params": params.canonical(),
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    public = _regenerate_response(
        store=store,
        text=text,
        voice_id=req.voice_id,
        voice_config=voice_config,
        params=params,
        result=result,
    )
    # 旧条目存在但参数变了 → 新条目是 created；同 key 才叫 replaced
    if existing and existing.get("cache_key") != target_key:
        public["previous_entry_cache_key"] = existing.get("cache_key")
        public["previous_entry_preserved"] = True
    return public


@router.post("/v1/audio/speech")
async def openai_speech(req: OpenAISpeechRequest) -> Response:
    started = time.perf_counter()
    text = _check_text(req.input)
    try:
        voice = voice_service.resolve(req.voice)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        params = _sampling_from_request(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info(
        "speech voice=%s chars=%d sampling=%s",
        voice.voice_id,
        len(text),
        params.canonical_json(),
    )
    synth_service.interactive_begin()
    try:
        result = await run_in_threadpool(
            synth_service.synthesize,
            text,
            voice,
            req.speed,
            None,
            settings.sample_rate,
            True,
            params,
            req.auto_markup,
        )
    finally:
        synth_service.interactive_end()
    store.touch(voice.voice_id)
    return _audio_response(result, voice.voice_id, req.response_format, result.elapsed_ms, started)


@router.post("/api/v1/tts")
async def tts(req: TTSRequest) -> Response:
    started = time.perf_counter()
    text = _check_text(req.text)
    ref = req.voice_id or req.voice
    try:
        voice = voice_service.resolve(ref)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        params = _sampling_from_request(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    engine_name = req.engine or voice.engine_hint
    logger.info(
        "tts voice=%s chars=%d sampling=%s",
        voice.voice_id,
        len(text),
        params.canonical_json(),
    )
    synth_service.interactive_begin()
    try:
        result = await run_in_threadpool(
            synth_service.synthesize,
            text,
            voice,
            req.speed,
            engine_name,
            settings.sample_rate,
            req.cache,
            params,
            req.auto_markup,
        )
    finally:
        synth_service.interactive_end()
    store.touch(voice.voice_id)
    return _audio_response(result, voice.voice_id, req.format, result.elapsed_ms, started)


@router.get("/api/tts/cache")
@router.get("/api/v1/tts/cache")
def list_tts_cache(
    sentence_md5: str | None = Query(default=None, description="L1 句子 MD5"),
    voice_id: str | None = Query(default=None, description="音色标识"),
    status: str | None = Query(default=None, description="ready / stale / failed"),
    text: str | None = Query(default=None, description="按句子文本查（服务端规范化后算 MD5）"),
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict:
    """按句子 MD5 / 音色 / 状态管理内容寻址缓存。"""
    store = tts_cache.get_cache()
    rows = store.find(
        sentence_md5_value=sentence_md5,
        voice_id=voice_id,
        status=status,
        text=text,
        limit=limit,
    )
    return {
        "count": len(rows),
        "cache_root": str(store.root),
        "entries": rows,
    }


@router.get("/api/tts/cache/failures")
@router.get("/api/v1/tts/cache/failures")
def list_tts_cache_failures(limit: int = Query(default=100, ge=1, le=1000)) -> dict:
    store = tts_cache.get_cache()
    rows = store.failures(limit=limit)
    return {"count": len(rows), "failures": rows}


@router.post("/api/tts/cache/rollback")
@router.post("/api/v1/tts/cache/rollback")
def rollback_tts_cache(req: CacheRollbackRequest) -> dict:
    try:
        return tts_cache.get_cache().rollback(req.cache_key, req.version)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/tts/cache/{cache_key}/versions")
@router.get("/api/v1/tts/cache/{cache_key}/versions")
def tts_cache_versions(cache_key: str) -> dict:
    rows = tts_cache.get_cache().versions(cache_key)
    if not rows:
        raise HTTPException(status_code=404, detail="缓存条目不存在")
    return {"cache_key": cache_key, "versions": rows}


@router.delete("/api/tts/cache/{cache_key}")
@router.delete("/api/v1/tts/cache/{cache_key}")
def delete_tts_cache(
    cache_key: str,
    purge_audio: bool = Query(default=True),
) -> dict:
    store = tts_cache.get_cache()
    if not store.delete(cache_key, purge_audio=purge_audio):
        raise HTTPException(status_code=404, detail="缓存条目不存在")
    return {"deleted": cache_key, "purge_audio": purge_audio}


class PrefetchItem(BaseModel):
    id: str = Field(min_length=1,max_length=128)
    text: str = Field(min_length=1,max_length=2048)


class PrefetchRequest(BaseModel):
    session_id: str = Field(min_length=16,max_length=128)
    items: list[PrefetchItem] = Field(min_length=1,max_length=32)
    voice_id: str | None = None
    voice: str | None = None
    engine: str | None = None
    speed: float = Field(default=1.0,ge=0.25,le=4.0)
    cache: bool = True
    auto_markup: bool = True
    sampling_params: SamplingOverride | None = None
    greedy: bool = False
    # Advisory context from the text already visible in the current reader;
    # never use unverified remote book identifiers to access additional files.
    book_id: str | None = Field(default=None,max_length=128)
    chapter: int | str | None = None
    revision: str | None = Field(default=None,max_length=128)
    context_before: str = Field(default="",max_length=2048)
    context_after: str = Field(default="",max_length=2048)


def _live_busy():
    # In-memory status only; no disk scans, no cancellation of formal jobs.
    with library._BATCH_LOCK:
        if library._BATCH and library._BATCH.get("status") == "running":
            return True
    with library._JOBS_LOCK:
        return (any(job.get("status") == "running" for job in library._JOBS.values())
                or synth_service.interactive_pending())


def _live_lookup(task):
    from ..services import live_synth
    voice,options=task.config
    return live_synth.live_lookup(task.text,voice,context_before=task.before,
                                     context_after=task.after,scope_id=task.key,**options)


def _live_generate(tasks,on_result,on_failed,should_stop):
    from ..services import live_synth
    voice,options=tasks[0].config
    live_synth.live_synthesize(
        [t.text for t in tasks],voice,
        contexts=[(t.before,t.after) for t in tasks],
        scope_ids=[t.key for t in tasks],on_result=on_result,on_failed=on_failed,
        should_stop=should_stop,**options)


def _live_lookup_many(tasks,on_result):
    from ..services import live_synth
    voice,options=tasks[0].config
    live_synth.live_synthesize([t.text for t in tasks],voice,
        contexts=[(t.before,t.after) for t in tasks],scope_ids=[t.key for t in tasks],
        on_result=on_result,cache_only=True,**options)


_live_windows=live_prefetch.LivePrefetch(_live_lookup,_live_generate,_live_busy,
                                         lookup_many=_live_lookup_many)
_live_audio_slots=threading.BoundedSemaphore(4)


@router.post("/api/v1/tts/prefetch")
def create_prefetch(req:PrefetchRequest,response:Response)->dict:
    response.headers["Cache-Control"]="no-store"
    if not req.cache:
        raise HTTPException(400,"reader prefetch requires durable cache; use the single-sentence endpoint otherwise")
    rows=[(item.id,_check_text(item.text)) for item in req.items]
    if len({i for i,_ in rows})!=len(rows):
        raise HTTPException(400,"duplicate prefetch item id")
    if sum(len(t) for _,t in rows)+len(req.context_before)+len(req.context_after)>8192:
        raise HTTPException(413,"reader prefetch text limit: 8192 characters")
    try:
        voice=voice_service.resolve(req.voice_id or req.voice)
    except FileNotFoundError as exc:
        raise HTTPException(404,str(exc)) from exc
    try:
        params=_sampling_from_request(req)
        profile=library.reader_profile()
        if not pool_corpus.enabled():
            raise ValueError("reader prefetch requires the shared asset pool")
        pool_corpus.checkpoint_profile(profile.get("format"),profile.get("bitrate"))
        options=dict(speed=req.speed,engine_name=req.engine or voice.engine_hint,
                     sample_rate=settings.sample_rate,sampling=params,
                     auto_markup=req.auto_markup,use_cache=True,profile=profile)
        # Exclude counters/last used; scope key contains the actual voice content
        # version, sampling, engine, profile and exact submitted sentence context.
        voice_data=voice.to_dict()
        for k in ("last_used_at","use_count","quality"):
            voice_data.pop(k,None)
        config_key=hashlib.sha256(json.dumps([voice_data,options["engine_name"],
                    options["speed"],options["sample_rate"],params.canonical(),
                    req.auto_markup,profile],sort_keys=True,ensure_ascii=False,
                    separators=(",",":")).encode()).hexdigest()
        with corpus_activity.operation():
            return _live_windows.create(req.session_id,rows,(voice,options),config_key,
                                        req.context_before.strip(),req.context_after.strip())
    except corpus_activity.Busy as exc:
        raise HTTPException(409,str(exc),headers={"Retry-After":"5"}) from exc
    except live_prefetch.CapacityError as exc:
        raise HTTPException(429,str(exc),headers={"Retry-After":"5"}) from exc
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc


@router.get("/api/v1/tts/prefetch/{window_id}")
def prefetch_status(window_id:str,response:Response,session_id:str=Query(min_length=16,max_length=128))->dict:
    response.headers["Cache-Control"]="no-store"
    try:
        return _live_windows.status(window_id,session_id)
    except KeyError as exc:
        raise HTTPException(404,"prefetch window not found or expired") from exc


@router.delete("/api/v1/tts/prefetch/{window_id}")
def cancel_prefetch(window_id:str,response:Response,session_id:str=Query(min_length=16,max_length=128))->dict:
    response.headers["Cache-Control"]="no-store"
    try:
        return _live_windows.cancel(window_id,session_id)
    except KeyError as exc:
        raise HTTPException(404,"prefetch window not found or expired") from exc


@router.get("/api/v1/tts/prefetch/{window_id}/audio")
def prefetch_audio(window_id:str,session_id:str=Query(min_length=16,max_length=128),
                   item_id:str=Query(min_length=1,max_length=128))->Response:
    # Lease starts before get_result so a cancelled-but-downloadable window
    # cannot race explicit orphan maintenance between lookup and decoding.
    try:
        with corpus_activity.operation():
            return _prefetch_audio_impl(window_id,session_id,item_id)
    except corpus_activity.Busy as exc:
        raise HTTPException(409,str(exc),headers={"Retry-After":"5"}) from exc


def _prefetch_audio_impl(window_id,session_id,item_id):
    try:
        result,config=_live_windows.get_result(window_id,session_id,item_id,with_config=True)
    except KeyError as exc:
        raise HTTPException(404,"prefetch window/item not found or expired") from exc
    except LookupError as exc:
        raise HTTPException(409,"prefetch item not ready",headers={"Retry-After":"1"}) from exc
    # Only this requested sentence is decoded; persisted background results stay
    # compact. Never mutate a shared result object while another client reads it.
    if not _live_audio_slots.acquire(blocking=False):
        raise HTTPException(429,"reader audio decoder busy",headers={"Retry-After":"1"})
    try:
        if result.audio is None:
            from ..services import live_synth
            result=replace(result,audio=live_synth.live_audio(result))
        voice_id=getattr(config[0],"voice_id","") if isinstance(config,tuple) else ""
        return _audio_response(result,voice_id,"wav",result.elapsed_ms)
    finally:
        _live_audio_slots.release()
