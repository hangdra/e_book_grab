"""阅读器接口：本机书架 + 预生成朗读数据（登记 / 状态 / 任务 / 分块音频）。

同一本书、同一章可以有多套 AI 音色朗读数据。所有"读"的接口都接受 `?voice=`
（音色版本 ID、`voice_id` 或音色名，不传用默认版本），`GET .../voices` 列版本，
`GET .../export` 按需下载（可指定章节子集 / 转码格式）。
"""

from __future__ import annotations

import re
import sqlite3
import threading
from uuid import UUID
from starlette.concurrency import run_in_threadpool
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask

from ..services.dubbing_pipeline import Pipeline
from ..platform import audio
from ..services import (
    library,
    pool_corpus,
    pool_migration,
    quality_issues,
    markup_config,
    pauses as pause_service,
    storage,
    synth_stats,
)

router = APIRouter(tags=["reader"], prefix="/api/v1/reader")


class AudioChangeRequest(BaseModel):
    md5: str
    voice: str
    action: str
    cursor: dict = Field(default_factory=dict)
    keys: list[tuple[int,int,int]] = Field(default_factory=list, max_length=64)


@router.post("/books/{book_id}/audio-changes")
def audio_change_feed(book_id: str, req: AudioChangeRequest):
    from ..services import audio_changes
    try:
        return audio_changes.request(library, book_id, req.md5, req.voice, req.action, req.cursor, req.keys)
    except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError, sqlite3.Error) as exc:
        raise HTTPException(409, str(exc)) from exc


class PronunciationRequest(BaseModel):
    book: str
    voice: str
    rules: dict[str,str]
    position: tuple[int,int,int,str] | None = None
    listen: bool = False
    redo: bool = False
    candidate: str = ""


class PronunciationRules(BaseModel):
    rules: dict[str,str]


@router.post("/pronunciation/validate")
def pronunciation_validate(req:PronunciationRules):
    from ..services.pronunciation import compile_rules
    try:
        compile_rules(req.rules)
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    return {"count":len(req.rules)}


class ApprovedWords(BaseModel):
    previous: list[str]
    items: list[str]


@router.get("/pronunciation/approved")
def pronunciation_approved(book:str):
    from ..services.pronunciation import approved
    try:
        return approved(book)
    except (ValueError,OSError) as exc:
        raise HTTPException(409,str(exc)) from exc


@router.post("/pronunciation/approved")
def update_pronunciation_approved(req:ApprovedWords,book:str):
    from ..services.pronunciation import save_approved
    try:
        return save_approved(library,book,req.previous,req.items)
    except (ValueError,OSError) as exc:
        raise HTTPException(409,str(exc)) from exc


@router.get("/pronunciation/library")
def pronunciation_library():
    from ..services.pronunciation import external
    return external()


@router.get("/pronunciation")
def pronunciation_defaults():
    from ..services.pronunciation import DEFAULTS
    return DEFAULTS


@router.post("/pronunciation")
def pronunciation_check(req:PronunciationRequest):
    from ..services import pronunciation
    try:
        if req.redo and (req.listen or not req.position):
            raise ValueError("请选择要纠音的单条录音")
        if req.listen and not req.position:
            raise ValueError("请选择录音")
        data=pronunciation.inspect(library,req.book,req.voice,req.rules,
                                   list(req.position) if req.position else None,req.listen,req.redo,req.candidate)
        return Response(data,media_type="audio/wav") if req.listen else data
    except (ValueError,OSError,RuntimeError,KeyError,IndexError) as exc:
        raise HTTPException(409,str(exc)) from exc


class PronunciationBatch(BaseModel):
    book: str
    voice: str
    rules: dict[str,str]
    items: list[tuple[int,int,int,str,str]] = Field(min_length=1,max_length=100000)
    max_attempts: int = Field(ge=1,le=20,strict=True)


@router.post("/pronunciation/batch")
def pronunciation_batch(req:PronunciationBatch | list[PronunciationBatch]):
    from ..services import pronunciation
    try:
        return pronunciation.start_batch(library,req)
    except (ValueError,RuntimeError,OSError) as exc:
        raise HTTPException(409,str(exc)) from exc


@router.get("/pronunciation/batch")
def active_pronunciation_batch():
    from ..services import pronunciation
    return pronunciation.active_batch()


@router.post("/pronunciation/batch/{job}/{action}")
def pronunciation_control(job:str,action:str):
    from ..services import pronunciation
    try:
        return pronunciation.control_batch(job,action)
    except KeyError:
        raise HTTPException(404,"本次纠音进度已失效")
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@router.get("/pronunciation/batch/{job}")
def pronunciation_progress(job:str):
    from ..services import pronunciation
    try:
        return pronunciation.batch_status(job)
    except KeyError:
        raise HTTPException(404,"本次纠音进度已失效，请重新查看替换清单")


class SenseRequest(BaseModel):
    max_attempts: int | None = Field(default=None,ge=1,le=20,strict=True)
    candidate: str = ""
    action: str
    targets: list[tuple[str,str]] = Field(default_factory=list, max_length=1000)
    tokens: list[str] = Field(default_factory=list, max_length=100000)


@router.get("/sense/books")
def sense_books():
    from ..services import sense_check
    return sense_check.catalog(library)


@router.get("/sense")
def sense_results(book:str="", variant:str="", offset:int=Query(0,ge=0), selection:bool=False,
                  include_unavailable:bool=False, run_id:str="",failed_only:bool=False):
    from ..services import sense_check
    return sense_check.page(book, variant, offset, selection, include_unavailable,run_id,failed_only)


@router.get("/sense/progress")
def sense_progress(run_id:str=""):
    from ..services import sense_check
    result=sense_check.status()
    if run_id:result["regen"]=sense_check.run_summary(run_id)
    return result


class SensePage(BaseModel):
    targets: list[tuple[str,str]] = Field(min_length=1,max_length=1000)
    offset: int = Field(default=0,ge=0)
    selection: bool = False
    include_unavailable: bool = False
    run_id: str = ""
    failed_only: bool = False


@router.post("/sense/page")
def sense_page_results(req:SensePage):
    from ..services import sense_check
    return sense_check.page("","",req.offset,req.selection,req.include_unavailable,
                            req.run_id,req.failed_only,targets=req.targets)


@router.get("/sense/{token}/audio")
def sense_audio(token:str,candidate:str=""):
    from ..services import sense_check
    try:
        return Response(sense_check.preview(token,candidate), media_type="audio/wav", headers={"Cache-Control":"no-store"})
    except (OSError,ValueError,RuntimeError) as exc:
        raise HTTPException(404,str(exc)) from exc


@router.post("/sense")
def sense_action(req:SenseRequest):
    from ..services import sense_check
    try:
        if req.action=="adopt" and len(req.tokens)==1 and req.candidate:
            return sense_check.adopt(library,req.tokens[0],req.candidate)
        if req.action == "scan":
            allowed={(x["book"],x["variant"]) for x in sense_check.catalog(library)}
            if not req.targets or not set(req.targets)<=allowed:
                raise ValueError("请选择已登记的书籍和音色")
            return sense_check.schedule(list(dict.fromkeys(req.targets)))
        if req.action in ("approve","ignore","regenerate"):
            return sense_check.act(library,req.tokens,req.action,req.max_attempts)
        if req.action in ("pause","resume"):
            return sense_check.pause(req.action=="pause")
        if req.action in ("enable","disable"):
            library._atomic_write_json(sense_check.setting_path(),req.action=="enable")
            return sense_check.status()
        raise ValueError("未知操作")
    except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
        raise HTTPException(409,str(exc)) from exc

_NO_STORE = {"cache-control": "no-store"}


@router.get("/pool/stats")
def pool_stats() -> dict:
    """Shared segment assets only; legacy audio is not included or modified."""
    return pool_corpus.stats()


@router.get("/pool/stats/summary")
def pool_stats_summary() -> dict:
    """Nonblocking, time-stamped counts for the live dashboard; never runs the full audit."""
    return pool_corpus.dashboard_stats()


class PoolMigrationRequest(BaseModel):
    book_md5: str = Field(pattern=r"^[a-f0-9]{32}$")
    remove_originals: bool = False


@router.get("/pool-migration")
def pool_migration_list() -> dict:
    return pool_migration.list_migration_status()


