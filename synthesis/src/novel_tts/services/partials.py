"""后台合成中间片段的持久化文件：中止任务后下一次可继续使用。

每个块一个 ``.part`` 文件：

- 第一行 JSON 头：版本、块文本 hash、合成配置指纹；不匹配就整体丢弃重来；
- 之后是若干记录：``<III``（句下标, 片段下标, 采样数）+ int16 PCM。

文件只追加、不重排；块最后一次完整落盘成功后由写盘线程删除。任务被停止或
服务重启时文件保留，下一次任务按 hash/配置校验后只补缺失的片段。
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import BinaryIO

import numpy as np

HEADER_VERSION = 1
_RECORD = struct.Struct("<III")


def part_path(directory: str | Path, chapter: int, chunk: int) -> Path:
    return Path(directory) / f"{int(chapter):06d}-{int(chunk):03d}.part"


def _new_header(
    chunk_hash: str, config_key: str, params: dict | None = None
) -> bytes:
    payload = {"v": HEADER_VERSION, "hash": chunk_hash, "config": config_key}
    if params:
        payload["params"] = params
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )


def open_for_resume(
    path: Path,
    chunk_hash: str,
    config_key: str,
    params: dict | None = None,
) -> tuple[BinaryIO, dict[tuple[int, int], tuple[int, int]]]:
    """打开/新建块中间文件，返回 (句柄, {(句下标, 片段下标): (数据偏移, 采样数)})。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    parts: dict[tuple[int, int], tuple[int, int]] = {}
    handle: BinaryIO | None = None
    if path.exists():
        handle = open(path, "r+b")
        try:
            line = handle.readline()
            try:
                header = json.loads(line.decode("utf-8")) if line.endswith(b"\n") else None
            except ValueError:
                # 仅无效的 JSON 头可按损坏处理，不能因打开或读取失败丢弃断点。
                header = None
            if (
                isinstance(header, dict)
                and header.get("v") == HEADER_VERSION
                and header.get("hash") == chunk_hash
                and header.get("config") == config_key
            ):
                size = path.stat().st_size
                while True:
                    pos = handle.tell()
                    record = handle.read(_RECORD.size)
                    if len(record) < _RECORD.size:
                        if record:
                            handle.truncate(pos)
                        break
                    sentence_index, part_index, n_samples = _RECORD.unpack(record)
                    data_pos = handle.tell()
                    end = data_pos + n_samples * 2
                    if end > size:
                        handle.truncate(pos)
                        break
                    handle.seek(end)
                    parts[(sentence_index, part_index)] = (data_pos, n_samples)
                handle.seek(0, 2)
            else:
                handle.close()
                handle = None
        except BaseException:
            handle.close()
            raise
    if handle is None:
        header_bytes = _new_header(chunk_hash, config_key, params)
        handle = open(path, "w+b", buffering=0)
        try:
            handle.write(header_bytes)
        except BaseException:
            handle.close()
            raise
    return handle, parts


def read_header(path: Path) -> dict | None:
    """只读中间文件第一行 JSON 头；用于开始任务时查历史合成参数。"""
    try:
        with open(path, "rb") as handle:
            line = handle.readline()
        header = json.loads(line.decode("utf-8"))
        return header if isinstance(header, dict) else None
    except (OSError, ValueError):
        return None


def append_part(
    handle: BinaryIO, sentence_index: int, part_index: int, audio: np.ndarray
) -> tuple[int, int]:
    """追加一个片段，返回 (PCM 数据偏移, 采样数)。"""
    samples = np.asarray(audio, dtype=np.float32).reshape(-1)
    pcm = np.rint(np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    handle.seek(0, 2)
    handle.write(_RECORD.pack(int(sentence_index), int(part_index), int(samples.size)))
    data_pos = handle.tell()
    handle.write(pcm)
    return data_pos, int(samples.size)


def read_part(
    handle: BinaryIO, offset: int, n_samples: int
) -> np.ndarray:
    handle.seek(int(offset))
    raw = handle.read(int(n_samples) * 2)
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32767.0


def discard(directory: str | Path, chapter: int, chunk: int) -> None:
    try:
        part_path(directory, chapter, chunk).unlink(missing_ok=True)
    except OSError:
        pass


class RetryLedger:
    """只保存未解决片段的最后一次 seed。单写者与合成任务共用生成锁。"""

    def __init__(self, directories):
        self.rows = {}
        for folder in set(directories):
            path = folder / "retry-seeds.json"
            if path.is_file():
                self.rows[folder] = json.loads(path.read_text("utf8"))

    def __bool__(self):
        return any(self.rows.values())

    def get(self, key):
        folder, part = key
        return self.rows.get(folder, {}).get(part)

    def update(self, keys, seed):
        dirty = set()
        for folder, part in keys:
            items = self.rows.setdefault(folder, {})
            if seed is None:
                if items.pop(part, None) is None:
                    continue
            else:
                items[part] = seed
            dirty.add(folder)
        for folder in dirty:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "retry-seeds.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.rows[folder]), "utf8")
            tmp.replace(path)
