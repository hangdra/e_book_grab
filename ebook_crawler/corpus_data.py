"""Authority-side corpus data inventory and explicit multi-scope deletion."""
import http.client,json,re,hashlib,sqlite3,os
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from .errors import ApiError
from . import retirement


def _valid_id(value):
    return isinstance(value,str) and bool(re.fullmatch(r"bk_[a-f0-9]{32}",value))


def _authority(server,current=None):
    current=server.service.canonical_list() if current is None else current;clean_ids={r.get("book_id") for r in current if r.get("book_id")};clean_md5={r.get("book_md5") for r in current if r.get("book_md5")}
    hashes={r[k] for r in current for k in ("text_md5","file_md5") if r.get(k)};works={r["work_id"] for r in current}
    # A real SQL alias is an active reference even when its content ID is no longer current.
    with server.service.db._connection() as conn:
        for (alias,) in conn.execute("SELECT alias FROM canonical_aliases"):
            value=str(alias).removeprefix("tts:").removeprefix("reader:")
            if _valid_id(value):clean_ids.add(value)
    doc=json.loads(server.library.books_file.read_text("utf8"));reader=doc.get("books",[]);reader_ids={r[k] for r in reader for k in ("book_id","tts_book_id") if r.get(k)}
    for row in reader:
        for alias in [row.get("id"),*(row.get("legacy_ids") or [])]:
            value=str(alias or "").removeprefix("tts:").removeprefix("reader:")
            if _valid_id(value):reader_ids.add(value)
    reader_md5={r.get("book_md5") for r in reader if r.get("book_md5")};reader_works={r.get("canonical_ref") or r.get("work_id") for r in reader if r.get("canonical_ref") or r.get("work_id")}
    reader_ids|={r["book_id"] for r in current if r.get("book_id") and r["work_id"] in reader_works};reader_md5|={r["book_md5"] for r in current if r.get("book_md5") and r["work_id"] in reader_works}
    return clean_ids,clean_md5,hashes,works,reader_ids,reader_md5,reader


def _meta(server,book):
    root=server.local_speech.directory.resolve();index=root/"readaloud/books.json"
    rows=json.loads(index.read_text("utf8")).get("books",{}) if index.exists() else {}
    entry=rows.get(book)
    if entry:
        path=(index.parent/entry.get("dir","")/"book.json").resolve()
        if not path.is_relative_to(root):raise ApiError("unverified registration path",409)
        return json.loads(path.read_text("utf8"))
    journal=root/"readaloud/retirement-journal"/(book+".json")
    if journal.exists():
        j=json.loads(journal.read_text("utf8"));plan=j.get("plan") or {}
        if plan.get("marker"):return plan["marker"]
        if j.get("completed") and j.get("result"):
            result=j["result"];return dict(id=book,md5=result["book_md5"],work_id=result.get("work_id"),retired_purged=True)
    raise ApiError("registration not found",404)


def _prose(chapters):
    if isinstance(chapters,dict):chapters=[chapters[k] for k in sorted(chapters,key=int)]
    h=hashlib.sha256();count=0
    for c in chapters:
        text=c.get("text") if "text" in c else "".join(c.get("sentences") or [])
        if not isinstance(text,str):return None
        body="".join(text.split());count+=len(body)
        raw=json.dumps([str(c.get("title") or "").strip(),body],ensure_ascii=False,separators=(",",":")).encode("utf8")
        h.update(len(raw).to_bytes(8,"big"));h.update(raw)
    return h.digest() if count else None


@lru_cache(maxsize=128)
def _canonical_fingerprints(service,work,revision):
    # Same SQL renderer and revision contract as canonical_snapshot, but no
    # full sentence segmentation just to compare ordered chapter prose.
    from .canonical import ALGORITHM,render_book_text,_complete
    from reader_app import bookid
    with service.db._connection() as db:
        db.execute("BEGIN")
        row=db.execute("SELECT * FROM books WHERE id=?",(work,)).fetchone()
        if row is None or not _complete(row):return None
        book=dict(row);text=render_book_text(book,service.db.get_all_chapters(work,connection=db))
        pinned=db.execute("SELECT contract FROM canonical_split_overrides WHERE work_id=?",(work,)).fetchone()
        if pinned:ALGORITHM="book-id-v2:"+pinned[0]
    actual=hashlib.sha256((ALGORITHM+"\0"+text).encode("utf8")).hexdigest()
    actual=hashlib.sha256((actual+"\0"+book["title"]).encode("utf8")).hexdigest()
    if actual!=revision:raise ApiError("authority revision changed",409)
    return _prose(bookid.parse_book(text)["chapters"]),hashlib.sha256(text.encode("utf8")).hexdigest()