@router.get("/books/{book_id}/pool-migration")
def pool_migration_status(book_id: str, book_md5: str = Query(pattern=r"^[a-f0-9]{32}$")) -> dict:
    try:
        return pool_migration.migration_status(book_id,book_md5)
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except (ValueError,RuntimeError) as exc:
        raise _bad_request(exc) from exc


def _require_local_migration(request: Request):
    if request.client is None or request.client.host not in {"127.0.0.1","::1"}:
        raise HTTPException(403, "旧语料迁移仅允许本机操作")


@router.post("/books/{book_id}/pool-migration")
def pool_migration_start(book_id: str, req: PoolMigrationRequest, request: Request) -> dict:
    _require_local_migration(request)
    try:
        return pool_migration.start_migration(book_id,req.book_md5,req.remove_originals)
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(409,str(exc)) from exc


@router.post("/books/{book_id}/pool-migration/stop")
def pool_migration_stop(book_id: str, req: PoolMigrationRequest, request: Request) -> dict:
    _require_local_migration(request)
    try:
        return pool_migration.stop_migration(book_id,req.book_md5)
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc


class ChapterIn(BaseModel):
    source_text: str | None = None
    index: int = Field(ge=0)
    title: str = ""
    sentences: list[str] = Field(default_factory=list)


class BookRegisterRequest(BaseModel):
    work_id: str | None = None
    name: str = ""
    total: int | None = Field(default=None, ge=0)
    source_novel_id: str | None = None
    chapters: list[ChapterIn] = Field(min_length=1)


class JobRequest(BaseModel):
    chapters: list[int] | None = None
    voice_id: str | None = None
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    overwrite: bool = False
    engine: str | None = None
    profile: str | None = Field(default=None, description="生成类型预设 ID，如 opus-24 / m4a-48")
    format: str | None = Field(default=None, description="不想用预设时直接给格式：opus/m4a/mp3/flac/wav")
    bitrate: int | None = Field(default=None, ge=0, description="有损格式码率 bps；不传用该格式默认")


class ReaderSettingsRequest(BaseModel):
    profile: str | None = Field(default=None, description="生成类型预设 ID（推荐）")
    format: str | None = Field(default=None, description="或只改格式：opus/m4a/mp3/flac/wav")
    bitrate: int | None = Field(default=None, ge=0, description="有损格式码率 bps")


class PauseSettingsRequest(BaseModel):
    pauses: dict[str, int] = Field(
        default_factory=dict,
        description="句末符号 → 停顿时长（毫秒）。支持 。！？!?…‥；;，,、：:. 以及 default / empty",
    )


class InlineMarkupSettingsRequest(BaseModel):
    engines: dict[str, bool] = Field(
        default_factory=dict,
        description="引擎名 → 是否启用内联标记/instruct；只更新传入的引擎",
    )
    default: bool | None = Field(
        default=None,
        description="未列出的引擎默认是否启用；不传则保持当前值",
    )
    quote_aware: dict[str, bool] = Field(
        default_factory=dict,
        description="引擎名 → 是否能把双引号内容识别为连续对白；只更新传入的引擎",
    )
    quote_default: bool | None = Field(
        default=None,
        description="未列出的引擎默认是否识别双引号对白；不传则保持当前值",
    )


class StorageCompactRequest(BaseModel):
    profile: str | None = Field(default=None, description="目标生成类型预设；不传用当前设置")
    format: str | None = Field(default=None, description="或直接指定目标格式")
    bitrate: int | None = Field(default=None, ge=0, description="目标码率 bps")
    keep_wav: bool = False
    clean_temp: bool = True
    purge_cache: bool = False


class CorpusDeleteRequest(BaseModel):
    voices: list[str] = Field(
        default_factory=list, description="要删除的音色版本 variant_id 列表"
    )
    chapters: list[int] | None = Field(
        default=None,
        description="章节下标列表；不传（或覆盖全部章节）表示删除这些音色版本的整套语料",
    )


class SentenceMatchRequest(BaseModel):
    voice: str | None = Field(default=None, description="音色版本 ID / voice_id / 音色名")
    sentences: list[str] = Field(default_factory=list, description="按句子文本查（服务端算 md5）")
    md5s: list[str] = Field(default_factory=list, description="也可以直接给句子 md5")
    chapters: list[int] | None = Field(default=None, description="只在这些章里找")


class ChapterMd5BatchRequest(BaseModel):
    md5s: list[str] = Field(default_factory=list, description="章节 md5 列表（最多 2000 个）")
    book_id: str | None = Field(default=None, description="只在这本书里找")


class Md5JobRequest(BaseModel):
    book_id: str | None = Field(default=None, description="同一 md5 命中多本书时指定哪本")
    chapters: list[int] | None = Field(default=None, description="按章节下标选章")
    chapter_md5s: list[str] | None = Field(default=None, description="按章节 md5 选章（优先于 chapters）")
    voice_id: str | None = Field(default=None, description="音色 ID；不传用服务端第一个可用音色")
    voice_name: str | None = Field(default=None, description="音色名（只用于展示/回填）")
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    overwrite: bool = False
    engine: str | None = None
    profile: str | None = Field(default=None, description="生成类型预设 ID，如 opus-24 / m4a-48")
    format: str | None = Field(default=None, description="可选：直接指定生成格式")
    bitrate: int | None = Field(default=None, ge=0, description="可选：有损格式码率 bps")


class BatchBookItem(BaseModel):
    book_id: str = Field(description="已收录电子书的 book_id")
    chapters: list[int] | None = Field(
        default=None, description="只合成这些章（按数组顺序执行）；不传/ null 表示整本，批量创建时 [] 表示未选章节"
    )


class BatchJobRequest(BaseModel):
    pipeline: Pipeline | None = None
    shutdown_after: bool = Field(default=False,strict=True)
    pronounce_rules: dict[str,str] | None = None
    sense_after: bool = False
    sense_retries: int = Field(default=1, ge=0, le=20, strict=True)
    qc_retries: int = Field(default=3, ge=0, le=20, strict=True)
    books: list[BatchBookItem] = Field(
        description="要按顺序合成的电子书列表（每本可单独选章）"
    )
    voice_id: str | None = Field(default=None, description="音色 ID；整批共用")
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    overwrite: bool = False
    engine: str | None = None
    profile: str | None = Field(default=None, description="生成类型预设 ID，如 opus-24 / m4a-48")
    format: str | None = Field(default=None, description="可选：直接指定生成格式")
    bitrate: int | None = Field(default=None, ge=0, description="可选：有损格式码率 bps")


def _not_found(exc: Exception) -> HTTPException:
    return HTTPException(status_code=404, detail=str(exc))


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/shelf")
def shelf() -> dict:
    novels = library.list_novels()
    return {"novels": novels, "roots": [str(p) for p in library.novel_roots()]}


@router.get("/shelf/{novel_id}")
def shelf_novel(novel_id: str) -> dict:
    try:
        return library.read_novel(novel_id)
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/books")
def books() -> dict:
    return {"books": library.list_books()}


@router.get("/jobs/active")
def active_job() -> dict:
    """当前正在运行的合成任务；页面刷新后用它接上进度并允许停止。

    `batch` 是最近一次批量合成任务（可跨多本电子书），页面用它恢复多选
    书本与章节、汇总进度；没有批量任务时为 null。
    """
    return {"job": library.active_job(), "batch": library.batch_state()}


class PredictionRequest(BaseModel):
    books: list[BatchBookItem] = Field(min_length=1)
    minimum: int = Field(ge=0, strict=True)
    maximum: int = Field(ge=0, strict=True)
    engine: str | None = None


@router.post("/batch/predict")
def predict_sentences(req: PredictionRequest) -> dict:
    from ..frontend.speech import predict
    from ..engines import default_engine_name

    engine = req.engine or default_engine_name()
    results = []
    try:
        for item in library._merge_batch_requests([b.model_dump() for b in req.books]):
            key = item["book_id"]
            meta = library._read_book(key)
            if not meta:
                raise FileNotFoundError(f"未登记的书 {key}")
            chapters = meta["chapters"]
            selected = item["chapters"] or sorted(map(int, chapters))
            if any(str(i) not in chapters for i in selected):
                raise ValueError("章节列表已变化，请刷新后重新选择")
            rows = ((i, chapters[str(i)].get("title"), chapters[str(i)].get("sentences", []))
                    for i in selected)
            results.append(dict(book_id=key, name=meta.get("name") or key, **predict(
                rows, req.minimum, req.maximum, split_markup=markup_config.enabled(engine),
                split_dialogue=markup_config.quote_aware(engine))))
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    return {"results": results}


