"""Read-only proof-based reader storage audit; never implicitly delete user data.

Run after verified canonical migration, ideally with the service stopped:
  python scripts/reader_storage_audit.py --data-dir data

Temporary test trees may use execute_temp_plan() to exercise the deletion phase.
Production application requires independent review of the exact plan/paths.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from contextlib import closing
import tempfile

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from ebook_crawler.book_text import render_book_text
from reader_app import bookid

GENERATED=re.compile(r"^(?:edition|published)-[0-9a-f]{32}\.txt$|^revision-[0-9a-f]{32}-[0-9a-f]{32}-[0-9a-f]{12}\.txt$",re.I)


def _json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _ro(path):
    conn=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    conn.row_factory=sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _canonical(db,key):
    row=db.execute("SELECT * FROM books WHERE id=?",(key,)).fetchone()
    if row is None or not row["total_chapters"] or row["crawled_chapters"]!=row["total_chapters"]:return None
    chapters=[dict(r) for r in db.execute("""
        SELECT c.id,c.legacy_idx AS idx,c.seq AS ordinal,c.title,c.url,
        'chapter' AS kind,c.volume_title_override,c.volume_id,
        COALESCE(v.title,'') AS volume_title,v.seq AS volume_seq,cc.content AS content
        FROM chapters c JOIN chapter_contents cc ON cc.chapter_id=c.id
        LEFT JOIN volumes v ON v.id=c.volume_id WHERE c.book_id=?
    """,(key,))]
    volumes=[dict(r) for r in db.execute("""
        SELECT id,legacy_idx AS idx,title,url,'volume' AS kind,'' AS content FROM volumes WHERE book_id=?
    """,(key,))]
    text=render_book_text(dict(row),sorted(chapters+volumes,key=lambda r:int(r["idx"])))
    parsed=bookid.parse_book(text)
    summary=bookid.parse_book_identity(text)["summary"]
    return dict(book_md5=summary["book_md5"],chapter_md5s=[c["md5"] for c in summary["chapters"]],
                chapter_titles=[c["title"] for c in parsed["chapters"]],
                volume_titles=[v["title"] for v in parsed["volumes"]])


def _hash(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
    return h.hexdigest()


def _values(value):
    if isinstance(value,str):yield value
    elif isinstance(value,dict):
        for item in value.values():yield from _values(item)
    elif isinstance(value,list):
        for item in value:yield from _values(item)


def audit(data_dir:Path):
    data=Path(data_dir).resolve()
    reader=data/"reader";books_root=(reader/"books").resolve()
    doc=_json(reader/"library.json")
    files={p.name.casefold():p.resolve() for p in books_root.glob("*.txt")
           if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(books_root)}
    refs={k:[] for k in files};proofs={};legacy_proofs={};legacy_refs={};blocked=[];current=[]
    def add_refs(value,label):
        for string in _values(value):
            lowered=string.casefold()
            for name in files.keys():
                if name in lowered and label not in refs[name]:refs[name].append(label)
            for key in legacy_proofs:
                if key.casefold() in lowered:
                    hits=legacy_refs.setdefault(key,[])
                    if label not in hits:hits.append(label)
    def path_of(value):
        p=Path(str(value or ""))
        return (p if p.is_absolute() else reader/p).resolve()
    with closing(_ro(data/"library.sqlite3")) as db:
        for b in doc.get("books",[]):
            key=b.get("canonical_ref")
            verified=_canonical(db,key) if key else None
            content=b.get("content") or {}
            if (not verified or content.get("book_md5")!=verified["book_md5"] or
                    [c.get("md5") for c in content.get("chapters",[])]!=verified["chapter_md5s"]):
                blocked.append("unverified-current-reader:"+str(b.get("id")))
            else:current.append(str(key))
            for proof in b.get("legacy_migrations") or []:
                if verified and proof.get("work_id")==key and proof.get("reader_id"):
                    legacy_proofs[proof["reader_id"]]=proof
                    if proof.get("path"):
                        path=Path(proof["path"]).resolve()
                        if path.is_relative_to(books_root) and files.get(path.name.casefold())==path:
                            proofs[path.name.casefold()]=proof
            value=b.get("book_path")
            if value:
                path=path_of(value);name=path.name.casefold()
                if name in files and files[name]==path and (not verified or name not in proofs):
                    refs[name].append("current-reader:"+str(b.get("id")))
    # The primary catalogue is treated above. All other JSON references,
    # including .bak, run/task journals and hidden corpus views, are conservative
    # blockers; no unknown references are assumed obsolete.
    add_refs(doc.get("legacy_audio_views",[]),"reader legacy audio view")
    for root in [data,data.parent/"run"]:
        if not root.is_dir():continue
        for p in root.rglob("*"):
            if not p.is_file() or p.is_symlink() or p==reader/"library.json":continue
            if not (p.suffix.lower()==".json" or p.name.lower().endswith(".json.bak")):continue
            try:
                if p.stat().st_size>64*1024*1024:
                    blocked.append("metadata-too-large:"+str(p.relative_to(root)));continue
                add_refs(_json(p),str(p))
            except (OSError,ValueError):
                blocked.append("unreadable-metadata:"+str(p.relative_to(root)))
    edition_candidates=[]
    sqlite_path=reader/"reading.sqlite3"
    if sqlite_path.is_file():
        with closing(_ro(sqlite_path)) as db:
            for row in db.execute("SELECT id,signature,revision,tail FROM editions"):
                legacy=legacy_proofs.get(row["id"])
                # An edition signature that has not been covered by migration
                # proof remains a reference, even if the old library.json row
                # was removed.
                if not legacy:
                    add_refs(row["signature"],"legacy-edition:"+row["id"])
                    edition_candidates.append(dict(id=row["id"],eligible=False,reason="no verified migration"))
                    continue
                raw="".join(r[0]+r[1] for r in db.execute("SELECT prefix,body FROM sections WHERE book=? ORDER BY seq",(row["id"],)))+row["tail"]
                summary=bookid.parse_book_identity(raw)["summary"]
                same=(summary["book_md5"]==legacy.get("book_md5") and
                      summary["text_md5"]==legacy.get("text_md5") and
                      [c["md5"] for c in summary["chapters"]]==legacy.get("chapter_md5s"))
                work=legacy["work_id"]
                old_assets={r[0] for r in db.execute("SELECT asset FROM shelf_speech WHERE book=?",(row["id"],))}
                new_assets={r[0] for r in db.execute("SELECT asset FROM shelf_speech WHERE book=?",(work,))}
                changes={tuple(r) for r in db.execute("SELECT chapter,position FROM corrections WHERE book=?",(row["id"],))}
                moved={tuple(r) for r in db.execute("SELECT chapter,position FROM edited_positions WHERE book=?",(work,))}
                old_repairs={tuple(r) for r in db.execute("SELECT chapter,position,original_asset,replacement FROM shelf_sentence_audio WHERE book=? AND revision=?",(row["id"],legacy.get("revision")))}
                new_repairs={tuple(r) for r in db.execute("SELECT chapter,position,original_asset,replacement FROM shelf_sentence_audio WHERE book=? AND revision=?",(work,legacy.get("canonical_revision")))}
                progress=_json(reader/"progress.json").get("items",{})
                marks=_json(reader/"bookmarks.json").get("items",{})
                state_ok=(old_assets<=new_assets and changes<=moved and old_repairs<=new_repairs and
                          "lib:"+row["id"] not in progress and "lib:"+row["id"] not in marks)
                edition_candidates.append(dict(id=row["id"],eligible=bool(same and state_ok),
                                              reason="verified current migration and state" if same and state_ok else "identity/state not confirmed"))
    # Check path/file/source-related (never materialize content) fields in other
    # SQLite stores. Unknown schema/query errors block all deletion.
    for db_path in (p for p in data.rglob("*") if p.is_file() and p.suffix.lower() in {".sqlite3",".sqlite",".db"}):
        if db_path.resolve()==sqlite_path.resolve() or db_path.is_symlink():continue
        try:
            with closing(_ro(db_path)) as db:
                for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                    quoted='"'+table.replace('"','""')+'"'
                    for c in db.execute("PRAGMA table_info("+quoted+")"):
                        col=c["name"]
                        if not re.search(r"path|file|source|root|scope|payload|metadata|manifest|directory|url",col,re.I):continue
                        qcol='"'+col.replace('"','""')+'"'
                        for value, in db.execute(f"SELECT {qcol} FROM {quoted} WHERE typeof({qcol})='text'"):
                            add_refs(value,str(db_path)+":"+table+"."+col)
        except (OSError,sqlite3.Error):
            blocked.append("unreadable-reference-db:"+str(db_path))
    candidates=[]
    for name,path in files.items():
        proof=proofs.get(name);digest=_hash(path);size=path.stat().st_size
        verified=bool(proof and proof.get("source_sha256")==digest and proof.get("size")==size)
        generated=bool(GENERATED.fullmatch(path.name))
        eligible=not blocked and not refs[name] and (verified or (generated and not proof))
        candidates.append(dict(path=str(path),sha256=digest,bytes=size,
            verified_migration=verified,generated=generated,references=refs[name],eligible=bool(eligible)))
    for row in edition_candidates:
        row["references"]=legacy_refs.get(row["id"],[])
        if blocked or row["references"]:row["eligible"]=False
    plan=dict(data_dir=str(data),verified_current=len(current),blockers=sorted(set(blocked)),
              files=sorted(candidates,key=lambda x:x["path"]),legacy_editions=edition_candidates,
              destructive=False)
    plan["plan_token"]=hashlib.sha256(json.dumps(plan,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    return plan


def execute_temp_plan(plan):
    """Exercise exact deletion mechanics only in a system temporary test tree."""
    data=Path(plan["data_dir"]).resolve()
    temp=Path(tempfile.gettempdir()).resolve()
    if not data.is_relative_to(temp) or data==temp:
        raise ValueError("Production cleanup requires separately approved execution of exact audited paths")
    fresh=audit(data)
    if fresh["plan_token"]!=plan["plan_token"] or fresh["blockers"]:
        raise ValueError("Cleanup plan changed; rerun audit")
    root=(data/"reader"/"books").resolve()
    removed=[]
    db_path=data/"reader"/"reading.sqlite3"
    ids=[x["id"] for x in fresh["legacy_editions"] if x["eligible"]]
    if ids:
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            for key in ids:
                conn.execute("DELETE FROM corrections WHERE book=?",(key,))
                conn.execute("DELETE FROM sections WHERE book=?",(key,))
                conn.execute("DELETE FROM editions WHERE id=?",(key,))
    for item in fresh["files"]:
        if not item["eligible"]:continue
        path=Path(item["path"])
        if path.is_symlink() or not path.resolve().is_relative_to(root) or _hash(path)!=item["sha256"]:
            raise ValueError("Candidate path changed")
        path.unlink()
        removed.append(str(path))
    return {"files":removed,"legacy_editions":ids}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir",required=True,type=Path)
    args=parser.parse_args()
    print(json.dumps(audit(args.data_dir),ensure_ascii=False,indent=2))

if __name__=="__main__":
    main()