def _canonical_prose(service,work,revision):
    pair=_canonical_fingerprints(service,work,revision)
    return pair[0] if pair else None


def _authority_rows_readonly(server):
    """The fast list and GET verifier never populate an identity cache on disk."""
    from .canonical import ALGORITHM,_complete,_snapshot
    svc=server.service;items=[]
    with svc.db._connection() as db:
        db.execute("BEGIN")
        for b in db.execute("SELECT id,total_chapters,crawled_chapters,title FROM books ORDER BY id").fetchall():
            if _complete(b) and not db.execute("SELECT 1 FROM canonical_identity WHERE work_id=? AND (algorithm=? OR EXISTS(SELECT 1 FROM canonical_split_overrides WHERE work_id=?))",(b["id"],ALGORITHM,b["id"])).fetchone():
                # Identity is not available without reprocessing. Fail closed until the normal authority refreshes it.
                items.append(dict(work_id=b["id"],title=b["title"],name=b["title"],book_id=None,book_md5=None,complete=False,identity_pending=True));continue
            items.append(_snapshot(svc,b["id"],db,body=False))
    return items


@lru_cache(maxsize=256)
def _meta_header(path,size,mtime_ns):
    meta=json.loads(path.read_text("utf8"))
    return {k:meta.get(k) for k in ("id","name","md5","canonical_ref","work_id","source","file_md5","text_md5","retired")}