@router.post("/batch/job")
def start_batch_job(req: BatchJobRequest, request: Request) -> dict:
    """开始多本电子书的批量合成（按 books 顺序逐本执行）。"""
    try:
        if req.shutdown_after:
            from ..services import batch_shutdown
            if not _shutdown_local(request,mutation=True):
                raise HTTPException(403,batch_shutdown.LOCAL_REASON)
            if not batch_shutdown.supported():
                raise HTTPException(409,batch_shutdown.UNSUPPORTED_REASON)
        if req.pronounce_rules is not None:
            from ..services.pronunciation import compile_rules
            compile_rules(req.pronounce_rules)
        return library.start_batch_job(
            [item.model_dump() for item in req.books],
            **({"pipeline":req.pipeline} if req.pipeline else {}),
            pronounce_rules=req.pronounce_rules,
            shutdown_after=req.shutdown_after,
            sense_after=req.sense_after,
            sense_retries=req.sense_retries,
            qc_retries=req.qc_retries,
            voice_id=req.voice_id,
            speed=req.speed,
            overwrite=req.overwrite,
            engine=req.engine,
            profile_id=req.profile,
            fmt=req.format,
            bitrate=req.bitrate,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/batch/regeneration-progress")
def regeneration_progress() -> dict:
    from ..services import quality_regen
    return {"regeneration":quality_regen.progress()}


@router.get("/batch/job")
def get_batch_job() -> dict:
    """最近一次批量合成任务（含逐书进度；服务重启后显示 interrupted）。"""
    return {"batch": library.batch_state()}


class BatchShutdownRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=4, max_length=96, strict=True)
    armed: bool = Field(strict=True)


def _shutdown_local(request: Request, *, mutation=False) -> bool:
    """A shutdown is more sensitive than general LAN TTS configuration.

    The local proxy appends the genuine peer to X-Forwarded-For and replaces
    Host with the worker port. Require loopback throughout and compare the
    browser Origin with the exact effective public authority (including port).
    """
    from urllib.parse import urlsplit

    hosts={"127.0.0.1","::1","localhost"}
    if not request.client or request.client.host not in hosts:
        return False
    forwarded=request.headers.get("x-forwarded-for")
    if forwarded is not None and any(h.strip() not in hosts for h in forwarded.split(",")):
        return False
    # Only honor the proxy authority on an explicitly forwarded loopback hop.
    raw_host=(request.headers.get("x-forwarded-host") if forwarded else None) or request.headers.get("host")
    proto=(request.headers.get("x-forwarded-proto") if forwarded else None) or request.url.scheme
    if not raw_host or proto not in {"http","https"}:
        return False
    try:
        authority=urlsplit(proto+"://"+raw_host)
        if (authority.hostname not in hosts or authority.username is not None
                or authority.password is not None or authority.path or authority.query or authority.fragment):
            return False
        expected=(proto,authority.hostname,authority.port or (443 if proto=="https" else 80))
        origin=request.headers.get("origin")
        if origin:
            parsed=urlsplit(origin)
            actual=(parsed.scheme,parsed.hostname,parsed.port or (443 if parsed.scheme=="https" else 80))
            if (actual!=expected or parsed.username is not None or parsed.password is not None
                    or parsed.path not in {"","/"} or parsed.query or parsed.fragment):
                return False
        elif mutation:
            # Do not accept ambient form/native POSTs without explicit same origin.
            return False
        if mutation:
            # The browser controls this forbidden header. Require it even
            # for loopback: another localhost port must not be able to spoof
            # forwarded authority on a direct worker request.
            if request.headers.get("sec-fetch-site")!="same-origin":
                return False
            if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
                return False
        return True
    except (ValueError,TypeError):
        return False


@router.post("/batch/sense")
def set_batch_sense(req: BatchShutdownRequest):
    try:
        return library.configure_batch_sense(req.task_id,req.armed)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@router.get("/batch/shutdown")
def get_batch_shutdown(request: Request, response: Response) -> dict:
    from ..services import batch_shutdown

    response.headers.update(_NO_STORE)
    if not _shutdown_local(request):
        return batch_shutdown.disabled_view()
    return library.batch_shutdown_state()


@router.post("/batch/shutdown")
def set_batch_shutdown(req: BatchShutdownRequest, request: Request, response: Response) -> dict:
    from ..services import batch_shutdown

    if not _shutdown_local(request,mutation=True):
        raise HTTPException(403,batch_shutdown.LOCAL_REASON)
    response.headers.update(_NO_STORE)
    try:
        return library.configure_batch_shutdown(req.task_id,req.armed)
    except RuntimeError as exc:
        raise HTTPException(409,str(exc)) from exc


@router.get("/batch/failures")
def get_batch_failures(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    status: str = "unresolved",
    book_id: str = "",
    task_id: str = "",
) -> dict:
    """持久质检失败列表；独立分页，不随任务轮询重复传输。"""
    try:
        return library.list_failures(offset=offset, limit=limit, status=status,
                                     book_id=book_id, task_id=task_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/batch/quality-issues")
def get_quality_issues(offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=200),
                       status:str="unresolved",book_id:str="",task_id:str="",kind:str="all") -> dict:
    """Read-only unified list of actual failed or pending quality records."""
    try:
        return quality_issues.list_issues(library,offset=offset,limit=limit,status=status,
                                          book_id=book_id,task_id=task_id,kind=kind)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/batch/quality-issues/{issue_id}/audio")
def preview_quality_issue(issue_id:str) -> Response:
    """Only existing verified pending-candidate PCM or associated failure WAV."""
    try:
        blob,mime=quality_issues.preview_issue(library,issue_id)
    except (FileNotFoundError,ValueError,OSError) as exc:
        raise HTTPException(status_code=404,detail=str(exc)) from exc
    return Response(blob,media_type=mime,headers={**_NO_STORE,"X-Content-Type-Options":"nosniff"})


class QualityRegenerateItem(BaseModel):
    id: str = Field(min_length=73,max_length=73)
    token: str = Field(min_length=64,max_length=64)


class QualityRegenerateRequest(BaseModel):
    items: list[QualityRegenerateItem] = Field(min_length=1,max_length=200)


@router.post("/batch/quality-issues/regenerate")
def regenerate_quality_issues(req:QualityRegenerateRequest) -> dict:
    from ..services import quality_regen
    try:
        return quality_regen.queue(library,[dict(id=x.id,token=x.token) for x in req.items])
    except (ValueError,RuntimeError,FileNotFoundError,OSError,KeyError,TypeError,IndexError,sqlite3.Error) as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc


class QualityApproveRequest(BaseModel):
    token: str = Field(min_length=64,max_length=64)


@router.post("/batch/quality-issues/{issue_id}/approve")
def approve_quality_issue(issue_id:str,req:QualityApproveRequest) -> dict:
    from ..services import quality_review
    try:
        return quality_review.approve(library,issue_id,req.token)
    except (ValueError,RuntimeError,FileNotFoundError,OSError,KeyError,TypeError,IndexError) as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=409,detail="语料事务未完成，请刷新核对候选后重试") from exc


@router.get("/batch/quality-issues/{issue_id}/reference")
def sample_quality_reference(issue_id:str,exclude:str="") -> dict:
    from ..services import quality_review
    try:
        return quality_review.reference(library,issue_id,exclude)
    except (FileNotFoundError,ValueError,OSError,KeyError,TypeError,IndexError) as exc:
        raise HTTPException(status_code=404,detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503,detail="语料库暂忙，请重新抽取") from exc


@router.get("/batch/quality-references/{token}/audio")
def preview_quality_reference(token:str) -> Response:
    from ..services import quality_review
    try:
        blob,mime=quality_review.preview_reference(library,token)
    except (ValueError,FileNotFoundError,OSError,KeyError,TypeError,IndexError) as exc:
        raise HTTPException(status_code=404,detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503,detail="语料库暂忙，请重新抽取") from exc
    return Response(blob,media_type=mime,headers={**_NO_STORE,"X-Content-Type-Options":"nosniff"})


class FailureSelectionRequest(BaseModel):
    ids: list[str] = Field(min_length=1,max_length=200)


class FailureDeleteRequest(FailureSelectionRequest):
    token: str


@router.post("/batch/failures/retry")
def retry_batch_failures(req: FailureSelectionRequest) -> dict:
    try:
        return library.retry_failures(req.ids)
    except (ValueError,RuntimeError,FileNotFoundError) as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc


