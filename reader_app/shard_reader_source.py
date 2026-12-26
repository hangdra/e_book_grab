"""Read-only canonical Reader corpus as a shard source (no local TTS model).

The adapter is strictly content-ID/voice/grid scoped. It never publishes
source registrations, starts synthesis, adopts outside files, or writes the
Reader index. Existing central pool and direct mounted assets have one wire
format; original compressed bytes are copied only from exact verified refs.
"""
from __future__ import annotations
from collections import OrderedDict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
from . import bookid
from .server import _reader_pool_roots,is_within
from .manage_catalog import reader_row
from synthesis.src.novel_tts.services import corpus_transfer as tr, corpus_transfer_v2 as v2, corpus_shard_v1 as shard,identity

_CACHE=OrderedDict();_LOCK=threading.RLock()


def _stamp(p):
    s=p.stat();return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)


def _cached_snapshot(service,head):
    key=(str(service.db.path),head["work_id"],head["revision"],head["book_md5"])
    with _LOCK:
        found=_CACHE.get(key)
        if found is not None:_CACHE.move_to_end(key);return found
    snap=service.canonical_snapshot(head["work_id"])
    if (snap["revision"],snap["book_md5"])!=(head["revision"],head["book_md5"]):
        raise tr.TransferError("本机规范正文已修改")
    with _LOCK:
        _CACHE[key]=snap
        while len(_CACHE)>2:_CACHE.popitem(last=False)
    return snap


