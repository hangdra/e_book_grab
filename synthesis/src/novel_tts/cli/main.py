"""novel-tts 命令行：init / doctor / serve / service。"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from .. import __version__
from ..config import settings
from ..platform import firewall, net, paths
from . import doctor, models


def _open_browser_later(url: str, delay: float = 1.5) -> None:
    def _go() -> None:
        time.sleep(delay)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_go, daemon=True).start()


def _announce(host: str, port: int) -> str:
    """打印本机 / 局域网访问地址，返回本机 URL。"""
    bind = net.normalize_host(host)
    local_url = f"http://{net.local_host(bind)}:{port}/"
    print(f"novel-tts {__version__}  ->  {local_url}")
    lan = net.lan_urls(port, bind)
    if lan:
        print(f"局域网访问: {'  '.join(lan)}（监听 {bind}:{port}）")
    else:
        print(f"当前只监听 {bind}:{port}，局域网其它机器无法访问（NOVEL_TTS_HOST=0.0.0.0 可放开）。")
    return local_url


def _open_firewall(args: argparse.Namespace, host: str, port: int) -> None:
    if getattr(args, "no_firewall", False):
        return
    _ok, message = firewall.ensure_windows_firewall_rule(port, host)
    if message:
        print(f"[firewall] {message}", flush=True)


def cmd_init(_args: argparse.Namespace) -> int:
    created = paths.ensure_dirs()
    from ..services import voices as voice_service  # noqa: PLC0415

    seeded = voice_service.ensure_seed()
    synced = voice_service.sync_presets()
    print(f"项目根: {paths.PROJECT_ROOT}")
    print(f"数据目录: {paths.data_dir()}")
    print(f"新建目录: {len(created)} 个")
    print(f"写入预置音色: {seeded} 个；升级为真实引擎: {synced} 个")
    print("下一步: .\\scripts\\start.ps1   （或 python -m novel_tts serve）")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    return doctor.run(as_json=args.json, strict=args.strict_no_c)


def cmd_models(args: argparse.Namespace) -> int:
    if args.action == "download":
        return models.download(args.engine, proxy=args.proxy, workers=args.workers)
    print("未知动作", file=sys.stderr)
    return 2


def _serve_child(args: argparse.Namespace, host: str, port: int) -> int:
    import faulthandler  # noqa: PLC0415

    import uvicorn  # noqa: PLC0415

    faulthandler.enable()  # 原生崩溃（CUDA/驱动）时把栈打到 stderr
    host = net.normalize_host(host)
    _announce(host, port)
    _open_firewall(args, host, port)
    uvicorn.run("novel_tts.api.app:app", host=host, port=port, workers=1, log_level=args.log_level)
    return 0


def _health_ok(host: str, port: int) -> bool:
    try:
        import urllib.request  # noqa: PLC0415

        with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=1.5) as resp:
            import json  # noqa: PLC0415

            return json.loads(resp.read().decode("utf-8")).get("status") == "ok"
    except Exception:
        return False


def _pid_path():
    return paths.run_dir() / "server.pid"


def _lan_reachable(host: str, port: int) -> bool:
    """从本机用局域网地址探一次；监听 127.0.0.1 的实例这里会是 False。"""
    import urllib.request  # noqa: PLC0415

    for url in net.lan_urls(port, host):
        try:
            with urllib.request.urlopen(url + "healthz", timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            continue
    return False


def _serve_detached(args: argparse.Namespace, host: str, port: int) -> int:
    host = net.normalize_host(host)
    local = net.local_host(host)
    if _health_ok(local, port):
        print(f"已在运行: http://{local}:{port}/")
        if net.is_wildcard(host) and not _lan_reachable(host, port):
            print(
                "注意: 正在运行的进程只监听了本机(127.0.0.1)，局域网仍然访问不到。\n"
                "      先停止再重启: python -m novel_tts stop  然后  .\\scripts\\start.ps1 -Detach"
            )
        return 0

    _announce(host, port)
    _open_firewall(args, host, port)

    logs = paths.logs_dir()
    paths.run_dir().mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    out = (logs / "server.log").open("ab")
    err = (logs / "server.err.log").open("ab")
    cmd = [
        sys.executable,
        "-m",
        "novel_tts",
        "serve",
        "--no-open",
        f"--host={host}",
        f"--port={port}",
        f"--log-level={args.log_level}",
    ]
    if getattr(args, "no_firewall", False):
        cmd.append("--no-firewall")
    kwargs = {"cwd": str(paths.PROJECT_ROOT), "stdout": out, "stderr": err, "stdin": subprocess.DEVNULL}
    proc = None
    try:
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            try:
                proc = subprocess.Popen(cmd, creationflags=flags | 0x01000000, **kwargs)  # + BREAKAWAY_FROM_JOB
            except OSError:
                proc = subprocess.Popen(cmd, creationflags=flags, **kwargs)
        else:
            proc = subprocess.Popen(cmd, start_new_session=True, **kwargs)
    finally:
        out.close()
        err.close()

    _pid_path().write_text(str(proc.pid), encoding="utf-8")
    print(f"已在后台启动 PID {proc.pid}")
    print(f"日志: {logs / 'server.log'}")
    print(f"停止: python -m novel_tts stop")
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    pid_file = _pid_path()
    if not pid_file.exists():
        print("没有找到 PID 文件；可能未通过 --detach 启动")
        return 0
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except ValueError:
        pid_file.unlink(missing_ok=True)
        return 1
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True)
    else:
        import signal  # noqa: PLC0415

        try:
            # --detach 的 supervisor 用 start_new_session 启动，和它拉起的
            # uvicorn 子进程在同一个进程组。只杀 supervisor 会把子进程留下
            # 继续占着端口，所以这里整组终止。
            pgid = os.getpgid(pid)
            if pgid == pid:
                os.killpg(pgid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    pid_file.unlink(missing_ok=True)
    print(f"已停止 PID {pid}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    paths.ensure_dirs()
    host = net.normalize_host(args.host or settings.host)
    port = int(args.port or settings.port)

    if getattr(args, "detach", False) and not getattr(args, "no_supervisor", False):
        return _serve_detached(args, host, port)

    if getattr(args, "no_supervisor", False) or os.environ.get("NOVEL_TTS_SUPERVISOR") == "0":
        return _serve_child(args, host, port)

    if not args.no_open:
        _open_browser_later(f"http://{net.local_host(host)}:{port}/")

    cmd = [
        sys.executable,
        "-m",
        "novel_tts",
        "serve",
        "--no-supervisor",
        f"--host={host}",
        f"--port={port}",
        "--no-open",
        f"--log-level={args.log_level}",
    ]
    if getattr(args, "no_firewall", False):
        cmd.append("--no-firewall")
    attempts = 0
    while True:
        proc = subprocess.Popen(cmd)
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
            return 130
        if code == 0:
            return 0
        attempts += 1
        print(f"[serve] 子进程退出码 {code}（{attempts}/5），2s 后重启…", flush=True)
        if attempts >= 5:
            print("[serve] 连续失败 5 次，停止。请查看上方 stderr / data/logs。", flush=True)
            return code
        time.sleep(2)


def _windows_service(args: argparse.Namespace) -> int:
    root = paths.PROJECT_ROOT
    py = Path(sys.executable)
    launcher = root / "scripts" / "launch_service.ps1"
    cmd = f'"{sys.executable}" -m novel_tts serve --no-open'
    task_cmd = f'powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{launcher}"'
    if args.action == "install":
        if not launcher.exists():
            print(f"缺少启动脚本: {launcher}", file=sys.stderr)
            return 1
        result = subprocess.run(
            ["schtasks", "/Create", "/TN", "NovelTTS", "/SC", "ONLOGON", "/TR", task_cmd, "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        ok = result.returncode == 0
        print(result.stdout.strip() or result.stderr.strip())
        print("已注册开机自启（会写系统计划任务，KB 级）" if ok else "注册失败")
        return 0 if ok else 1
    if args.action == "status":
        result = subprocess.run(
            ["schtasks", "/Query", "/TN", "NovelTTS"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        print(result.stdout.strip() or result.stderr.strip())
        return 0 if result.returncode == 0 else 1
    if args.action == "uninstall":
        result = subprocess.run(
            ["schtasks", "/Delete", "/TN", "NovelTTS", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        print(result.stdout.strip() or result.stderr.strip())
        return 0 if result.returncode == 0 else 1
    print("未知动作", file=sys.stderr)
    return 2


def _macos_service(args: argparse.Namespace) -> int:
    label = "com.noveltts.server"
    plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if args.action == "install":
        paths.ensure_dirs()
        logs = paths.logs_dir()
        py = sys.executable
        env_xml = "\n".join(
            f"    <key>{k}</key><string>{v}</string>"
            for k, v in {
                "NOVEL_TTS_HOME": str(paths.PROJECT_ROOT),
                "NOVEL_TTS_DATA_DIR": str(paths.data_dir()),
                "TMPDIR": str(paths.tmp_dir()),
                "PIP_CACHE_DIR": str(paths.cache_dir() / "pip"),
                "HF_HOME": str(paths.cache_dir() / "hf"),
                "PYTHONPATH": str(paths.PROJECT_ROOT / "src"),
            }.items()
        )
        content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key>
  <array><string>{py}</string><string>-m</string><string>novel_tts</string><string>serve</string><string>--no-open</string></array>
  <key>WorkingDirectory</key><string>{paths.PROJECT_ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
{env_xml}
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>StandardOutPath</key><string>{logs / 'server.log'}</string>
  <key>StandardErrorPath</key><string>{logs / 'server.err.log'}</string>
</dict>
</plist>
"""
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(content, encoding="utf-8")
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)], capture_output=True)
        result = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)], capture_output=True, text=True)
        print(result.stdout or result.stderr or f"已写入 {plist}")
        return 0 if result.returncode == 0 else 1
    if args.action == "status":
        result = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True)
        print(result.stdout or result.stderr)
        return 0 if result.returncode == 0 else 1
    if args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)], capture_output=True)
        plist.unlink(missing_ok=True)
        print("已卸载 launchd 自启")
        return 0
    return 2


