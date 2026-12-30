"""Per-edition and voice change feed. No audio is stored in the journal."""
import base64
import json
import uuid
from contextlib import closing
from datetime import datetime, timezone

from . import corpus_transfer as tr, identity, pool_corpus


def record(db, md5, voice, manifest, positions):
    scope = md5 + "/" + voice
    db.execute("INSERT OR IGNORE INTO audio_heads VALUES(?,?,0)", (scope, uuid.uuid4().hex))
    seq = db.execute("SELECT seq FROM audio_heads WHERE scope=?", (scope,)).fetchone()[0]
    for i in positions:
        seq = db.execute("""INSERT INTO audio_changes(scope,previous,chapter,chunk,position,generation,created)
            VALUES(?,?,?,?,?,?,?)""", (scope, seq, manifest["chapter"], manifest["chunk"], i,
            manifest["pool_generation"], datetime.now(timezone.utc).isoformat())).lastrowid
    db.execute("UPDATE audio_heads SET seq=? WHERE scope=?", (seq, scope))


def republish(meta, voice, old, new, publish):
    before = old["pool"]["parts"]
    positions = [i for i,p in enumerate(new["pool"]["parts"])
                 if i >= len(before) or before[i]["asset_id"] != p["asset_id"]]
    if not positions:
        return publish()
    with pool_corpus.get_pool()._tx() as db:
        record(db, meta.get("md5") or identity.book_md5(meta["chapters"]), voice, new, positions)
        publish()


def _history(db, book, voice):
    # Pre-journal targeted replacements still have occurrence records.
    for r in db.execute("""SELECT chapter,chunk,position FROM sense_checks
            WHERE book=? AND variant=? AND status='replaced'""", (book, voice)):
        yield list(r)
    for r in db.execute("""SELECT q.detail FROM quality_approvals q JOIN quality_regenerations r
            ON q.token=r.token WHERE r.state='succeeded'"""):
        d = json.loads(r[0])
        if d.get("book_id")==book and d.get("variant_id")==voice and "chunk" in (d.get("checkpoint") or {}):
            yield [d["chapter"],d["checkpoint"]["chunk"],-1]


def request(lib, book, md5, voice, action, cursor, keys):
    book = lib.validate_id(book)
    voice = lib.validate_variant(voice)
    meta = lib._read_book(book)
    if not meta or not md5 or meta.get("md5") != md5:
        raise ValueError("合成端书籍版本不匹配")
    lib.variant_entry(book, voice)
    pool = pool_corpus.get_pool()
    if not pool:
        raise ValueError("未找到共享池")
    scope = md5 + "/" + voice
    with closing(pool._checkpoint_connection()) as db:
        db.execute("BEGIN")
        head = db.execute("SELECT epoch,seq FROM audio_heads WHERE scope=?", (scope,)).fetchone()
        epoch, end = tuple(head) if head else ("",0)
        result = dict(book=book, md5=md5, voice=voice, cursor=dict(epoch=epoch,seq=end))
        if action == "audit":
            return result
        if action == "changes":
            after = cursor.get("seq",0)
            if cursor.get("epoch") and cursor["epoch"] != epoch or after > end:
                return dict(result, gap=True)
            changes = list(_history(db,book,voice)) if not cursor else []
            for row in db.execute("""SELECT seq,previous,chapter,chunk,position FROM audio_changes
                    WHERE scope=? AND seq>? ORDER BY seq LIMIT 2001""", (scope, after)):
                if row["previous"] != after:
                    return dict(result, gap=True)
                if len(changes)>=2000 and after!=cursor.get("seq",0):
                    break
                changes.append([row["chapter"],row["chunk"],row["position"]])
                after = row["seq"]
            if after!=end and len(changes)<2000:
                return dict(result,gap=True)
            result["cursor"]["seq"]=after
            return dict(result, changes=changes, more=after!=end)
        if action not in ("describe","fetch") or len(keys)>64 or (action=="fetch" and not 1<=len(keys)<=32):
            raise ValueError("分句请求范围错误")
        rows=[]
        manifests={}
        total_bytes=0
        for ch,k,pos in keys:
            if min(ch,k)<0 or pos < -1 or (action=="fetch" and pos<0):
                raise ValueError("句片位置错误")
            path=lib.chunk_manifest_path(book,voice,ch,k)
            if path not in manifests:manifests[path]=pool_corpus.read_manifest(path)
            m=manifests[path]
            cm=meta["chapters"].get(str(ch))
            if not cm or not pool_corpus.is_virtual(m) or m["pool_owner"]!=pool_corpus.owner(path):
                raise ValueError("变更块无法核验，保留本地录音")
            rec=m["pool"]
            if (m["chapter"],m["chunk"],m["variant_id"])!=(ch,k,voice) or len(m["segments"])!=len(rec["parts"]):
                raise ValueError("服务端分句范围不一致")
            for i in (range(len(rec["parts"])) if pos==-1 else [pos]):
                if i>=len(rec["parts"]):
                    raise ValueError("分句位置已变化")
                part=rec["parts"][i]
                seg=m["segments"][i]
                a=db.execute("""SELECT a.* FROM refs r JOIN assets a ON r.asset=a.id
                    WHERE r.owner=? AND r.generation=? AND r.position=? AND a.id=?""",
                    (m["pool_owner"],m["pool_generation"],i,part["asset_id"])).fetchone()
                if not a:
                    raise ValueError("语料引用已变化")
                row=dict(key=[ch,k,i],chapter_md5=cm["md5"],first=m["first"],count=m["count"],
                         index=seg["index"],part=seg["part_index"],text=seg.get("n_text") or seg["text"],
                         corrected=bool(seg.get("corrected")),raw=seg.get("raw_text"),sentence_md5=seg.get("md5"),
                         pack=a["pack"],asset=a["id"],generation=m["pool_generation"])
                if action=="fetch":
                    p=db.execute("SELECT * FROM packs WHERE id=?", (a["pack"],)).fetchone()
                    total_bytes+=len(p["blob"])
                    if len(keys)>1 and total_bytes>16*1024**2:
                        raise ValueError("分句下载批次过大")
                    tr._check_full(a,p,part,rec)
                    if tr.digest(p["blob"])!=p["id"]:
                        raise ValueError("源音频校验失败")
                    row.update(asset_info=tr._asset_dict(a),pack_info=tr._pack_dict(p),
                               blob=base64.b64encode(p["blob"]).decode("ascii"))
                rows.append(row)
        return dict(result,rows=rows)
