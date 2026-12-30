"""Consumer-side review and scoped publication of changed, downloaded sentence audio."""
import base64
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import quote

from synthesis.src.novel_tts.services import corpus_transfer as tr, corpus_receive, part_timing
from . import server as srv, bookid, edit_audio


def _require(ok, message="语料身份或版本不一致，请重新检查"):
    if not ok:
        raise srv.ApiError(409, message)


def _voices(lib, book):
    seen=set()
    roots=[lib.resolve_audio(book)]
    if book.get("canonical_ref"):
        for source in edit_audio.current_state(lib,book).get("sources",[]):
            if source.get("work_id")==book["canonical_ref"]:
                roots.append(lib.resolve_audio(book,canonical_header=source))
    for root in roots:
        if not root or not root.is_dir() or root in seen:
            continue
        seen.add(root)
        yield from _directory(lib,root)


def _directory(lib,root):
    for folder in [root, *lib._iter_voice_dirs(root)]:
        path = folder / "index.json"
        if not path.is_file() or not srv.is_within(path, root) or path.is_symlink() or folder.is_symlink():
            continue
        index = srv.read_json_file(path, {})
        if index.get("variant_id") and index.get("book_id"):
            yield tr.owner_for(folder), folder, index


def _book(lib,book_id):
    book=lib.get_book_raw(book_id)
    if book.get("canonical_ref"):
        header=lib._canonical_call("canonical_summary",book["canonical_ref"])
        _require(header.get("complete"),"正在编辑或正文不完整")
        _require(header.get("revision") and header.get("work_id",book["canonical_ref"])==book["canonical_ref"])
        book=dict(book,revision=header["revision"],_review_md5=header.get("book_md5"))
    return book


def _current_md5(lib,book):
    # canonical_summary reads the revision and digest in one SQL snapshot.
    # book_content_identity would render and split the entire novel again.
    if book.get("canonical_ref") and book.get("_review_md5"):
        return book["_review_md5"]
    return lib.book_content_identity(book)["book_md5"]


