"""内容指纹：电子书 / 章节 / 句子三级 md5（消费端按 md5 关联语料）。

约定（写进接口文档，消费端可自行复算；与 ebook-library/bookid.py 逐字节一致）：

- `sentence_md5 = md5(utf-8(sentence.strip()))`
- `chapter_md5  = md5(utf-8("\\n".join(s.strip() for s in sentences)))`
- `book_md5     = md5(utf-8("\\n\\n".join(chapter_text for chapter in 章节顺序)))`
  其中 `chapter_text = "\\n".join(sentences)`
- `text_md5     = md5(utf-8(normalize(整个电子书解码后的文本)))`
  其中 `normalize` = 换行统一成 `\\n`（`\\r\\n`/`\\r` → `\\n`）后去掉首尾空白
- `file_md5     = md5(电子书文件原始字节)`（只有服务端拿得到源文件时才有）

`book_md5` 只看"章节顺序 + 句子文本"，与文件名、编码、绝对路径无关：
同一本书换个文件名重新导入，仍然命中同一份音色语料。

注意：内容指纹针对**未归一化**的原文句子；新 manifest 把原文放在
`segments[].sentence_text`，数字转汉字等朗读归一化结果写在 `text` / `n_text`；
句子 md5 仍由 `sentence_text` 计算，不能用片段文本改写。

`MD5_VERSION` 与 ebook-library 保持一致：当前为 4。卷章推断修正需重新验证指纹，版本号
用于让旧缓存重新校验/重写。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .tts_cache import normalize_sentence_text as cache_normalize_text
from .tts_cache import sentence_md5 as cache_sentence_md5

MD5_VERSION = 4
MD5_ALGO = "md5"


def md5_text(text: str) -> str:
    """原始字符串的 md5（不做任何归一化）。"""
    return hashlib.md5((text or "").encode("utf-8")).hexdigest()


def normalize_text(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def text_md5(text: str) -> str:
    """整本文本 md5：先换行统一 + strip，再取 md5（与消费端 bookid.text_md5 一致）。"""
    return md5_text(normalize_text(text))


def sentence_md5(text: str) -> str:
    return md5_text((text or "").strip())


def chapter_md5(sentences: list[str] | tuple[str, ...]) -> str:
    return md5_text("\n".join((item or "").strip() for item in (sentences or [])))


def chapter_text(sentences: list[str] | tuple[str, ...]) -> str:
    return "\n".join((item or "").strip() for item in (sentences or []))


def book_md5(chapters: dict) -> str:
    """chapters: book.json 里的 {index: {sentences: [...]}}，按 index 数值升序拼接。"""
    try:
        keys = sorted((chapters or {}), key=lambda k: int(k))
    except (TypeError, ValueError):
        keys = sorted(chapters or {})
    parts: list[str] = []
    for key in keys:
        item = chapters[key] if isinstance(chapters[key], dict) else {}
        parts.append(chapter_text(item.get("sentences") or []))
    return md5_text("\n\n".join(parts))


def is_md5(value: str) -> bool:
    value = (value or "").strip().lower()
    return len(value) == 32 and all(ch in "0123456789abcdef" for ch in value)


def file_md5(path: Path) -> str:
    """按块算文件 md5（大文件不一次性读进内存）。"""
    digest = hashlib.md5()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()



def book_id_contract(*, md5_version: int | None = None,
                     splitter_version: int | None = None,
                     max_segment_chars: int | None = None) -> dict:
    """Stable configuration of the current content-id rule (not a voice key)."""
    from ..frontend import segment

    return {
        "md5_version": MD5_VERSION if md5_version is None else int(md5_version),
        "splitter_version": segment.SPLITTER_VERSION if splitter_version is None else int(splitter_version),
        "max_segment_chars": segment.DEFAULT_MAX_SEGMENT_CHARS if max_segment_chars is None else int(max_segment_chars),
    }


def book_id_from_md5(book_md5: str, *, md5_version: int | None = None,
                     splitter_version: int | None = None,
                     max_segment_chars: int | None = None) -> str:
    """Versioned public content id; legacy book_md5 remains a geometry digest.

    All callers share this UTF-8 compact JSON contract. The current geometry
    already encodes chapter and sentence order/boundaries. Display title,
    mutable paths, work_id and audio-specific configuration are excluded.
    """
    digest = str(book_md5 or "").lower()
    if not is_md5(digest):
        raise ValueError("无效的书本内容MD5")
    contract = book_id_contract(md5_version=md5_version,
                                splitter_version=splitter_version,
                                max_segment_chars=max_segment_chars)
    payload = ["book-id-v2", digest, contract["md5_version"], contract["splitter_version"],
               {"max_segment_chars": contract["max_segment_chars"]}]
    return "bk_" + md5_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True))


def splitter_signature() -> str:
    """Canonical serialization used by catalog cache/revision compatibility."""
    return json.dumps(book_id_contract(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
