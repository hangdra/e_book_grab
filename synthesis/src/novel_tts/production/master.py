"""Bounded video mastering. A cut is immutable, each render is a child asset."""
import hashlib
import json
import tempfile

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from . import selection, store, workflow


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    speed: float = Field(default=1.,ge=.75,le=1.35)
    pause_ms: int = Field(default=320,ge=0,le=2000)
    paragraph_ms: int = Field(default=650,ge=0,le=4000)
    level: bool = True
    trim: bool = True
    deess: bool = True
    warmth: float = Field(default=1.,ge=0,le=4)
    effect: str = ""
    sentence: int | None = Field(default=None,ge=1,le=100)
    start: float | None = Field(default=None,ge=0,le=10000)
    end: float | None = Field(default=None,gt=0,le=10000)


def plan(db,pid,aid,settings):
    row = store.require(db.execute("""SELECT rate,samples,revision,choices,script FROM assets a
        LEFT JOIN script_cuts c ON a.id=c.asset LEFT JOIN uploads u ON u.asset=a.id
        WHERE a.id=? AND a.project=? AND (c.script IS NOT NULL OR (u.purpose='import' AND u.authorized=1))""",
        (aid,pid)).fetchone())
    if not row["script"]:
        if settings.sentence is not None:
            raise ValueError("导入的 WAV 没有句界，请指定干声时间范围")
        settings = settings.model_copy(update={"trim":False})
    parts = json.loads(row["choices"] or "[]")
    count = 1+sum(bool(p.get("gap",1)) for p in parts[1:]) if parts else 0
    if settings.effect:
        if settings.effect not in workflow.NODES["effects"][1]["preset"][2]:
            raise ValueError("未知音效")
        if settings.sentence is not None:
            if settings.sentence>count or settings.start is not None or settings.end is not None:
                raise ValueError(f"请选择第 1 至 {count} 句")
        elif settings.start is None or settings.end is None or not (
                0<=settings.start<settings.end<=row["samples"]/row["rate"]):
            raise ValueError("请选择有效的干声时间范围")
    if settings.speed!=1:
        if abs(settings.speed-1)<.01:
            raise ValueError("请按 0.01 倍调整语速")
        from ..platform.audio import find_ffmpeg
        if not find_ffmpeg():
            raise ValueError("变速需要 FFmpeg，请恢复原速或检查依赖")
    return dict(params=settings.model_dump(),edition=row["revision"],script=row["script"],
                count=count,rate=row["rate"],samples=row["samples"])


