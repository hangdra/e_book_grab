"""本机共享目录。只从各库登记的 ID 解析正文，列目录不触发导入。"""
import json
import logging
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path

from .errors import ApiError
from reader_app.server import ApiError as ReaderError


def _reader_entries(server, canonical=None):
    shelf=server.library
    if canonical is None:
        canonical={r["work_id"]:r for r in server.service.canonical_list()}
    with shelf.lock:
        books=json.loads(shelf.books_file.read_text("utf8")).get("books",[])
    for row in books:
        ref=row.get("canonical_ref") or row.get("work_id")
        current=canonical.get(ref)
        if current:
            if current.get("complete"):
                path=shelf.resolve_user_path(row.get("book_path")) or shelf.books_dir/(str(row["id"])+".txt")
                yield row,path,(current.get("size"),current.get("revision_ns"))
            continue
        # Only an old unbound catalogue may need the reader's migration path.
        try:
            current_row=shelf.get_book_raw(row["id"])
        except ReaderError:
            continue
        ref=current_row.get("canonical_ref") or current_row.get("work_id")
        current=canonical.get(ref)
        if current and current.get("complete"):
            path=shelf.resolve_user_path(current_row.get("book_path")) or shelf.books_dir/(str(current_row["id"])+".txt")
            yield current_row,path,(current.get("size"),current.get("revision_ns"))


def _local_catalog(server):
    for row in server.service.db.list_books():
        if row.get("crawled_chapters"):
            yield "clean:" + row["id"], row["title"], None
    for row, path, _sig in _reader_entries(server):
        yield "reader:" + row["id"], row["name"], path


def catalog(server):
    yield from _local_catalog(server)
    root = server.local_speech.directory.resolve()
    index = root / "readaloud/books.json"
    if not index.is_file():
        return
    seen = set()
    for key, row in json.loads(index.read_text("utf8")).get("books", {}).items():
        path = (index.parent / row.get("dir", "") / "book.json").resolve()
        if path.is_relative_to(root) and path.is_file() and path not in seen:
            seen.add(path)
            yield "tts:" + key, row.get("name") or key, path


def _origin_entries(server):
    shelf=server.library
    canonical={row["work_id"]:row for row in server.service.canonical_list()}
    reader_entries=list(_reader_entries(server,canonical))
    for row,path,sig in reader_entries:
        try:
            row=shelf.get_book_raw(row["id"])
        except ReaderError:
            continue
        ref=row.get("canonical_ref") or row.get("work_id")
        current=canonical.get(ref)
        if current and current.get("complete"):
            yield "reader:"+row["id"],path,["canonical",ref,current["revision"]],current["book_md5"]
    for work,current in canonical.items():
        if current.get("complete"):
            yield "clean:"+work,None,["canonical",work,current["revision"]],current["book_md5"]


def _save_origins(path, entries):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False), "utf8")
        tmp.replace(path)
    except OSError:
        logging.getLogger(__name__).warning("无法保存书籍来源缓存", exc_info=True)


def _scan_origins(server, publish):
    from reader_app import bookid
    target = server.local_speech.directory / "cache" / "local-origins-v1.json"
    try:
        cache = json.loads(target.read_text("utf8"))
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    current, origins, pending = {}, {}, []

    def record(key, signature, digest):
        current[key] = [signature, digest]
        label = "本机阅读库" if key.startswith("reader:") else "本机清洗书库"
        origins.setdefault(digest, set()).add(label)

    for key, path, revision, digest in _origin_entries(server):
        signature = [bookid.MD5_VERSION, bookid.SPLITTER_VERSION, revision]
        old = cache.get(key)
        if (not digest and isinstance(old, list) and len(old) == 2
                and old[0] == signature and isinstance(old[1], str)):
            digest = old[1]
        if digest:
            record(key, signature, digest)
        else:
            pending.append((key, path, signature))

    def snapshot(remaining):
        publish({"origins": {k: sorted(v) for k, v in origins.items()},
                 "book_md5s": {key: value[1] for key, value in current.items()},
                 "remaining": remaining})

    last = time.monotonic()
    if pending:
        snapshot(len(pending))
    # Complete canonical summaries already include the digest. No old TXT or
    # a second parse of the full novel is performed during origin polling.
    if current != cache:
        _save_origins(target, current)
    snapshot(0)


