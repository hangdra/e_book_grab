"""Compact, rebuildable per-source metadata index (no audio BLOBs).
The previously authenticated/strictly verified source SQLite remains authority.
One local catalogue row per immutable source; short record SHA checked on read.
"""
from dataclasses import dataclass
from collections.abc import Mapping
import hashlib
import struct
import zlib
try:
    from novel_tts.services import corpus_transfer as tr,corpus_shard_store as s
except ImportError:
    from synthesis.src.novel_tts.services import corpus_transfer as tr,corpus_shard_store as s

PACK=struct.Struct(">32sIIBII")
CHUNK=struct.Struct(">16sIIIIQI32sII")
FORMATS=("opus","wav","flac")
KEYS=("id","shard","rate","count","format","bitrate","bytes")
KEY_INDEX={k:i for i,k in enumerate(KEYS)}

class Locator(Mapping):
    __slots__=("values",)
    def __init__(self,pk,sid,rate,count,fmt,bitrate,size):
        self.values=(pk,sid,rate,count,fmt,bitrate,size)
    def __getitem__(self,key):return self.values[KEY_INDEX[key]]
    def __iter__(self):return iter(KEYS)
    def __len__(self):return len(KEYS)

@dataclass(frozen=True,slots=True)
class Chunk:
    md5:str
    first:int
    count:int
    offset:int
    length:int
    sha:bytes
    refs:int
    deps:bytes

    def pack_ids(self):
        for p in range(0,len(self.deps),32):yield self.deps[p:p+32].hex()


def pack_blob(rows):
    return b"".join(PACK.pack(bytes.fromhex(pk),p["rate"],p["count"],FORMATS.index(p["format"]),p["bitrate"],p["bytes"]) for pk,p in sorted(rows.items()))


def unpack_packs(raw,sid):
    s._require(len(raw)%PACK.size==0 and len(raw)//PACK.size<=s.MAX_PACKS,"挂载定位摘要不符")
    out={}
    for pk,rate,count,f,bitrate,nbytes in PACK.iter_unpack(raw):
        key=pk.hex();s._require(f<len(FORMATS) and key not in out,"挂载定位摘要重复或格式错误")
        p=Locator(key,sid,rate,count,FORMATS[f],bitrate,nbytes)
        s._pack({k:p[k] for k in tr._PACK_FIELDS});out[key]=p
    return out


def build(doc,physical,kind):
    packs=pack_blob(physical)
    chunks=bytearray();records=bytearray()
    header={k:doc[k] for k in ("book_id","book_md5","revision","variant")} if kind=="source" else {}
    for c in doc.get("chapters",[]):
        remote=c["chapter"];md5=c["chapter_md5"]
        for manifest in c["chunks"]:
            aa={p["asset_id"]:doc["assets"][p["asset_id"]] for p in manifest["pool"]["parts"]}
            pp={a["pack"]:doc["packs"][a["pack"]] for a in aa.values()}
            raw=zlib.compress(tr.dumps(dict(manifest=manifest,assets=aa,packs=pp)),1)
            offset=len(records);records.extend(raw);deps=b"".join(bytes.fromhex(pk) for pk in sorted(pp))
            chunks.extend(CHUNK.pack(bytes.fromhex(md5),remote,manifest["chunk"],manifest["first"],manifest["count"],offset,len(raw),hashlib.sha256(raw).digest(),len(manifest["pool"]["parts"]),len(pp)))
            chunks.extend(deps)
    records=bytes(records);chunks=bytes(chunks);header=tr.dumps(header)
    return header,packs,chunks,records


def digest(sid,doc_sha,header,packs,chunks):
    return hashlib.sha256(sid.encode()+doc_sha.encode()+header+packs+chunks).hexdigest()


def unpack_chunks(raw,record_length):
    out={};i=0;end=0
    while i<len(raw):
        s._require(i+CHUNK.size<=len(raw),"挂载句位摘要截断")
        md5,remote,ix,first,count,offset,n,sha,refs,np=CHUNK.unpack_from(raw,i);i+=CHUNK.size
        size=np*32;s._require(np<=s.MAX_PACKS and i+size<=len(raw) and (remote,ix) not in out and offset==end and n>0 and offset+n<=record_length,"挂载句位摘要非法")
        deps=raw[i:i+size];i+=size;end=offset+n
        out[remote,ix]=Chunk(md5.hex(),first,count,offset,n,sha,refs,deps)
    s._require(end==record_length and len(out)<=s.MAX_CHUNKS,"挂载索引记录数量不一致")
    return out


def read_record(db,rowid,chunk):
    with db.blobopen("source_index","records",rowid,readonly=True) as f:
        f.seek(chunk.offset);raw=f.read(chunk.length)
    s._require(len(raw)==chunk.length and hashlib.sha256(raw).digest()==chunk.sha,"派生句位索引字节变化")
    dec=zlib.decompressobj()
    data=dec.decompress(raw,s.MAX_META+1)
    s._require(len(data)<=s.MAX_META and dec.eof and not dec.unconsumed_tail and not dec.unused_data,"派生句位索引异常")
    return s._json(data)