@router.post("/batch/failures/delete/preview")
def preview_batch_failure_delete(req: FailureSelectionRequest) -> dict:
    try:
        return library.preview_failure_delete(req.ids)
    except (ValueError,RuntimeError,FileNotFoundError) as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc


@router.post("/batch/failures/delete")
def delete_batch_failures(req: FailureDeleteRequest) -> dict:
    try:
        return library.apply_failure_delete(req.ids,req.token)
    except (ValueError,RuntimeError,FileNotFoundError) as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc


@router.post("/batch/failures/delete/sync")
def retry_batch_failure_sync(req: FailureSelectionRequest) -> dict:
    """Repeat only a previously confirmed, durable local revision sync."""
    try:
        return library.retry_failure_sync(req.ids)
    except (ValueError,RuntimeError,FileNotFoundError) as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc


@router.post("/batch/job/stop")
def stop_batch_job() -> dict:
    """停止批量任务：不再开始下一本，当前书完成当前块后停下。"""
    return {"batch": library.stop_batch_job()}


@router.get("/corpus")
def corpus_overview(directory_only: bool=False) -> dict:
    """目录先行；旧调用默认保持精确完整汇总。"""
    items = library.corpus_overview(directory_only=directory_only)
    if directory_only:
        return {"books":items,"book_count":len(items),
                "voice_count":sum(len(item["voices"]) for item in items),
                "directory_only":True,"stats_known":False}
    return {
        **{k:sum(r[k] for r in items) for k in ("checkpoint_parts","checkpoint_soft","checkpoint_ms","checkpoint_bytes")},
        "books": items,
        "book_count": len(items),
        "voice_count": sum(len(item["voices"]) for item in items),
        "chunks_done": sum(int(item["chunks_done"]) for item in items),
        "bytes": sum(int(item["bytes"]) for item in items),
        "duration_ms": sum(int(item["duration_ms"]) for item in items),
    }


@router.get("/corpus/space")
def corpus_space_summary(response: Response, request: Request) -> dict:
    from ..services import corpus_space
    from .speech import _live_windows
    response.headers["Cache-Control"]="no-store"
    defer=request.headers.get("X-Corpus-Auto-Refresh-Defer")=="1"
    allowed=lambda:corpus_space.automatic_refresh_allowed(library,_live_windows)
    idle=not defer and allowed()
    return corpus_space.snapshot.get(pool_corpus.root(),auto_refresh=idle,
        read_options={"parallel":True,"allowed":allowed} if idle else None)


@router.post("/corpus/space/refresh")
def corpus_space_refresh(response: Response, request: Request) -> dict:
    _purge_authority(request)
    from ..services import corpus_space
    from .speech import _live_windows
    response.headers["Cache-Control"]="no-store"
    allowed=lambda:corpus_space.automatic_refresh_allowed(library,_live_windows)
    idle=request.headers.get("X-Corpus-Auto-Refresh-Defer")!="1" and allowed()
    return corpus_space.snapshot.get(pool_corpus.root(),force=True,
        read_options={"parallel":True,"allowed":allowed} if idle else None)


class OrphanCleanupRequest(BaseModel):
    token: str = Field(min_length=32,max_length=128)


@router.post("/corpus/orphans/preview")
def corpus_orphan_preview(response: Response, request: Request) -> dict:
    _purge_authority(request)
    from ..services import corpus_space
    from .speech import _live_windows
    response.headers["Cache-Control"]="no-store"
    try:
        return corpus_space.preview(pool_corpus.root(),library,_live_windows)
    except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
        raise HTTPException(409,str(exc)) from exc


@router.post("/corpus/orphans/cleanup")
def corpus_orphan_cleanup(req: OrphanCleanupRequest,response: Response,request: Request) -> dict:
    _purge_authority(request)
    from ..services import corpus_space
    from .speech import _live_windows
    response.headers["Cache-Control"]="no-store"
    try:
        return corpus_space.cleanup(pool_corpus.root(),library,_live_windows,req.token)
    except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
        raise HTTPException(409,str(exc)) from exc


@router.get("/synth-stats")
def synth_stats_api(
    limit: int = Query(default=5, ge=1, le=50, description="取最近多少条真实合成记录"),
) -> dict:
    """最近 N 条稳态真实合成：纯合成耗时 / 音频时长（RTF）。

    缓存命中、Opus 编码和一次性的模型加载/预热都不计入。
    """
    return synth_stats.recent(limit, backfill=True)


def _sync_origin(request: Request) -> str:
    host = request.client.host if request.client else "未知"
    return f"远端 {host} 同步"


@router.put("/books/{book_id}")
def register_book(book_id: str, req: BookRegisterRequest) -> dict:
    try:
        return library.register(
            book_id,
            req.name,
            [chapter.model_dump() for chapter in req.chapters],
            total=req.total,
            source_novel_id=req.source_novel_id,
            work_id=req.work_id,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


_ebook_sync_lock = threading.Lock()


@router.get("/ebook-sync/{digest}")
def ebook_exists(digest: str, request: Request) -> dict:
    if not re.fullmatch("[a-f0-9]{32}", digest):
        raise HTTPException(400, "无效的电子书指纹")
    match = library._find_book_by_signature(digest)
    return {"exists": bool(match), "needs_origin": bool(
        match and _sync_origin(request) not in match[1].get("origins", [])
    )}


def _receive_ebook(digest: str, name: str, work_id: str, raw: bytes, origin: str) -> dict:
    with _ebook_sync_lock:
        if not re.fullmatch("[a-f0-9]{32}", digest):
            raise HTTPException(400, "无效的电子书指纹")
        match = library._find_book_by_signature(digest)
        if match:
            key, meta, _ = match
            if origin not in meta.setdefault("origins", []):
                meta["origins"].append(origin)
                library._write_book(key, meta)
            return {"imported": False}
        try:
            result = library.import_text_book(
                digest + ".txt", raw, name=name, expected=digest,
                origin=origin,
                work_id=str(UUID(work_id)) if work_id else None,
            )
        except ValueError as exc:
            raise _bad_request(exc) from exc
        return {"imported": result["imported"]}


@router.post("/ebook-sync/{digest}")
async def receive_ebook(digest: str, request: Request, name: str, work_id: str = "") -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 60 * 1024 * 1024:
            raise HTTPException(413, "电子书超过 60 MB")
        raw.extend(chunk)
    return await run_in_threadpool(_receive_ebook, digest, name, work_id, bytes(raw), _sync_origin(request))


class RetirementRequest(BaseModel):
    work_id: str
    protected_ids: list[str] = Field(default_factory=list,max_length=20000)
    book_id: str
    book_md5: str


@router.post("/internal/canonical-retire")
def retire_canonical(req: RetirementRequest, request: Request):
    import os,secrets
    from ..services import retirement
    token=os.environ.get("EBOOK_LOCAL_REVISION_TOKEN") or ""
    if (not token or not request.client or request.client.host not in {"127.0.0.1","::1"}
        or not secrets.compare_digest(request.headers.get("X-Local-Revision-Token",""),token)):
        raise HTTPException(403,"local SQL authority required")
    try:return retirement.retire(library,req.work_id,req.protected_ids,req.book_id,req.book_md5)
    except (ValueError,RuntimeError,OSError) as exc:raise HTTPException(409,str(exc)) from exc


class HistoricalPurgeRequest(RetirementRequest):
    token: str | None = None
    confirm: bool = False


def _purge_authority(request):
    import os,secrets
    token=os.environ.get("EBOOK_LOCAL_REVISION_TOKEN") or ""
    if (not token or not request.client or request.client.host not in {"127.0.0.1","::1"}
        or not secrets.compare_digest(request.headers.get("X-Local-Revision-Token",""),token)):
        raise HTTPException(403,"local SQL authority required")


class CorpusDataRequest(BaseModel):
    protected_ids: list[str] = Field(default_factory=list,max_length=20000)
    protected_md5s: list[str] = Field(default_factory=list,max_length=20000)
    protected_work_ids: list[str] = Field(default_factory=list,max_length=20000)
    protected_source_hashes: list[str] = Field(default_factory=list,max_length=40000)
    page: int = Field(1,ge=1)
    page_size: int = Field(50,ge=1,le=100)
    book_id: str | None = None
    book_ids: list[str] | None = Field(default=None,max_length=100)


@router.post("/internal/canonical-purge/inventory")
def corpus_data_inventory(req: CorpusDataRequest,request: Request):
    from ..services import corpus_data
    _purge_authority(request)
    try:return corpus_data.inventory(library,req.protected_ids,req.protected_md5s,req.protected_work_ids,req.page,req.page_size,req.protected_source_hashes,req.book_id,req.book_ids)
    except (ValueError,RuntimeError,OSError,sqlite3.Error) as exc:raise HTTPException(409,str(exc)) from exc


@router.post("/internal/canonical-purge/preview")
def preview_canonical_purge(req: HistoricalPurgeRequest,request: Request):
    from ..services import retirement_purge
    _purge_authority(request)
    try:return retirement_purge.preview(library,req.work_id,req.book_id,req.book_md5,req.protected_ids)
    except (ValueError,RuntimeError,OSError,sqlite3.Error) as exc:raise HTTPException(409,str(exc)) from exc


@router.post("/internal/canonical-purge")
def apply_canonical_purge(req: HistoricalPurgeRequest,request: Request):
    from ..services import retirement_purge
    _purge_authority(request)
    if req.confirm is not True or not req.token:raise HTTPException(400,"exact preview confirmation required")
    try:return retirement_purge.apply(library,req.work_id,req.book_id,req.book_md5,req.protected_ids,req.token)
    except (ValueError,RuntimeError,OSError,sqlite3.Error) as exc:raise HTTPException(409,str(exc)) from exc


@router.post("/import")
async def import_book(
    request: Request,
    filename: str = Query(description="上传的 TXT 文件名"),
    name: str | None = Query(default=None, description="可选书名；不传用文件名词干"),
    canonical_ref: str | None = Query(default=None),
    expected_md5: str | None = Query(default=None),
    canonical_revision: str | None = Query(default=None),
    expected_book_id: str | None = Query(default=None),
    content_sha256: str | None = Query(default=None),
    metadata_only: bool = Query(default=False),
) -> dict:
    """服务端批量合成页：直接上传 TXT，解析章节并登记成可合成的书。"""
    raw = await request.body()
    if len(raw) > 60 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="TXT 文件超过 60 MB，请拆分后上传")
    try:
        origin = {"clean": "本机清洗书库", "reader": "本机阅读库"}.get(
            request.query_params.get("origin"), "上传 TXT")
        proofs = (canonical_ref, expected_md5, canonical_revision, expected_book_id, content_sha256)
        if any(v is not None for v in proofs):
            if not all(proofs):
                raise ValueError("规范正文登记需同时提供work_id、内容MD5、修订SHA256、版本化内容ID及正文SHA256")
            if request.client is None or request.client.host not in {"127.0.0.1","::1"}:
                raise HTTPException(403, "规范正文登记仅允许本机网关")
            if filename.lower().endswith(".zip"):
                raise ValueError("规范正文登记必须为UTF-8正文")
            return await run_in_threadpool(library.import_canonical_text, filename, raw, name=name,
                                           canonical_ref=canonical_ref, expected_md5=expected_md5,
                                           canonical_revision=canonical_revision,
                                           expected_book_id=expected_book_id,content_sha256=content_sha256,
                                           origin=origin,metadata_only=metadata_only)
        if filename.lower().endswith(".zip"):
            return library.import_edition_zip(raw)
        return await run_in_threadpool(library.import_text_book, filename, raw, name=name, origin=origin)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"保存/登记 TXT 失败：{exc}") from exc