def origins_progress(server, poll=False):
    def publish(state):
        with server.origins_lock:
            server.origins_progress = state

    def run():
        try:
            _scan_origins(server, publish)
        except Exception:
            logging.getLogger(__name__).exception("书籍来源核对失败")
            publish({"origins": {}, "book_md5s": {}, "remaining": 0, "failed": True})

    with server.origins_lock:
        state = server.origins_progress
        if state is not None and (poll or state["remaining"]):
            return state
        server.origins_progress = {"origins": {}, "book_md5s": {}, "remaining": -1}
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
    worker.join(timeout=0.1)
    return server.origins_progress


def local_origins(server):
    state = origins_progress(server)
    while state["remaining"]:
        time.sleep(0.05)
        state = origins_progress(server, poll=True)
    return state["origins"]


@lru_cache(maxsize=256)
def _tts_catalog_metadata(path, size, mtime_ns):
    """Actual registered TTS content fingerprint, not the index/alias ID."""
    from reader_app import bookid
    meta = json.loads(path.read_text("utf8"))
    digest = str(meta.get("md5") or meta.get("book_md5") or "").lower()
    registration=dict(book_id=meta.get("content_id") or meta.get("id"),book_md5=digest,
        canonical_ref=meta.get("canonical_ref"),canonical_revision=meta.get("canonical_revision"),
        id_version=meta.get("id_version"),retired=bool(meta.get("retired")))
    if len(digest) == 32 and all(c in "0123456789abcdef" for c in digest):
        return digest,bool(meta.get("retired")),meta.get("canonical_ref") or meta.get("work_id"),registration
    chapters = meta.get("chapters") or {}
    if not chapters:
        return "",bool(meta.get("retired")),meta.get("canonical_ref") or meta.get("work_id"),registration
    digest=bookid.book_md5_from_chapter_texts([
        "\n".join(str(value or "").strip() for value in chapters[key].get("sentences", []))
        for key in sorted(chapters, key=int)
    ])
    registration["book_md5"]=digest
    return digest,bool(meta.get("retired")),meta.get("canonical_ref") or meta.get("work_id"),registration


@lru_cache(maxsize=128)
def _tts_ordered_identity_proof(path, size, mtime_ns):
    """Compact, file-revision-keyed evidence; never retain prose in the cache."""
    import hashlib
    meta = json.loads(path.read_text("utf8"))
    if meta.get("retired"):
        return None
    def md5(value):
        value = str(value or "").lower()
        return value if len(value) == 32 and all(c in "0123456789abcdef" for c in value) else ""
    digest = md5(meta.get("md5") or meta.get("book_md5"))
    file_digest, text_digest = md5(meta.get("file_md5")), md5(meta.get("text_md5"))
    chapters = meta.get("chapters")
    if not digest or not file_digest or not text_digest or not isinstance(chapters, dict) or not chapters:
        return None
    checksum = hashlib.sha256()
    actual_md5 = hashlib.md5()
    count = 0
    for i, key in enumerate(sorted(chapters, key=int)):
        chapter = chapters[key]
        if str(i) != str(key) or not isinstance(chapter, dict) or chapter.get("index") != i:
            return None
        title, sentences = chapter.get("title"), chapter.get("sentences")
        if not isinstance(title, str) or not isinstance(sentences, list) or not all(isinstance(sentence, str) for sentence in sentences):
            return None
        # Preserve chapter order, exact titles, sentence boundaries and every character.
        raw = json.dumps([i, title, sentences], ensure_ascii=False, separators=(",", ":")).encode("utf8")
        checksum.update(len(raw).to_bytes(8, "big")); checksum.update(raw)
        if i:actual_md5.update(b"\n\n")
        actual_md5.update("\n".join(sentence.strip() for sentence in sentences).encode("utf8"))
        count += len(sentences)
    if not count or actual_md5.hexdigest()!=digest:
        return None
    return {"id": meta.get("id"), "content_id": meta.get("content_id"), "id_version": meta.get("id_version"),
            "contract": meta.get("book_id_contract"), "md5_version": meta.get("md5_version"),
            "canonical_ref": meta.get("canonical_ref") or meta.get("work_id"), "revision": meta.get("canonical_revision"),
            "md5": digest, "file_md5": file_digest, "text_md5": text_digest,
            "geometry": checksum.hexdigest(), "chapters": len(chapters), "sentences": count}


