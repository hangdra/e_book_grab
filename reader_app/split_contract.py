"""Exact-source validation and compact, book-scoped pinned sentence boundaries."""
from __future__ import annotations
import hashlib,json,re
from . import bookid
from synthesis.src.novel_tts.services import identity


def signature(contract):
    return json.dumps(contract,ensure_ascii=False,separators=(",",":"),sort_keys=True)


def contract_for(meta):
    c=meta.get("book_id_contract")
    if not isinstance(c,dict) or set(c)!={"md5_version","splitter_version","max_segment_chars"} or any(type(v) is not int for v in c.values()):raise ValueError("远端分句合同无效")
    if c["md5_version"]!=identity.MD5_VERSION or c["splitter_version"]<1 or not 1<=c["max_segment_chars"]<=4096:raise ValueError("不支持远端分句合同")
    return c


def offsets_for(body,sentences,*,complete=True):
    """Locate exact ordered slices; only inter-sentence whitespace may be skipped."""
    trim=bookid._JS_WS+"\x1c\x1d\x1e\x1f\x85"
    cursor=0;offsets=[]
    for s in sentences:
        if not isinstance(s,str) or not s or s!=s.strip(trim) or "\n" in s or "\r" in s:raise ValueError("非法句子")
        i=body.find(s,cursor)
        if i<0 or (complete and body[cursor:i].strip(trim)):raise ValueError("远端分句未无损覆盖本地正文")
        offsets.append([i,i+len(s)]);cursor=i+len(s)
    if complete and body[cursor:].strip(trim):raise ValueError("远端分句遗漏正文")
    return offsets


def _restore_chapter(body,spans):
    sentences=[];lines=[];cursor=0;line=-1;current=0
    for start,end in spans:
        if type(start) is not int or type(end) is not int or not 0<=cursor<=start<end<=len(body):raise ValueError("分句边界无效")
        current+=body.count("\n",cursor,start)
        s=body[start:end]
        if current!=line:lines.append([]);line=current
        lines[-1].append(s);sentences.append(s);cursor=end
    if offsets_for(body,sentences)!=spans:raise ValueError("分句边界校验失败")
    return sentences,lines


def validate(raw:bytes,remote:dict):
    if not isinstance(remote,dict) or remote.get("version")!=1 or remote.get("id_version")!=2:raise ValueError("远端未提供可验证的版本化分句")
    sha=hashlib.sha256(raw).hexdigest()
    if remote.get("source_sha256")!=sha:raise ValueError("远端原文与本地当前正文不同，禁止更新分句")
    c=contract_for(remote);text=raw.decode("utf8");parsed=bookid.parse_book(text);rows=remote.get("chapters")
    if not isinstance(rows,list) or not rows or len(rows)!=len(parsed["chapters"]):raise ValueError("远端章节数量不同")
    spans=[];reg=[];summary_rows=[];total=chars=0
    for i,(r,ch) in enumerate(zip(rows,parsed["chapters"])):
        if not isinstance(r,dict) or r.get("index")!=i or r.get("title")!=ch.get("title"):raise ValueError("远端章节顺序或标题不同")
        ss=r.get("sentences")
        if not isinstance(ss,list) or any(not isinstance(s,str) or len(s)>c["max_segment_chars"] for s in ss):raise ValueError("远端句子超长/无效")
        offs=offsets_for(ch["text"],ss);digest=bookid.chapter_md5(ss)
        if r.get("md5")!=digest:raise ValueError("远端章节MD5不匹配")
        spans.append(offs);reg.append(dict(index=i,title=ch["title"],sentences=ss));count=sum(map(len,ss));total+=len(ss);chars+=count
        v=ch.get("vol",-1);vol=parsed.get("volumes") or []
        summary_rows.append(dict(index=i,title=ch["title"],md5=digest,chars=count,sentences=len(ss),text_chars=bookid.utf16_len(ch["text"]),vol=v,volume_title=vol[v].get("title","") if isinstance(v,int) and 0<=v<len(vol) else ""))
    digest=identity.book_md5({str(r["index"]):r for r in reg});bid=identity.book_id_from_md5(digest,**c)
    if digest!=remote.get("book_md5") or bid!=remote.get("book_id"):raise ValueError("远端整书MD5/内容ID不匹配")
    if not re.fullmatch(r"[a-f0-9]{64}",str(remote.get("revision") or "")):raise ValueError("远端修订无效")
    summary=dict(md5_version=c["md5_version"],splitter_version=c["splitter_version"],id_version=2,splitter_signature=signature(c),book_id_contract=c,book_md5=digest,file_md5=hashlib.md5(raw).hexdigest(),text_md5=bookid.text_md5(text),chapters=summary_rows,chapter_count=len(rows),sentences=total,chars=chars)
    return dict(source_sha256=sha,remote_revision=remote["revision"],book_id=bid,contract=c,summary=summary,offsets=spans)


def restore(text,proof):
    raw=text.encode("utf8")
    if hashlib.sha256(raw).hexdigest()!=proof["source_sha256"]:raise ValueError("书籍原文已改变，旧分句不可使用")
    parsed=bookid.parse_book(text);summary=proof["summary"];spans=proof["offsets"];reg=[]
    if len(parsed["chapters"])!=len(spans) or len(spans)!=len(summary["chapters"]):raise ValueError("分句章数量冲突")
    for i,(ch,offs,row) in enumerate(zip(parsed["chapters"],spans,summary["chapters"])):
        ss,lines=_restore_chapter(ch["text"],offs)
        if row.get("index")!=i or row.get("title")!=ch["title"] or bookid.chapter_md5(ss)!=row["md5"]:raise ValueError("持久化分句摘要不一致")
        ch["sentence_lines"]=lines;reg.append(dict(index=i,title=ch["title"],sentences=ss))
    if identity.book_md5({str(r["index"]):r for r in reg})!=summary["book_md5"]:raise ValueError("持久化整书分句MD5不一致")
    return parsed,reg