def bounds(x,rate):
    width = rate//100
    frames = x[:len(x)//width*width].reshape(-1,width)
    active = np.flatnonzero(np.max(abs(frames),axis=1)>.001)
    if len(active)<4:
        return 0,len(x)
    return int(active[0])*width,int(active[-1]+1)*width


def process(x,rate,s):
    from scipy import signal
    if s.speed!=1:
        from ..platform.audio import time_stretch
        y = time_stretch(x,rate,s.speed)
        if y is x or not len(y):
            raise ValueError("变速失败")
        x = y
    x = x.astype(np.float32,copy=True)
    lu = selection.loudness(x,rate) if s.level else None
    if lu is not None:
        x *= 10**(np.clip(-19-lu,-6,6)/20)
    if s.warmth:
        pole = np.exp(-2*np.pi*150/rate)
        x += signal.lfilter([1-pole],[1,-pole],x)*(10**(s.warmth/20)-1)
    if s.deess:
        high = signal.sosfilt(signal.butter(2,5000,"highpass",fs=rate,output="sos"),x)
        k = np.exp(-1/(.008*rate))
        def energy(a):
            return signal.lfilter([1-k],[1,-k],a*a)
        amount = np.clip((energy(high)/(energy(x)+1e-8)-.25)*3,0,1)
        x -= high*amount*(1-10**(-3/20))
    return x


def sentences(parts):
    group = []
    for part in parts:
        if group and part.get("gap",1):
            yield group
            group = []
        group.append(part)
    if group:
        yield group


def render(pid,rid,aid,snap):
    from .scripts import write_track
    info = snap["master"]
    s = Settings(**info["params"])
    rate = info["rate"]
    with store.database() as db:
        row = store.require(db.execute("""SELECT a.digest,c.choices,a.rowid FROM assets a
            LEFT JOIN script_cuts c ON c.asset=a.id WHERE a.project=? AND a.id=?""",(pid,aid)).fetchone())
        imported = None
        if info["script"]:
            parts = json.loads(row["choices"])
        else:
            # Imports may contain additional RIFF chunks; never assume a 44-byte header.
            _,imported = workflow.decode(store.asset(db,pid,aid)["wav"])
            parts = [dict(id=aid,start=0,length=len(imported))]
        digest = hashlib.sha256()
        with db.blobopen("assets","wav",row["rowid"],readonly=True) as blob:
            while chunk:=blob.read(1024**2):
                digest.update(chunk)
        if digest.hexdigest()!=row["digest"]:
            raise ValueError("素材校验失败")
    timeline = []
    previous_tail = 0
    peak = 0.
    cursor = 0
    tail = np.zeros(0)
    with tempfile.SpooledTemporaryFile(max_size=4*1024**2) as pcm:
        def emit(x):
            nonlocal peak,cursor,tail
            if len(x):
                overlap = min(len(x),len(tail))
                if overlap:
                    x[:overlap] += tail[:overlap]
                    tail = tail[overlap:]
                peak = max(peak,float(np.max(abs(x))))
                pcm.write(x.astype("<f4").tobytes())
                cursor += len(x)

        for number,group in enumerate(sentences(parts),1):
            first,last = group[0],group[-1]
            start,end = first["start"],last["start"]+last["length"]
            if end-start>120*rate:
                raise ValueError("单句过长")
            with store.database() as db:
                if store.require(db.execute("SELECT status FROM runs WHERE id=?",(rid,)).fetchone())[0]!="running":
                    return
                if imported is None:
                    with db.blobopen("assets","wav",row["rowid"],readonly=True) as blob:
                        blob.seek(44+2*start)
                        raw = blob.read(2*(end-start))
                    if len(raw)!=2*(end-start):
                        raise ValueError("句子长度不符")
                    source = np.frombuffer(raw,"<i2").astype(np.float32)/32768
                else:
                    source = imported
            x = process(source,rate,s)
            a,b = bounds(x,rate)
            left = max(0,a-round(.05*rate)) if s.trim else 0
            right = min(len(x),b+round(.12*rate)) if s.trim else len(x)
            if number>1:
                raw_gap = start-(parts_before["start"]+parts_before["length"])
                ms = s.paragraph_ms if raw_gap>rate*.5 else s.pause_ms
                gap = max(0,round(ms*rate/1000)-previous_tail-(a-left)) if s.trim else raw_gap
                emit(np.zeros(gap,dtype=np.float32))
            previous_tail = right-b
            parts_before = last
            ratio = len(x)/(end-start)
            x = x[left:right]
            if s.trim:
                fade = min(round(rate*.004),a-left,right-b)
                if fade:
                    x[:fade] *= np.linspace(0,1,fade)
                    x[-fade:] *= np.linspace(1,0,fade)
            offset = cursor
            lo,hi = 0,0
            if s.effect:
                if s.sentence==number:
                    hi = len(x)
                elif s.start is not None:
                    lo = max(0,round((s.start*rate-start)*ratio)-left)
                    hi = min(len(x),round((s.end*rate-start)*ratio)-left)
            if hi>lo:
                params = dict(snap["config"]["effects"],preset=s.effect)
                y = workflow.effects(x[lo:hi],rate,params)
                x[lo:hi] = y[:hi-lo]
                emit(x[:hi])
                extra = y[hi-lo:]
                if len(extra):
                    tail = np.pad(tail,(0,max(0,len(extra)-len(tail))))
                    tail[:len(extra)] += extra
                emit(x[hi:])
            else:
                emit(x)
            timeline.append(dict(sentence=number,start=offset,end=cursor,
                                 ids=[p["id"] for p in group],effect=hi>lo))
        if s.effect and not any(t["effect"] for t in timeline):
            raise ValueError("音效区域没有覆盖语音")
        extra = len(tail)
        emit(np.zeros(extra,dtype=np.float32))
        scale = max(1.,peak/.999)
        pcm.seek(0)
        def blocks():
            while chunk:=pcm.read(1024**2):
                yield np.frombuffer(chunk,"<f4")/scale
        metrics = dict(timeline=timeline,tail_samples=extra,samples=cursor,source_digest=row["digest"],
                       attenuation_db=round(20*np.log10(scale),3))
        with store.database() as db:
            if db.execute("SELECT status FROM runs WHERE id=?",(rid,)).fetchone()[0]!="running":
                return
            store.require(db.execute("SELECT 1 FROM assets WHERE project=? AND id=?",(pid,aid)).fetchone())
            out = write_track(db,pid,rate,blocks(),expected=cursor,parent=aid)
            metrics["output_digest"] = db.execute("SELECT digest FROM assets WHERE id=?",(out,)).fetchone()[0]
            db.execute("INSERT INTO results VALUES(?,?,?,?)",(rid,aid,out,json.dumps(metrics)))