@router.post("/books/{book_id}/link-version")
def link_version(book_id: str, parent: str) -> dict:
    try:
        return library.link_edition(book_id, parent)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/books/{book_id}/split-contract")
def book_split_contract(book_id: str):
    """Exact pinned canonical source and sentence geometry; read-only, no synthesis."""
    try:
        from ..services import identity
        book_id=library.validate_id(book_id);meta=library._read_book(book_id)
        if not meta or meta.get("retired") or not meta.get("canonical_ref") or not meta.get("canonical_content_sha256") or meta.get("id_version")!=2:
            raise HTTPException(404,"该登记没有可验证的规范分句合同")
        library._validate_canonical_snapshot_header(meta)
        chapters=[dict(index=int(k),title=c.get("title",""),sentences=c["sentences"],md5=identity.chapter_md5(c["sentences"])) for k,c in sorted(meta["chapters"].items(),key=lambda item:int(item[0]))]
        return dict(version=1,id_version=2,book_id=meta["id"],book_md5=meta["md5"],book_id_contract=meta["book_id_contract"],source_sha256=meta["canonical_content_sha256"],revision=meta["canonical_revision"],work_id=meta["canonical_ref"],chapters=chapters)
    except (ValueError,KeyError) as exc:raise HTTPException(409,str(exc)) from exc