def _fast_rows(server,selected,registry,canonical,authority,identity_pending):
    ci,cm,h,w,ri,rm,_=authority;data_root=server.local_speech.directory.resolve();index=data_root/"readaloud/books.json";items=[]
    # Zero is only reported for an actually empty registered scope: no manifests
    # and no pending header under its path. No expensive asset scans on the first page.
    pending_scopes=None;pool=data_root/"readaloud/asset-pool/pool.sqlite3"
    try:
        if pool.exists():
            with closing(sqlite3.connect(pool.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
                pending_scopes=[os.path.normcase(row[0]) for row in db.execute("SELECT DISTINCT scope FROM pending_chunks")]
        else:pending_scopes=[]
    except (sqlite3.Error,OSError):pass
    for key in selected:
        current=canonical.get(key);registered=key in registry
        row=dict(book_id=key,book_md5=(current or {}).get("book_md5"),name=(current or {}).get("name") or registry.get(key,{}).get("name") or key,work_id=(current or {}).get("work_id") or registry.get(key,{}).get("work_id") or "",registered=registered,eligible=False,default_selected=False,verification_pending=False,counts_pending=registered,associated_parts=None,associated_assets=None,protected_assets=None,published_parts=None,pending_parts=None,legacy_parts=None,reader_reference=None,cleaning_reference=None,reader_relation="unknown",cleaning_relation="unknown",reference_status="verifying",reason="verifying exact references")
        if key in ci or key in ri:row.update(reference_status="current",reader_reference=key in ri,cleaning_reference=key in ci,reader_relation="direct" if key in ri else "none",cleaning_relation="direct" if key in ci else "none",reason="current authority or reader source protected")
        else:row.update(verification_pending=True,reason="authority identity pending" if identity_pending else "verifying exact references")
        if not registered:
            row.update(associated_parts=0,associated_assets=0,protected_assets=0,published_parts=0,pending_parts=0,legacy_parts=0,counts_pending=False,reason="current SQL book; no exact registered corpus")
        else:
            try:
                path=(index.parent/registry[key].get("dir","")/"book.json").resolve()
                if not path.is_relative_to(data_root):raise ValueError("unverified registration path")
                if not current:
                    st=path.stat();meta=_meta_header(path,st.st_size,st.st_mtime_ns);row.update(book_md5=meta.get("md5"),name=meta.get("name") or row["name"],work_id=meta.get("canonical_ref") or meta.get("work_id") or "")
                if pending_scopes is not None:
                    root=path.parent;prefix=os.path.normcase(str(root))+os.sep
                    has_pending=any(s.startswith(prefix) for s in pending_scopes)
                    has_manifest=any(next((d/"chapters").glob("*-*.json"),None) is not None for d in (root/"voices").glob("*") if d.is_dir())
                    if not has_pending and not has_manifest:row.update(associated_parts=0,associated_assets=0,protected_assets=0,published_parts=0,pending_parts=0,legacy_parts=0,counts_pending=False)
            except (ValueError,OSError,TypeError):row.update(counts_pending=True)
        items.append(row)
    return items


def _source_sha(server,meta,resume_token=None):
    """For a relation label only; deletion still uses independent ownership/fingerprint proof."""
    source=meta.get("source") or {};raw_path=source.get("path")
    if source.get("kind")!="shelf" or not raw_path:return None
    path=Path(raw_path).resolve();root=(server.local_speech.directory/"novels").resolve()
    if not path.is_relative_to(root):return None
    if not path.is_file():
        # Only a durable *matching* scoped journal may recover proof after the
        # confirmed source file has already been removed in an interrupted run.
        book=meta.get("id")
        if not resume_token or not _valid_id(book):return None
        journal=server.local_speech.directory/"readaloud/retirement-journal"/(book+".json")
        if not journal.is_file():return None
        data=json.loads(journal.read_text("utf8"));plan=data.get("plan") or {};prior=plan.get("source") or {}
        if data.get("token")!=resume_token or plan.get("book_id")!=book or plan.get("book_md5")!=meta.get("md5") or Path(prior.get("path") or "").resolve()!=path:return None
        proof=prior.get("sha256")
        return proof if isinstance(proof,str) and re.fullmatch(r"[a-f0-9]{64}",proof) else None
    before=path.stat();h=hashlib.sha256();md5=hashlib.md5()
    with path.open("rb") as f:
        for piece in iter(lambda:f.read(262144),b""):h.update(piece);md5.update(piece)
    after=path.stat()
    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns) or md5.hexdigest()!=meta.get("file_md5"):return None
    return h.hexdigest()


def _evaluate(server,book,authority,meta,canonical_rows=None,resume_token=None):
    clean_ids,clean_md5,hashes,works,reader_ids,reader_md5,reader=authority
    digest=str(meta.get("md5") or "");work=str(meta.get("canonical_ref") or meta.get("work_id") or "")
    direct_clean=book in clean_ids;direct_read=book in reader_ids
    clean_fingerprint=digest in clean_md5 or any(meta.get(k) in hashes for k in ("file_md5","text_md5"))
    reader_fingerprint=digest in reader_md5
    source=(meta.get("source") or {}).get("path")
    if source:
        for row in reader:
            for field in ("book_path","audio_dir"):
                path=server.library.resolve_user_path(row.get(field))
                if path and (path.resolve()==Path(source).resolve() or path.resolve()==Path(source).with_suffix(".readaloud").resolve()):direct_read=True
    if direct_clean or direct_read:
        return dict(reader_reference=direct_read,cleaning_reference=direct_clean,reader_relation="direct" if direct_read else "none",cleaning_relation="direct" if direct_clean else "none",eligible=False,default_selected=False,reference_status="current",reason="current authority or reader source directly referenced")
    old=_prose(meta.get("chapters") or []);matched=None;source_matched=None;raw_sha=None;source_checked=False
    summaries={r["work_id"]:r for r in canonical_rows} if canonical_rows is not None else None
    for candidate in sorted(works):
        snapshot=summaries.get(candidate,{}) if summaries is not None else server.service.canonical_summary(candidate)
        if not snapshot.get("complete") or not snapshot.get("revision"):continue
        if not old and not clean_fingerprint:continue
        # Cached verification is keyed by exact revision; strict preview/apply recomputes live SQL fingerprints.
        pair=(_canonical_fingerprints if canonical_rows is not None else _canonical_fingerprints.__wrapped__)(server.service,candidate,snapshot["revision"])
        if not pair:continue
        prose,sql_sha=pair
        if old and prose==old:matched=snapshot;break
        if any(meta.get(k) and meta.get(k)==snapshot.get(k) for k in ("file_md5","text_md5")):
            if not source_checked:
                try:raw_sha=_source_sha(server,meta,resume_token)
                except OSError:raw_sha=None
                source_checked=True
            if raw_sha and raw_sha==sql_sha:source_matched=snapshot
    # Reference flags are *only* exact current/alias/source-path references, never inferred from a digest.
    # Relationship labels are independent of cleanup eligibility.
    if (clean_fingerprint or reader_fingerprint) and not matched:
        related_reader="same_source" if source_matched and source_matched.get("book_id") in reader_ids else "unknown" if reader_fingerprint else "none"
        if source_matched and not work:
            try:retirement._reader_plan(server,work,book,digest)
            except (ApiError,OSError,ValueError) as exc:
                return dict(reader_reference=None,cleaning_reference=False,reader_relation="unknown",cleaning_relation="same_source",eligible=False,default_selected=False,reference_status="unknown",reason=str(exc))
            # The worker still has to prove app-owned, exclusive path/hash,
            # exact scope/geometry and all asset references. Never default-select.
            return dict(reader_reference=False,cleaning_reference=False,reader_relation=related_reader,cleaning_relation="same_source",reference_status="same_source",default_selected=False,
                        reason="exact source bytes preserved in current SQL; old split geometry differs; manual old-scope removal only",
                        _source_proof=dict(sha256=raw_sha,work_id=source_matched["work_id"],revision=source_matched["revision"]))
        return dict(reader_reference=False,cleaning_reference=False,reader_relation=related_reader,cleaning_relation="same_source" if source_matched else "unknown" if clean_fingerprint else "none",eligible=False,default_selected=False,reference_status="unknown",reason="authority fingerprint match without exact ordered prose/source proof; not a direct reference")
    if work in works:
        row=next((r for r in reader if (r.get("canonical_ref") or r.get("work_id"))==work),None)
        return dict(reader_reference=False,cleaning_reference=False,reader_relation="historical" if row else "none",cleaning_relation="historical",eligible=False,default_selected=False,reference_status="unknown",reason="current work still exists; historical relationship needs review")
    try:retirement._reader_plan(server,work,book,digest)
    except (ApiError,OSError,ValueError) as exc:return dict(reader_reference=None,cleaning_reference=False,reader_relation="unknown",cleaning_relation="unknown",eligible=False,default_selected=False,reference_status="unknown",reason=str(exc))
    if matched:
        return dict(reader_reference=False,cleaning_reference=False,reader_relation="same_content" if matched.get("book_id") in reader_ids else "none",cleaning_relation="same_content",reference_status="same_content",default_selected=False,reason="exact ordered chapter prose preserved in SQL; no direct reference; only explicit old-scope removal")
    return dict(reader_reference=False,cleaning_reference=False,reader_relation="none",cleaning_relation="none")


def inventory(server,page=1,page_size=50,book_id=None,verify=False):
    with server.library.sync_guard,server.service._state_lock,server.library.lock:
        rows=_authority_rows_readonly(server);authority=_authority(server,rows);ci,cm,h,w,ri,rm,_=authority
        identity_pending=any(r.get("identity_pending") for r in rows)
        local=server.local_speech.directory.resolve()/"readaloud/books.json"
        registry=json.loads(local.read_text("utf8")).get("books",{}) if local.exists() else {}
        canonical={r["book_id"]:r for r in rows if r.get("book_id")}
        keys=sorted(set(registry)|set(canonical));keys=[k for k in keys if k==book_id] if book_id else keys
        selected=keys[(page-1)*page_size:page*page_size]
        if not verify:return dict(books=_fast_rows(server,selected,registry,canonical,authority,identity_pending),page=page,page_size=page_size,total=len(keys),active_blocked=None)
        if not book_id:raise ApiError("exact book_id required for verification",400)
    target=server.local_speech.proxy_target()
    if not target:raise ApiError("local worker unavailable",409)
    data=dict(protected_ids=sorted(ci|ri),protected_md5s=sorted(cm|rm),protected_work_ids=sorted(w),protected_source_hashes=sorted(h),page=1,page_size=page_size,book_ids=selected)
    conn=http.client.HTTPConnection(target[0],int(target[1]),timeout=120)
    try:
        conn.request("POST","/api/v1/reader/internal/canonical-purge/inventory",body=json.dumps(data).encode(),headers={"Content-Type":"application/json","X-Local-Revision-Token":server.local_speech.revision_token})
        response=conn.getresponse();result=json.loads(response.read())
    except (OSError,ValueError,http.client.HTTPException) as exc:raise ApiError(str(exc),503) from exc
    finally:conn.close()
    if response.status!=200:raise ApiError(str(result.get("detail") or "inventory unavailable"),response.status)
    # Worker scan can take seconds for a large published corpus. Do not hold
    # authority/shelf locks while waiting; fresh snapshots below invalidate stale eligibility.
    with server.library.sync_guard,server.service._state_lock,server.library.lock:
        fresh_rows=_authority_rows_readonly(server);fresh_authority=_authority(server,fresh_rows)
        fresh_revisions={r["work_id"]:r.get("revision") for r in fresh_rows}
        prior_revisions={r["work_id"]:r.get("revision") for r in rows}
        stable=(fresh_revisions==prior_revisions and fresh_authority==authority)
        rows=fresh_rows;authority=fresh_authority;ci,cm,h,w,ri,rm,_=authority
        identity_pending=any(r.get("identity_pending") for r in rows)
        reported={row["book_id"]:row for row in result["books"]}
        for key in selected:
            if key in reported:continue
            if key in canonical and key not in registry:
                r=canonical[key];reported[key]=dict(book_id=key,book_md5=r["book_md5"],name=r.get("name") or r.get("title"),work_id=r["work_id"],reference_status="current",reader_reference=key in ri,cleaning_reference=True,reader_relation="direct" if key in ri else "none",cleaning_relation="direct",eligible=False,default_selected=False,registered=False,associated_parts=0,associated_assets=0,protected_assets=0,published_parts=0,pending_parts=0,legacy_parts=0,reason="current SQL book; no exact registered corpus")
            else:reported[key]=dict(book_id=key,eligible=False,default_selected=False,reference_status="unknown",reader_reference=None,cleaning_reference=None,reader_relation="unknown",cleaning_relation="unknown",associated_parts=None,associated_assets=None,protected_assets=None,reason="registration changed during list")
        result.update(books=[reported[k] for k in selected],page=page,page_size=page_size,total=len(keys))
        for row in result["books"]:
            row.update(verification_pending=False,counts_pending=row.get("associated_parts") is None)
            if row.get("registered") is False:continue
            if not stable:
                row.update(eligible=False,default_selected=False,reader_reference=None,cleaning_reference=None,reader_relation="unknown",cleaning_relation="unknown",reference_status="unknown",reason="authority changed during verification; refresh required");continue
            if identity_pending and row["book_id"] not in ci|ri:
                row.update(eligible=False,default_selected=False,reader_reference=None,cleaning_reference=None,reader_relation="unknown",cleaning_relation="unknown",reference_status="unknown",reason="authority identity refresh pending");continue
            try:
                meta=_meta(server,row["book_id"])
                if meta.get("md5")!=row.get("book_md5") or str(meta.get("canonical_ref") or meta.get("work_id") or "")!=row.get("work_id"):
                    row.update(eligible=False,default_selected=False,reader_reference=None,cleaning_reference=None,reader_relation="unknown",cleaning_relation="unknown",reference_status="unknown",reason="registration changed during verification; refresh required");continue
                checks=_evaluate(server,row["book_id"],authority,meta,rows);proof=checks.pop("_source_proof",None)
                row.update(checks)
                if proof and row.get("source_sha256")!=proof["sha256"]:
                    row.update(eligible=False,default_selected=False,reference_status="unknown",reason="worker ownership or source fingerprint not verified; retained")
            except (ApiError,OSError,ValueError) as exc:row.update(reader_reference=None,cleaning_reference=None,eligible=False,default_selected=False,reference_status="unknown",reason=str(exc))
        for row in result["books"]:row.pop("source_sha256",None)
        return result


def _source_confirmation(reader_token,proof,worker_token):
    raw=json.dumps([reader_token,proof,worker_token],sort_keys=True,separators=(",",":"),ensure_ascii=False)
    return "source-v1:"+hashlib.sha256(raw.encode("utf8")).hexdigest()


def _one(server,book,item=None):
    with server.library.sync_guard,server.service._state_lock,server.library.lock:
        # A completed exact confirmation may have timed out at the client.
        # Read its immutable receipt only; no new authority mutation or worker apply.
        if item and str(item.get("reader_token") or "").startswith("source-v1:"):
            journal=server.local_speech.directory/"readaloud/retirement-journal"/(book+".json")
            if journal.is_file():
                j=json.loads(journal.read_text("utf8"));r=j.get("result") or {}
                if j.get("completed") and j.get("token")==item.get("token") and r.get("source_sha256") and all(r.get(k)==item.get(k) for k in ("book_id","book_md5","work_id")):
                    return r
        meta=_meta(server,book);authority=_authority(server);checks=_evaluate(server,book,authority,meta,resume_token=item.get("token") if item else None)
        if checks.get("eligible") is False:raise ApiError(checks["reason"],409)
        proof=checks.get("_source_proof");expected=proof["sha256"] if proof else None
        body=dict(book_id=book,work_id=str(meta.get("canonical_ref") or meta.get("work_id") or ""),book_md5=meta.get("md5"))
        if item is None:
            result=retirement.purge(server,body,preview=True,allow_standalone=True,expected_source_sha=expected)
            if proof:result["reader_token"]=_source_confirmation(result["reader_token"],proof,result["token"])
            return result
        if any(item.get(k)!=v for k,v in body.items()):raise ApiError("registration identity changed; preview again",409)
        reader_token=item.get("reader_token") or ""
        if proof:
            _,_,raw_token=retirement._reader_plan(server,body["work_id"],book,body["book_md5"])
            if reader_token!=_source_confirmation(raw_token,proof,item.get("token")):raise ApiError("same-source authority or reader proof changed; preview again",409)
            reader_token=raw_token
        elif str(reader_token).startswith("source-v1:"):
            raise ApiError("same-source authority proof is no longer current; preview again",409)
        return retirement.purge(server,dict(body,confirm=True,token=item.get("token"),reader_token=reader_token),allow_standalone=True,expected_source_sha=expected)


def preview(server,body):
    ids=body.get("book_ids")
    if not isinstance(ids,list) or not 1<=len(ids)<=100 or not all(_valid_id(i) for i in ids) or len(set(ids))!=len(ids):raise ApiError("select 1–100 distinct registered book IDs",400)
    items=[]
    for book in sorted(ids):
        try:
            r=_one(server,book);items.append(dict(r,eligible=True,associated_assets=r["unique_assets"],associated_parts=r["published_refs"]+r["pending_refs"]+r.get("legacy_parts",0),removable_assets=r["unreferenced_assets"],published_parts=r["published_refs"],pending_parts=r["pending_refs"]))
        except (ApiError,ValueError,OSError) as exc:items.append(dict(book_id=book,eligible=False,reason=str(exc)))
    return dict(items=items,eligible=all(r["eligible"] for r in items))


def delete(server,body):
    items=body.get("items")
    if body.get("confirm") is not True or not isinstance(items,list) or not 1<=len(items)<=100 or not all(isinstance(i,dict) and _valid_id(i.get("book_id")) and i.get("token") and i.get("reader_token") for i in items) or len({i["book_id"] for i in items})!=len(items):raise ApiError("explicit confirmed preview items required",400)
    results=[]
    for item in sorted(items,key=lambda i:i["book_id"]):
        book=item["book_id"]
        try:results.append(_one(server,book,item))
        except (ApiError,ValueError,OSError) as exc:results.append(dict(book_id=book,completed=False,reason=str(exc)))
    return dict(items=results,completed=all(r.get("completed") for r in results))
