"""Conservative book-manifest pins for central pool maintenance.

Read only the existing corpus chunk JSON. Older reader manifests may omit the
owner/generation or carry an incomplete refs row set; their actual recipe still
supports playback. They must be protected independently of the SQL refs index.
The authority/worker maintenance gates must be held during a destructive plan.
No book body, PCM, compressed audio or unrelated filesystem content is read.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import threading

_CHUNK = re.compile(r"(?:c)?\d+-\d+\.json\Z", re.I)
_ASSET = re.compile(r"[0-9a-f]{64}\Z")
_MAX_JSON = 16 * 1024**2
_MAX_FILES = 200_000
_MAX_DIRS = 100_000
_MAX_CACHED_FILES = 50_000
_MAX_CACHED_IDS = 500_000
_CACHE = OrderedDict()
_CACHE_IDS = 0
_LOCK = threading.RLock()


def _stamp(path):
    try:
        s = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
        raise ValueError("语料索引包含链接或重解析路径，无法安全核验")
    return (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _track(path, tracked, *, directory=None):
    s = _stamp(path)
    if s is not None:
        if directory is True and not stat.S_ISDIR(s[2]):
            raise ValueError("语料目录不是普通目录")
        if directory is False and not stat.S_ISREG(s[2]):
            raise ValueError("语料索引不是普通文件")
    if path in tracked and tracked[path] != s:
        raise RuntimeError("语料索引扫描期间发生变化，请重新刷新")
    tracked[path] = s
    return s


def _absolute(path):
    # The caller supplies application-owned configured roots. Reject links
    # rather than silently following a registered path to an unrelated tree.
    p = Path(os.path.abspath(os.path.expanduser(os.fspath(path))))
    for q in (p, *p.parents):
        _stamp(q)
    if p == Path(p.anchor):
        raise ValueError("不能将整个磁盘作为语料索引目录")
    return p


def _json_file(path, tracked, *, missing=False, known_stamp=None):
    s = known_stamp if known_stamp is not None else _track(path, tracked, directory=False)
    if s is None:
        if missing:
            return None
        raise RuntimeError("语料索引文件在扫描期间消失")
    if not 0 < s[3] <= _MAX_JSON:
        raise ValueError("语料索引文件尺寸超限或为空")
    with open(path, "rb") as f:
        data = f.read(_MAX_JSON + 1)
    if len(data) != s[3] or len(data) > _MAX_JSON or _stamp(path) != s:
        raise RuntimeError("语料索引文件在读取期间变化")
    try:
        doc = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("存在无法解析的语料清单，保留所有候选资产") from exc
    if not isinstance(doc, dict):
        raise ValueError("语料清单格式无法核验")
    return doc


def _ids(doc):
    kind = doc.get("storage_kind")
    possible = [doc.get(key) for key in ("pool", "recipe", "asset_recipe")
                if key in doc and doc.get(key) is not None]
    if kind not in {"pool_manifest_v1", "asset_pool"} and not possible:
        return b""
    # Even a legacy/mislabelled pool recipe may be playable: protect its asset
    # IDs instead of inferring ownership from a missing owner or a wrong label.
    if not possible:
        raise ValueError("共享语料清单缺少配方，保留所有候选资产")
    result = []
    for recipe in possible:
        if not isinstance(recipe, dict) or not isinstance(recipe.get("parts"), list) or not recipe["parts"]:
            raise ValueError("共享语料配方不完整，保留所有候选资产")
        for part in recipe["parts"]:
            a = part.get("asset_id") if isinstance(part, dict) else None
            if not isinstance(a, str) or not _ASSET.fullmatch(a):
                raise ValueError("共享语料资产标识无法核验")
            result.append(bytes.fromhex(a))
    return b"".join(dict.fromkeys(result))


def _path_key(path):
    # Fixed-size path digest keeps tens of thousands of Path objects and
    # their many duplicated components out of the resident cache.
    return hashlib.sha256(os.fsencode(os.path.normcase(os.fspath(path)))).digest()


def _stamp_key(value):
    return hashlib.sha256(repr(value).encode("ascii")).digest()


def _project(path, tracked, fresh):
    global _CACHE_IDS
    s = _track(path, tracked, directory=False)
    if s is None:
        raise RuntimeError("语料清单在扫描期间消失")
    key = _path_key(path)
    signature = _stamp_key(s)
    with _LOCK:
        old = _CACHE.get(key)
        if not fresh and old is not None and old[0] == signature:
            _CACHE.move_to_end(key)
            return old[1]
    ids = _ids(_json_file(path, tracked, known_stamp=s))
    with _LOCK:
        old = _CACHE.pop(key, None)
        if old is not None:
            _CACHE_IDS -= len(old[1]) // 32
        if len(ids) // 32 <= _MAX_CACHED_IDS:
            _CACHE[key] = (signature, ids)
            _CACHE_IDS += len(ids) // 32
        while len(_CACHE) > _MAX_CACHED_FILES or _CACHE_IDS > _MAX_CACHED_IDS:
            _, (_, out) = _CACHE.popitem(last=False)
            _CACHE_IDS -= len(out) // 32
    return ids


def _add_dir(roots, path, tracked, *, relative_to=None, registered=False):
    if not isinstance(path, (str, os.PathLike)) or not str(path).strip():
        raise ValueError("书籍语料目录登记无效")
    p = Path(os.path.expanduser(os.fspath(path)))
    if not p.is_absolute():
        if relative_to is None:
            raise ValueError("书籍语料目录未明确")
        p = relative_to / p
    p = _absolute(p)
    if _track(p, tracked, directory=True) is not None:
        if registered and not any(p == base or p.is_relative_to(base) for base in roots):
            # External directories are allowed only as the exact registered
            # corpus, not arbitrary ancestors or a broad user directory.
            if not (p.name.endswith(".readaloud") or re.fullmatch(r"bk_[0-9a-f]{32}", p.name)
                    or (p / "index.json").is_file() or (p / "voices").is_dir()):
                raise ValueError("外部登记目录无法证明为语料目录")
            if any(base.is_relative_to(p) for base in roots):
                raise ValueError("外部登记指向其他语料目录祖先")
        roots.add(p)


def _read_registries(root, reader, tracked):
    readaloud = root.parent
    synth = readaloud.parent
    roots = set()
    _add_dir(roots, readaloud, tracked)
    _add_dir(roots, reader / "readaloud", tracked)
    index = _json_file(readaloud / "books.json", tracked, missing=True)
    if index is not None:
        rows = index.get("books")
        if not isinstance(rows, dict):
            raise ValueError("TTS 书籍登记无效")
        for row in rows.values():
            if not isinstance(row, dict):
                raise ValueError("TTS 书籍登记无效")
            _add_dir(roots, row.get("dir"), tracked, relative_to=readaloud, registered=True)
    library = _json_file(reader / "library.json", tracked, missing=True)
    if library is not None:
        for kind in ("books", "legacy_audio_views"):
            rows = library.get(kind, [])
            if not isinstance(rows, list):
                raise ValueError("阅读库索引无效")
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("阅读库索引无效")
                prior = row.get("previous_audio_dirs") or []
                if not isinstance(prior, list):
                    raise ValueError("旧语料目录索引无效")
                for path in [row.get("audio_dir"), *prior]:
                    if path:
                        _add_dir(roots, path, tracked, relative_to=reader, registered=True)
    # A standalone TTS book stores its derivative folder next to the novel;
    # discover these explicitly configured shelf roots, never read their text.
    novels = {synth / "novels"}
    for raw in re.split(r"[;\n]", os.getenv("NOVEL_TTS_NOVELS_DIR", "")):
        if raw.strip():
            novels.add(_absolute(raw.strip()))
    # Check crash-left whole-book deletion stages at the Reader root. The
    # stage may contain renamed metadata; its ownership cannot be guessed.
    if _track(reader, tracked, directory=True) is not None:
        with os.scandir(reader) as entries:
            if any(e.name.startswith(".book-audio-delete-") for e in entries):
                raise RuntimeError("存在待核验的阅读语料清理暂存，保留原始资产")
    return roots, novels


def _manifest_paths(root, reader, tracked):
    roots, novels = _read_registries(root, reader, tracked)
    # Ignore only definitely irrelevant application-owned directories. Other
    # nested historical folders still hold legitimate recipe files.
    skip = {root, root.parent / "live-pending", root.parent / "retirement-journal"}
    dirs_seen = set()
    files = set()
    stack = [(p, True) for p in roots] + [(p, p.name.endswith(".readaloud")) for p in novels]
    # Walk the named corpus areas, with non-corpus shelf parents used solely
    # to discover *.readaloud directories. No symlink/junction traversal.
    while stack:
        p, corpus = stack.pop()
        p = Path(p)
        if p in skip or (p, corpus) in dirs_seen:
            continue
        dirs_seen.add((p, corpus))
        if len(dirs_seen) > _MAX_DIRS:
            raise ValueError("语料目录数量超限，不能确认完整索引")
        if _track(p, tracked, directory=True) is None:
            continue
        with os.scandir(p) as entries:
            for e in entries:
                q = p / e.name
                if q in skip:
                    continue
                if e.name.startswith((".historical-delete-", ".book-audio-delete-")):
                    raise RuntimeError("存在待核验的历史语料清理暂存")
                if e.is_symlink() or getattr(e, "is_junction", lambda: False)():
                    # In a corpus subtree an unknown link may hide a recipe.
                    # In a shelf root it may hide a *.readaloud directory.
                    if corpus or e.is_dir(follow_symlinks=True) or e.name.endswith(".readaloud"):
                        raise ValueError("语料索引目录包含链接，无法完整核验")
                    continue
                if e.is_dir(follow_symlinks=False):
                    if e.name in {"cache", ".cache", "__pycache__", "models", "partial", "tmp"}:
                        continue
                    stack.append((q, corpus or e.name.endswith(".readaloud")))
                elif corpus and _CHUNK.fullmatch(e.name):
                    files.add(q)
                    if len(files) > _MAX_FILES:
                        raise ValueError("语料清单数量超限，不能确认完整索引")
    # Historical part index may reference an archived or external exact
    # manifest outside the current registered directories. It is an index,
    # not an authority to open arbitrary files; use only known chunk names.
    pi = root.parent.parent / "cache" / "reader-sentence-parts.sqlite3"
    if _track(pi, tracked, directory=False) is not None:
        _track(Path(str(pi) + "-wal"), tracked, directory=False)
        with closing(sqlite3.connect(pi.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            for (raw,) in db.execute("SELECT path FROM manifests"):
                if not isinstance(raw, str) or not raw.strip():
                    raise ValueError("历史语料索引路径不可核验")
                if not Path(raw).is_absolute():
                    raise ValueError("历史索引缺少绝对路径")
                p = _absolute(raw)
                if not (any(p.is_relative_to(base) for base in roots) or any(q.name.endswith(".readaloud") or re.fullmatch(r"bk_[a-f0-9]{32}", q.name) or q.name == "reuse-history" for q in p.parents)):
                    raise ValueError("历史索引目录不属于已知语料范围")
                if not _CHUNK.fullmatch(p.name):
                    raise ValueError("历史语料索引不是预期块清单")
                if _track(p, tracked, directory=False) is not None:
                    files.add(p)
                    if len(files) > _MAX_FILES:
                        raise ValueError("语料清单数量超限")
    return files


def _reader_root(root, explicit):
    if explicit is not None:
        return _absolute(explicit)
    authority = os.getenv("EBOOK_DATA_DIR")
    if authority:
        return _absolute(Path(os.path.expanduser(authority)) / "reader")
    synth = root.parent.parent
    # LocalSpeech's default directory is <EBOOK_DATA_DIR>/synthesis. A
    # custom worker root without authority path cannot establish which
    # Reader catalog to protect. Fail closed instead of guessing.
    if os.getenv("EBOOK_TTS_DATA_DIR") or synth.name.casefold() != "synthesis":
        raise ValueError("自定义合成目录需要明确 EBOOK_DATA_DIR 才能核验阅读库")
    return _absolute(synth.parent / "reader")


def collect(root: Path, candidate_ids=None, *, reader_root=None, fresh=False, parallel=False, allowed=None) -> set[str]:
    """Get exact recipe asset pins; absence is meaningful only on success.

    candidate_ids limits the returned set, not the completeness of traversal.
    Every call re-enumerates all authorized corpus paths and verifies the
    registry, directories, and exact file identity/size/mtime before returning.
    Unchanged projections are cached in bounded memory; fresh=True re-parses
    every chunk for a destructive confirmation. parallel=True is for a caller
    that has established the maintenance/idle gate; ordinary background
    refresh defaults to one reader and may provide an allowed callback to
    defer work at bounded batch boundaries. No SQL row or audio is changed.
    """
    def check_allowed():
        if allowed is not None and not allowed():
            raise RuntimeError("合成或同步正在处理，语料清单扫描已暂缓")
    check_allowed()
    root = _absolute(root)
    if root.name != "asset-pool" or root.parent.name != "readaloud":
        raise ValueError("共享语料目录结构无法核验")
    reader = _reader_root(root, reader_root)
    tracked = {}
    files = _manifest_paths(root, reader, tracked)
    candidates = None
    if candidate_ids is not None:
        try:
            supplied = set(candidate_ids)
            if not all(isinstance(a, str) and _ASSET.fullmatch(a) for a in supplied):
                raise ValueError("候选资产标识无法核验")
            candidates = {bytes.fromhex(a) for a in supplied}
        except (ValueError, TypeError) as exc:
            raise ValueError("候选资产标识无效") from exc
        # Invalid IDs cannot be proven against a legacy manifest. A caller
        # should retain them rather than claim they are unindexed.
        if len(candidates) != len(supplied):
            raise ValueError("候选资产标识无法核验")
    protected = set()
    def add(ids):
        parts = (ids[i:i+32] for i in range(0, len(ids), 32))
        if candidates is None:
            protected.update(parts)
        else:
            protected.update(a for a in parts if a in candidates)
    ordered = sorted(files)
    with _LOCK:
        cold = not any(_path_key(path) in _CACHE for path in ordered)
    if parallel and (fresh or cold) and len(ordered) >= 128:
        # Bounded parallel I/O for cold many-small-file scans. No unbounded
        # futures, no extra parse on warm hits, and at most four reads at once.
        # Each worker tracks a distinct path; the cache has its own lock.
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="manifest-pin") as executor:
            for start in range(0, len(ordered), 128):
                check_allowed()
                for ids in executor.map(lambda path: _project(path, tracked, fresh),
                                        ordered[start:start+128]):
                    add(ids)
    else:
        for i, path in enumerate(ordered):
            if i % 128 == 0:
                check_allowed()
            add(_project(path, tracked, fresh))
    # Re-check all path identities, including currently absent registered
    # directories, to catch files/roots that changed after enumeration.
    # App writers use atomic manifest replacement under the maintenance gate.
    check_allowed()
    if any(_stamp(path) != s for path, s in tracked.items()):
        raise RuntimeError("语料索引在扫描期间发生变化，请重新刷新")
    return {a.hex() for a in protected}


def cache_info() -> dict:
    """Aggregate projection budget (not the process total RSS)."""
    with _LOCK:
        return {"files": len(_CACHE), "asset_ids": _CACHE_IDS, "packed_id_bytes": _CACHE_IDS * 32,
                "cache_object_bytes": sys.getsizeof(_CACHE) + sum(sys.getsizeof(key) + sys.getsizeof(value)
                    + sys.getsizeof(value[0]) + sys.getsizeof(value[1]) for key, value in _CACHE.items())}
