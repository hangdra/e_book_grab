from __future__ import annotations

import argparse
import atexit
import json
import logging
import os
import signal
import socket
import sys
import threading
import webbrowser
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ebook_crawler.config import Settings
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService


_PROJECT_ROOT = Path(__file__).resolve().parent
_RUNTIME_DIR = _PROJECT_ROOT / "run"
_PID_FILE = _RUNTIME_DIR / "server.pid"
_STATE_FILE = _RUNTIME_DIR / "server.json"


def _configure_logging() -> None:
    level_name = os.environ.get("EBOOK_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )


def _write_runtime_files(host: str, port: int, url: str) -> None:
    """记录当前服务进程，供 stop.bat / stop.sh 定位和停止。"""
    _RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    pid_text = f"{os.getpid()}\n"
    state = {
        "pid": os.getpid(),
        "host": host,
        "port": int(port),
        "url": url,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": sys.executable,
        "cwd": os.getcwd(),
    }
    for path, content in (
        (_PID_FILE, pid_text),
        (_STATE_FILE, json.dumps(state, ensure_ascii=False) + "\n"),
    ):
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temp.write_text(content, encoding="utf-8")
        os.replace(temp, path)


def _cleanup_runtime_files() -> None:
    """只清理属于当前进程的 PID/状态文件，避免误删其它实例的记录。"""
    try:
        if _PID_FILE.is_file() and _PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            _PID_FILE.unlink()
    except OSError:
        pass
    try:
        if _STATE_FILE.is_file():
            state = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            if str(state.get("pid")) == str(os.getpid()):
                _STATE_FILE.unlink()
    except (OSError, ValueError):
        pass


def _banner(url: str, settings: Settings) -> str:
    proxy_text = settings.proxy_url or "不使用代理（直连）"
    stop_hint = "Ctrl+C 或另开窗口运行 stop.bat" if os.name == "nt" else "Ctrl+C 或运行 ./stop.sh"
    return "\n".join(
        [
            "",
            "  云台书屋 · 电子书采集台",
            "  " + "-" * 42,
            f"  后台地址：{url}",
            f"  数据目录：{settings.data_dir}",
            f"  网页爬取代理：{proxy_text}",
            "  其他网络请求：直连",
            f"  停止服务：{stop_hint}",
            "",
        ]
    )


def _port_in_use(host: str, port: int, *, timeout: float = 0.4) -> bool:
    """检查目标端口是否已经有人在监听。"""
    probe_host = host
    if host in ("", "0.0.0.0"):
        probe_host = "127.0.0.1"
    elif host in ("::", "[::]"):
        probe_host = "::1"
    try:
        with socket.create_connection((probe_host, port), timeout=timeout):
            return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="云台书屋电子书采集器后台")
    parser.add_argument("--host", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, help="监听端口（默认 8111）")
    parser.add_argument("--open", action="store_true", help="启动后自动在浏览器打开后台")
    parser.add_argument("--tts", action="store_true", help="启动本机语音合成子服务")
    parser.add_argument("--lan", action="store_true", help="允许局域网访问书屋全部页面；默认局域网只开放合成 API")
    args = parser.parse_args(argv)

    _configure_logging()
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logger = logging.getLogger("ebook_crawler")

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    updates: dict[str, object] = {}
    if args.host:
        updates["host"] = args.host
    if args.port is not None:
        updates["port"] = args.port
    if args.lan and not args.host:
        updates["host"] = "0.0.0.0"
    if updates:
        settings = replace(settings, **updates)
    if not 1 <= settings.port <= 65535:
        print("端口必须在 1-65535 之间。", file=sys.stderr)
        return 2

    if _port_in_use(settings.host, settings.port):
        print(
            f"端口 {settings.host}:{settings.port} 已被占用，"
            "可能已经有一个电子书采集台实例正在运行。",
            file=sys.stderr,
        )
        print(
            "请先运行 stop.bat（或 ./stop.sh）停止旧服务，"
            "或使用 --port 指定其他端口。",
            file=sys.stderr,
        )
        return 1

    service = LibraryService(settings)
    try:
        server = create_server(service)
    except OSError as exc:
        service.shutdown(wait=False)
        print(f"无法监听 {settings.host}:{settings.port}：{exc}", file=sys.stderr)
        print("请确认端口未被占用，或使用 --port 指定其他端口。", file=sys.stderr)
        return 1
    server.lan_pages = bool(args.lan)

    if args.tts:
        try:
            server.local_speech.control("start")
        except Exception as exc:
            logger.warning("本机合成服务未启动：%s",exc)
    actual_host, actual_port = server.server_address[:2]
    display_host = "127.0.0.1" if actual_host in ("0.0.0.0", "::") else actual_host
    url = f"http://{display_host}:{actual_port}/"
    try:
        _write_runtime_files(actual_host, actual_port, url)
    except OSError as exc:
        print(f"警告：无法写入运行状态文件 {_RUNTIME_DIR}：{exc}", file=sys.stderr)
    atexit.register(_cleanup_runtime_files)

    shutdown_requested = threading.Event()

    def request_shutdown(signum: int, _frame: object) -> None:
        if shutdown_requested.is_set():
            return
        shutdown_requested.set()
        logger.info("收到终止信号（%s），正在停止服务…", signum)
        threading.Thread(target=server.shutdown, name="ebook-shutdown", daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, request_shutdown)
    except (AttributeError, OSError, ValueError):
        pass

    print(_banner(url, settings), flush=True)
    if args.open:
        timer = threading.Timer(0.5, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n正在停止服务…", flush=True)
    finally:
        server.server_close()
        service.shutdown(wait=False)
        _cleanup_runtime_files()
        logger.info("服务已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
