"""On-demand read-only registered corpus inventory; actual deletion uses scoped purge."""
import json,re,sqlite3
from contextlib import closing
from pathlib import Path
from . import retirement_purge as purge


def _counts(lib,root):
    refs=[];scopes=[];legacy=0
    for folder in (root/"voices").glob("*"):
        if not folder.is_dir():continue
        scopes.append(lib.pool_corpus.checkpoint_scope_path(folder/"partial"))
        for path in (folder/"chapters").glob("*-*.json"):
            m=lib.pool_corpus.read_manifest(path)
            if not m:raise ValueError("unreadable corpus manifest")
            if lib.pool_corpus.is_virtual(m):
                if m.get("pool_owner")!=lib.pool_corpus.owner(path):raise ValueError("unverified corpus owner")
                refs.append([m["pool_owner"],m["pool_generation"]])
            else:
                ext=str(m.get("ext") or "")
                if not re.fullmatch(r"[a-zA-Z0-9]{1,5}",ext):raise ValueError("unknown legacy corpus format")
                audio=path.with_suffix("."+ext)
                if not audio.is_file() or audio.stat().st_size!=m.get("bytes"):raise ValueError("legacy audio absent or changed")
                legacy+=len(m.get("segments") or []) or int(m["count"])
    if not refs and not scopes:return dict(associated_assets=0,associated_parts=legacy,published_parts=0,pending_parts=0,legacy_parts=legacy,protected_assets=0)
    dbpath=lib.pool_corpus.root()/"pool.sqlite3"
    if not dbpath.exists():
        if refs:raise ValueError("shared asset database absent")
        return dict(associated_assets=0,associated_parts=legacy,published_parts=0,pending_parts=0,legacy_parts=legacy,protected_assets=0)
    with closing(purge._db(dbpath)) as db:
        # No BLOB data read. Published/pending occurrences counted once per stored reference.
        query="""WITH owners AS (SELECT json_extract(value,'$[0]') owner,json_extract(value,'$[1]') generation FROM json_each(?)),
        pp AS (SELECT p.asset FROM pending_parts p JOIN pending_chunks c USING(owner,generation) WHERE c.scope IN (SELECT value FROM json_each(?))),
        rr AS (SELECT r.asset FROM refs r JOIN owners USING(owner,generation)), all_assets AS (SELECT asset FROM rr UNION SELECT asset FROM pp)
        SELECT (SELECT count(*) FROM rr),(SELECT count(*) FROM pp),(SELECT count(*) FROM all_assets)"""
        published,pending,assets=db.execute(query,(json.dumps(refs),json.dumps(scopes))).fetchone()
    return dict(associated_assets=assets,associated_parts=legacy+published+pending,published_parts=published,pending_parts=pending,legacy_parts=legacy,protected_assets=None)


def inventory(lib,protected_ids,protected_md5s,protected_work_ids,page=1,page_size=50,protected_source_hashes=(),book_id=None,book_ids=None):
    """Main authority provides protection IDs/hashes, not a user-controlled delete scope."""
    with lib._BOOK_REGISTRATION_LOCK:
        keys=sorted(lib._load_index()["books"]);keys=[k for k in keys if k==book_id] if book_id else keys;keys=[k for k in keys if k in book_ids] if book_ids is not None else keys;total=len(keys);items=[];busy=lib.generation_busy()
        for key in keys[(page-1)*page_size:page*page_size]:
            row=dict(book_id=key,eligible=False,default_selected=False,reference_status="unknown",associated_assets=None,associated_parts=None,protected_assets=None)
            try:
                meta=lib._read_book(key);root=lib.locate(key)
                if not meta or not root:raise ValueError("registered metadata unavailable")
                digest=str(meta.get("md5") or "");work=str(meta.get("canonical_ref") or meta.get("work_id") or "")
                row.update(name=meta.get("name") or key,book_md5=digest,work_id=work)
                plan=None
                if key in protected_ids:row.update(reference_status="current",reason="current authority registration")
                elif work in protected_work_ids:row.update(reference_status="unknown",reason="authority work still exists; historical relation requires review")
                else:
                    matched=digest in protected_md5s or meta.get("file_md5") in protected_source_hashes or meta.get("text_md5") in protected_source_hashes
                    row.update(reference_status="same_content" if matched else "orphan",reason="authority fingerprint match requires exact proof" if matched else "no authority content match")
                    if busy:row.update(reason="worker active; preview unavailable")
                    else:
                        try:
                            plan=purge.preview(lib,work,key,digest,protected_ids)
                            row.update(eligible=True,default_selected=not matched,reason="exact owned scope verified",protected_assets=plan["protected_assets"],source_sha256=plan.get("source_sha256"))
                        except (ValueError,OSError,RuntimeError,sqlite3.Error,KeyError,TypeError) as exc:row.update(reference_status="unknown",reason=str(exc))
                if plan is not None:
                    row.update(associated_assets=plan["unique_assets"],associated_parts=plan["published_refs"]+plan["pending_refs"]+plan.get("legacy_parts",0),published_parts=plan["published_refs"],pending_parts=plan["pending_refs"],legacy_parts=plan.get("legacy_parts",0),protected_assets=plan["protected_assets"])
                elif busy and any(next((d/"chapters").glob("*-*.json"),None) is not None for d in (root/"voices").glob("*") if d.is_dir()):
                    row.update(counts_pending=True,reason=row.get("reason") or "worker active; corpus count deferred")
                else:
                    protected=row.get("protected_assets");row.update(_counts(lib,root));row["protected_assets"]=protected
            except (ValueError,OSError,RuntimeError,sqlite3.Error,KeyError,TypeError) as exc:
                row.update(eligible=False,default_selected=False,reference_status="unknown",reason=str(exc))
            items.append(row)
        return dict(books=items,page=page,page_size=page_size,total=total,active_blocked=busy)