def _verified_legacy_identity(legacy_path, current_path, legacy_id, current):
    """Read-only proof that an old geometry-ID registration is the same current prose.

    Equal MD5 alone, a title, a retired/missing sentence list, or a stale current
    registration is insufficient. Do not attach, rewrite or migrate either ID.
    """
    digest = current.get("book_md5") or ""
    current_id, work = current.get("book_id"), current.get("work_id")
    if not digest or legacy_id != "bk_" + digest or not current_id or legacy_id == current_id or not work or not current.get("complete"):
        return False
    try:
        def proof(path):
            stat = path.stat()
            return _tts_ordered_identity_proof(path, stat.st_size, stat.st_mtime_ns)
        old, new = proof(legacy_path), proof(current_path)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, UnicodeError):
        return False
    if not old or not new:
        return False
    contract = new["contract"]
    if (old["id"] != legacy_id or old["content_id"] not in (None, "", legacy_id)
            or old["id_version"] not in (None, 1) or old["contract"] or old["canonical_ref"] not in (None, "", work)
            or new["id"] != current_id or new["content_id"] != current_id or new["id_version"] != 2
            or not isinstance(contract, dict) or new["canonical_ref"] != work
            or not current.get("revision") or new["revision"] != current["revision"]
            or new["md5_version"] is None or old["md5_version"] != new["md5_version"]
            or contract.get("md5_version") != new["md5_version"] or new["md5"] != digest):
        return False
    from synthesis.src.novel_tts.services import identity
    try:
        if identity.book_id_from_md5(digest, **contract)!=current_id:
            return False
    except (TypeError, ValueError, OverflowError):
        return False
    if any(current.get(key) and current[key]!=new[key] for key in ("file_md5", "text_md5")):
        return False
    if current.get("splitter_signature") and current["splitter_signature"]!=json.dumps(contract, ensure_ascii=False, separators=(",", ":"), sort_keys=True):
        return False
    return all(old[key] == new[key] for key in ("md5", "file_md5", "text_md5", "geometry", "chapters", "sentences"))


def _annotate_verified_legacy_identity(rows, canonical, tts_paths):
    """Only annotate unique current clean identity; both original registration IDs stay intact."""
    clean_ids = {row.get("book_id") for row in rows if row.get("id", "").startswith("clean:") and not row.get("historical")}
    by_md5 = {}
    for snapshot in canonical.values():
        if snapshot.get("complete") and snapshot.get("book_id") in clean_ids and snapshot.get("book_md5"):
            by_md5.setdefault(snapshot["book_md5"], []).append(snapshot)
    for row in rows:
        if not row.get("historical") or row.get("retired") or not row.get("id", "").startswith("tts:"):
            continue
        legacy_id, digest = row.get("book_id"), row.get("book_md5")
        if not digest or legacy_id != "bk_" + digest:
            continue
        candidates = by_md5.get(digest, [])
        if len(candidates) != 1:
            continue
        current = candidates[0]
        legacy_path, current_path = tts_paths.get(legacy_id), tts_paths.get(current.get("book_id"))
        if not legacy_path or not current_path or not _verified_legacy_identity(legacy_path, current_path, legacy_id, current):
            continue
        row.update(same_current_book_id=current["book_id"], same_current_work_id=current["work_id"],
                   same_content_evidence="legacy_id_geometry_v1")


