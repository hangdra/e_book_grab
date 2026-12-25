from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是整数：{raw!r}") from exc


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是数字：{raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    """运行配置。默认只监听本机，并只允许抓取云台书屋相关域名。"""

    data_dir: Path
    web_dir: Path
    preprocess_dir: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8111
    browse_url: str = "http://www.b111.net/toplist/class_all.htm"
    rank_url: str = "http://www.b111.net/toplist/allvisit.htm"
    allowed_hosts: tuple[str, ...] = (
        "www.b111.net",
        "b111.net",
        "tw.hjwzw.com",
        "ixdzs8.com",
        "down7.ixdzs8.com",
        "www.kanunu8.com",
        "kanunu8.com",
    )
    crawl_workers: int = 10
    request_delay: float = 0.35
    request_interval: float = 3.0
    connect_timeout: float = 10.0
    read_timeout: float = 30.0
    request_retries: int = 2
    proxy_url: str | None = "http://127.0.0.1:1080"  # 仅外部网页爬取使用
    translation_chunk_size: int = 2000
    translation_delay: float = 0.05
    user_agent: str = DEFAULT_USER_AGENT

    @classmethod
    def from_env(cls) -> "Settings":
        root = Path(__file__).resolve().parent.parent
        data_raw = os.environ.get("EBOOK_DATA_DIR", "").strip()
        data_dir = Path(data_raw).expanduser() if data_raw else root / "data"
        hosts_raw = os.environ.get("EBOOK_ALLOWED_HOSTS", "").strip()
        if hosts_raw:
            allowed_hosts = tuple(
                host.strip().lower()
                for host in hosts_raw.split(",")
                if host.strip()
            )
        else:
            allowed_hosts = (
                "www.b111.net",
                "b111.net",
                "tw.hjwzw.com",
                "ixdzs8.com",
                "down7.ixdzs8.com",
                "www.kanunu8.com",
                "kanunu8.com",
            )

        workers = _int_env("EBOOK_WORKERS", 10)
        workers = max(1, min(workers, 10))
        delay = max(0.0, _float_env("EBOOK_REQUEST_DELAY", 0.35))
        interval = max(0.0, _float_env("EBOOK_REQUEST_INTERVAL", 3.0))
        interval = min(interval, 24 * 60 * 60.0)
        chunk_size = max(500, _int_env("EBOOK_TRANSLATION_CHUNK_SIZE", 2000))
        browse_url = (
            os.environ.get("EBOOK_BROWSE_URL", "").strip()
            or "http://www.b111.net/toplist/class_all.htm"
        )
        rank_url = (
            os.environ.get("EBOOK_RANK_URL", "").strip()
            or "http://www.b111.net/toplist/allvisit.htm"
        )
        preprocess_raw = os.environ.get("EBOOK_PREPROCESS_DIR", "").strip()
        preprocess_dir = (
            Path(preprocess_raw).expanduser().resolve()
            if preprocess_raw
            else (root / "deal_e_book").resolve()
        )
        proxy_raw = os.environ.get("EBOOK_PROXY_URL")
        if proxy_raw is None:
            proxy_url: str | None = "http://127.0.0.1:1080"
        else:
            proxy_value = proxy_raw.strip()
            if proxy_value.lower() in ("", "direct", "none", "off", "0"):
                proxy_url = None
            else:
                if "://" not in proxy_value:
                    proxy_value = "http://" + proxy_value
                proxy_url = proxy_value

        return cls(
            data_dir=data_dir.resolve(),
            web_dir=root / "web",
            preprocess_dir=preprocess_dir,
            host=os.environ.get("EBOOK_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=_int_env("EBOOK_PORT", 8111),
            browse_url=browse_url,
            rank_url=rank_url,
            allowed_hosts=allowed_hosts,
            crawl_workers=workers,
            request_delay=delay,
            request_interval=interval,
            proxy_url=proxy_url,
            translation_chunk_size=chunk_size,
            translation_delay=max(0.0, _float_env("EBOOK_TRANSLATION_DELAY", 0.05)),
        )
