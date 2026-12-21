"""Windows 防火墙放行（让局域网其它机器能访问本服务）。

只在「监听非回环地址」且系统是 Windows 时才尝试；需要管理员权限。
失败不算错误：服务照常启动，只是会打印一条带命令的提示。
"""

from __future__ import annotations

import os
import subprocess

from . import net

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def rule_name(port: int) -> str:
    return f"novel-tts TCP {port}"


def enabled() -> bool:
    value = os.environ.get("NOVEL_TTS_FIREWALL", "").strip().lower()
    if not value:
        return True
    return value not in _FALSE


def hint(port: int) -> str:
    """没放行时给用户抄的命令（需要管理员）。"""
    name = rule_name(port)
    return (
        f'netsh advfirewall firewall add rule name="{name}" dir=in action=allow '
        f"protocol=TCP localport={port} profile=any"
    )


def check_windows_firewall_rule(port: int) -> tuple[bool, str]:
    """只读检查规则在不在（不需要管理员）。非 Windows / 已关闭时视为通过。"""
    if os.name != "nt" or not enabled():
        return True, ""
    if _rule_exists(rule_name(port)):
        return True, f"已放行 TCP {port}（规则「{rule_name(port)}」）"
    return False, f"未找到放行规则「{rule_name(port)}」，局域网可能被 Windows 防火墙拦住"


def ensure_windows_firewall_rule(port: int, host: str | None = None) -> tuple[bool, str]:
    """返回 (是否已放行 / 无需放行, 说明)。"""
    if os.name != "nt":
        return True, ""
    if not enabled():
        return False, "已按 NOVEL_TTS_FIREWALL=0 跳过防火墙放行"
    if net.is_loopback(host):
        return True, ""

    name = rule_name(port)
    if _rule_exists(name):
        return True, f"防火墙已放行 TCP {port}（规则「{name}」）"

    result = _run(
        [
            "netsh",
            "advfirewall",
            "firewall",
            "add",
            "rule",
            f"name={name}",
            "dir=in",
            "action=allow",
            "protocol=TCP",
            f"localport={port}",
            "profile=any",
        ]
    )
    if result.returncode == 0:
        return True, f"已在防火墙放行 TCP {port}（规则「{name}」）"

    detail = (result.stdout or result.stderr or "").strip()
    if "already exists" in detail.lower() or "已存在" in detail:
        return True, f"防火墙已放行 TCP {port}（规则「{name}」）"
    message = f"未能自动放行 TCP {port}（需要管理员）。以管理员 PowerShell 执行：{hint(port)}"
    return False, message + (f"；原因：{detail}" if detail else "")


def _rule_exists(name: str) -> bool:
    result = _run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"])
    return result.returncode == 0


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
    except OSError as exc:  # pragma: no cover
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr=str(exc))