def catalog_rows(server):
    """Join an incremental origin scan with registered TTS fingerprints."""
    state = origins_progress(server)
    hashes = dict(state.get("book_md5s") or {})
    rows = []
    canonical = {row["work_id"]:row for row in server.service.canonical_list()}
    from .canonical_tts import matches, pending_states
    pending=pending_states(server.service)
    verified_current={}
    reader_refs={}
    for row, _, _ in _reader_entries(server,canonical):
        try:
            row=server.library.get_book_raw(row["id"])
            reader_refs[row["id"]]=row.get("canonical_ref") or row.get("work_id")
        except ReaderError:
            continue
    current_ids={r.get("book_id") for r in canonical.values() if r.get("book_id")}
    by_id={r.get("book_id"):r for r in canonical.values() if r.get("book_id")}
    tts_paths={}
    for key, name, path in catalog(server):
        digest = hashes.get(key, "");retired=False;historical_work=None;registration={}
        if key.startswith("tts:") and path:
            try:
                stat = path.stat()
                digest,retired,historical_work,registration = _tts_catalog_metadata(path, stat.st_size, stat.st_mtime_ns)
                tts_paths[key[4:]]=path
            except (OSError, ValueError, KeyError, TypeError):
                digest = ""
            if digest:
                hashes[key] = digest
        ref = key[6:] if key.startswith("clean:") else reader_refs.get(key[7:]) if key.startswith("reader:") else None
        # Never promote an old splitter's geometry MD5 to the current ID.
        tts_id=key[4:] if key.startswith("tts:") else None
        snap = canonical.get(ref) or (by_id.get(tts_id) if tts_id else None) or {}
        if snap:
            if tts_id and registration.get("book_id")==tts_id and matches(registration,snap):
                verified_current[snap["work_id"]]=snap["book_id"]
            digest = snap.get("book_md5") or ""
            if digest: hashes[key]=digest
        rows.append({"id":key,"title":name,"book_md5":digest,
                     "work_id":snap.get("work_id") or historical_work,"canonical_ref":snap.get("work_id") or registration.get("canonical_ref"),
                     "retired":retired,
                     "book_id":snap.get("book_id") or tts_id,
                     "tts_book_id":snap.get("tts_book_id") or tts_id,
                     "complete":snap.get("complete"),"historical":bool(tts_id and tts_id not in current_ids),
                     "registration_sync":pending.get(snap.get("work_id")) if snap else None})
    for row in rows:
        if key.startswith("draft_") and not row.get("canonical_ref"):
            books.append(dict(row,historical=False,registered=True))
            continue
        ref=row.get("canonical_ref");target_id=verified_current.get(ref)
        if target_id and target_id==row.get("book_id"):row["registration_sync"]=None
        if row.get("historical") and target_id and target_id!=row.get("book_id"):
            row.update(superseded=True,superseded_by_book_id=target_id,superseded_by_work_id=ref)
    _annotate_verified_legacy_identity(rows, canonical, tts_paths)
    return {"books": rows, "book_md5s": hashes, "remaining": state.get("remaining", 0)}


def _selected_snapshot(server, key):
    """Resolve registered local aliases; TTS history is never a current book."""
    if not isinstance(key, str):
        raise ApiError("无效书籍ID", 400)
    service = server.service
    if key.startswith("clean:"):
        return service.canonical_snapshot(key[6:])
    if key.startswith("reader:"):
        try:
            row = server.library.get_book_raw(key[7:])
            ref = row.get("canonical_ref")
            if not ref:
                # Lazy legacy registration is implemented by Shelf.
                server.library.book_bytes(row)
                row = server.library.get_book_raw(key[7:])
                ref = row.get("canonical_ref") or row.get("work_id")
            return service.canonical_snapshot(ref)
        except ReaderError as exc:
            raise ApiError(exc.message, exc.status) from exc
    if key.startswith("tts:"):
        try:
            return service.canonical_snapshot(key)
        except ApiError as exc:
            if exc.status_code != 404:
                raise
            # A pre-existing TTS record may have no alias yet. Only resolve by
            # an unambiguous current content identity; never read old text.
            return service.canonical_snapshot(key[4:])
    raise ApiError("本地书籍ID不存在", 404)


def _complete_snapshot(server, key):
    snap = _selected_snapshot(server, key)
    if not snap.get("complete") or not snap.get("text"):
        raise ApiError("书籍章节未齐", 409)
    return snap


def source(server, key):
    snap = _complete_snapshot(server, key)
    return snap.get("title") or snap.get("name"), snap["text"]


