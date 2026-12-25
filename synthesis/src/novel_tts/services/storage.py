"""存量朗读数据优化：把历史块音频统一转成更省空间的格式/码率。

只做“文件级”转码，不重新跑 TTS：
- 支持任意历史格式（wav / flac / mp3 / m4a / ogg / opus）转目标格式；
- 同一格式但码率更高时，按目标码率原地重压（例如 Opus 24k → 16k）；
- 每块先写同目录临时文件、校验时长、再原子替换，失败保留原件；
- 同步改写块 manifest（format/ext/bitrate/bytes）与章节 summary 的 bytes。

服务运行中也能执行：写文件是原子的；转完后会 bump 版本 revision，
让服务端缓存的章节统计自动失效。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Iterable

from ..platform import audio, paths

_TOLERANCE_SEC = 0.15

#: 章节目录里会出现的音频扩展名（新数据 opus 用 .ogg；兼容其它项目的 .opus）。
AUDIO_EXTS = ("wav", "flac", "ogg", "opus", "mp3", "m4a")

#: 选“最佳来源”的优先级：越高越接近无损/音质越好。
_QUALITY_ORDER = {"wav": 6, "flac": 5, "m4a": 4, "mp3": 3, "ogg": 2, "opus": 2}

_CHUNK_STEM_RE = re.compile(r"^\d+-\d+$")

ProgressFn = Callable[[dict], None] | None


def human_mb(num_bytes: float) -> str:
    return f"{num_bytes / 1024 / 1024:.1f}MB"


def _fmt_for_ext(ext: str) -> str | None:
    value = audio.EXT_FORMAT.get(ext.lower().lstrip("."))
    return value


def _normalize_fmt_or_none(value: object) -> str | None:
    if not value:
        return None
    try:
        return audio.normalize_format(str(value))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# 目录发现
# --------------------------------------------------------------------------- #
def book_dirs(readaloud_root: Path | None = None) -> list[Path]:
    """所有含 book.json 的数据目录：readaloud 根下 + books.json 里登记的外部目录。"""
    root = Path(readaloud_root) if readaloud_root else paths.readaloud_dir()
    found: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        try:
            if not path.is_dir() or not (path / "book.json").is_file():
                return
            key = str(path.resolve())
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            found.append(path)

    index = root / "books.json"
    if index.is_file():
        try:
            payload = json.loads(index.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        for entry in (payload.get("books") or {}).values():
            raw = str((entry or {}).get("dir") or "")
            if raw:
                add(Path(raw) if Path(raw).is_absolute() else root / raw)
    for child in sorted(root.iterdir()) if root.is_dir() else []:
        add(child)
    # 额外目录（例如另一个项目/另一个盘的历史数据）：分号或换行分隔。
    for raw in re.split(r"[;\n]", os.environ.get("NOVEL_TTS_READALOUD_DIRS", "")):
        raw = raw.strip()
        if raw:
            add(Path(raw).expanduser())
    return found


def chapter_dirs(directory: Path) -> list[Path]:
    """一本书的所有块目录：旧版 `chapters/` + 每个音色版本的 `voices/<id>/chapters/`。"""
    out: list[Path] = []
    legacy = directory / "chapters"
    if legacy.is_dir():
        out.append(legacy)
    voices = directory / "voices"
    if voices.is_dir():
        for child in sorted(voices.iterdir()):
            if child.is_dir() and (child / "chapters").is_dir():
                out.append(child / "chapters")
    return out


def iter_chapter_dirs(directories: Iterable[Path]) -> Iterable[tuple[Path, Path]]:
    for directory in directories:
        for chapters in chapter_dirs(directory):
            yield directory, chapters


# --------------------------------------------------------------------------- #
# 块文件与 manifest
# --------------------------------------------------------------------------- #
def _audio_files_by_stem(chapters: Path) -> dict[str, dict[str, Path]]:
    groups: dict[str, dict[str, Path]] = {}
    try:
        children = list(chapters.iterdir())
    except OSError:
        return groups
    for path in children:
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        ext = path.suffix.lower().lstrip(".")
        if ext not in AUDIO_EXTS:
            continue
        stem = path.name[: -len(path.suffix)] if path.suffix else path.name
        if not _CHUNK_STEM_RE.match(stem):
            continue
        groups.setdefault(stem, {})[ext] = path
    return groups


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _duration(path: Path) -> float:
    try:
        return float(audio.probe(path)["duration_sec"])
    except Exception:  # noqa: BLE001  校验失败就当作“对不上”，宁可保守不删原件
        return -1.0


def _manifest_path(chapters: Path, stem: str) -> Path:
    return chapters / f"{stem}.json"


def _estimated_bitrate(path: Path, manifest: dict | None) -> int:
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    duration_ms = 0
    if isinstance(manifest, dict):
        try:
            duration_ms = int(manifest.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration_ms = 0
    if duration_ms <= 0:
        seconds = _duration(path)
        if seconds > 0:
            duration_ms = int(round(seconds * 1000))
    if duration_ms <= 0:
        return 0
    return int(round(size * 8 * 1000 / duration_ms))


def _best_source(files: dict[str, Path]) -> Path:
    ordered = sorted(
        files.items(),
        key=lambda item: (_QUALITY_ORDER.get(item[0], 0), item[0]),
        reverse=True,
    )
    return ordered[0][1]


def _source_for_manifest(
    files: dict[str, Path], manifest: dict | None
) -> Path:
    """优先用 manifest 里记录的那个格式文件，避免把旧 wav 当成新格式的源。"""
    if not isinstance(manifest, dict):
        return _best_source(files)
    fmt = _normalize_fmt_or_none(manifest.get("format"))
    if not fmt:
        ext = str(manifest.get("ext") or "").lower().lstrip(".")
        if ext in files:
            return files[ext]
        return _best_source(files)
    ext = audio.FORMAT_EXT.get(fmt, fmt)
    if ext in files:
        return files[ext]
    if fmt == "opus":
        for candidate in ("ogg", "opus"):
            if candidate in files:
                return files[candidate]
    return _best_source(files)


def _rename_temp(target: Path) -> Path:
    ext = target.suffix
    return target.with_name(f"{target.stem}.tmp{ext if ext else ''}")


def _write_manifest(path: Path, fmt: str, ext: str, bitrate: int, size: int) -> bool:
    data = _read_json(path)
    if data is None or data.get("storage_kind") == "pool_manifest_v1":
        return False
    data["format"] = fmt
    data["ext"] = ext
    data["bitrate"] = int(bitrate)
    data["bytes"] = int(size)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return True


def _rewrite_summary(chapters: Path, chapter: int) -> None:
    """按磁盘上的真实文件重算本章 summary 的 bytes（duration 不动，来自 manifest）。"""
    summary_path = chapters / f"{chapter:06d}.json"
    summary = _read_json(summary_path)
    if summary is None:
        return
    chunks = summary.get("chunks")
    if not isinstance(chunks, dict):
        return
    total = 0
    changed = False
    for raw_index, item in chunks.items():
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            continue
        if isinstance(item, dict) and item.get("storage_kind") == "pool_manifest_v1":
            total += int(item.get("bytes") or 0)
            continue
        base = chapters / f"{chapter:06d}-{int(index):03d}"
        size = 0
        for ext in ("ogg", "opus", "mp3", "m4a", "flac", "wav"):
            candidate = base.with_name(f"{base.name}.{ext}")
            try:
                if candidate.is_file():
                    size = candidate.stat().st_size
                    break
            except OSError:
                continue
        if isinstance(item, dict):
            if item.get("bytes") != size:
                changed = True
            item["bytes"] = size
        total += size
    if summary.get("bytes") != total:
        changed = True
    summary["bytes"] = total
    if not changed:
        return
    tmp = summary_path.with_name(summary_path.name + ".tmp")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, summary_path)


def _bump_variant_revision(chapters: Path, directory: Path) -> None:
    """压缩完更新 voices.json 的 revision，服务端章节统计缓存会自动失效。"""
    try:
        if chapters.parent.parent.name != "voices":
            return
        variant = chapters.parent.name
    except (AttributeError, ValueError):
        return
    fp = directory / "voices.json"
    data = _read_json(fp)
    if data is None:
        return
    entry = (data.get("voices") or {}).get(variant)
    if not isinstance(entry, dict):
        return
    entry["revision"] = int(entry.get("revision") or 0) + 1
    entry["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    data["updated_at"] = entry["updated_at"]
    tmp = fp.with_name(fp.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, fp)


# --------------------------------------------------------------------------- #
# 转码
# --------------------------------------------------------------------------- #
def _extras_to_remove(
    files: dict[str, Path], keep: set[Path], keep_wav: bool
) -> list[Path]:
    out: list[Path] = []
    for ext, path in files.items():
        if path in keep:
            continue
        if keep_wav and ext == "wav":
            continue
        out.append(path)
    return out


def _estimate_target_bytes(
    fmt: str, bitrate: int, duration_ms: int, source_size: int
) -> int:
    if duration_ms > 0:
        seconds = duration_ms / 1000.0
        if fmt == "wav":
            return int(seconds * audio.PCM_BITRATE / 8.0)
        if fmt == "flac":
            return int(seconds * audio.PCM_BITRATE / 8.0 * 0.554)
        return int(seconds * max(1, bitrate) / 8.0)
    # 没有时长：按经验压缩比估
    if fmt == "wav":
        return source_size * 4
    if fmt == "flac":
        return int(source_size * 0.55)
    ratio = max(1, bitrate) / float(audio.PCM_BITRATE)
    return int(max(1, source_size) * ratio)


def _needs_conversion(
    source: Path, manifest: dict | None, fmt: str, bitrate: int
) -> tuple[bool, int]:
    """返回 (是否需要转码, 当前码率)。无损目标已同格式则跳过；有损不往上转。"""
    source_fmt = _fmt_for_ext(source.suffix) or fmt
    mfmt = _normalize_fmt_or_none((manifest or {}).get("format")) or source_fmt
    if mfmt != source_fmt:
        # manifest 与文件对不上：按文件真实格式判断
        mfmt = source_fmt
    if mfmt != fmt:
        return True, 0
    if audio.DEFAULT_BITRATE.get(fmt, 0) == 0:
        return False, 0
    current = 0
    if isinstance(manifest, dict):
        try:
            current = int(manifest.get("bitrate") or 0)
        except (TypeError, ValueError):
            current = 0
        if _normalize_fmt_or_none(manifest.get("format")) not in (None, fmt):
            current = 0
    if current <= 0:
        current = _estimated_bitrate(source, manifest)
    target = int(bitrate or audio.DEFAULT_BITRATE.get(fmt, 0) or 0)
    if target <= 0:
        return False, current
    # 已经比目标更省（或一样）：不往上转，直接跳过。
    return current > int(target * 1.02), current


def _process_chunk(
    chapters: Path,
    stem: str,
    files: dict[str, Path],
    fmt: str,
    target_ext: str,
    bitrate: int,
    dry_run: bool,
    keep_wav: bool,
) -> dict:
    """处理单块；返回统计。不同块之间没有共享状态，可并发执行。"""
    try:
        chapter = int(stem.split("-", 1)[0])
    except (TypeError, ValueError):
        return {}
    manifest_fp = _manifest_path(chapters, stem)
    manifest = _read_json(manifest_fp)
    source = _source_for_manifest(files, manifest)
    target_path = chapters / f"{stem}.{target_ext}"
    need, _current_rate = _needs_conversion(source, manifest, fmt, bitrate)
    keep = {source, target_path} if not need else {target_path}
    extras = _extras_to_remove(files, keep, keep_wav)

    if not need:
        if not extras:
            return {}
        size = sum(_size(p) for p in extras)
        if not dry_run:
            for path in extras:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        return {
            "chapter": chapter,
            "converted": 0,
            "skipped": 1,
            "before": size,
            "after": 0,
            "changed": not dry_run,
        }

    source_size = _size(source)
    chunk_before = sum(_size(p) for p in files.values())
    duration_ms = 0
    if isinstance(manifest, dict):
        try:
            duration_ms = int(manifest.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration_ms = 0

    if dry_run:
        return {
            "chapter": chapter,
            "converted": 1,
            "skipped": 0,
            "before": chunk_before,
            "after": _estimate_target_bytes(fmt, bitrate, duration_ms, source_size),
            "changed": False,
        }

    tmp = _rename_temp(target_path)
    tmp.unlink(missing_ok=True)
    try:
        audio.transcode_file(source, tmp, fmt, bitrate)
        if not tmp.is_file() or tmp.stat().st_size <= 0:
            raise RuntimeError("转码输出为空")
        src_sec = duration_ms / 1000.0 if duration_ms > 0 else _duration(source)
        dst_sec = _duration(tmp)
        if src_sec > 0 and (dst_sec < 0 or abs(dst_sec - src_sec) > _TOLERANCE_SEC):
            raise RuntimeError(f"时长对不上（{src_sec:.2f}s → {dst_sec:.2f}s）")
        os.replace(tmp, target_path)
        cleanup = _extras_to_remove(files, {target_path}, keep_wav)
        for path in cleanup:
            if path == target_path:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001  单块失败不能中断整本书
        tmp.unlink(missing_ok=True)
        print(f"    ! {target_path.name} 转换失败，保留原文件：{exc}")
        return {
            "chapter": chapter,
            "converted": 0,
            "skipped": 0,
            "before": chunk_before,
            "after": chunk_before,
            "changed": False,
        }

    size_after = target_path.stat().st_size
    _write_manifest(manifest_fp, fmt, target_ext, bitrate, size_after)
    return {
        "chapter": chapter,
        "converted": 1,
        "skipped": 0,
        "before": chunk_before,
        "after": size_after,
        "changed": True,
    }


def compact_chapters(
    chapters: Path,
    fmt: str,
    bitrate: int,
    dry_run: bool,
    keep_wav: bool,
    progress: ProgressFn = None,
    workers: int = 0,
) -> tuple[int, int, int, int]:
    """返回 (处理块数, 跳过/清理块数, 转换前字节, 转换后字节)。"""
    fmt = audio.normalize_format(fmt)
    target_ext = audio.FORMAT_EXT[fmt]
    default_rate = int(audio.DEFAULT_BITRATE.get(fmt, 0) or 0)
    bitrate = 0 if default_rate == 0 else int(bitrate or default_rate)
    if not chapters.is_dir():
        return 0, 0, 0, 0

    converted = skipped = 0
    before = after = 0
    touched_chapters: set[int] = set()
    groups = _audio_files_by_stem(chapters)
    items = sorted(groups.items())
    total = len(items)
    started = time.perf_counter()
    workers = max(1, int(workers or 1))
    # dry-run 只读 manifest，不值得开线程；有损压缩/解码交给 ffmpeg 子进程，线程并发即可。
    if dry_run:
        workers = 1

    def consume(done: int, result: dict | None) -> None:
        nonlocal converted, skipped, before, after
        if result:
            converted += int(result.get("converted") or 0)
            skipped += int(result.get("skipped") or 0)
            before += int(result.get("before") or 0)
            after += int(result.get("after") or 0)
            if result.get("changed"):
                touched_chapters.add(int(result["chapter"]))
        if progress and (done % 100 == 0 or done == total):
            progress(_progress_payload(
                chapters, done, total, converted, skipped, before, after, started
            ))

    if workers <= 1:
        for done, (stem, files) in enumerate(items, start=1):
            result = _process_chunk(
                chapters, stem, files, fmt, target_ext, bitrate, dry_run, keep_wav
            )
            consume(done, result)
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="compact") as pool:
            futures = {
                pool.submit(
                    _process_chunk,
                    chapters, stem, files, fmt, target_ext, bitrate, dry_run, keep_wav,
                ): stem
                for stem, files in items
            }
            for done, future in enumerate(as_completed(futures), start=1):
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    print(f"    ! {futures[future]} 处理失败：{exc}")
                    result = None
                consume(done, result)

    if not dry_run:
        # 全部 summary 都校对一遍（只写有变化的）：之前中途被 Ctrl+C 打断时
        # 可能已经有块换成新码率、但 summary 还停在中途前的字节数。
        for summary_fp in sorted(chapters.glob("*.json")):
            if not re.fullmatch(r"\d{6}\.json", summary_fp.name):
                continue
            try:
                _rewrite_summary(chapters, int(summary_fp.stem))
            except (OSError, ValueError):
                continue
    return converted, skipped, before, after


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _progress_payload(
    chapters: Path,
    done: int,
    total: int,
    converted: int,
    skipped: int,
    before: int,
    after: int,
    started: float,
) -> dict:
    return {
        "kind": "chapters",
        "chapters_dir": str(chapters),
        "done": done,
        "total": total,
        "converted": converted,
        "skipped": skipped,
        "bytes_before": before,
        "bytes_after": after,
        "elapsed_sec": round(time.perf_counter() - started, 1),
    }


def compact_book(
    directory: Path,
    fmt: str,
    bitrate: int,
    dry_run: bool,
    keep_wav: bool,
    progress: ProgressFn = None,
    workers: int = 0,
) -> tuple[int, int, int, int]:
    total = [0, 0, 0, 0]
    changed = False
    for chapters in chapter_dirs(directory):
        result = compact_chapters(
            chapters, fmt, bitrate, dry_run, keep_wav, progress=progress, workers=workers
        )
        for index in range(4):
            total[index] += result[index]
        if (result[0] or result[1]) and not dry_run:
            changed = True
    if changed:
        for chapters in chapter_dirs(directory):
            _bump_variant_revision(chapters, directory)
    return total[0], total[1], total[2], total[3]


def compact_books(
    directories: Iterable[Path],
    fmt: str,
    bitrate: int,
    dry_run: bool,
    keep_wav: bool,
    progress: ProgressFn = None,
    workers: int = 0,
) -> tuple[int, int, int, int]:
    total = [0, 0, 0, 0]
    for directory in directories:
        result = compact_book(
            directory, fmt, bitrate, dry_run, keep_wav, progress=progress, workers=workers
        )
        for index in range(4):
            total[index] += result[index]
    return total[0], total[1], total[2], total[3]


# --------------------------------------------------------------------------- #
# 统计 / 清理
# --------------------------------------------------------------------------- #
def scan_audio(directories: Iterable[Path]) -> dict:
    """统计存量音频：按格式/文件数/字节，用于页面显示和压缩预览。"""
    formats: dict[str, dict] = {}
    total_bytes = total_files = 0
    books: list[dict] = []
    for directory in directories:
        book_bytes = book_files = 0
        variants: list[dict] = []
        for chapters in chapter_dirs(directory):
            group = _audio_files_by_stem(chapters)
            v_bytes = 0
            v_files = 0
            for files in group.values():
                for ext, path in files.items():
                    size = _size(path)
                    fmt = _fmt_for_ext(ext) or ext
                    row = formats.setdefault(fmt, {"format": fmt, "files": 0, "bytes": 0})
                    row["files"] += 1
                    row["bytes"] += size
                    v_files += 1
                    v_bytes += size
            book_files += v_files
            book_bytes += v_bytes
            if v_files:
                variants.append(
                    {
                        "dir": str(chapters.parent),
                        "variant_id": chapters.parent.name if chapters.parent.parent.name == "voices" else "",
                        "files": v_files,
                        "bytes": v_bytes,
                    }
                )
        total_files += book_files
        total_bytes += book_bytes
        if book_files:
            books.append(
                {
                    "dir": str(directory),
                    "name": directory.name,
                    "files": book_files,
                    "bytes": book_bytes,
                    "variants": variants,
                }
            )
    return {
        "files": total_files,
        "bytes": total_bytes,
        "formats": sorted(formats.values(), key=lambda r: r["bytes"], reverse=True),
        "books": books,
    }


def preview(
    directories: Iterable[Path],
    fmt: str,
    bitrate: int,
) -> dict:
    dirs = list(directories)
    inventory = scan_audio(dirs)
    converted, skipped, before, after = compact_books(
        dirs, fmt, bitrate, dry_run=True, keep_wav=False
    )
    saved = max(0, before - after)
    return {
        "inventory": inventory,
        "target": audio.resolve_profile(fmt, bitrate),
        "would_convert": converted,
        "would_clean": skipped,
        "bytes_before": before,
        "bytes_after": after,
        "bytes_saved": saved,
        "bytes_after_total": max(0, int(inventory["bytes"]) - saved),
    }


def _cleanup_temps(chapters: Path, dry_run: bool) -> tuple[int, int]:
    """清理崩溃留下的 `.tmp.<ext>` 文件与空临时目录。"""
    files = 0
    bytes_removed = 0
    try:
        children = list(chapters.iterdir())
    except OSError:
        return 0, 0
    for path in children:
        try:
            if path.is_file():
                name = path.name
                if name.endswith(".tmp.json") or re.search(r"\.tmp\.(ogg|opus|wav|m4a|mp3|flac)$", name):
                    bytes_removed += path.stat().st_size
                    files += 1
                    if not dry_run:
                        path.unlink(missing_ok=True)
            elif path.is_dir() and re.match(r"^(tmp|tmp[a-z0-9]+)$", path.name):
                # 只删空目录，避免误删正在使用的临时文件
                if not any(path.iterdir()):
                    if not dry_run:
                        path.rmdir()
        except OSError:
            continue
    return files, bytes_removed


def clean_temps(directories: Iterable[Path], dry_run: bool = False) -> dict:
    files = 0
    bytes_removed = 0
    for _, chapters in iter_chapter_dirs(directories):
        f, b = _cleanup_temps(chapters, dry_run)
        files += f
        bytes_removed += b
    return {"files": files, "bytes": bytes_removed}


def purge_synth_cache(dry_run: bool) -> dict:
    """清空可再生的合成缓存与按需转码缓存。"""
    removed: list[dict] = []
    total_files = total_bytes = 0
    for name, cache in (
        ("audio_cache", paths.audio_cache_dir()),
        ("tts_cache", paths.tts_cache_dir()),
        ("voice_prompts", paths.cache_dir() / "voice-prompts"),
        ("reader_transcode", paths.cache_dir() / "reader_transcode"),
    ):
        if not cache.is_dir():
            continue
        count = size = 0
        for path in cache.rglob("*"):
            try:
                if path.is_file():
                    count += 1
                    size += path.stat().st_size
            except OSError:
                continue
        total_files += count
        total_bytes += size
        if not dry_run:
            shutil.rmtree(cache, ignore_errors=True)
        removed.append({"name": name, "path": str(cache), "files": count, "bytes": size})
    return {"files": total_files, "bytes": total_bytes, "removed": removed}


# --------------------------------------------------------------------------- #
# 后台压缩任务（页面「一键压缩历史数据」用）
# --------------------------------------------------------------------------- #
_JOB_LOCK = threading.RLock()
_JOB: dict | None = None


def compact_job_state() -> dict | None:
    with _JOB_LOCK:
        if _JOB is None:
            return None
        out = {k: v for k, v in _JOB.items() if k not in {"thread"}}
        started = out.get("started_at_ts")
        if out.get("status") == "running" and started:
            out["elapsed_sec"] = round(time.time() - float(started), 1)
        return out


def _update_job(**updates) -> None:
    with _JOB_LOCK:
        if _JOB is not None:
            _JOB.update(updates)


def start_compact_job(
    directories: Iterable[Path],
    fmt: str,
    bitrate: int,
    *,
    keep_wav: bool = False,
    clean_temp: bool = True,
    purge_cache: bool = False,
    workers: int = min(4, os.cpu_count() or 1),
) -> dict:
    """启动后台压缩任务；同一时刻只允许一个，返回任务快照。"""
    global _JOB
    dirs = list(directories)
    with _JOB_LOCK:
        if _JOB is not None and _JOB.get("status") == "running":
            return compact_job_state() or {}
        _JOB = {
            "status": "running",
            "target": audio.resolve_profile(fmt, bitrate),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            "started_at_ts": time.time(),
            "finished_at": "",
            "books": len(dirs),
            "current": "",
            "converted": 0,
            "skipped": 0,
            "bytes_before": 0,
            "bytes_after": 0,
            "message": "",
            "cleaned_temp": {},
            "purged_cache": {},
        }

    def run() -> None:
        from . import library  # noqa: PLC0415  避免服务层循环导入

        acquired = library.try_acquire_generation_slot()
        if not acquired:
            _update_job(
                status="error",
                message="正在合成朗读数据，先停止/等待生成任务完成再压缩",
                finished_at=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            )
            return
        try:
            if clean_temp:
                _update_job(cleaned_temp=clean_temps(dirs, dry_run=False))
            total = [0, 0, 0, 0]
            for directory in dirs:
                _update_job(current=str(directory))
                base = list(total)

                def on_progress(p: dict, base=base) -> None:
                    _update_job(
                        current=str(p.get("chapters_dir") or directory),
                        converted=base[0] + int(p.get("converted") or 0),
                        skipped=base[1] + int(p.get("skipped") or 0),
                        bytes_before=base[2] + int(p.get("bytes_before") or 0),
                        bytes_after=base[3] + int(p.get("bytes_after") or 0),
                    )

                result = compact_book(
                    directory,
                    fmt,
                    bitrate,
                    False,
                    keep_wav,
                    progress=on_progress,
                    workers=workers,
                )
                for index in range(4):
                    total[index] += result[index]
                _update_job(
                    converted=total[0],
                    skipped=total[1],
                    bytes_before=total[2],
                    bytes_after=total[3],
                )
            if purge_cache:
                _update_job(purged_cache=purge_synth_cache(False))
            _update_job(
                status="done",
                current="",
                converted=total[0],
                skipped=total[1],
                bytes_before=total[2],
                bytes_after=total[3],
                message=f"完成：转换 {total[0]} 块，清理 {total[1]} 块",
                finished_at=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            )
        except Exception as exc:  # noqa: BLE001
            _update_job(
                status="error",
                message=f"{type(exc).__name__}: {exc}"[:500],
                finished_at=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            )
        finally:
            library.release_generation_slot()

    thread = threading.Thread(target=run, name="reader-compact", daemon=True)
    thread.start()
    return compact_job_state() or {}
