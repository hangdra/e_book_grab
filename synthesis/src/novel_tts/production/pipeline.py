"""Versioned, deterministic script planning. No database or model calls."""
import hashlib
import json
import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from ..services.quality import spoken_units

VERSION = 2
PRE = {"reader":"电子书阅读器分句", "width":"全角英数转半角", "space":"合并行内空白", "sentence":"按标点分句",
       "limit":"拆分超长切片"}
GATES = {"quality":"音频质检", "verify":"核对读音"}
SCORES = {"speaker":"参考声纹", "continuity":"衔接特征"}
LABELS = {**PRE, **GATES, **SCORES, "warmth":"试听暖声"}
DEFAULT = ["space","sentence","limit",*GATES,*SCORES,"warmth"]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    before: list[str] = Field(default_factory=lambda:DEFAULT[:3],max_length=len(PRE))
    after: list[str] = Field(default_factory=lambda:DEFAULT[3:],max_length=5)
    limit: int = Field(default=120,ge=10,le=120)
    retries: int = Field(default=0,ge=0,le=2)
    failure: Literal["continue","stop"] = "continue"
    auto_select: bool = True
    auto_cut: bool = False
    pronunciation: bool = True


def validate(plan):
    for order,allowed in ((plan.before,PRE),(plan.after,{**GATES,**SCORES,"warmth":""})):
        if len(set(order))!=len(order) or set(order)-allowed.keys():
            raise HTTPException(422,"管道节点重复、未知或所在阶段不正确")
    if "limit" in plan.before and plan.before[-1]!="limit":
        raise HTTPException(422,"长句拆分须放在文本处理末尾")
    if {"reader","sentence"} <= set(plan.before):
        raise HTTPException(422,"请选择一种分句逻辑")
    gates = set(plan.after).intersection(GATES)
    if "quality" not in gates or set(plan.after[:len(gates)])!=gates:
        raise HTTPException(422,"音频质检必需，所有检查必须先于评分")
    if "verify" not in gates and plan.auto_select:
        raise HTTPException(422,"关闭读音核对时请关闭自动选句，逐条听认后签注")
    if "warmth" in plan.after and plan.after[-1]!="warmth":
        raise HTTPException(422,"暖声只处理试听副本，须在干声评分后执行")
    if plan.auto_cut and (not plan.auto_select or not set(plan.after).intersection(SCORES)):
        raise HTTPException(422,"自动送后期需要自动选句和至少一项评分")


def sentence_parts(paragraph):
    from ..frontend.segment import split_text_to_segments
    return [s["text"] for s in split_text_to_segments(paragraph,max_segment_chars=max(1,len(paragraph)))]


def pause(line,index):
    if not index or line.get("fragment"):
        return 0
    return .65 if line["break_before"] else .32


def chunks(text,limit,protected=()):
    """Prefer a clause break without splitting protected readings."""
    unsafe = {i for term in protected for m in re.finditer(re.escape(term),text)
              for i in range(m.start()+1,m.end())}
    for m in re.finditer(r'[a-zA-Z0-9０-９Ａ-Ｚａ-ｚ]+(?:[./:%+_-][a-zA-Z0-9０-９Ａ-Ｚａ-ｚ]+)*[%％]?',text):
        unsafe.update(range(m.start()+1,m.end()))
    start = 0
    while len(text)-start>limit:
        cuts = [i for i in range(start+limit,start,-1)
                if i not in unsafe and spoken_units(text[start:i]) and
                text[i] not in '，。！？；：、,!?;:”’」']
        if not cuts:
            raise HTTPException(422,"切片上限无法容纳完整单词或数字，请增加上限或手动分行")
        stop = next((i for i in cuts if text[i-1] in '，、：,：;；。？！ \t'),cuts[0])
        yield text[start:stop]
        start = stop
    yield text[start:]


WIDTH = str.maketrans({n:n-0xfee0 for lo,hi in [('０','９'),('Ａ','Ｚ'),('ａ','ｚ')]
                       for n in range(ord(lo),ord(hi)+1)})


def prepare(text,plan):
    validate(plan)
    trace,lines = [],[]
    rewriter = None
    if plan.pronunciation:
        from ..services import pronunciation
        rewriter = pronunciation.compile_rules(pronunciation.DEFAULTS)
        rules_digest = fingerprint([pronunciation.DEFAULTS,pronunciation.external()])
    for paragraph,original in enumerate(text.splitlines()):
        if not original.strip():
            continue
        parts = [(original,0,0)]
        for node in plan.before:
            out = []
            for part,parent,fragment in parts:
                if node=="reader":
                    from ..services.book_import import chapter_sentences
                    out.extend((s,i,0) for i,s in enumerate(chapter_sentences({"text":part})))
                elif node=="sentence":
                    out.extend((s,i,0) for i,s in enumerate(sentence_parts(part)))
                elif node=="limit":
                    hits = set()
                    if rewriter:
                        try:
                            rewriter.rewrite(part,hits)
                        except ValueError as exc:
                            raise HTTPException(422,str(exc)) from exc
                    out.extend((s,parent,i) for i,s in enumerate(chunks(part.strip(),plan.limit,hits)))
                elif node=="width":
                    out.append((part.translate(WIDTH),parent,fragment))
                elif node=="space":
                    out.append((re.sub(r'\s+',' ',part),parent,fragment))
            parts = out
            trace.append(dict(paragraph=paragraph,node=node,outputs=[s for s,_,_ in parts]))
        first = True
        for part,parent,fragment in parts:
            part = part.strip()
            if not spoken_units(part):
                continue
            if len(part)>120:
                raise HTTPException(422,"切片超过 120 字，请开启长句拆分或手动换行")
            try:
                target = rewriter.rewrite(part) if rewriter else part
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from exc
            lines.append(dict(text=part,expected=target,corrected=target!=part,paragraph=paragraph,parent=parent,fragment=fragment,
                              break_before=first,question=part.rstrip('”’」').endswith(('？','?')),
                              selected=None,locked=False))
            first = False
    if not lines:
        raise HTTPException(422,"稿件至少需要一个可朗读的切片")
    if rewriter:
        trace.append(dict(paragraph=0,node="pronunciation",outputs=[l["expected"] for l in lines if l["corrected"]],rules=rules_digest))
    return lines,trace


def fingerprint(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def preview(text,plan,count):
    lines,trace = prepare(text,plan)
    inputs = dict(version=VERSION,text=text,plan=plan.model_dump(),count=count,lines=lines,trace=trace)
    slots = count*len(lines)
    # Planning estimate only. Audio payload excludes SQLite overhead and derived cuts.
    seconds = sum(spoken_units(line["expected"]) for line in lines)/4
    return dict(lines=lines,trace=trace,signature=fingerprint(inputs),slots=slots,
                seconds=round(seconds+sum(pause(l,i) for i,l in enumerate(lines)),1),
                estimate_mib=round(seconds*count*24000*6/1048576,2),
                maximum=slots*(1+plan.retries),version=VERSION)


def outcome(job):
    lines = job["lines"]
    options = [c for l in lines for c in l["options"]]
    failed = sum(not c["ok"] for c in options)
    missing = [i+1 for i,l in enumerate(lines) if not l["selected"]]
    empty = [i+1 for i,l in enumerate(lines) if not any(c["ok"] and c.get("whole_ok",True) for c in l["options"])]
    status = job["status"]
    if status=="ready":
        status = "gaps" if empty else "review" if missing else "complete"
    return dict(state=status,failed=failed,attempts=len(options),missing=missing,empty=empty)