@router.get("/books/{book_id}/chapters")
def book_chapter_catalog(book_id: str) -> dict:
    """Return only the registered, pinned text directory; no corpus audit."""
    try:
        data = library.chapter_catalog(book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    if data is None:
        raise HTTPException(status_code=404, detail="该版本已移除或章节文件不可读，请刷新书籍列表后重新选择")
    return data


@router.get("/books/{book_id}/status")
def book_status(
    book_id: str,
    voice: str | None = Query(default=None, description="音色版本 ID / voice_id / 音色名，默认版本可省略"),
    include_checkpoints: bool = Query(default=False, description="批量页：额外统计已持久化句级断点"),
    profile: str | None = Query(default=None, description="批量页选中的生成类型"),
) -> dict:
    try:
        data=(library.status(book_id,voice,include_checkpoints=True,profile_id=profile)
              if include_checkpoints else library.status(book_id,voice))
    except ValueError as exc:
        raise _bad_request(exc) from exc
    if data is None:
        raise HTTPException(status_code=404, detail="该版本已移除或章节文件不可读，请刷新书籍列表后重新选择")
    return data


@router.get("/books/{book_id}/estimate")
def book_estimate(
    book_id: str,
    voice: str | None = Query(default=None, description="音色 ID / 音色名（与 voice_id 等价）"),
    voice_id: str | None = Query(default=None, description="音色 ID"),
    speed: float = Query(default=1.0, ge=0.25, le=4.0, description="生成语速"),
    profile: str | None = Query(default=None, description="生成类型预设 ID，如 opus-24 / m4a-48"),
    format: str | None = Query(default=None, description="或只指定格式：opus/m4a/mp3/flac/wav", alias="format"),
    bitrate: int | None = Query(default=None, ge=0, description="有损格式码率 bps"),
    chapter: int | None = Query(default=None, ge=0, description="要预估的章节下标，默认第一章"),
    overwrite: bool = Query(default=False, description="按全部重新生成计算（否则只算尚未生成部分）"),
    engine: str | None = Query(default=None, description="引擎名；默认使用音色自带引擎"),
    probe: bool = Query(
        default=False,
        description="Compatibility parameter; GET estimates never start model inference. Use voice evaluation for explicit calibration.",
    ),
) -> dict:
    """Read-only estimate: history and text prediction, never a GPU calibration probe."""
    try:
        return library.estimate_book(
            book_id,
            voice_id=voice_id or voice,
            speed=speed,
            profile_id=profile,
            fmt=format,
            bitrate=bitrate,
            chapter=chapter,
            overwrite=overwrite,
            engine=engine,
            probe=False,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/books/{book_id}/voices")
def book_voices(book_id: str) -> dict:
    """这本书已保存的所有 AI 音色朗读版本（需求端按版本下载/试听）。"""
    try:
        variants = library.list_variants(book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    if library.locate(book_id) is None:
        raise HTTPException(status_code=404, detail="这本书还没有预生成数据")
    return {
        "book_id": book_id,
        "default": library.resolve_variant(book_id) if variants else "",
        "voices": variants,
        "count": len(variants),
    }


@router.delete("/books/{book_id}/voices/{variant}")
def delete_book_voice(book_id: str, variant: str) -> dict:
    try:
        library.delete_variant(book_id, variant)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"deleted": f"{book_id}:{variant}"}


@router.get("/books/{book_id}/corpus")
def book_corpus(book_id: str, directory_only: bool=False, summary_only: bool=False, published_only: bool=False) -> dict:
    """后台「语料管理」：一本书的章节列表、AI 音色版本与逐章语料分布。"""
    try:
        if sum((directory_only,summary_only,published_only))>1:raise ValueError("目录、汇总和已发布语料模式不能同时启用")
        if summary_only:return library.corpus_book_summary(book_id)
        if published_only:return library.corpus_detail(book_id,published_only=True)
        return library.corpus_detail(book_id,directory_only=directory_only)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/books/{book_id}/corpus/chapters/{chapter}/playlist")
def corpus_playlist(book_id:str,chapter:int,voice:str,offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=200),after:int=-1,after_part:int=-1):
    try:return library.corpus_inventory.playlist(library,book_id,voice,chapter,offset,limit,after,after_part)
    except (FileNotFoundError,ValueError) as exc:raise _not_found(exc) from exc

@router.get("/books/{book_id}/corpus/chapters/{chapter}/parts/{sentence}/{part}/audio")
def corpus_part_audio(book_id:str,chapter:int,sentence:int,part:int,voice:str,generation:str,asset:str,wav:bool=False):
    try:
        blob,mime=library.corpus_inventory.preview(library,book_id,voice,chapter,sentence,part,generation,asset,wav)
    except (FileNotFoundError,ValueError,OSError) as exc:raise _not_found(exc) from exc
    return Response(blob,media_type=mime,headers={**_NO_STORE,"X-Content-Type-Options":"nosniff"})

@router.post("/books/{book_id}/corpus/delete")
def delete_book_corpus(book_id: str, req: CorpusDeleteRequest) -> dict:
    """后台「语料管理」：按「所选音色 × 所选章节」批量删除朗读语料。"""
    try:
        return library.delete_corpus(book_id, req.voices, req.chapters)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/books/{book_id}/corpus/partials/delete")
def delete_book_partials(book_id: str) -> dict:
    """后台「语料管理」：删除本书所有音色版本未最终落盘的中间生成数据。"""
    try:
        return library.delete_partials(book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _parse_chapters(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    out: list[int] = []
    for part in re.split(r"[,;\s]+", raw.strip()):
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError as exc:
            raise ValueError(f"chapters 里有非法章节号: {part}") from exc
    return out or None


def _parse_md5s(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    out = [part.strip().lower() for part in re.split(r"[,;\s]+", raw.strip()) if part.strip()]
    return out or None


def _zip_response(path: Path, filename: str) -> FileResponse:
    return FileResponse(
        path,
        media_type="application/zip",
        filename=filename,
        headers={**_NO_STORE, "x-ai-generated": "true", "x-tts-engine": "reader"},
        background=BackgroundTask(lambda: path.unlink(missing_ok=True)),
    )


@router.get("/books/{book_id}/export")
def export_book(
    book_id: str,
    voice: str | None = Query(default=None, description="音色版本 ID / voice_id / 音色名"),
    chapters: str | None = Query(default=None, description="章节子集，逗号分隔，如 1,2,5；不传导出全部"),
    response_format: str | None = Query(
        default=None,
        alias="format",
        description="转码目标格式 opus/m4a/mp3/wav/flac（默认沿用落盘格式）",
    ),
    text: bool = Query(default=True, description="是否在 manifest 里附带整章文本"),
) -> FileResponse:
    """把一个音色版本打成 zip 下载（音频 + 逐块时间轴 + manifest.json + index.json）。"""
    try:
        path: Path
        filename: str
        path, filename = library.export_zip(
            book_id,
            variant=voice,
            chapters=_parse_chapters(chapters),
            fmt=response_format,
            include_text=bool(text),
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return _zip_response(path, filename)


@router.get("/books/{book_id}/ebook")
def download_ebook(book_id: str) -> Response:
    """下载服务端登记的电子书正文（有源文件给源文件，没有则按章节句子重建）。"""
    try:
        payload = library.ebook_download(book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    filename = str(payload.get("filename") or "ebook.txt")
    ascii_name = "ebook.txt"
    suffix = Path(filename).suffix or ".txt"
    ascii_name = "ebook" + suffix
    headers = {
        "content-disposition": (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(filename)}"
        ),
        **_NO_STORE,
        "x-book-id": str(payload.get("book_id") or book_id),
        "x-book-md5": str(payload.get("md5") or ""),
        "x-ebook-source": str(payload.get("source") or ""),
    }
    return Response(
        content=bytes(payload.get("data") or b""),
        media_type="application/octet-stream",
        headers=headers,
    )


@router.get("/by-md5/{book_md5}")
def lookup_by_book_md5(
    book_md5: str,
    book_id: str | None = Query(default=None, description="同一 md5 命中多本书时，只看这一本"),
) -> dict:
    """电子书 md5（也可以是文件 md5 / 文本 md5）→ 章节 × 音色 列表 + 下载地址。"""
    try:
        return library.lookup_book_by_md5(book_md5, book_id=book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/by-md5/{book_md5}/chapters/{chapter_md5}")
def lookup_by_chapter_md5_under_book(
    book_md5: str,
    chapter_md5: str,
    book_id: str | None = Query(default=None),
    voice: str | None = Query(default=None),
) -> dict:
    """限定在这本书里，用章节 md5 找这一章在各音色下的块/时间轴/下载地址。"""
    try:
        books = library.lookup_book_by_md5(book_md5, book_id=book_id)
        candidates = {row["book_id"] for row in books["books"]}
        hits = library.lookup_chapter_by_md5(chapter_md5)
        hits["hits"] = [
            hit for hit in hits["hits"] if hit["book_id"] in candidates
        ]
        if not hits["hits"]:
            raise FileNotFoundError(f"这本书里没有章节 md5 {chapter_md5}")
        if voice:
            for hit in hits["hits"]:
                hit["voices"] = [
                    cell for cell in hit["voices"] if cell["variant_id"] == voice
                ]
            hits["hits"] = [hit for hit in hits["hits"] if hit["voices"]]
            if not hits["hits"]:
                raise FileNotFoundError(f"这一章没有音色版本 {voice}")
        hits["count"] = len(hits["hits"])
        hits["book"] = books["book"]
        best = hits["hits"][0]
        hits["sentence_md5s"] = library.chapter_sentence_md5s(
            best["book_id"], int(best["chapter_index"]), voice
        )
        return hits
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/by-md5/{book_md5}/export")
def export_by_book_md5(
    book_md5: str,
    book_id: str | None = Query(default=None, description="同一 md5 命中多本书时指定哪本"),
    voice: str | None = Query(default=None, description="音色版本 ID / voice_id / 音色名"),
    chapters: str | None = Query(default=None, description="章节下标子集，逗号分隔"),
    chapter_md5s: str | None = Query(default=None, description="章节 md5 子集，逗号分隔"),
    response_format: str | None = Query(default=None, alias="format"),
    text: bool = Query(default=True),
) -> FileResponse:
    """按电子书 md5 下载指定音色版本（可只下某几章，按章节下标或章节 md5）。"""
    try:
        found = library.lookup_book_by_md5(book_md5, book_id=book_id)
        target = found["book"]["book_id"]
        path, filename = library.export_zip(
            target,
            variant=voice or None,
            chapters=_parse_chapters(chapters),
            fmt=response_format,
            include_text=bool(text),
            chapter_md5s=_parse_md5s(chapter_md5s),
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return _zip_response(path, filename)


@router.post("/by-md5/{book_md5}/match")
def match_by_sentence_md5(book_md5: str, req: SentenceMatchRequest) -> dict:
    """句子 md5 匹配：给句子文本或 md5，返回已有音频所在的块/起点/下载地址。"""
    if not req.sentences and not req.md5s:
        raise HTTPException(status_code=400, detail="sentences / md5s 至少给一个")
    try:
        found = library.lookup_book_by_md5(book_md5)
        book_id = found["book"]["book_id"]
        return library.match_sentences(
            book_id,
            voice=req.voice,
            texts=req.sentences,
            md5s=req.md5s,
            chapters=req.chapters,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


def _resolve_md5_book(book_md5: str, book_id: str | None = None) -> dict:
    found = library.lookup_book_by_md5(book_md5, book_id=book_id)
    found["book_id"] = found["book"]["book_id"]
    return found


@router.get("/by-md5/{book_md5}/status")
def status_by_book_md5(
    book_md5: str,
    book_id: str | None = Query(default=None, description="同一 md5 命中多本书时指定哪本"),
    voice: str | None = Query(default=None, description="音色版本 ID / voice_id / 音色名"),
) -> dict:
    """按电子书 md5 直接拿一本书的生成状态（省掉先查 book_id 的一步）。"""
    try:
        found = _resolve_md5_book(book_md5, book_id)
        target = found["book_id"]
        data = library.status(target, voice)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    if data is None:
        raise HTTPException(status_code=404, detail="这本书还没有预生成数据")
    data["matched_by"] = found["query"]["matched_by"]
    return data


@router.post("/by-md5/{book_md5}/job")
def start_job_by_book_md5(book_md5: str, req: Md5JobRequest) -> dict:
    """按电子书 md5（或 file_md5 / text_md5）触发某个音色的合成。

    消费端只需要知道内容 md5 + 音色 ID：命中已登记的书直接开任务；
    这本书还没登记时返回 404（先 PUT /books/{book_id} 登记章节句子）。
    """
    try:
        found = _resolve_md5_book(book_md5, req.book_id)
        target = found["book_id"]
        chapter_indices = req.chapters
        missing_md5s: list[str] = []
        if req.chapter_md5s:
            resolved = library.chapters_for_chapter_md5s(target, req.chapter_md5s)
            if not resolved["chapters"]:
                raise FileNotFoundError("这本书里没有匹配这些章节 md5 的章节")
            chapter_indices = resolved["chapters"]
            missing_md5s = resolved["missing"]
        job = library.start_job(
            target,
            chapters=chapter_indices,
            voice_id=req.voice_id,
            speed=req.speed,
            overwrite=req.overwrite,
            engine=req.engine,
            profile_id=req.profile,
            fmt=req.format,
            bitrate=req.bitrate,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if chapter_indices is None:
        chapter_indices = [
            int(row["index"]) for row in (found.get("chapters") or []) if row.get("index") is not None
        ]
    return {
        "book_id": target,
        "book_md5": found["book"].get("md5", ""),
        "matched_by": found["query"]["matched_by"],
        "chapter_indices": list(chapter_indices),
        "missing_chapter_md5s": missing_md5s,
        "job": job,
    }


@router.get("/by-md5/{book_md5}/job")
def get_job_by_book_md5(
    book_md5: str,
    book_id: str | None = Query(default=None, description="同一 md5 命中多本书时指定哪本"),
    voice: str | None = Query(default=None, description="音色版本 ID / voice_id / 音色名"),
) -> dict:
    """按电子书 md5 轮询某个音色的合成任务。"""
    try:
        found = _resolve_md5_book(book_md5, book_id)
        target = found["book_id"]
        variant: str | None = None
        if voice:
            try:
                variant = library.resolve_variant(target, voice)
            except ValueError:
                return {"status": "idle", "book_id": target}
        job = library.job_state(target, variant)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    if job is None:
        return {"status": "idle", "book_id": target}
    job["book_id"] = target
    return job


@router.post("/by-md5/{book_md5}/job/stop")
def stop_job_by_book_md5(
    book_md5: str,
    book_id: str | None = Query(default=None, description="同一 md5 命中多本书时指定哪本"),
) -> dict:
    """按电子书 md5 停止正在跑的合成任务（任务只在当前块结束后停）。"""
    try:
        found = _resolve_md5_book(book_md5, book_id)
        job = library.stop_job(found["book_id"])
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    return job or {"status": "idle"}


@router.post("/by-chapter-md5")
def lookup_chapters_by_md5_batch(req: ChapterMd5BatchRequest) -> dict:
    """批量章节 md5 查询：一次拿回每个章节 md5 在哪些书/音色下有数据。"""
    if not req.md5s:
        raise HTTPException(status_code=400, detail="md5s 不能为空")
    try:
        return library.lookup_chapters_by_md5s(req.md5s, book_id=req.book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/by-chapter-md5/{chapter_md5}")
def lookup_by_chapter_md5(
    chapter_md5: str,
    book_id: str | None = Query(default=None, description="只在某本书里找"),
) -> dict:
    """章节 md5 → 含这一章的所有书与音色版本（书 md5 变了也能靠章节 md5 命中）。"""
    try:
        return library.lookup_chapter_by_md5(chapter_md5, book_id=book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/by-chapter-md5/{chapter_md5}/export")
def export_by_chapter_md5(
    chapter_md5: str,
    book_id: str | None = Query(default=None),
    voice: str | None = Query(default=None),
    response_format: str | None = Query(default=None, alias="format"),
    text: bool = Query(default=True),
) -> FileResponse:
    """按章节 md5 下载这一章（用命中的第一本书 / 指定书或音色版本）。"""
    try:
        hits = library.lookup_chapter_by_md5(chapter_md5, book_id=book_id)
        if voice:
            hits["hits"] = [
                hit
                for hit in hits["hits"]
                if any(cell["variant_id"] == voice for cell in hit["voices"])
            ]
            if not hits["hits"]:
                raise FileNotFoundError(f"这一章没有音色版本 {voice}")
        best = hits["hits"][0]
        path, filename = library.export_zip(
            best["book_id"],
            variant=voice or None,
            chapters=[int(best["chapter_index"])],
            fmt=response_format,
            include_text=bool(text),
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return _zip_response(path, filename)


@router.post("/books/{book_id}/job")
def start_job(book_id: str, req: JobRequest) -> dict:
    try:
        return library.start_job(
            book_id,
            chapters=req.chapters,
            voice_id=req.voice_id,
            speed=req.speed,
            overwrite=req.overwrite,
            engine=req.engine,
            profile_id=req.profile,
            fmt=req.format,
            bitrate=req.bitrate,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/books/{book_id}/job")
def get_job(
    book_id: str,
    voice: str | None = Query(default=None, description="只看某个音色版本的任务，默认用当前版本"),
) -> dict:
    variant: str | None = None
    if voice:
        try:
            variant = library.resolve_variant(book_id, voice)
        except ValueError:
            # 这个音色还没生成过任何数据：没有任务，避免回退到别的音色
            return {"status": "idle", "book_id": book_id}
    try:
        job = library.job_state(book_id, variant)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    if job is None:
        return {"status": "idle"}
    return job


@router.post("/books/{book_id}/job/stop")
def stop_job(book_id: str) -> dict:
    try:
        job = library.stop_job(book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return job or {"status": "idle"}


@router.get("/books/{book_id}/chapters/{chapter}")
def chapter_detail(
    book_id: str,
    chapter: int,
    voice: str | None = Query(default=None, description="音色版本，默认版本可省略"),
) -> dict:
    try:
        return library.chapter_detail(book_id, chapter, voice)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/books/{book_id}/chapters/{chapter}/pool-transfer")
def chapter_pool_transfer(book_id: str, chapter: int, voice: str, chunks: str, md5: str) -> Response:
    """Original compressed sentence packs, exact current chapter/variant, no codec."""
    from ..services import corpus_transfer
    try:
        indices=[int(c) for c in chunks.split(",")]
        package=corpus_transfer.export(library,book_id,chapter,voice,indices,md5)
        return Response(package,media_type="application/zip",headers=_NO_STORE)
    except (ValueError,TypeError) as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/pool-transfer-v2/capabilities")
def pool_transfer_v2_capabilities():
    from ..services import corpus_transfer_v2
    return corpus_transfer_v2.capabilities()


async def _read_pool_transfer_v2_request(request):
    import json
    raw=bytearray()
    length=request.headers.get("content-length")
    if length and (not length.isdecimal() or len(length)>9 or int(length)>128*1024):
        raise HTTPException(413,"语料大包选择过大")
    async for block in request.stream():
        if len(raw)+len(block)>128*1024:
            raise HTTPException(413,"语料大包选择过大")
        raw.extend(block)
    return json.loads(raw)


@router.post("/books/{book_id}/pool-transfer-v2/chapters")
async def pool_transfer_v2_chapters(book_id: str, request: Request):
    from ..services import corpus_transfer_v2 as v2
    try:
        payload=await _read_pool_transfer_v2_request(request)
        return await run_in_threadpool(v2.describe,library,book_id,payload)
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except (ValueError,TypeError,UnicodeError) as exc:
        raise _bad_request(exc) from exc


@router.post("/books/{book_id}/pool-transfer-v2")
async def pool_transfer_v2_prepare(book_id: str, request: Request):
    from ..services import corpus_transfer_v2 as v2
    from ..services.corpus_transfer import TransferError
    try:
        payload=await _read_pool_transfer_v2_request(request)
        return await run_in_threadpool(v2.store.prepare,library,book_id,payload)
    except v2.PackageBusy as exc:
        raise HTTPException(503, str(exc),headers={"Retry-After":"2"}) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except (TransferError,ValueError,TypeError,UnicodeError) as exc:
        raise _bad_request(exc) from exc


@router.get("/books/{book_id}/pool-transfer-v2/{package_id}")
def pool_transfer_v2_download(book_id: str, package_id: str, request: Request):
    from fastapi.responses import StreamingResponse
    from ..services import corpus_transfer_v2 as v2
    try:
        lease=v2.store.lease(library.validate_id(book_id),package_id,
                             request.headers.get("range"),request.headers.get("if-range"))
        # Content-Length is explicit: the unified Reader gateway streams
        # fixed-length responses without buffering the entire file.
        return StreamingResponse(lease.chunks(),status_code=lease.status,
                    media_type="application/zip",headers=lease.headers,background=BackgroundTask(lease.close))
    except v2.BadRange as exc:
        raise HTTPException(416,str(exc),headers={"Content-Range":f"bytes */{exc.size}"}) from exc
    except v2.PackageExpired as exc:
        raise HTTPException(410,str(exc)) from exc
    except v2.PackageMissing as exc:
        raise _not_found(exc) from exc
    except v2.PackageBusy as exc:
        raise HTTPException(503,str(exc),headers={"Retry-After":"2"}) from exc
    except (ValueError,TypeError) as exc:
        raise _bad_request(exc) from exc


@router.delete("/books/{book_id}/pool-transfer-v2/{package_id}")
def pool_transfer_v2_release(book_id: str, package_id: str):
    from ..services import corpus_transfer_v2 as v2
    try:
        return v2.store.release(library.validate_id(book_id),package_id)
    except v2.PackageMissing as exc:
        raise _not_found(exc) from exc
    except (ValueError,TypeError) as exc:
        raise _bad_request(exc) from exc


class _LeasedAudioResponse(FileResponse):
    def __init__(self,*args,release,**kwargs):
        super().__init__(*args,**kwargs)
        self._release=release

    async def __call__(self,scope,receive,send):
        try:
            await super().__call__(scope,receive,send)
        finally:
            self._release()


@router.get("/books/{book_id}/chapters/{chapter}/chunks/{chunk}/audio")
def chunk_audio(
    book_id: str,
    chapter: int,
    chunk: int,
    voice: str | None = Query(default=None, description="音色版本，默认版本可省略"),
    response_format: str | None = Query(
        default=None,
        alias="format",
        description="可选：把该块转成 opus/m4a/mp3/wav 再返回（给播不了 ogg 的客户端兜底）",
    ),
) -> FileResponse:
    try:
        path, fmt, release = library.leased_chunk_audio_file(book_id, chapter, chunk, voice, response_format)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    return _LeasedAudioResponse(
        path, release=release,
        media_type=audio.media_type_for(fmt),
        headers={
            **_NO_STORE,
            "x-audio-format": fmt,
            "x-tts-engine": "reader",
            "x-ai-generated": "true",
        },
    )


@router.get("/books/{book_id}/chapters/{chapter}/chunks/{chunk}/manifest")
def chunk_manifest(
    book_id: str,
    chapter: int,
    chunk: int,
    voice: str | None = Query(default=None, description="音色版本，默认版本可省略"),
    response_format: str | None = Query(default=None, alias="format", description="可选物化格式，与音频下载一致"),
) -> dict:
    try:
        return library.chapter_manifest(book_id, chapter, chunk, voice, response_format)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc


@router.delete("/collection/{book_id}")
def delete_collected_book(book_id: str, md5: str) -> dict:
    try:
        return {"deleted": library.delete_collected_book(book_id, md5)}
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/books/{book_id}")
def delete_book(book_id: str) -> dict:
    try:
        library.delete_book(book_id)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    return {"deleted": book_id}


@router.delete("/books/{book_id}/chapters/{chapter}")
def delete_chapter(
    book_id: str,
    chapter: int,
    voice: str | None = Query(default=None, description="只删这个音色版本，默认版本可省略"),
) -> dict:
    try:
        library.delete_chapter(book_id, chapter, voice)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    return {"deleted": f"{book_id}:{chapter}"}


@router.get("/config")
def reader_config() -> dict:
    """页面用来显示/校准分块大小与生成类型（与库里实际用的值保持一致）。"""
    return {
        "chunk_sentences": library.chunk_sentences_default(),
        "novel_roots": [str(p) for p in library.novel_roots()],
        "settings": library.reader_settings(),
        "last_task": library.last_task(),
        "pauses": pause_service.current(),
        "inline_markup": markup_config.describe(),
        "profiles": audio.reader_profiles(),
        "ffmpeg_available": audio.ffmpeg_available(),
    }


@router.get("/pauses")
def get_pauses() -> dict:
    """句末停顿配置：符号 → 毫秒。合成新语料时写入 manifest 的 pause_after_ms。"""
    return pause_service.describe()


@router.put("/pauses")
def put_pauses(req: PauseSettingsRequest) -> dict:
    try:
        return pause_service.update(req.pauses)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.delete("/pauses")
def reset_pauses() -> dict:
    """恢复默认的句末停顿配置。"""
    return pause_service.reset()


@router.get("/inline-markup")
def get_inline_markup() -> dict:
    """按引擎的内联标记开关：false 时跳过自动分析、按标记切分和 instruct。"""
    return markup_config.describe()


@router.put("/inline-markup")
def put_inline_markup(req: InlineMarkupSettingsRequest) -> dict:
    """更新并持久化引擎开关；只改传入的引擎项。"""
    try:
        return markup_config.update(
            req.engines,
            default=req.default,
            quote_aware=req.quote_aware,
            quote_default=req.quote_default,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.delete("/inline-markup")
def reset_inline_markup() -> dict:
    """恢复默认的引擎内联标记开关。"""
    return markup_config.reset()


@router.get("/settings")
def get_reader_settings() -> dict:
    """当前朗读数据生成类型 + 可选类型清单（按压缩率从高到低排序）。"""
    return {
        "settings": library.reader_settings(),
        "profiles": audio.reader_profiles(),
        "ffmpeg_available": audio.ffmpeg_available(),
    }


@router.put("/settings")
def put_reader_settings(req: ReaderSettingsRequest) -> dict:
    """选择后台合成朗读数据的落盘类型；只影响之后新合成的块。"""
    try:
        result = library.update_reader_settings(
            profile_id=req.profile, fmt=req.format, bitrate=req.bitrate
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return {
        "settings": result,
        "profiles": audio.reader_profiles(),
        "ffmpeg_available": audio.ffmpeg_available(),
    }


def _storage_dirs(book_id: str | None = None) -> list[Path]:
    if book_id:
        directory = library.locate(book_id)
        if directory is None or not directory.is_dir():
            raise FileNotFoundError(f"未找到这本书的朗读数据目录: {book_id}")
        return [directory]
    return storage.book_dirs()


@router.get("/storage")
def reader_storage(
    book_id: str | None = Query(default=None, description="只看这一本书；不传看全部已登记/已发现的朗读数据"),
    profile: str | None = Query(default=None, description="按哪个生成类型预估；不传用当前设置"),
) -> dict:
    """历史朗读数据体积统计 + 按目标类型压缩的预估（只读，不改文件）。"""
    try:
        directories = _storage_dirs(book_id)
        current = library.reader_profile()
        target = (
            audio.resolve_profile(profile_id=profile)
            if profile
            else current
        )
        data = storage.preview(directories, target["format"], int(target.get("bitrate") or 0))
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    return {
        **data,
        "settings": library.reader_settings(),
        "profiles": audio.reader_profiles(),
        "generation_busy": library.generation_busy(),
        "ffmpeg_available": audio.ffmpeg_available(),
    }


@router.post("/storage/compact")
def reader_storage_compact(req: StorageCompactRequest) -> dict:
    """后台把历史朗读数据统一压到目标类型（逐块原子替换，可重复执行）。"""
    try:
        directories = _storage_dirs()
        if req.profile or req.format or req.bitrate is not None:
            target = audio.resolve_profile(req.format, req.bitrate, req.profile)
        else:
            target = library.reader_profile()
        if target["format"] != "wav" and not audio.ffmpeg_available():
            raise RuntimeError("压缩需要 ffmpeg，请先安装或设置 NOVEL_TTS_FFMPEG")
        if library.generation_busy():
            raise RuntimeError("正在合成朗读数据，先停止/等待生成任务完成再压缩")
        job = storage.start_compact_job(
            directories,
            target["format"],
            int(target.get("bitrate") or 0),
            keep_wav=req.keep_wav,
            clean_temp=req.clean_temp,
            purge_cache=req.purge_cache,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    except FileNotFoundError as exc:
        raise _not_found(exc) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job": job}


@router.get("/storage/compact")
def reader_storage_compact_state() -> dict:
    return {"job": storage.compact_job_state()}