class Review:
    def __init__(self, lib, book_id, req):
        self.lib, self.book_id = lib, book_id
        self.book = book = _book(lib,book_id)
        self.service = req["service_id"]
        self.base = srv.normalize_service_url(lib._service_raw(self.service)["url"])
        self.key = req["voice_key"]
        self.folder = next((p for k,p,_ in _voices(lib,book) if k==self.key),None)
        _require(self.folder is not None)
        self.path = self.folder/"index.json"
        self.original = self.path.read_bytes()
        self.index = json.loads(self.original)
        self.current = _current_md5(lib,book)
        self.md5 = self.index.get("book_md5") or self.current
        _require(self.md5 and self.current)
        self.edited = self.current != self.md5
        self.texts = {}
        if self.edited:
            state = edit_audio.current_state(lib,book)
            _require(edit_audio.source_header(lib,book,state,self.folder,self.index),
                     "正文不同且缺少本书编辑来源证明，已保留本地录音")
        self.voice, self.remote = self.index["variant_id"], self.index["book_id"]
        self.url = "/api/v1/reader/books/"+quote(self.remote,safe="")+"/audio-changes"
        self.scope = tr.digest(tr.dumps([self.base,self.remote,self.md5,self.voice,self.current]))
        self.chunks = {}
        for chapter in self.index["chapters"]:
            for chunk in chapter["chunks"]:
                key = (chapter.get("remote_index",chapter["index"]),chunk["index"])
                _require(key not in self.chunks, "章节映射不唯一")
                self.chunks[key] = (chapter,chunk)
        self.pool = srv._pool_backend()[0]

    def call(self, action, keys=(), cursor=None):
        data = self.lib._tts_post_json(self.base,self.url,dict(md5=self.md5,voice=self.voice,
                                            action=action,keys=keys,cursor=cursor or {}))
        _require((data.get("book"),data.get("md5"),data.get("voice"))==(self.remote,self.md5,self.voice))
        return data

    def local(self,key):
        ch,k = key
        chapter,chunk = self.chunks[key]
        path = self.folder/f"c{int(chapter['index']):04d}-{int(k):03d}.json"
        _require(not path.is_symlink() and chunk.get("manifest",path.name)==path.name)
        raw = path.read_bytes()
        m = json.loads(raw)
        _require(m.get("portable_pool_transfer")==1 and m.get("source_book_id")==self.remote
                 and m.get("source_variant_id")==self.voice and m.get("remote_chapter")==ch
                 and m.get("source_chapter_md5")==chapter["md5"] and m.get("chunk")==k
                 and m.get("pool_owner")==tr.owner_for(path)
                 and len(m["pool"]["parts"])==len(m["segments"]),
                 "仅支持已下载、来源和分句位置可核验的共享池语料")
        return path,raw,m

    def validate(self,m,row):
        ch,k,i = row["key"]
        _require(type(i) is int and 0<=i<len(m["segments"]))
        seg = m["segments"][i]
        _require((row["chapter_md5"],row["first"],row["count"],row["index"],row["part"])==
                 (m["source_chapter_md5"],m["first"],m["count"],seg["index"],seg["part_index"]))
        if row["text"]!=(seg.get("n_text") or seg["text"]):
            _require(row.get("corrected") and seg.get("md5") and seg.get("raw_text")
                     and row.get("sentence_md5")==seg["md5"] and row.get("raw")==seg["raw_text"])
        return m["pool"]["parts"][i]["asset_id"]

    def compatible(self,m,row):
        if not self.edited:
            return True
        ch=m["chapter"]
        if ch not in self.texts:
            self.texts[ch]=edit_audio.chapter_texts(self.lib,self.book,ch)
        idx=row["index"]
        seg=m["segments"][row["key"][2]]
        return (0<=idx<len(self.texts[ch]) and bool(seg.get("md5"))
                and seg["md5"]==bookid.sentence_md5(self.texts[ch][idx]))

    def guard(self):
        self.lib._check_pool_migration_idle()
        _require(not self.lib._running_sync_jobs_locked(), "本地下载或维护正在运行，请稍后更新")
        book = _book(self.lib,self.book_id)
        _require(book.get("canonical_ref")==self.book.get("canonical_ref")
                 and book.get("revision")==self.book.get("revision")
                 and _current_md5(self.lib,book)==self.current
                 and any(k==self.key and p==self.folder for k,p,_ in _voices(self.lib,book))
                 and self.path.read_bytes()==self.original, "检查后本地版本已改变，请重新检查")

    def check(self,full):
        current = self.index.get("audio_change_cursors",{}).get(self.scope,{})
        pending = self.index.get("audio_change_pending",{}).get(self.scope,[])
        keys = set()
        if full:
            head = self.call("audit")["cursor"]
            keys.update((ch,k,-1) for ch,k in self.chunks)
        else:
            keys.update(tuple(key) for key in pending if tuple(key[:2]) in self.chunks)
            head = current
            while True:
                data = self.call("changes",cursor=head)
                _require(not data.get("gap"),"合成端记录不连续，请明确选择全量核验")
                for key in data["changes"]:
                    if tuple(key[:2]) in self.chunks:
                        keys.add(tuple(key))
                _require(not data["more"] or data["cursor"]["seq"]>head.get("seq",0))
                head = data["cursor"]
                if not data["more"]:
                    break
        keys = sorted(k for k in keys if k[2]==-1 or (*k[:2],-1) not in keys)
        items = []
        skipped = 0
        with closing(self.pool._checkpoint_connection()) as db:
            for start in range(0,len(keys),32):
                batch = keys[start:start+32]
                local = {key:self.local(key)[2] for key in {x[:2] for x in batch}}
                wanted = {(ch,k,i) for ch,k,pos in batch for i in
                          (range(len(local[ch,k]["segments"])) if pos==-1 else [pos])}
                for row in self.call("describe",batch)["rows"]:
                    key = tuple(row["key"])
                    _require(key in wanted)
                    wanted.remove(key)
                    m = local[key[:2]]
                    asset = self.validate(m,row)
                    old = db.execute("""SELECT a.pack FROM refs r JOIN assets a ON r.asset=a.id
                        WHERE r.owner=? AND r.generation=? AND r.position=? AND r.asset=?""",
                        (m["pool_owner"],m["pool_generation"],key[2],asset)).fetchone()
                    _require(old, "本地语料引用不完整")
                    if old[0]!=row["pack"]:
                        if not self.compatible(m,row):
                            skipped+=1
                            continue
                        items.append(dict(key=key,old=asset,pack=row["pack"],generation=row["generation"],
                                          index=row["index"],part=row["part"],text=row["text"],
                                          chapter=self.chunks[key[:2]][0]["index"]))
                _require(not wanted,"服务端未返回全部请求位置，未推进同步记录")
        # Save outstanding positions with the watermark, including audit-only discoveries.
        outstanding = [list(item["key"]) for item in items]
        if outstanding!=pending or head!=current:
            with self.lib.lock:
                self.guard()
                self.index.setdefault("audio_change_cursors",{})[self.scope] = head
                self.index.setdefault("audio_change_pending",{})[self.scope] = outstanding
                srv.atomic_write_bytes(self.path,tr.dumps(self.index))
        return dict(items=items,checked=len(keys),full=full,scope=self.scope,skipped=skipped,edited=self.edited)

    def fetch_rows(self,keys):
        try:
            rows=self.call("fetch",keys)["rows"]
        except srv.ApiError as exc:
            detail=exc.extra.get("remote_detail","")
            if len(keys)<2:raise
            if detail=="分句下载批次过大":
                mid=len(keys)//2
                return self.fetch_rows(keys[:mid])+self.fetch_rows(keys[mid:])
            if detail!="分句请求范围错误":raise
            # Older producers only accept one position per request.
            with ThreadPoolExecutor(4) as executor:
                return [r for part in executor.map(lambda k:self.fetch_rows([k]),keys) for r in part]
        _require([tuple(r["key"]) for r in rows]==keys,"下载位置不完整或顺序已变化")
        return rows

    def fetch(self, choice, m, row=None):
        key = tuple(choice["key"])
        if row is None:row, = self.fetch_rows([key])
        _require(tuple(row["key"])==key and self.validate(m,row)==choice["old"]
                 and row["generation"]==choice["generation"] and row["pack"]==choice["pack"])
        _require(self.compatible(m,row),"本地该句已编辑，保留原音")
        a,p = tr._asset_dict(row["asset_info"]),tr._pack_dict(row["pack_info"])
        blob = base64.b64decode(row["blob"],validate=True)
        _require(p["id"]==row["pack"]==tr.digest(blob) and p["bytes"]==len(blob)
                 and a["id"]==row["asset"],"下载音频校验失败")
        tr._check_full(a,p,a,m["pool"])
        return a,p,blob,row

    def prepare_chunk(self,key,selected,downloaded):
        ch,k = key
        path,raw,m = self.local(key)
        chapter,chunk = self.chunks[key]
        assets,packs,blobs = {},{},{}
        for choice in selected:
            a,p,blob,row = self.fetch(choice,m,downloaded[tuple(choice["key"])])
            if row.get("corrected"):
                idx=choice["key"][2]
                m["segments"][idx].update(text=row["text"],n_text=row["text"],corrected=True)
                m["pool"]["parts"][idx].update(key="",reuse_key="",reuse_excluded="manual_qc")
            assets[a["id"]],packs[p["id"]],blobs[p["id"]] = a,p,blob
            part_timing.replace_part(m,choice["key"][2],a["id"],a["count"])
        # Fill unchanged positions locally. Only the selected compressed packs crossed the network.
        with closing(self.pool._checkpoint_connection()) as db:
            for part in m["pool"]["parts"]:
                aid = part["asset_id"]
                if aid not in assets:
                    a = tr._asset_dict(db.execute("SELECT * FROM assets WHERE id=?",(aid,)).fetchone())
                    p = db.execute("SELECT * FROM packs WHERE id=?",(a["pack"],)).fetchone()
                    _require(tr.digest(p["blob"])==p["id"],"本地音频校验失败")
                    assets[aid],packs[p["id"]],blobs[p["id"]] = a,tr._pack_dict(p),p["blob"]
        m["chapter"]=ch
        m["remote_generation"]=selected[0]["generation"]
        tr._validate_chunks([m],assets,packs,ch,self.voice,{k:chunk})
        item=corpus_receive._prepared(self.remote,ch,chapter["md5"],self.voice,chapter["index"],
                                      self.folder,None,[m],assets,packs,blobs)
        return item,path,raw,chunk

    def publish(self,prepared,metrics):
        # Pin the complete new recipes before touching any existing files.
        # Keep old refs until every manifest and the one book index are durable.
        tick=time.perf_counter()
        with closing(tr.ReceiveWriter()) as writer,self.lib.lock:
            tr._elapsed(metrics,"lock",tick)
            tick=time.perf_counter()
            self.guard()
            for _,path,raw,_ in prepared:
                _require(path.read_bytes()==raw,"下载期间本地语料已改变，请重新检查")
            tr._elapsed(metrics,"guard",tick)
            results=corpus_receive._commit(self.pool,[p[0] for p in prepared],writer,metrics)
            tick=time.perf_counter()
            saved=[];retire=[]
            def publish_manifest(pair):
                (_,path,raw,chunk),(_,manifests)=pair
                (target,m),=manifests
                _require(target==path and path.read_bytes()==raw)
                old=json.loads(raw)
                chunk.update(duration_ms=m["duration_ms"],bytes=m["bytes"])
                srv.atomic_write_bytes(path,tr.dumps(m)+b"\n")
                saved.append((path,raw))
                if old.get("pool_generation") and old["pool_generation"]!=m["pool_generation"]:
                    retire.append((old["pool_owner"],old["pool_generation"]))
            try:
                pairs=zip(prepared,results,strict=True)
                if len(prepared)<4:
                    for pair in pairs:publish_manifest(pair)
                else:
                    # _commit guarantees unique paths. Join even on failure before rollback.
                    with ThreadPoolExecutor(4) as executor:
                        list(executor.map(publish_manifest,pairs))
                tr._elapsed(metrics,"manifest",tick)
                tick=time.perf_counter()
                self.index["updated_at"]=srv.now_iso()
                content=tr.dumps(self.index)
                srv.atomic_write_bytes(self.path,content)
                self.original=content
                tr._elapsed(metrics,"index",tick)
            except Exception:
                for path,raw in reversed(saved):srv.atomic_write_bytes(path,raw)
                raise
            tick=time.perf_counter()
            if retire:
                try:
                    with writer.transaction(self.pool) as db:
                        db.executemany("DELETE FROM refs WHERE owner=? AND generation=?",retire)
                except (OSError,ValueError,sqlite3.Error,RuntimeError):
                    srv.LOG.warning("语料更新已提交，旧引用暂留",exc_info=True)
            tr._elapsed(metrics,"retire",tick)
            tick=time.perf_counter()
        tr._elapsed(metrics,"close",tick)


