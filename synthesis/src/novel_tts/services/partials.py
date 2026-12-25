"""后台合成中间片段的持久化文件：中止任务后下一次可继续使用。

每个块一个 ``.part`` 文件：

- 第一行 JSON 头：版本、块文本 hash、合成配置指纹；不匹配就整体丢弃重来；
- 之后是若干记录：``<III``（句下标, 片段下标, 采样数）+ int16 PCM。

文件只追加、不重排；块最后一次完整落盘成功后由写盘线程删除。任务被停止或
服务重启时文件保留，下一次任务按 hash/配置校验后只补缺失的片段。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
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
        payload["params"] = params.copy()
        if "sentence_index" in params:
            payload["sentence_index"] = payload["params"].pop("sentence_index")
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )


def open_for_resume(
    path: Path,
    chunk_hash: str,
    config_key: str,
    params: dict | None = None,
    indexed: dict | None = None,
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
                    if indexed is not None and header.get("sentence_index"):
                        row = header["sentence_index"].get(str(sentence_index), {})
                        key = row.get("parts", {}).get(str(part_index))
                        if key and row.get("md5"):
                            indexed[key] = (row["md5"], data_pos, n_samples)
                            reuse_key = row.get("reuse", {}).get(str(part_index))
                            if reuse_key:
                                indexed[reuse_key] = (row["md5"], data_pos, n_samples)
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


def open_legacy_readonly(path, chunk_hash, config_key):
    """Read complete old .part records without opening for write/truncate."""
    handle=Path(path).open("rb")
    try:
        header=json.loads(handle.readline())
        if (header.get("v")!=HEADER_VERSION or header.get("hash")!=chunk_hash
                or header.get("config")!=config_key):
            handle.close()
            return None,{}
        size=os.fstat(handle.fileno()).st_size
        records={}
        while len(record:=handle.read(_RECORD.size))==_RECORD.size:
            sentence,part,count=_RECORD.unpack(record)
            offset=handle.tell()
            end=offset+count*2
            if count<=0 or end>size:
                break
            records[(sentence,part)]=(offset,count)
            handle.seek(end)
        return handle,records
    except (ValueError,TypeError,AttributeError):
        handle.close()
        return None,{}
    except BaseException:
        handle.close()
        raise


def read_header(path: Path) -> dict | None:
    """只读中间文件第一行 JSON 头；用于开始任务时查历史合成参数。"""
    try:
        with open(path, "rb") as handle:
            line = handle.readline()
        header = json.loads(line.decode("utf-8"))
        return header if isinstance(header, dict) else None
    except (OSError, ValueError):
        return None


def index_completed(path: Path, found: dict) -> None:
    """只索引实际写完的记录。跳过 PCM，不修复或截断历史文件。"""
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            header = json.loads(handle.readline())
            if header.get("v") != HEADER_VERSION:
                return
            index = header.get("sentence_index")
            if not index:
                return
            while len(record := handle.read(_RECORD.size)) == _RECORD.size:
                sentence, piece, count = _RECORD.unpack(record)
                offset = handle.tell()
                end = offset + count * 2
                if end > stat.st_size:
                    break
                key = index[str(sentence)]["parts"][str(piece)]
                if count and isinstance(key, str):
                    found[key] = (index[str(sentence)]["md5"], offset, count)
                    reuse_key = index[str(sentence)].get("reuse", {}).get(str(piece))
                    if reuse_key:
                        found[reuse_key] = (index[str(sentence)]["md5"], offset, count)
                handle.seek(end)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return


def sync_index(folder, pending=None, found=None):
    """任务结束批量写入。异常中断后只补扫大小或时间变化的文件。"""
    if not folder.is_dir():
        return
    with os.scandir(folder) as entries:
        files = {e.name: e.stat() for e in entries if e.name.endswith(".part")
                 and e.is_file(follow_symlinks=False)}
    db = folder / "parts.sqlite3"
    if not files:
        db.unlink(missing_ok=True)
        return
    with closing(sqlite3.connect(db, timeout=1)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS chunks(name TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, records TEXT)")
        saved = dict((name, (size, mtime)) for name, size, mtime in
                     conn.execute("SELECT name,size,mtime FROM chunks"))
        conn.executemany("DELETE FROM chunks WHERE name=?", [(n,) for n in saved.keys() - files.keys()])
        for name, stat in files.items():
            path = folder / name
            stamp = (stat.st_size, stat.st_mtime_ns)
            if saved.get(name) == stamp:
                if found is None:
                    continue
                rows = json.loads(conn.execute("SELECT records FROM chunks WHERE name=?", (name,)).fetchone()[0])
            else:
                rows = (pending or {}).get(path)
                if not rows or max(v[1] + v[2]*2 for v in rows.values()) != stat.st_size:
                    rows = {}
                    index_completed(path, rows)
                conn.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?)",
                             (name, *stamp, json.dumps(rows)))
            if found is not None:
                for key, (_, offset, count) in rows.items():
                    found.setdefault(key, (path, stat, offset, count))


def refresh_index(folder, pending=None, found=None):
    try:
        sync_index(folder, pending, found)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        # 索引是缓存，不能阻断合成或覆盖断点。
        return


def read_indexed(path, stat, offset, count):
    with path.open("rb") as handle:
        current = os.fstat(handle.fileno())
        if (current.st_size != stat.st_size
                or current.st_mtime_ns != stat.st_mtime_ns):
            return None
        pcm = read_part(handle, offset, count)
        return pcm if len(pcm) == count else None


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
