"""FastAPI 应用装配。"""

from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import settings
from ..engines import default_engine_name, get_engine
from ..platform import paths
from ..services import markup_config
from ..services import voices as voice_service
from . import markup, production, reader, speech, studio, system, voices


@asynccontextmanager
async def lifespan(_app: FastAPI):
    paths.ensure_dirs()
    paths.assert_no_c_paths()
    voice_service.ensure_seed()
    voice_service.sync_presets()
    # 首次启动落盘默认配置，之后用户直接改 data/readaloud/inline-markup.json 即可。
    markup_config.ensure_file()
    engine_name = default_engine_name()
    preload = (os.environ.get("NOVEL_TTS_PRELOAD") or "none").strip().lower()
    if preload not in {"none", "off", "0", ""} and engine_name in {"qwen3tts", "mlx"}:
        # 后台预加载模型，避免第一次试听再等
        threading.Thread(target=lambda name=engine_name: get_engine(name).warmup(), daemon=True).start()
    try:
        yield
    finally:
        from ..services import batch_shutdown
        batch_shutdown.plan.service_exit()


app = FastAPI(
    title="novel-tts",
    version=__version__,
    description="本地中文小说朗读服务：录音色 / 随机音色 / 朗读",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    # "null" = 直接用 file:// 打开本地页面时浏览器发的 Origin；局域网 IP 走 regex。
    allow_origins=[f"http://127.0.0.1:{settings.port}", f"http://localhost:{settings.port}", "null"],
    allow_origin_regex=(
        r"^https?://(127\.0\.0\.1|localhost|\[::1\]"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(:\d+)?$|^null$"
    ),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "x-tts-engine",
        "x-tts-voice",
        "x-tts-cache",
        "x-tts-cache-key",
        "x-tts-sentence-md5",
        "x-tts-duration",
        "x-tts-elapsed-ms",
        "x-tts-timing",
        "x-tts-sampling",
        "x-tts-seed",
        "x-tts-inline-markup",
        "x-audio-sample-rate",
        "x-audio-channels",
        "x-audio-format",
        "x-ai-generated",
    ],
)


@app.middleware("http")
async def _no_cache_web_assets(request, call_next):
    """页面与静态 JS/CSS 每次刷新都重新校验，避免浏览器拿旧脚本导致新控件不显示。"""
    if request.scope["path"].startswith((production.PREFIX, "/tts/production")):
        return await production.guard(request, call_next)
    response = await call_next(request)
    path = request.url.path
    if path in {
        "/",
        "/index.html",
        "/batch",
        "/batch.html",
        "/corpus",
        "/corpus.html",
        "/tts",
        "/tts/",
        "/tts/index.html",
        "/sense", "/tts/sense", "/pronunciation", "/tts/pronunciation",
        "/tts/batch",
        "/tts/batch.html",
        "/tts/corpus",
        "/tts/corpus.html",
    } or path.startswith("/static/") or path.startswith("/tts/static/"):
        response.headers["cache-control"] = "no-store"
    return response


app.include_router(production.router)
app.include_router(speech.router)
app.include_router(markup.router)
app.include_router(voices.router)
app.include_router(studio.router)
app.include_router(reader.router)
app.include_router(system.router)

_web = paths.web_dir()
if _web.exists():
    app.mount("/static", StaticFiles(directory=str(_web)), name="static")
    app.mount("/tts/static", StaticFiles(directory=str(_web)), name="tts-static")

@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(_web / "index.html")


@app.get("/pronunciation", include_in_schema=False)
@app.get("/tts/pronunciation", include_in_schema=False)
def pronunciation_page() -> FileResponse:
    return FileResponse(_web / "pronunciation.html")


@app.get("/sense", include_in_schema=False)
@app.get("/tts/sense", include_in_schema=False)
def sense_page() -> FileResponse:
    return FileResponse(_web / "sense.html")


@app.get("/batch", include_in_schema=False)
@app.get("/batch.html", include_in_schema=False)
def batch_page() -> FileResponse:
    return FileResponse(_web / "batch.html")


@app.get("/corpus", include_in_schema=False)
@app.get("/corpus.html", include_in_schema=False)
def corpus_page() -> FileResponse:
    return FileResponse(_web / "corpus.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


@app.get("/tts/", include_in_schema=False)
@app.get("/tts/index.html", include_in_schema=False)
def tts_index() -> FileResponse:
    return FileResponse(_web / "index.html")


@app.get("/tts", include_in_schema=False)
def tts_index_redirect() -> RedirectResponse:
    return RedirectResponse(url="/tts/", status_code=308)


@app.get("/tts/batch", include_in_schema=False)
@app.get("/tts/batch.html", include_in_schema=False)
def tts_batch_page() -> FileResponse:
    return FileResponse(_web / "batch.html")


@app.get("/tts/corpus", include_in_schema=False)
@app.get("/tts/corpus.html", include_in_schema=False)
def tts_corpus_page() -> FileResponse:
    return FileResponse(_web / "corpus.html")
