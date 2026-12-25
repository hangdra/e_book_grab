"""CPU-only replay of real batch checkpoint path at measured GPU burst cadence.
Nothing here requires or accesses a real book, real GPU, production data or API.
"""
from pathlib import Path
import argparse,collections,hashlib,json,os,sqlite3,sys,tempfile,threading,time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch
PROJECT=Path(__file__).resolve().parents[1]

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--folder",type=Path,required=True)
    parser.add_argument("--mode",choices=("old","batch8","batch8ram"),required=True)
    parser.add_argument("--burst-seconds",type=float,default=5.5)
    args=parser.parse_args()
    root=args.folder.resolve()
    assert Path(tempfile.gettempdir()).resolve() in root.parents and PROJECT not in root.parents
    assert not (root/"data").exists()
    root.mkdir(exist_ok=True)
    mode=args.mode; n=1 if mode=="old" else 8;items=256 if mode=="batch8ram" else 64;mib=128 if mode=="batch8ram" else 32
    env=dict(EBOOK_DATA_DIR=str(root/"data"),NOVEL_TTS_DATA_DIR=str(root/"data"),NOVEL_TTS_CACHE_DIR=str(root/"cache"),
        NOVEL_TTS_TMP=str(root/"tmp"),NOVEL_TTS_ENGINE="mock",EBOOK_TEST_MOCK_TTS="1",CUDA_VISIBLE_DEVICES="-1",
        NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_BATCH_SIZE="32",NOVEL_TTS_SENTENCE_VARIANTS="4",NOVEL_TTS_CONTINUOUS="1",
        NOVEL_TTS_INCREMENTAL_PENALTY="1",NOVEL_TTS_REFILL_QUEUE_BATCHES="4",NOVEL_TTS_READER_WINDOW_CHARS="0",
        NOVEL_TTS_READER_USE_CACHE="0",NOVEL_TTS_CHECKPOINT_WORKERS="2",
        NOVEL_TTS_CHECKPOINT_BATCH_SIZE=str(n),NOVEL_TTS_CHECKPOINT_QUEUE_ITEMS=str(items),
        NOVEL_TTS_CHECKPOINT_QUEUE_MIB=str(mib),OMP_NUM_THREADS="1",MKL_NUM_THREADS="1")
    os.environ.update(env)
    sys.path[:0]=[str(PROJECT),str(PROJECT/"synthesis/src")]
    import numpy as np,psutil
    try:psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    except (AttributeError,OSError,psutil.Error):pass
    from novel_tts.services import library,synth,pool_corpus
    from novel_tts.assets.model import VoiceAsset
    from novel_tts.assets import store
    from novel_tts import engines
    from novel_tts.engines import performance
    from novel_tts.platform import paths
    assert Path(paths.data_dir()).resolve()==(root/"data").resolve()
    voice=VoiceAsset("v_burst_fixture","Synthetic numeric fixture","preset",engine_hint="mock",design={"speaker":"Vivian"},
                     content_hash=hashlib.sha256(b"burst-cpu-fixture").hexdigest())
    store.save(voice)
    people=list("春夏秋冬山水风云江河湖海星月晨夜")
    locations=list("东西南北前后左右红黄蓝绿青紫灰白")
    verbs=["打开","收起"]
    universe=[a+b+v+"木盒。" for v in verbs for a in people for b in locations]
    assert len(set(universe))==512
    rowsA=universe[:192];rowsB=rowsA[:64]+universe[192:320];rowsC=universe[320:]
    books={}
    for i,rows in enumerate((rowsA,rowsB,rowsC)):
        name="burst-book-"+str(i);chapters=[dict(index=c,title="原创数值输入",sentences=rows[c*96:(c+1)*96]) for c in range(2)]
        library.register(name,name,chapters,total=2);books[name]=len(rows)
    calls=[]
    def generate(jobs,**kwargs):
        start=time.perf_counter(); seed=kwargs["sampling"].seed
        time.sleep(args.burst_seconds*len(jobs)/128)
        waves=[]
        for text,_ in jobs:
            digest=hashlib.sha256((str(seed)+text).encode()).digest()
            rng=np.random.default_rng(int.from_bytes(digest[:8],"little"))
            count=24000+4000*(digest[8]%12) # 1.0..2.83s PCM, speech-like durations, no audio delivery
            raw=rng.integers(-16000,16001,size=count,dtype=np.int16)
            raw[:40]=0;raw[-40:]=0
            waves.append(raw.astype(np.float32)/32768.)
        calls.append(dict(start=start,end=time.perf_counter(),rows=len(jobs),seed=seed,
                          pcm_bytes=sum(x.nbytes for x in waves)))
        return waves
    engine=SimpleNamespace(name="qwen3tts",version="cpu-burst-mock",synthesize_batch=generate,available=lambda:True)
    # No model calls. The persistent encoder, Opus, verify, transactions,
    # occurrence/alias refs, manifests and writer are all actual production code.
    with patch.object(engines,"get_engine",return_value=engine),patch.object(synth,"_engine_for",return_value=engine),\
         patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport(ok=True,issues=[])),\
         patch.object(synth,"_slow_rate",return_value=None),patch.object(library.estimate_service,"ensure_calibration",return_value=None):
        start=time.perf_counter()
        state=library.start_batch_job([dict(book_id=b) for b in books],voice_id=voice.voice_id,
              speed=1.,engine="mock",fmt="opus",bitrate=24000)
        while True:
            if not library.generation_busy():
                state=library.batch_state() or state
                break
            if time.perf_counter()-start>240:
                library.stop_batch_job();raise TimeoutError("isolated CPU burst benchmark timeout")
            time.sleep(.2)
        wall=time.perf_counter()-start
    snap=performance.snapshot();p=snap["pipeline"];ck=p["checkpoint"]
    pool=pool_corpus.get_pool();stats=pool.stats()
    with closing(sqlite3.connect(pool.db_path.as_uri()+"?mode=ro",uri=True)) as db:
        identity=list(db.execute("SELECT raw_hash,decoded_hash,count FROM assets ORDER BY raw_hash,decoded_hash,count"))
    # Compare canonical decoded PCM identities across modes; container serial
    # numbers can legitimately differ and are not part of the comparison.
    fingerprint=hashlib.sha256(json.dumps(identity,separators=(",",":")).encode()).hexdigest()
    events=list(performance._checkpoint_events)
    produced=committed=0
    timeline=[]
    for t,pd,qg,cd in events:
        produced+=pd;committed+=cd;timeline.append((t,pd,cd,produced,committed))
    bursts=[]
    for idx,c in enumerate(calls):
        en=calls[idx+1]["start"] if idx+1<len(calls) else start+wall
        arrivals=[x for x in timeline if c["end"]<=x[0]<en and x[1]]
        if not arrivals:continue
        target=arrivals[-1][3]
        done=next((x[0] for x in timeline if x[4]>=target),None)
        span=done-arrivals[0][0] if done else None
        logical=sum(x[1] for x in arrivals)
        bursts.append(dict(rows=c["rows"],logical_parts=logical,model_simulated_sec=c["end"]-c["start"],
                           service_wall_sec=span,commit_parts_per_sec=logical/span if span and span>0 else None,
                           producer_between_windows_sec=en-c["end"]))
    out=dict(mode=mode,n=n,items=items,mib=mib,wall_sec=wall,task_wall_ms=p.get("elapsed_ms"),
        capacity_wait_ms=ck["capacity_wait_ms"],drain_wait_ms=ck["drain_wait_ms"],total_queue_wait_ms=ck.get("producer_wait_ms",0),
        peak_parts=ck["peak_parts"],peak_pcm_bytes=ck["peak_pcm_bytes"],peak_tasks=ck["peak_tasks"],
        produced=ck["produced_parts"],committed=ck["committed_parts"],consumed=ck["consumed_parts"],
        encoded=ck["encoded_parts"],reused=ck["reused_asset_parts"],physical_asset_count=stats["assets"],
        references=stats["references"],pending_refs=stats["pending_refs"],fingerprint=fingerprint,
        simulated_engine_calls=calls,bursts=bursts,stages=p.get("stages"),state_status=state.get("status"),
        checkpoint=ck,raw_part_files=len(list((root/"data").rglob("*.part"))))
    (root/"report.json").write_text(json.dumps(out,default=str,indent=2),"utf8")
    print("RESULT "+json.dumps({k:v for k,v in out.items() if k not in ("stages","simulated_engine_calls","checkpoint")},default=str),flush=True)
    assert state.get("status")=="done",state
    assert ck["produced_parts"]==ck["committed_parts"]==ck["consumed_parts"]==576
    assert stats["assets"]==512 and stats["references"]==576 and stats["pending_refs"]==0
    assert not out["raw_part_files"]
if __name__=="__main__":main()

