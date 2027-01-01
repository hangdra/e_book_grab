"""Standalone voice production lab. Import the API only after redirecting all writable paths."""
import os
from pathlib import Path
import socket
import tempfile


def isolate():
    root = Path(tempfile.mkdtemp(prefix="voice-production-")).resolve()
    models = Path(__file__).resolve().parents[4]/"data"/"synthesis"/"models"
    os.environ.update(EBOOK_DATA_DIR=str(root/"ebook"), EBOOK_TTS_DATA_DIR=str(root/"tts"),
                      NOVEL_TTS_DATA_DIR=str(root/"tts"), NOVEL_TTS_CACHE_DIR=str(root/"cache"),
                      NOVEL_TTS_TMP=str(root/"tmp"), NOVEL_TTS_EXPORTS=str(root/"exports"),
                      NOVEL_TTS_BACKUPS=str(root/"backups"), HF_HOME=str(root/"hf"),
                      HF_HUB_OFFLINE="1", TORCH_HOME=str(root/"torch"),
                      NOVEL_TTS_PRELOAD="none")
    os.environ.setdefault("NOVEL_TTS_QWEN_MODEL",str(models/"qwen3tts-0.6b-base"))
    os.environ.setdefault("NOVEL_TTS_QWEN_CUSTOM_MODEL",str(models/"qwen3tts-0.6b-custom"))
    os.environ.setdefault("SENSEVOICE_MODEL_DIR",str(models/"sensevoice-zh-en-ja-ko-yue-2024-07-17-int8"))
    os.environ.setdefault("ERES2NETV2_MODEL_DIR",str(models/"eres2netv2"))
    os.environ.setdefault("NOVEL_TTS_GPU_GRAPH","0")
    return root


def standalone_app():
    from fastapi import FastAPI
    from ..api import production
    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    app.middleware("http")(production.guard)
    app.include_router(production.router)
    return app


def main():
    root = isolate()
    import uvicorn
    app = standalone_app()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        print(f"配音工作室独立实验  http://127.0.0.1:{sock.getsockname()[1]}/tts/production",flush=True)
        print(f"临时目录  {root}  本次关闭后不自动清理，下次启动使用新目录。",flush=True)
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, proxy_headers=False))
        server.run(sockets=[sock])


if __name__ == "__main__":
    main()
