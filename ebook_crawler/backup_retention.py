"""Retention policy for completed automatic cleaning backups.

Only one complete snapshot per backup type is retained. Unknown/incomplete
directories are deliberately kept. Cross-process locking serializes creation
and retention, including separate CLI instances.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import stat
import time

LOG = logging.getLogger(__name__)
_NAME = re.compile(r"\d{8}-\d{6}(?:-[1-9]\d*)?\Z")


def _is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


@contextmanager
def _lock(base: Path):
    # Locks are retained as a harmless empty regular file, not a snapshot.
    path = base.parent / ("." + base.name + ".retention.lock")
    if (path.exists() or path.is_symlink()) and _is_link(path):
        raise OSError("备份锁路径不是普通文件")
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if path.stat().st_size == 0:
                handle.write(b"\0")
                handle.flush()
            deadline = time.monotonic() + 120
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("备份锁等待超时")
                    time.sleep(0.1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def write_manifest(backup: Path, manifest: dict) -> None:
    """Completion marker is atomic, written only after SQLite and file copies."""
    temp = backup / "manifest.json.tmp"
    with temp.open("x", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temp, backup / "manifest.json")


def _complete_files(base: Path, candidate: Path) -> tuple[list[Path], list[Path]] | None:
    if candidate.parent != base or not _NAME.fullmatch(candidate.name):
        return None
    try:
        if _is_link(candidate) or not candidate.is_dir() or candidate.resolve().parent != base.resolve():
            return None
        manifest = candidate / "manifest.json"
        database = candidate / "library.sqlite3"
        if not all(p.is_file() and not _is_link(p) for p in (manifest, database)):
            return None
        with database.open("rb") as fh:
            if fh.read(16) != b"SQLite format 3\0":
                return None
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("books"), list) or not isinstance(data.get("files"), list):
            return None
        if Path(data.get("source_data_dir", "")).resolve() != base.parent.parent.resolve():
            return None
        if not isinstance(data.get("created_at"), str):
            return None
        datetime.fromisoformat(data["created_at"])
        allowed = {manifest, database}
        for item in data["files"]:
            if not isinstance(item, str):
                return None
            rel = Path(item)
            if rel.is_absolute() or rel.drive or len(rel.parts) < 2 or rel.parts[0] != "books" or ".." in rel.parts:
                return None
            allowed.add(candidate / rel)
        seen: set[Path] = set()
        directories: list[Path] = []
        stack = [candidate]
        while stack:
            folder = stack.pop()
            for item in folder.iterdir():
                if _is_link(item) or not item.resolve().is_relative_to(candidate.resolve()):
                    return None
                if item.is_dir():
                    if not any(item in p.parents for p in allowed):
                        return None
                    directories.append(item)
                    stack.append(item)
                elif item.is_file() and item in allowed:
                    seen.add(item)
                else:
                    # Unlisted user file or other object: never remove the snapshot.
                    return None
        if seen != allowed:
            return None
        return list(seen), directories
    except (OSError, ValueError, TypeError):
        return None


def _retain_latest(base: Path, current: Path) -> None:
    if _complete_files(base, current) is None:
        LOG.warning("新备份完整性无法确认，保留所有历史：%s", current)
        return
    for old in base.iterdir():
        if old == current:
            continue
        checked = _complete_files(base, old)
        if checked is None:
            continue
        files, directories = checked
        try:
            # Strict manifest allow-list. No recursive delete or traversal of links.
            # If the DB is locked by a restore reader, keep the entire snapshot.
            # Remove DB first; a partly cleaned snapshot will fail validation.
            for path in sorted(files, key=lambda p: (p.name != "library.sqlite3", p.name == "manifest.json")):
                path.unlink()
            for path in sorted(directories, key=lambda p: len(p.parts), reverse=True):
                path.rmdir()
            old.rmdir()
        except OSError:
            LOG.warning("旧自动备份清理失败，保留未清理文件：%s", old, exc_info=True)


@contextmanager
def snapshot_directory(base: Path):
    """After successful completion, prune only other complete snapshots."""
    base = Path(base).absolute()
    if base.name not in {"preprocess", "chapter_cleaner"} or base.parent.name != "backups":
        raise ValueError("无效备份类型")
    # Do not follow redirected backup roots.
    for path in (base.parent, base):
        if (path.exists() or path.is_symlink()) and _is_link(path):
            raise OSError("备份目录不能是链接或重解析点")
        path.mkdir(exist_ok=True)
    if base.resolve() != base.parent.parent.resolve() / "backups" / base.name:
        raise OSError("备份路径越界")
    with _lock(base):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = base / stamp
        suffix = 1
        while backup.exists():
            backup = base / f"{stamp}-{suffix}"
            suffix += 1
        backup.mkdir(exist_ok=False)
        yield backup
        try:
            _retain_latest(base, backup)
        except OSError:
            # A valid new backup must not be reported as failed just because
            # best-effort removal of the old ones encountered a filesystem error.
            LOG.warning("自动备份保留策略未能完成：%s", base, exc_info=True)