class ReaderSource:
    def __init__(self,shelf,book_id,*,catalog=None):
        if not isinstance(book_id,str) or not re.fullmatch(r"bk_[0-9a-f]{32}",book_id):
            raise FileNotFoundError("需要准确当前正文ID")
        self.shelf=shelf;self.service=shelf.canonical_service
        head=self.service.canonical_summary(book_id)
        if head.get("book_id")!=book_id or not head.get("complete"):
            raise FileNotFoundError("本机当前正文版本不存在")
        self.head=head;self.book_id=book_id
        self._POOL_AUDIO_READ_LOCK=shelf.sync_guard
        snap=self.snap=_cached_snapshot(self.service,head)
        self.book=reader_row(shelf,head["work_id"])[0]
        audio=shelf.resolve_audio(self.book)
        if audio is None or not audio.is_dir() or not is_within(audio,shelf.dir):
            raise FileNotFoundError("没有本机管理的朗读数据目录")
        self.audio=audio.resolve();self.catalog=catalog
        if catalog is None:
            from .mounted_corpus import open_catalog
            self.catalog=open_catalog(create=False)
        self.central=None;self.pack_locations={}
        registered=snap.get("registered_chapters")
        if not registered:
            registered=[dict(index=i,title=c.get("title",""),sentences=bookid.chapter_sentences(c))
                        for i,c in enumerate(snap["chapters"])]
        self.chapters={}
        for row in registered:
            ci=int(row["index"]);sentences=row["sentences"]
            self.chapters[str(ci)]=dict(index=ci,title=row["title"],sentences=sentences,
                        md5=identity.chapter_md5(sentences),chars=sum(map(len,sentences)))
        self.voices={};duplicates=set()
        paths=list(shelf._corpus_index_paths(self.audio))
        if self.catalog:
            mounted_scopes=self.catalog.scopes_under(self.audio)
            paths=list(dict.fromkeys([*paths,*(Path(scope)/"index.json" for scope in mounted_scopes)]))
        for fp in paths:
            fp=Path(fp)
            if fp.is_symlink() or not is_within(fp,self.audio):continue
            try:
                if fp.is_file():
                    before=_stamp(fp);idx=json.loads(fp.read_bytes())
                    if before!=_stamp(fp):continue
                else:
                    before=None;idx=self.catalog.index_for_scope(str(fp.parent.resolve())) if self.catalog else None
                    if not idx:continue
                if (idx.get("book_id"),idx.get("book_md5"))!=(book_id,head["book_md5"]):continue
                voice=str(idx.get("variant_id") or "")
                if not voice or len(voice)>160:continue
                chapters=idx.get("chapters")
                if not isinstance(chapters,list):continue
                mapping={}
                for row in chapters:
                    ci=row.get("index")
                    if type(ci) is not int or ci in mapping or row.get("md5")!=self.chapters.get(str(ci),{}).get("md5"):
                        raise ValueError("source index geometry")
                    mapping[ci]=row
                if not mapping:continue
                if voice in self.voices:duplicates.add(voice)
                else:self.voices[voice]=dict(root=fp.parent,fp=fp,stamp=before,index=idx,chapters=mapping)
            except (OSError,ValueError,TypeError,AttributeError):continue
        # Different native/migrated grids under the same variant must not be
        # merged or represented as one source. Select only unambiguous voices.
        for voice in duplicates:self.voices.pop(voice,None)
        if not self.voices:raise FileNotFoundError("没有可证明当前正文/音色匹配的本机朗读索引")
        self.meta=dict(id=book_id,md5=head["book_md5"],canonical_ref=head["work_id"],
                       canonical_revision=head["revision"],chapters=self.chapters,name=head["name"])

    def validate_id(self,b):
        if b!=self.book_id:raise tr.TransferError("源身份变化")
        return b

    def _read_book(self,b):
        self.validate_id(b)
        current=self.service.canonical_summary(self.head["work_id"])
        if (current.get("book_id"),current.get("book_md5"),current.get("revision"))!=(self.book_id,self.head["book_md5"],self.head["revision"]):
            raise tr.TransferError("源正文修订已变化")
        return self.meta

    def _validate_canonical_snapshot_header(self,m):
        if m is not self.meta:raise tr.TransferError("源身份变化")

    def _load_voices(self,b):
        self.validate_id(b)
        return dict(voices=self.voices)

    def _voice(self,voice):
        if not voice:voice=next(iter(self.voices))
        v=self.voices.get(voice)
        if not v:raise tr.TransferError("源音色索引不存在")
        actual=_stamp(v["fp"]) if v["fp"].is_file() else None
        if actual!=v["stamp"]:raise tr.TransferError("源音色索引已变化")
        return voice,v

    def _read_summary(self,b,voice,ch):
        self.validate_id(b);voice,v=self._voice(voice)
        c=v["chapters"].get(ch,{})
        return dict(md5=c.get("md5"),chunks=c.get("chunks") or [])

    def _chunk_candidates(self,cm,summary):
        if summary.get("md5")!=cm["md5"]:return []
        out=[];seen=set();end=0
        for row in sorted(summary["chunks"],key=lambda r:r.get("index",-1)):
            ix,first,count=(row.get(k) for k in ("index","first","count"))
            if (any(type(x) is not int for x in (ix,first,count)) or ix<0 or ix in seen or first<end
                    or count<=0 or first+count>len(cm["sentences"])):
                raise tr.TransferError("源块位置不一致")
            seen.add(ix);end=first+count;out.append((ix,row,first,count))
        return out

    def _central_path(self):
        if self.central is None:
            self.central=next((Path(root)/"pool.sqlite3" for root in _reader_pool_roots()
                               if (Path(root)/"pool.sqlite3").is_file() and not (Path(root)/"pool.sqlite3").is_symlink()),None)
        if self.central is None:raise FileNotFoundError("本机中心语料池不存在")
        return self.central

    def _central_db(self):
        return sqlite3.connect(self._central_path().resolve().as_uri()+"?mode=ro",uri=True,timeout=20)

    def coverage_stamp(self):
        # Metadata cache only, not a transfer authorization. The real
        # requested chapter and BLOB are always verified again at export.
        pool=[]
        try:
            p=self._central_path()
            for file in (p,Path(str(p)+"-wal")):
                if file.is_file() and (file==p or file.stat().st_size>0):pool.append(_stamp(file))
        except FileNotFoundError:pass
        mounts=[]
        for voice,v in self.voices.items():
            mounts.append((voice,str(v["root"]),v["stamp"],_stamp(v["root"]) if v["root"].is_dir() else None,
                self.catalog.scope_stamp(str(v["root"].resolve())) if self.catalog else None))
        return (self.head["revision"],tuple(pool),tuple(mounts))

    def _central_record(self,root,row,recipe,m):
        name=row.get("manifest")
        if not isinstance(name,str) or Path(name).name!=name:raise tr.TransferError("源块文件名不安全")
        path=root/name
        if (path.is_symlink() or not is_within(path,root) or m.get("pool_owner")!=tr.owner_for(path)
                or not m.get("pool_generation")):
            raise tr.TransferError("源语料归属不一致")
        with closing(self._central_db()) as db:
            db.row_factory=sqlite3.Row;db.execute("BEGIN")
            actual=[tuple(r) for r in db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                    (m["pool_owner"],m["pool_generation"]))]
            if actual!=[(i,p["asset_id"]) for i,p in enumerate(recipe["parts"])]:
                raise tr.TransferError("源语料已发布引用不一致")
            ids={p["asset_id"] for p in recipe["parts"]}
            assets={r["id"]:tr._asset_dict(r) for r in v2._rows(db,"assets",",".join(tr._ASSET_FIELDS),ids)}
            pids={a["pack"] for a in assets.values()}
            packs={r["id"]:tr._pack_dict(r) for r in v2._rows(db,"packs",",".join(tr._PACK_FIELDS),pids)}
        for pk in packs:self.pack_locations[pk]="central"
        return assets,packs

    def shard_chunk(self,b,voice,ch,cm,ix,row,first,count,known_assets,known_packs):
        self.validate_id(b);voice,v=self._voice(voice);root=v["root"]
        # The direct provider is authoritative for mounted slots, including
        # a prior durable commit whose old index projection was interrupted.
        rec=self.catalog.manifest_record(str(root.resolve()),ch,ix) if self.catalog else None
        if rec:
            m=rec["manifest"];assets=rec["assets"];packs=rec["packs"]
            if m.get("source_chapter_md5")!=cm["md5"] or m.get("source_variant_id")!=voice:
                raise tr.TransferError("挂载语料分句/音色不符")
            for pk in packs:self.pack_locations[pk]="mounted"
        else:
            name=row.get("manifest")
            if not isinstance(name,str) or Path(name).name!=name:raise tr.TransferError("源块文件名无效")
            path=root/name
            if not path.is_file() or path.is_symlink() or not is_within(path,root):
                raise tr.TransferError("源块没有可验证分段索引")
            m=json.loads(path.read_bytes())
            if m.get("storage_kind")!="pool_manifest_v1":raise tr.TransferError("源旧式朗读资料需先转换")
            assets,packs=self._central_record(root,row,tr._ordered(m["pool"]),m)
        if (m.get("chapter"),m.get("chunk"),m.get("first"),m.get("count"))!=(ch,ix,first,count):
            raise tr.TransferError("源语料位置不符")
        if (m.get("source_variant_id") or m.get("variant_id"))!=voice:
            raise tr.TransferError("源语料音色不符")
        sentences=cm["sentences"][first:first+count]
        if m.get("md5")!=identity.chapter_md5(sentences):
            raise tr.TransferError("源语料块正文MD5不符")
        seen={}
        for seg in m.get("segments") or []:
            si=seg.get("index");pi=seg.get("part_index",0);pc=seg.get("part_count",1)
            if (type(si) is not int or not first<=si<first+count or
                type(pi) is not int or type(pc) is not int or not 0<=pi<pc or
                seg.get("md5")!=identity.sentence_md5(cm["sentences"][si]) or
                seg.get("sentence_text")!=cm["sentences"][si]):
                raise tr.TransferError("源逐句原文/子片段不符")
            parts=seen.setdefault(si,[])
            if pi!=len(parts) or (parts and pc!=parts[0]):raise tr.TransferError("源子片段顺序不符")
            parts.append(pc)
        if set(seen)!=set(range(first,first+count)) or any(len(parts)!=parts[0] for parts in seen.values()):
            raise tr.TransferError("源分句时间轴不完整")
        public={k:v for k,v in m.items() if k not in {"pool_owner","pool_generation","pending_checkpoint",
                "reusable_parts","mount_scope","mount_revision","legacy_reader_migration"}}
        public.update(chapter=ch,chunk=ix,variant_id=voice,storage_kind="pool_manifest_v1",
                      remote_generation=m.get("pool_generation") or m.get("remote_generation"),pool=tr._ordered(m["pool"]))
        expected={ix:dict(first=first,count=count)}
        tr._validate_chunks([public],assets,packs,ch,voice,expected,max_chunks=1)
        if not public["remote_generation"]:raise tr.TransferError("源语料发布代号缺失")
        aa={k:a for k,a in assets.items() if k not in known_assets}
        pp={k:p for k,p in packs.items() if k not in known_packs}
        if any(known_assets[k]!=a for k,a in assets.items() if k in known_assets) or any(known_packs[k]!=p for k,p in packs.items() if k in known_packs):
            raise tr.TransferError("同SHA语料元数据不同")
        return public,aa,pp

    def shard_packs(self,ids):
        ids=set(ids);mounted={pk for pk in ids if self.pack_locations.get(pk)=="mounted"}
        central=ids-mounted
        out={}
        if mounted:
            if hasattr(self.catalog,"read_packs"):
                out.update({pk:row[0] for pk,row in self.catalog.read_packs(mounted).items()})
            else:
                out.update({pk:self.catalog.read_pack(pk)[0] for pk in mounted})
        if central:
            if any(self.pack_locations.get(pk)!="central" for pk in central):raise tr.TransferError("源压缩包归属缺失")
            with closing(self._central_db()) as db:
                out.update(dict(v2._rows(db,"packs","id,blob",central)))
        if set(out)!=ids:raise tr.TransferError("已发布压缩包缺失")
        return out

    def shard_pack(self,pk):
        loc=self.pack_locations.get(pk)
        if loc=="mounted":
            blob,_meta=self.catalog.read_pack(pk)
            return blob
        if loc=="central":
            with closing(self._central_db()) as db:
                row=db.execute("SELECT blob FROM packs WHERE id=?",(pk,)).fetchone()
                if row:return row[0]
        raise tr.TransferError("已发布压缩包缺失")

    def chapter_directory(self):
        self._read_book(self.book_id)
        return dict(book_id=self.book_id,tts_book_id=self.book_id,book_md5=self.head["book_md5"],md5=self.head["book_md5"],
            canonical_revision=self.head["revision"],work_id=self.head["work_id"],
            canonical_ref=self.head["work_id"],id_version=self.head.get("id_version",2),name=self.head["name"],retired=False,total=len(self.chapters),
            chapters=[{**{k:c[k] for k in ("index","title","md5","chars")},"sentences":len(c["sentences"])} for c in self.chapters.values()])

    def chapter_detail(self,ci,voice):
        self._read_book(self.book_id)
        voice,v=self._voice(voice);cm=self.chapters.get(str(ci))
        if cm is None:raise FileNotFoundError("源章节不存在")
        candidates=self._chunk_candidates(cm,self._read_summary(self.book_id,voice,ci))
        length=len(cm["sentences"]);widths=set()
        for i,_,first,count in candidates:
            if i>0 and first%i==0:widths.add(first//i)
            elif first+count<length:widths.add(count)
        if len(widths)>1:raise tr.TransferError("源音色块网格不一致")
        width=next(iter(widths),candidates[0][3] if candidates else 10)
        if width<=0 or any(first!=i*width or count!=min(width,length-first) for i,_,first,count in candidates):
            raise tr.TransferError("源音色不是完整可索引块网格")
        ready={}
        for i,row,first,count in candidates:
            try:
                m,_,_=self.shard_chunk(self.book_id,voice,ci,cm,i,row,first,count,{},{})
            except (ValueError,KeyError,TypeError,FileNotFoundError):continue
            ready[i]=m
        total=(length+width-1)//width
        self._read_book(self.book_id)
        return dict(book_id=self.book_id,chapter=ci,title=cm["title"],md5=cm["md5"],variant_id=voice,
                    sentences=length,chunk_sentences=width,chunks_total=total,chunks_done=len(ready),
                    ready=total>0 and len(ready)==total,chunks=[dict(index=i,first=i*width,count=min(width,length-i*width),
                        ready=i in ready,duration_ms=ready[i]["duration_ms"] if i in ready else 0,
                        bytes=ready[i].get("bytes",0) if i in ready else 0,
                        **({"storage_kind":"pool_manifest_v1","format":ready[i]["format"]} if i in ready else {})) for i in range(total)])

    def shard_describe(self,b,payload):
        self.validate_id(b)
        if payload.get("book_md5")!=self.head["book_md5"] or payload.get("revision")!=self.head["revision"]:
            raise tr.TransferError("源正文或分句修订已变化")
        rows=payload.get("chapters")
        if not isinstance(rows,list) or not 0<len(rows)<=shard.MAX_CHAPTERS:raise tr.TransferError("源章节选择数量无效")
        voice=payload.get("voice");self._voice(voice);out=[];seen=set()
        for row in rows:
            ci=row.get("chapter")
            if set(row)!={"chapter","md5"} or type(ci) is not int or ci in seen:raise tr.TransferError("源章节选择无效")
            seen.add(ci);d=self.chapter_detail(ci,voice)
            if d["md5"]!=row["md5"]:raise tr.TransferError("源章节MD5变化")
            out.append(d)
        return dict(protocol=shard.FORMAT,book_id=b,book_md5=self.head["book_md5"],revision=self.head["revision"],variant=voice,details=out)
