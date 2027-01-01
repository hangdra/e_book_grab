"""Offline synthetic EOS salvage A/B. Never run alongside the production service."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"synthesis/src"))

def require_offline():
    if (ROOT/"run/server.json").exists() or (ROOT/"run/server.pid").exists():
        raise SystemExit("Production runtime indicator present: stop service first.")
    with socket.socket() as s:
        s.settimeout(.3)
        if s.connect_ex(("127.0.0.1",8111))==0:
            raise SystemExit("Production port active.")

def worker(mode, count, cap):
    tmp=Path(tempfile.mkdtemp(prefix="ebook-eos-ab-")).resolve()
    env=dict(EBOOK_DATA_DIR=str(tmp),EBOOK_TTS_DATA_DIR=str(tmp),NOVEL_TTS_DATA_DIR=str(tmp),
             NOVEL_TTS_CACHE_DIR=str(tmp),HF_HOME=str(tmp),HF_HUB_OFFLINE="1",
             NOVEL_TTS_QWEN_CUSTOM_MODEL=str(ROOT/"data/synthesis/models/qwen3tts-0.6b-custom"),
             NOVEL_TTS_BATCH_SIZE="32",NOVEL_TTS_VRAM_RESERVE_PERCENT="15",
             NOVEL_TTS_VRAM_FLOOR_MB="1536",NOVEL_TTS_GRAPH_MAX_FRAMES="40000",
             NOVEL_TTS_GPU_GRAPH="1",NOVEL_TTS_REFILL_QUEUE_BATCHES="4",
             NOVEL_TTS_GRAPH_METRICS="1",NOVEL_TTS_INCREMENTAL_PENALTY="1",
             NOVEL_TTS_CONTINUOUS="1",NOVEL_TTS_REAL_EOS="1",NOVEL_TTS_GRAPH_PROFILE="0")
    os.environ.update(env)
    import novel_tts  # Configure GPU caches before torch.
    import torch
    from novel_tts.engines import qwen3tts as q, qwen3tts_graph as g, performance,lifecycle
    from novel_tts.services.synth import _generate_isolated
    from novel_tts.services.quality import check_audio
    from novel_tts.config import settings
    if not torch.cuda.is_available() or settings.batch_size!=32:
        raise RuntimeError("CUDA B32 required")
    voice=SimpleNamespace(design={"speaker":"Vivian"})
    short=["你好。","请坐。","谢谢你。","早点休息。","下次再见。","门开了。","外面下雨了。","我们出发吧。"]
    long="晨雾渐渐散去，山间清澈的小溪缓缓流淌，远处的鸟鸣在寂静中回响，他停下脚步，望向遥远的群山。"
    texts=[long if i%16==15 else short[i%len(short)] for i in range(count)]
    engine=q.Qwen3TTSEngine()
    actual=engine.synthesize_batch
    calls=[]
    def tracked(jobs,**kwargs):
        calls.append(len(jobs))
        return actual(jobs,**kwargs)
    before_legacy=g.GraphTalker.__setattr__
    def set_legacy(self,name,value):
        # Match former full-window EOS rejection. Budget policy is held
        # identical in both arms to isolate the salvage effect.
        before_legacy(self,name,False if name=="_allow_partial_eos" else value)
    with lifecycle.task():
        try:
            engine.synthesize_batch([(short[0],voice)]*32,sampling={"seed":42})
        except (g.GraphIncompleteError,g.OfficialGenerationIncompleteError):
            pass
        torch.cuda.synchronize()
        performance._rows.clear()
        for key in performance._counts:
            performance._counts[key]=0
        torch.cuda.reset_peak_memory_stats()
        start=time.perf_counter()
        # Force an identical small request limit in both isolated workers,
        # not in production. Long rows should hit it; short rows may EOS.
        from contextlib import nullcontext
        with patch.object(q,"_max_new_tokens",return_value=cap), (patch.object(g.GraphTalker,"__setattr__",set_legacy) if mode=="legacy" else nullcontext()):
            out,stopped=_generate_isolated(SimpleNamespace(synthesize_batch=tracked),[(t,voice) for t in texts],
                                           speed=1,sample_rate=24000,sampling={"seed":42},batch_size=32)
        torch.cuda.synchronize()
        wall=time.perf_counter()-start
        if stopped or [i for i,_,_ in out]!=list(range(count)):
            raise RuntimeError("missing/reordered outcome")
        passed,quality_failed,eos_failed,spans=[],[],[],[]
        cursor=0
        for i,w,err in out:
            if err:
                assert w is None
                eos_failed.append(i)
            elif check_audio(w,24000,texts[i]).ok:
                passed.append(i)
                spans.append((i,cursor,len(w)))
                cursor+=len(w)
            else:
                quality_failed.append(i)
        stats=performance.snapshot()
        free,total=torch.cuda.mem_get_info()
        return dict(mode=mode,count=count,cap=cap,calls=calls,submitted_rows=sum(calls),
                    wall_sec=wall,passed=passed,eos_failed=eos_failed,quality_failed=quality_failed,
                    retry_indices=sorted(eos_failed+quality_failed),synthetic_spans=spans,
                    audio_sec=cursor/24000,clips_per_second=len(passed)/wall,
                    graph_valid_frames_per_second=stats.get("kv_valid_audio_frames",0)/wall,
                    peak_reserved_mib=torch.cuda.max_memory_reserved()//2**20,
                    free_mib=free//2**20,total_mib=total//2**20,stats=stats)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-offline",action="store_true")
    parser.add_argument("--worker",choices=["legacy","salvage"])
    parser.add_argument("--count",type=int,choices=[32,96],default=96)
    parser.add_argument("--cap",type=int,default=120)
    args=parser.parse_args()
    if not args.confirm_offline:
        raise SystemExit("Explicit --confirm-offline required after production service is stopped.")
    require_offline()
    if args.worker:
        print("RESULT "+json.dumps(worker(args.worker,args.count,args.cap),default=str),flush=True)
        return
    folder=Path(tempfile.mkdtemp(prefix="ebook-eos-ab-report-"))
    print(folder,flush=True)
    for mode in ("legacy","salvage"):
        log=folder/(mode+".log")
        with log.open("x",encoding="utf8") as f:
            subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--confirm-offline",
                            "--worker",mode,"--count",str(args.count),"--cap",str(args.cap)],
                           cwd=folder,stdout=f,stderr=subprocess.STDOUT,check=True,timeout=900,
                           env=dict(os.environ,PYTHONUTF8="1"))
        line=next(x for x in log.read_text("utf8").splitlines() if x.startswith("RESULT "))
        (folder/(mode+".json")).write_text(line[7:],encoding="utf8")
        print(line,flush=True)

if __name__=="__main__":
    main()