def handle(lib,book_id,req):
    try:
        if req["action"]=="voices":
            return dict(voices=[dict(key=k,name=i.get("voice_name") or i["variant_id"],variant=i["variant_id"])
                                for k,_,i in _voices(lib,_book(lib,book_id))])
        review=Review(lib,book_id,req)
        if req["action"] in ("check","audit"):
            return review.check(req["action"]=="audit")
        _require(req["scope"]==review.scope)
        selected=req["items"]
        _require(0<len(selected)<=128)
        if req["action"]=="preview":
            choice,=selected
            key=tuple(choice["key"][:2])
            _,p,blob,_=review.fetch(choice,review.local(key)[2])
            return dict(format=p["format"],data=base64.b64encode(blob).decode("ascii"))
        _require(req["action"]=="apply")
        groups={}
        for choice in selected:
            key=tuple(choice["key"][:2])
            groups.setdefault(key,[]).append(choice)
        keys=[tuple(c["key"]) for c in selected]
        _require(len(set(keys))==len(keys),"重复的语料位置")
        fetch_time=prepare_time=write_time=0.
        metrics={}
        prepared=[]
        pending=set()
        def flush():
            nonlocal write_time
            if not prepared:return
            tick=time.monotonic()
            review.publish(prepared,metrics)
            write_time+=time.monotonic()-tick
            prepared.clear()
            pending.clear()
        for start in range(0,len(keys),32):
            batch=keys[start:start+32]
            tick=time.monotonic()
            downloaded=dict(zip(batch,review.fetch_rows(batch),strict=True))
            fetched=time.monotonic()
            fetch_time+=fetched-tick
            prior=write_time
            for key in dict.fromkeys(k[:2] for k in batch):
                # A split chunk must read the previously published recipe.
                if key in pending:flush()
                choices=[c for c in groups[key] if tuple(c["key"]) in downloaded]
                item=review.prepare_chunk(key,choices,downloaded)
                if sum(p[0].size for p in prepared)+item[0].size>corpus_receive.GROUP_BYTES:flush()
                prepared.append(item)
                pending.add(key)
            prepare_time+=time.monotonic()-fetched-(write_time-prior)
        flush()
        return dict(updated=len(selected),fetch_sec=fetch_time,prepare_sec=prepare_time,write_sec=write_time,
                    write_ms=metrics)
    except (OSError,ValueError,TypeError,KeyError,IndexError,sqlite3.Error) as exc:
        raise srv.ApiError(409,"更新中断，请重新检查。"+str(exc)[:180]) from exc