def cmd_service(args: argparse.Namespace) -> int:
    if os.name == "nt":
        return _windows_service(args)
    if sys.platform == "darwin":
        return _macos_service(args)
    print("当前平台不支持自启注册；请用 scripts/start.sh 手动启动", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="novel-tts", description="本地中文小说朗读服务")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="建目录、写入预置音色")
    p_init.set_defaults(func=cmd_init)

    p_doctor = sub.add_parser("doctor", help="环境自检")
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.add_argument("--strict-no-c", action="store_true", help="发现 C 盘路径时退出码 2")
    p_doctor.set_defaults(func=cmd_doctor)

    p_serve = sub.add_parser("serve", help="启动服务")
    p_serve.add_argument("--host", default=None, help="监听地址，默认 0.0.0.0（局域网可访问）；仅本机用 127.0.0.1")
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--no-open", action="store_true")
    p_serve.add_argument("--detach", action="store_true", help="后台运行（Windows/macOS）")
    p_serve.add_argument("--no-firewall", action="store_true", help="不自动添加 Windows 防火墙放行规则")
    p_serve.add_argument("--no-supervisor", action="store_true", help=argparse.SUPPRESS)
    p_serve.add_argument("--log-level", default="info")
    p_serve.set_defaults(func=cmd_serve)

    p_stop = sub.add_parser("stop", help="停止 --detach 启动的服务")
    p_stop.set_defaults(func=cmd_stop)

    p_models = sub.add_parser("models", help="模型下载")
    p_models.add_argument("action", choices=["download"])
    p_models.add_argument("--engine", default="qwen3tts", help="qwen3tts | qwen3tts-custom | all")
    p_models.add_argument("--proxy", default=None, help="例如 http://127.0.0.1:1080")
    p_models.add_argument("--workers", type=int, default=4)
    p_models.set_defaults(func=cmd_models)

    p_service = sub.add_parser("service", help="开机自启（默认不注册）")
    p_service.add_argument("action", choices=["install", "status", "uninstall"])
    p_service.set_defaults(func=cmd_service)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
