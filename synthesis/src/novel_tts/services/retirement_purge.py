"""Explicit one-book derived corpus retirement, previewed and crash-resumable.

Never use global GC, recursively remove a directory, or touch another book.
The sole durable purge receipt lives in the same transaction as targeted refs,
lookup keys and unreferenced assets. A small file journal protects crash replay.
"""
from contextlib import closing
from pathlib import Path
import hashlib,json,os,re,sqlite3
from uuid import UUID


def _sha(p):
    h=hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda:f.read(65536),b""):h.update(chunk)
    return h.hexdigest()


def _token(plan):return hashlib.sha256(json.dumps(plan,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()


def _db(path):return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=3)


def _path(root,relative):
    p=root/relative
    if p.resolve()!=p.absolute() or not p.resolve().is_relative_to(root.resolve()):raise ValueError("unsafe historical path")
    return p


def _journal(lib,book):return lib._root()/"retirement-journal"/(book+".json")


def _geometry(lib,ch,first,count,digest):
    if not ch or first<0 or count<=0 or first+count>lib._chapter_sentence_count(ch):return False
    expected=(ch["retired_ranges"].get(f"{first}:{count}") if "retired_lengths" in ch else lib._hash_sentences(ch["sentences"][first:first+count]))
    return bool(expected and expected==digest)


def _guard(lib,work,book,md5,protected):
    if work:UUID(str(work))
    if not re.fullmatch(r"bk_[a-f0-9]{32}",book) or not lib.identity.is_md5(md5):raise ValueError("invalid historical identity")
    if book in protected:raise ValueError("current canonical content protected")
    if lib.generation_busy():raise RuntimeError("generation or maintenance active")


def _pool_plan(db,refs,pending):
    args=(json.dumps(refs),json.dumps(pending))
    sql="""WITH rr AS (SELECT json_extract(value,'$[0]') owner,json_extract(value,'$[1]') generation FROM json_each(?)),
      pp AS (SELECT json_extract(value,'$[0]') owner,json_extract(value,'$[1]') generation FROM json_each(?)),
      oldr AS (SELECT r.asset FROM refs r JOIN rr USING(owner,generation)), oldp AS (SELECT p.asset FROM pending_parts p JOIN pp USING(owner,generation)),
      candidates AS (SELECT asset FROM oldr UNION SELECT asset FROM oldp),
      protected AS (SELECT r.asset FROM refs r JOIN candidates c ON c.asset=r.asset WHERE NOT EXISTS(SELECT 1 FROM rr WHERE owner=r.owner AND generation=r.generation)
        UNION SELECT p.asset FROM pending_parts p JOIN candidates c ON c.asset=p.asset WHERE NOT EXISTS(SELECT 1 FROM pp WHERE owner=p.owner AND generation=p.generation)
        UNION SELECT asset FROM staged UNION SELECT asset FROM quality_approvals UNION SELECT expected_asset FROM quality_regenerations UNION SELECT result_asset FROM quality_regenerations WHERE result_asset IS NOT NULL),
      removable AS (SELECT asset FROM candidates WHERE asset NOT IN protected),
      freepacks AS (SELECT DISTINCT pack FROM assets a WHERE id IN removable AND NOT EXISTS(SELECT 1 FROM assets b WHERE b.pack=a.pack AND b.id NOT IN removable))
      SELECT (SELECT count(*) FROM oldr) published_refs,(SELECT count(*) FROM oldp) pending_refs,(SELECT count(*) FROM candidates) unique_assets,
        (SELECT count(*) FROM candidates WHERE asset IN protected) protected_assets,(SELECT count(*) FROM removable) unreferenced_assets,
        (SELECT count(*) FROM keys WHERE asset IN removable) removable_keys,(SELECT count(*) FROM freepacks) removable_packs,
        (SELECT coalesce(sum(bytes),0) FROM packs WHERE id IN freepacks) removable_bytes,
        (SELECT json_group_array(asset) FROM (SELECT asset FROM candidates ORDER BY asset)) candidates"""
    cur=db.execute(sql,args);r=dict(zip([x[0] for x in cur.description],cur.fetchone()));assets=json.loads(r.pop("candidates"));return r,assets


def _standalone_source(lib,book,meta,root):
    """An application-owned sibling only; external or ambiguous sources are never purged."""
    src=meta.get("source") or {};base=(lib.paths.data_dir()/"novels").resolve()
    if src.get("kind")!="shelf" or src.get("storage")!="sibling" or not src.get("path") or meta.get("canonical_ref") or meta.get("work_id") or meta.get("legacy_source"):
        raise ValueError("unproven standalone ownership")
    path=Path(src["path"]).absolute()
    if path.resolve()!=path or path.parent!=base or path.suffix.lower()!=".txt" or not path.is_file() or path.stat().st_nlink!=1 or lib._storage_dir_for(book,path)!=root or lib._novel_id(path)!=src.get("novel_id"):
        raise ValueError("unproven standalone source path")
    raw=path.read_bytes()
    if hashlib.md5(raw).hexdigest()!=meta.get("file_md5") or lib.identity.text_md5(lib.decode_text_bytes(raw))!=meta.get("text_md5") or meta.get("id")!=book:
        raise ValueError("standalone source fingerprint changed")
    for other in lib._load_index()["books"]:
        if other==book:continue
        m=lib._read_book(other)
        if not m:raise ValueError("unverified other registration")
        for field in ("source","legacy_source"):
            src_meta=m.get(field) or {}
            other_src=src_meta.get("path") if isinstance(src_meta,dict) else src_meta
            if other_src and Path(other_src).resolve()==path:raise ValueError("shared standalone source")
    return dict(path=str(path),sha256=hashlib.sha256(raw).hexdigest(),size=len(raw))


def _make_plan(lib,work,book,md5,protected,locked=False):
    if not locked:_guard(lib,work,book,md5,protected)
    loc=lib.locate(book);meta=lib._read_book(book)
    root=(loc if not work and loc else lib._root()/book).absolute()
    if not loc or not meta or loc.resolve()!=root.resolve() or root.resolve()!=root or root.is_symlink():raise ValueError("not an owned historical directory")
    src=meta.get("source") or {};source=None
    if work:
        if (src.get("kind")!="canonical_sql" or src.get("storage")!="derived" or src.get("path") or meta.get("legacy_source") or
            str(meta.get("canonical_ref"))!=work or str(src.get("work_id"))!=work or meta.get("md5")!=md5):raise ValueError("unproven SQL-derived ownership")
        lib._validate_canonical_snapshot_header(meta)
    else:
        source=_standalone_source(lib,book,meta,root)
    if meta.get("md5")!=md5 or (not meta.get("retired") and lib.identity.book_md5(meta.get("chapters") or {})!=md5):raise ValueError("historical geometry mismatch")
    for other in (lib._load_index().get("books") or {}):
        if other!=book and lib.locate(other) and lib.locate(other).resolve()==root:raise ValueError("shared physical book directory")
    files={};refs=[];virtual_proofs=[];pending=[];scopes={};legacy_parts=0
    voice_doc=lib.pool_corpus.read_manifest(root/"voices.json")
    if voice_doc is None and not (root/"voices.json").exists():voice_doc={"voices":{}}
    if not voice_doc or not isinstance(voice_doc.get("voices"),dict):raise ValueError("unproven historical voice index")
    voices=voice_doc["voices"]
    def remember(p):
        relative=str(p.relative_to(root));p=_path(root,relative)
        if not p.is_file() or p.stat().st_nlink!=1:raise ValueError("unproven historical file ownership")
        files[relative]=dict(size=p.stat().st_size,sha256=_sha(p))
    for variant,entry in voices.items():
        lib.validate_variant(variant);folder=root/"voices"/variant;size=lib._entry_chunk_sentences(entry,meta)
        scopes[lib.pool_corpus.checkpoint_scope_path(folder/"partial")]=size
        for p in (folder/"chapters").glob("*-*.json"):
            m=lib.pool_corpus.read_manifest(p)
            if not m:raise ValueError("unknown historical manifest")
            ch=meta.get("chapters",{}).get(str(m.get("chapter")))
            if p.name!=f"{int(m['chapter']):06}-{int(m['chunk']):03}.json" or not _geometry(lib,ch,int(m['first']),int(m['count']),m.get("hash")):raise ValueError("historical manifest geometry unproven")
            if lib.pool_corpus.is_virtual(m):
                if m.get("pool_owner")!=lib.pool_corpus.owner(p):raise ValueError("virtual owner/refs unproven")
                refs.append([m["pool_owner"],m["pool_generation"]]);virtual_proofs.append(m)
            else:
                ext=str(m.get("ext") or "")
                if not re.fullmatch(r"[a-zA-Z0-9]{1,5}",ext):raise ValueError("unknown legacy audio format")
                ap=p.with_suffix("."+ext)
                if not ap.is_file() or ap.stat().st_size!=m.get("bytes"):raise ValueError("legacy audio ownership unproven")
                remember(ap);legacy_parts+=len(m.get("segments") or []) or int(m["count"])
            remember(p)
        for p in (folder/"chapters").glob("*.json"):
            if str(p.relative_to(root)) in files:continue
            if not re.fullmatch(r"\d{6}\.json",p.name):raise ValueError("unknown chapter metadata")
            d=lib.pool_corpus.read_manifest(p);ch=meta.get("chapters",{}).get(str(int(p.stem)))
            if not d or not ch or d.get("hash")!=ch.get("hash"):raise ValueError("unproven historical summary")
            remember(p)
        job=folder/"job.json"
        if job.exists():
            d=lib.pool_corpus.read_manifest(job)
            if not d or d.get("book_id")!=book or d.get("status") in {"running","queued","paused"}:raise ValueError("historical job ownership/terminal state unproven")
            remember(job)
        seed=folder/"partial"/"retry-seeds.json"
        if seed.exists():remember(seed)
    if (root/"voices.json").exists():remember(root/"voices.json")
    body=root/"book.json"
    if body.resolve()!=body.absolute() or body.stat().st_nlink!=1:raise ValueError("unproven historical metadata ownership")
    body_sha=_sha(body)
    # Fail closed on any unrecognised physical data. No recursive delete.
    actual={str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
    if actual-set(files)-{"book.json"}:raise ValueError("unrecognised historical files; retain and review")
    poolpath=lib.pool_corpus.root()/"pool.sqlite3"
    if not poolpath.exists() and virtual_proofs:raise ValueError("shared asset DB unavailable")
    from contextlib import nullcontext
    with closing(_db(poolpath)) if poolpath.exists() else nullcontext(None) as db:
        if db is not None:db.row_factory=sqlite3.Row
        for m in virtual_proofs:
            recipe=m["pool"];rows=db.execute("""SELECT r.position,r.asset,a.count,a.start,k.count AS pack_count,k.rate,k.format,k.bytes
                FROM refs r JOIN assets a ON a.id=r.asset JOIN packs k ON k.id=a.pack WHERE owner=? AND generation=? ORDER BY position""",(m["pool_owner"],m["pool_generation"])).fetchall()
            parts=recipe["parts"]
            if len(rows)!=len(parts) or not all(r["position"]==i and r["asset"]==p["asset_id"] and r["count"]==p["count"] and r["rate"]==recipe["sample_rate"] and r["bytes"]>0 and 0<=r["start"]<=r["pack_count"]-r["count"] for i,(r,p) in enumerate(zip(rows,parts))):
                raise ValueError("virtual manifest reference geometry unproven")
        for scope,size in scopes.items() if db else ():
            for h in db.execute("SELECT * FROM pending_chunks WHERE scope=?",(scope,)):
                own,gen=lib.pool_corpus.checkpoint_ids(scope,h["chapter"],h["chunk"],h["group_hash"],h["config_key"],h["rate"],h["format"],h["bitrate"])
                ch=meta.get("chapters",{}).get(str(h["chapter"]));first=int(h["chunk"])*size;count=min(size,lib._chapter_sentence_count(ch or {})-first)
                if (own,gen)!=(h["owner"],h["generation"]) or not _geometry(lib,ch,first,count,h["group_hash"]):raise ValueError("pending reference ownership unproven")
                pending.append([own,gen])
        if db:
            root_prefix=os.path.normcase(str(root.resolve()))+os.sep
            for (scope,) in db.execute("SELECT DISTINCT scope FROM pending_chunks"):
                if os.path.normcase(str(scope)).startswith(root_prefix) and scope not in scopes:raise ValueError("unlisted pending checkpoint scope")
        if db and db.execute("SELECT 1 FROM quality_regenerations WHERE state IN ('queued','running','prepared') AND plan LIKE ?",('%'+book+'%',)).fetchone():raise RuntimeError("historical quality replacement active")
        stats,candidates=_pool_plan(db,sorted(refs),sorted(pending)) if db else (dict.fromkeys(("published_refs","pending_refs","unique_assets","protected_assets","unreferenced_assets","removable_keys","removable_packs","removable_bytes"),0),[])
    failure=lib._failure_file()
    if failure.exists():
        with closing(_db(failure)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='retry_failures'").fetchone() and db.execute("SELECT 1 FROM retry_failures WHERE identity LIKE ?",('%'+book+'%',)).fetchone():raise RuntimeError("unsettled hard retry ledger")
            qc=db.execute("SELECT count(*) FROM failures WHERE book_id=? AND status='unresolved'",(book,)).fetchone()[0]
    else:qc=0
    index=lib.paths.data_dir()/"cache"/"reader-sentence-parts.sqlite3"
    if index.exists():
        with closing(_db(index)) as db:
            for manifest,audio in db.execute("SELECT path,audio FROM manifests"):
                if audio and Path(audio).resolve().is_relative_to(root) and not Path(manifest).resolve().is_relative_to(root):raise ValueError("legacy audio referenced by other manifest")
    marker={k:meta[k] for k in ("id","content_id","id_version","book_id_contract","name","work_id","canonical_ref","canonical_revision","canonical_content_sha256","source","file_md5","text_md5","file_size","md5","md5_version","md5_algo","total","created_at") if k in meta}
    marker.update(retired=True,retired_purged=True,chapters={})
    plan=dict(work_id=work,book_id=book,book_md5=md5,body_sha256=body_sha,body_bytes=body.stat().st_size,files=files,refs=sorted(refs),pending=sorted(pending),assets=candidates,stats=stats,qc_records=qc,marker=marker)
    plan["legacy_parts"]=legacy_parts
    if source:plan.update(source=source,root=str(root))
    return plan


def _public(plan,token):
    return dict(book_id=plan["book_id"],work_id=plan["work_id"],book_md5=plan["book_md5"],token=token,
        old_body_bytes=plan["body_bytes"],old_files=len(plan["files"]),old_file_bytes=sum(r["size"] for r in plan["files"].values()),
        preserved_quality_records=plan["qc_records"],source_bytes=(plan.get("source") or {}).get("size",0),source_sha256=(plan.get("source") or {}).get("sha256"),legacy_parts=plan.get("legacy_parts",0),**plan["stats"])


def preview(lib,work,book,md5,protected):
    with lib._BOOK_REGISTRATION_LOCK,lib._POOL_AUDIO_READ_LOCK:
        _guard(lib,work,book,md5,protected)
        path=_journal(lib,book)
        if path.exists():
            journal=json.loads(path.read_text(encoding="utf8"))
            if journal.get("work_id")!=work or journal.get("book_md5")!=md5:raise ValueError("retirement journal identity changed")
            return journal["result"] if journal.get("completed") else _public(journal["plan"],journal["token"])
        plan=_make_plan(lib,work,book,md5,protected);return _public(plan,_token(plan))


def _remove_legacy_index(lib,root):
    p=lib.paths.data_dir()/"cache"/"reader-sentence-parts.sqlite3"
    if not p.exists():return
    with closing(sqlite3.connect(p,timeout=3)) as db,db:
        for manifest,audio in db.execute("SELECT path,audio FROM manifests").fetchall():
            inside=Path(manifest).resolve().is_relative_to(root)
            if not inside and audio and Path(audio).resolve().is_relative_to(root):raise RuntimeError("external audio index appeared")
            if inside:
                for table in ("parts","occurrences","occurrence_scans"):db.execute(f"DELETE FROM {table} WHERE manifest=?",(manifest,))
                db.execute("DELETE FROM manifests WHERE path=?",(manifest,))


def _commit_assets(lib,plan,token):
    pool=lib.pool_corpus.get_pool();refs=plan["refs"];pending=plan["pending"];candidates=plan["assets"]
    if pool is None:
        if refs or pending or candidates:raise RuntimeError("asset pool missing")
        return dict(removed_keys=0,removed_assets=0,removed_packs=0,removed_bytes=0,retained_assets=0)
    with pool._tx() as db:
        db.execute("CREATE TABLE IF NOT EXISTS scoped_purge_receipts(token TEXT PRIMARY KEY,payload TEXT NOT NULL)")
        old=db.execute("SELECT payload FROM scoped_purge_receipts WHERE token=?",(token,)).fetchone()
        if old:return json.loads(old[0])
        # Build the missing reverse foreign-key index under the maintenance slot, not on an active GPU hot path.
        db.execute("CREATE INDEX IF NOT EXISTS keys_asset ON keys(asset)")
        # Verify the exact candidate set didn't grow unexpectedly after preview.
        _,actual=_pool_plan(db,refs,pending)
        if not set(actual)<=set(candidates):raise RuntimeError("scope changed after confirmation")
        for own,gen in refs:db.execute("DELETE FROM refs WHERE owner=? AND generation=?",(own,gen))
        for own,gen in pending:db.execute("DELETE FROM pending_chunks WHERE owner=? AND generation=?",(own,gen))
        db.execute("CREATE TEMP TABLE purge_candidates(id TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO purge_candidates VALUES (?)",[(x,) for x in candidates])
        db.execute("""CREATE TEMP TABLE purge_remove AS SELECT a.id,a.pack FROM assets a JOIN purge_candidates c USING(id)
          WHERE NOT EXISTS(SELECT 1 FROM refs WHERE asset=a.id) AND NOT EXISTS(SELECT 1 FROM pending_parts WHERE asset=a.id)
          AND NOT EXISTS(SELECT 1 FROM staged WHERE asset=a.id) AND NOT EXISTS(SELECT 1 FROM quality_approvals WHERE asset=a.id)
          AND NOT EXISTS(SELECT 1 FROM quality_regenerations WHERE expected_asset=a.id OR result_asset=a.id)""")
        keys=db.execute("DELETE FROM keys WHERE asset IN (SELECT id FROM purge_remove)").rowcount
        assets=db.execute("DELETE FROM assets WHERE id IN (SELECT id FROM purge_remove)").rowcount
        packs,nbytes=db.execute("SELECT count(*),coalesce(sum(bytes),0) FROM packs WHERE id IN (SELECT pack FROM purge_remove) AND NOT EXISTS(SELECT 1 FROM assets WHERE pack=packs.id)").fetchone()
        db.execute("DELETE FROM packs WHERE id IN (SELECT pack FROM purge_remove) AND NOT EXISTS(SELECT 1 FROM assets WHERE pack=packs.id)")
        result=dict(removed_keys=keys,removed_assets=assets,removed_packs=packs,removed_bytes=nbytes,retained_assets=len(candidates)-assets)
        db.execute("INSERT INTO scoped_purge_receipts VALUES (?,?)",(token,json.dumps(result)))
        return result


def apply(lib,work,book,md5,protected,token):
    _guard(lib,work,book,md5,protected)
    with lib._BOOK_REGISTRATION_LOCK,lib._POOL_AUDIO_READ_LOCK:
        if not lib.try_acquire_generation_slot():raise RuntimeError("worker busy")
        try:
            path=_journal(lib,book);root=(lib._root()/book).absolute()
            if path.exists():
                journal=json.loads(path.read_text(encoding="utf8"))
                if journal.get("token")!=token or journal.get("work_id")!=work or journal.get("book_md5")!=md5:raise ValueError("retirement confirmation changed")
                if journal.get("completed"):return journal["result"]
                plan=journal["plan"]
            else:
                # Already hold generation slot; the read-only plan skips only
                # its busy guard, never identity or ownership checks.
                plan=_make_plan_locked(lib,work,book,md5,protected)
                if _token(plan)!=token:raise ValueError("historical scope changed; preview again")
                journal=dict(token=token,work_id=work,book_md5=md5,plan=plan);lib._atomic_write_json(path,journal)
            if not work:
                source=Path(plan["source"]["path"]);root=Path(plan["root"])
                if source.resolve()!=source or source.parent!=(lib.paths.data_dir()/"novels").resolve() or root!=lib._storage_dir_for(book,source):raise RuntimeError("standalone scope changed")
                if source.exists() and (_sha(source)!=plan["source"]["sha256"] or source.stat().st_nlink!=1):raise RuntimeError("standalone source changed")
                for other in lib._load_index()["books"]:
                    if other==book:continue
                    m=lib._read_book(other)
                    if not m:raise ValueError("unverified other registration")
                    for field in ("source","legacy_source"):
                        src_meta=m.get(field) or {};other_src=src_meta.get("path") if isinstance(src_meta,dict) else src_meta
                        if other_src and Path(other_src).resolve()==source:raise RuntimeError("shared source appeared")
            if root.resolve()!=root or not root.is_dir():raise RuntimeError("historical directory changed")
            if any(book in key or Path(key).is_relative_to(root) for key in lib._POOL_AUDIO_LEASES):raise RuntimeError("historical audio playback active")
            # Check all remaining files before any unlink. Missing files after a
            # crash are safe because a durable exact plan exists.
            for relative,proof in plan["files"].items():
                f=_path(root,relative)
                if f.exists() and (_sha(f)!=proof["sha256"] or f.stat().st_nlink!=1):raise RuntimeError("historical file changed")
            bp=root/"book.json"
            if bp.exists() and _sha(bp)!=plan["body_sha256"]:
                current=lib.pool_corpus.read_manifest(bp)
                if current!=plan["marker"]:raise RuntimeError("historical text changed")
            # First remove all derivative occurrence indexes, then exact files,
            # then the candidate-only ref/key/asset transaction.
            _remove_legacy_index(lib,root)
            with lib._INDEX_LOCK:
                lib._load_index()["books"].pop(book,None);lib._save_index()
            if not bp.exists() or _sha(bp)==plan["body_sha256"]:lib._atomic_write_json(bp,plan["marker"])
            with lib._BOOK_LOCK:lib._BOOK_CACHE.pop(book,None)
            with lib._JOBS_LOCK:lib._JOBS.pop(book,None)
            with lib._VOICES_LOCK:lib._VOICES_CACHE.pop(book,None)
            with lib._STATS_LOCK:
                for key in [k for k in lib._STATS_CACHE if k[0]==book]:lib._STATS_CACHE.pop(key,None)
            for relative in plan["files"]:
                f=_path(root,relative)
                if f.exists():f.unlink()
            if not work and source.exists():source.unlink()
            result=_commit_assets(lib,plan,token)
            failure=lib._failure_file()
            if failure.exists():
                with closing(sqlite3.connect(failure,timeout=3)) as db,db:
                    db.execute("UPDATE failures SET status='resolved',resolution='retired_source',resolved_at=? WHERE book_id=? AND status='unresolved'",(lib.now_iso(),book))
            result=dict(_public(plan,token),**result,completed=True)
            lib._atomic_write_json(path,dict(token=token,work_id=work,book_md5=md5,completed=True,result=result))
            return result
        finally:lib.release_generation_slot()


def _make_plan_locked(lib,work,book,md5,protected):
    return _make_plan(lib,work,book,md5,protected,locked=True)