def open_book(server, payload):
    key = payload.get("id")
    target = payload.get("target")
    snap = _complete_snapshot(server, key)
    work = snap["work_id"]
    title = snap.get("title") or snap.get("name")
    if target == "clean" and not key.startswith("clean:"):
        book = server.service.db.get_book(work)
        if not book:
            raise ApiError("统一书籍记录不存在", 404)
        return {"ok":True,"book":server.service._public_book(book,None),
                "work_id":work,"book_id":snap["book_id"],"book_md5":snap["book_md5"],
                "reused":True}
    if target == "reader" and not key.startswith("reader:"):
        try:
            result = server.library.link_canonical(work,name=title)
        except ReaderError as exc:
            raise ApiError(exc.message,exc.status) from exc
        row = result.get("book") or result
        return {"id":row["id"],"name":row["name"],"work_id":work,"book_id":snap["book_id"],
                "book_md5":snap["book_md5"],"created":bool(result.get("created",False))}
    if target == "tts" and not key.startswith("tts:"):
        return {"name":title,"text":snap["text"],"origin":key.split(":")[0],
                "canonical_ref":work,"work_id":work,"book_id":snap["book_id"],
                "book_md5":snap["book_md5"],"canonical_revision":snap["revision"]}
    raise ApiError("请选择不同的目标", 400)


def tts_catalog_rows(server):
    """One current SQL directory, joined with the worker's immutable content registrations."""
    import http.client
    worker_rows = []
    available = False
    target = server.local_speech.proxy_target()
    if target:
        conn = http.client.HTTPConnection(target[0],int(target[1]),timeout=20)
        try:
            conn.request("GET","/api/v1/reader/books")
            response = conn.getresponse()
            if response.status == 200:
                data=json.loads(response.read())
                worker_rows = data.get("books") or []
                available = True
        except (OSError,ValueError,http.client.HTTPException):
            pass
        finally:
            conn.close()
    registered = {str(row.get("book_id")):row for row in worker_rows if isinstance(row,dict)}
    from .canonical_tts import matches, pending_states
    pending=pending_states(server.service)
    books=[]
    current_ids=set()
    verified_current={}
    for row in server.service.canonical_list():
        cid=row.get("tts_book_id") or row.get("book_id")
        current_ids.add(cid)
        old=registered.get(cid) or {}
        digest=row.get("book_md5") or ""
        matched=matches(old,row)
        if matched:verified_current[row["work_id"]]=cid
        books.append(dict(old if matched else {},**{
            "book_id":cid,"tts_book_id":cid,"book_md5":digest,"md5":digest,
            "work_id":row["work_id"],"canonical_ref":row["work_id"],
            "canonical_revision":row.get("revision"),"name":row.get("title") or row.get("name"),
            "complete":bool(row.get("complete")),"registered":matched if available else None,
            "legacy_registration":bool(old and not matched),
            "total":row.get("total_chapters",old.get("total",0)),"historical":False,
            "sources":row.get("sources",[]),
            "registration_sync":pending.get(row["work_id"]) if not matched else None,
        }))
    history=[]
    for key,row in registered.items():
        if key in current_ids:continue
        ref=row.get("canonical_ref");target_id=verified_current.get(ref)
        item=dict(row,historical=True,registered=True)
        if target_id and target_id!=key:item.update(superseded=True,superseded_by_book_id=target_id,superseded_by_work_id=ref)
        history.append(item)
    return {"books":books,"historical_books":history,"worker_available":available}


def predict_shared(server, payload):
    from synthesis.src.novel_tts.services import book_import
    from .text_tools import predict_book

    if not all(isinstance(k, str) for k in payload["book_ids"]):
        raise ApiError("书籍 ID 无效。", 400)
    results = []
    for key in dict.fromkeys(payload["book_ids"]):
        if ":" not in key:
            response = server.service.text_tools("predict", dict(payload, book_ids=[key]))
            results.extend(response["results"])
            continue
        name, text = source(server, key)
        chapters = book_import.parse_book(text)["chapters"]
        rows = (dict(idx=i, title=row.get("title"), content=row["text"])
                for i, row in enumerate(chapters))
        results.append(dict(book_id=key, name=name, **predict_book(server.service, rows, payload)))
    return {"results": results}
