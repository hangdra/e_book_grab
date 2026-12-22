"""环境自检：解释器、torch/CUDA、ffmpeg、路径（C 盘）、端口、音色库。"""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path

from ..config import settings
from ..platform import audio, firewall, gpu, net, paths


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        try:
            return sock.connect_ex((host, port)) != 0
        except OSError:
            return False


def _port_status(host: str, port: int) -> tuple[bool, str]:
    if _port_free(host, port):
        return True, "可用"
    try:
        import urllib.request

        with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("status") == "ok":
            return True, "已有 novel-tts 在运行"
    except Exception:
        pass
    return False, "被其它进程占用"


def _interpreter_in_project() -> bool:
    exe = Path(sys.executable).resolve()
    try:
        exe.relative_to(paths.PROJECT_ROOT)
        return True
    except ValueError:
        return False


def collect() -> dict:
    paths.ensure_dirs()
    checks: list[dict] = []

    checks.append(
        {
            "name": "interpreter",
            "ok": _interpreter_in_project(),
            "detail": str(Path(sys.executable)),
            "hint": "" if _interpreter_in_project() else "当前不是项目内 .venv；建议用 .venv\\Scripts\\python.exe",
        }
    )
    checks.append({"name": "python", "ok": sys.version_info >= (3, 12), "detail": sys.version.split()[0]})

    gpu_info = gpu.detect()
    try:
        from ..engines.mlx_engine import available as mlx_available  # noqa: PLC0415

        mlx_ok = mlx_available()
    except Exception:
        mlx_ok = False
    checks.append(
        {
            "name": "torch",
            # Mac 上没有 CUDA 是正常的：MPS / MLX 都能跑。这里只要求“有可用加速器”。
            "ok": bool(gpu_info.get("cuda") or gpu_info.get("mps") or mlx_ok),
            "detail": f"{gpu_info.get('torch')} cuda={gpu_info.get('cuda')} mps={gpu_info.get('mps')} "
            f"mlx={mlx_ok} tier={gpu_info.get('tier')}"
            + (f" device={gpu_info.get('device')}" if gpu_info.get("device") else ""),
            "hint": gpu_info.get("error") or "",
        }
    )
    checks.append(
        {
            "name": "mlx",
            "ok": mlx_ok or sys.platform != "darwin",
            "detail": (
                "非 macOS（跳过）"
                if sys.platform != "darwin"
                else ("可用（Apple Silicon 原生）" if mlx_ok else "不可用或未安装（需 Apple Silicon + 足够统一内存）")
            ),
            "hint": "" if mlx_ok or sys.platform != "darwin" else "MLX 需要 Apple Silicon；8GB 机型请使用 4bit/6bit 量化模型（或 mock / 连接 Windows 服务）",
        }
    )

    ffmpeg = audio.find_ffmpeg()
    checks.append({"name": "ffmpeg", "ok": bool(ffmpeg), "detail": ffmpeg or "未找到"})

    from ..engines import default_engine_name, list_engines  # noqa: PLC0415

    engines = list_engines()
    engine_detail = ", ".join(f"{e['name']}={'ok' if e['available'] else 'missing'}" for e in engines)
    checks.append(
        {
            "name": "engine",
            "ok": any(e["available"] for e in engines),
            "detail": f"default={default_engine_name()} | {engine_detail}",
        }
    )

    bad = paths.c_drive_paths()
    checks.append(
        {
            "name": "paths",
            "ok": not bad,
            "detail": "全部在项目目录" if not bad else "C 盘: " + ", ".join(f"{n}={p}" for n, p in bad),
            "hint": "" if not bad else "运行 scripts/env.ps1 或设置 NOVEL_TTS_DATA_DIR",
        }
    )
    for name, path in paths.named_paths():
        checks.append({"name": f"path:{name}", "ok": True, "detail": str(path)})

    bind_host = net.normalize_host(settings.host)
    probe_host = net.local_host(bind_host)
    port_ok, port_detail = _port_status(probe_host, settings.port)
    checks.append(
        {
            "name": "port",
            "ok": port_ok,
            "detail": f"{probe_host}:{settings.port} {port_detail}（监听 {bind_host}）",
        }
    )
    lan = net.lan_urls(settings.port, bind_host)
    checks.append(
        {
            "name": "lan",
            "ok": bool(lan),
            "detail": "  ".join(lan) if lan else f"仅本机可用 http://127.0.0.1:{settings.port}/",
            "hint": ""
            if lan
            else "设置 NOVEL_TTS_HOST=0.0.0.0（默认值）即可局域网访问；只想本机就用 127.0.0.1",
        }
    )
    if lan and os.name == "nt" and firewall.enabled():
        fire_ok, fire_detail = firewall.check_windows_firewall_rule(settings.port)
        checks.append(
            {
                "name": "firewall",
                "ok": fire_ok,
                "detail": fire_detail,
                "hint": "" if fire_ok else f"以管理员 PowerShell 执行：{firewall.hint(settings.port)}",
            }
        )

    # 延迟导入，避免 doctor 之外的地方加载这些模块
    from ..services import voices as voice_service  # noqa: PLC0415
    from ..studio import pool  # noqa: PLC0415

    voice_count = len(voice_service.list_voices())
    checks.append({"name": "voices", "ok": True, "detail": f"{voice_count} 个音色 / 预置池 {pool.pool_size()} 个"})
    checks.append(
        {
            "name": "presets",
            "ok": pool.pool_size() > 0,
            "detail": str(paths.assets_dir() / "voices_preset" / "pool.json"),
        }
    )

    ok = all(
        c["ok"]
        for c in checks
        if c["name"] in {"interpreter", "python", "torch", "ffmpeg", "paths", "port", "presets", "engine"}
    )
    return {"ok": ok, "strict_no_c": paths.strict_no_c(), "checks": checks, "gpu": gpu_info}


def format_text(report: dict) -> str:
    lines = []
    for item in report["checks"]:
        mark = "OK  " if item["ok"] else "FAIL"
        lines.append(f"[{mark}] {item['name']:<14} {item['detail']}")
        if item.get("hint") and not item["ok"]:
            lines.append(f"       -> {item['hint']}")
    lines.append("")
    lines.append(f"总体: {'通过' if report['ok'] else '有问题'}")
    return "\n".join(lines)


def run(as_json: bool = False, strict: bool = False) -> int:
    report = collect()
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_text(report))
    if report["strict_no_c"] or strict or os.environ.get("NOVEL_TTS_STRICT_NO_C") == "1":
        if paths.c_drive_paths():
            print("严格模式：检测到 C 盘路径，退出码 2", file=sys.stderr)
            return 2
    return 0 if report["ok"] else 1
