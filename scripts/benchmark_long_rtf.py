"""Real full library batch long workload; isolated temporary data, offline production guard."""
from __future__ import annotations
import argparse,collections,hashlib,json,math,os,random,re,socket,sqlite3,statistics,subprocess,sys,tempfile,threading,time
from contextlib import closing, nullcontext
from pathlib import Path

PROJECT=Path(__file__).resolve().parents[1]
def fixtures():
    rng=random.Random(20261224)
    subjects=["小林","小周","阿宁","阿禾","阿明","阿岚","阿青","小陶","小许","阿云","小舟","小石","阿文","阿然","小夏","阿远"]
    places=["山间小径","老街尽头","清晨的车站","村口的石桥","河岸的长椅","城南的花园","木屋门前","田野旁边","院里的石桌旁","安静的书房","树荫遮住的小路","林中空地","旧仓房外","湖边的木栈道","门廊的台阶旁","缓坡下的草地"]
    acts=["翻看随身带来的笔记","整理背包里剩下的物品","把刚收到的信笺收好","查看地图上标记的位置","打量四周渐渐明亮的景色","收起摊在手边的纸张","缓慢地擦净鞋边的泥土","记下路途上遗漏的细节","重新系紧外套的纽扣","仔细辨认远处的路标","蹲下来观察树叶的纹路","轻轻摆正放歪的水杯","把小小的木盒放回桌面","拾起掉落在脚边的围巾","停下来等后面的人追上","清点口袋里剩下的零钱"]
    endings=["心里便渐渐安定下来","又看了一眼天边的云","随后朝前方继续走去","远处传来低低的笑声","也记起了早先的约定","身边的人点了点头","外面仍旧吹着微风","这才终于松了一口气","仿佛刚刚做完一场梦","于是决定稍作停留","片刻后听见阵阵鸟鸣","手中仍留有余温","后来想起一件小事","一切又恢复了平静","转身朝着来路张望","静静等候着同伴"]
    extra=["夕阳把落叶照成温暖的金色","门外的水声和脚步声逐渐远去","一阵带着青草气息的微风拂过面颊","身旁的孩子仍在小声商量接下来的行程","远山的轮廓在淡淡的雾气中显得格外清楚","直到街上的灯光逐盏亮起","他把先前没说完的话重新整理了一遍","窗外细小的雨点落在青瓦和栏杆上"]
    templates=[]
    # 80 unique short; 224 medium; 176 medium-long; 32 natural long.
    for i in range(80):
        verb=["点点头","抬起手","笑了笑","回过头","停住脚步"][i//16]
        templates.append(subjects[i%16]+verb+"。")
    for i in range(224):
        a,b,c=rng.sample(range(16),3)
        t=f"{subjects[a]}在{places[b]}，{acts[c]}，{endings[(i+a+b)%16]}。"
        templates.append(t)
    for i in range(176):
        a,b,c=rng.sample(range(16),3)
        t=f"{subjects[a]}慢慢走到{places[b]}，{acts[c]}，{extra[(i+a)%8]}，{endings[(i+b)%16]}。"
        templates.append(t)
    for i in range(32):
        a,b,c=rng.sample(range(16),3)
        t=f"等风声稍微平息，{subjects[a]}才从{places[b]}站起来，{acts[c]}，{extra[(i+a)%8]}，{extra[(i+b+3)%8]}，{endings[(i+c)%16]}。"
        templates.append(t)
    # Collision-safe selection preserving desired bucket quotas.
    if len(set(templates))!=512:
        seen=set()
        for i,t in enumerate(templates):
            if t in seen:
                a=next(x for x in endings if t[:-1]+"，"+x+"。" not in seen)
                t=t[:-1]+"，"+a+"。";templates[i]=t
            seen.add(t)
    tiny=["好。","嗯。","行。","走吧。","等等。","别急。","谢谢。","再见。"]*8
    rows=templates+tiny
    rng.shuffle(rows)
    assert len(rows)==576 and len(set(templates))==512
    assert max(map(len,rows))<=140 and len(set(rows))>=512
    return rows
def percentile(a,p):
    a=sorted(a); pos=(len(a)-1)*p; n=int(pos)
    return a[n]+(a[min(n+1,len(a)-1)]-a[n])*(pos-n)
def save_json(path,obj):
    path.write_text(json.dumps(obj,ensure_ascii=False,default=str,indent=2),encoding="utf8")
def guard(folder):
    real=folder.resolve()
    if Path(tempfile.gettempdir()).resolve() not in real.parents or PROJECT.resolve() in real.parents:
        raise RuntimeError("Fresh system TEMP child required")
    if any((PROJECT/"run"/x).exists() for x in ("server.pid","server.json")):
        raise RuntimeError("Production run marker present")
    with socket.socket() as s:
        s.settimeout(.4)
        if s.connect_ex(("127.0.0.1",8111))==0:
            raise RuntimeError("Production 8111 listening")
    return real
def env_setup(folder,args):
    for sub in ("data","cache","tmp","hf","torch","triton","cuda","exports","backups"):
        if (folder/sub).exists() and any((folder/sub).iterdir()):
            raise RuntimeError("Refusing existing benchmark storage: "+sub)
        (folder/sub).mkdir(exist_ok=True)
    # Only read existing model files. No persistent server/auth/cache data reused.
    env=dict(EBOOK_DATA_DIR=str(folder/"data"),EBOOK_TTS_DATA_DIR=str(folder/"data"),
        NOVEL_TTS_DATA_DIR=str(folder/"data"),NOVEL_TTS_HOME=str(PROJECT/"synthesis"),
        NOVEL_TTS_CACHE_DIR=str(folder/"cache"),NOVEL_TTS_TMP=str(folder/"tmp"),
        NOVEL_TTS_EXPORTS=str(folder/"exports"),NOVEL_TTS_BACKUPS=str(folder/"backups"),
        HF_HOME=str(folder/"hf"),HF_HUB_OFFLINE="1",TRANSFORMERS_OFFLINE="1",
        TORCHINDUCTOR_CACHE_DIR=str(folder/"torch"),TRITON_CACHE_DIR=str(folder/"triton"),
        CUDA_CACHE_PATH=str(folder/"cuda"),NOVEL_TTS_QWEN_CUSTOM_MODEL=str(PROJECT/"data/synthesis/models/qwen3tts-0.6b-custom"),
        NOVEL_TTS_ENGINE="qwen3tts",NOVEL_TTS_BATCH_SIZE="32",NOVEL_TTS_VRAM_RESERVE_PERCENT="15",
        NOVEL_TTS_VRAM_FLOOR_MB="1536",NOVEL_TTS_GRAPH_MAX_FRAMES="40000",
        NOVEL_TTS_GPU_GRAPH="1",NOVEL_TTS_REFILL_QUEUE_BATCHES=str(args.refill_queue_batches),NOVEL_TTS_REFILL_EOS_INTERVAL="4",
        NOVEL_TTS_GRAPH_METRICS="1",NOVEL_TTS_GRAPH_PROFILE="0",NOVEL_TTS_INCREMENTAL_PENALTY="1",
        NOVEL_TTS_CONTINUOUS="1",NOVEL_TTS_REAL_EOS="1",NOVEL_TTS_SHARED_POOL="1",
        NOVEL_TTS_SENTENCE_VARIANTS="4",NOVEL_TTS_READER_WINDOW_CHARS="0",
        NOVEL_TTS_READER_USE_CACHE="0",NOVEL_TTS_CHECKPOINT_WORKERS="2",
        NOVEL_TTS_CHECKPOINT_BATCH_SIZE=str(args.codec_batch_size),
        NOVEL_TTS_ASYNC_QC=str(args.async_qc),
        NOVEL_TTS_SEED="42",NOVEL_TTS_NO_GC="1",NOVEL_TTS_AUTO_UNLOAD="1",
        NOVEL_TTS_QC_SEED_RETRIES="2",NOVEL_TTS_QC_SLOW_RETRIES="2",
        NOVEL_TTS_POOL_GC_ON_DELETE="0",NOVEL_TTS_WARMUP_SYNTH="1")
    if args.fixture_count != 576 or args.variants != 4 or args.flag:
        # Experimental arms are explicit, independent and repeatable. No production env override.
        explicit={key: "1" for key in ("duration_sort","incremental_penalty","graph_metrics",
                    "adaptive_eos","short_kv","full_sub","codec_trim","real_eos","continuous")}
        explicit["codec_sort"]="0"
        explicit.update(dict(args.flag))
        env.update({"NOVEL_TTS_"+key.upper(): value for key,value in explicit.items()})
        env["NOVEL_TTS_SENTENCE_VARIANTS"]=str(args.variants)
    for key,value in (("NOVEL_TTS_CHECKPOINT_QUEUE_ITEMS",args.queue_items),
                      ("NOVEL_TTS_CHECKPOINT_QUEUE_MIB",args.queue_mib)):
        if value is not None:env[key]=str(value)
        else:os.environ.pop(key,None) # production adaptive RAM defaults, not old benchmark cap
    env["NOVEL_TTS_CROSS_WINDOW_REFILL"]=os.environ.get("NOVEL_TTS_CROSS_WINDOW_REFILL","0")
    os.environ.update(env)
    os.environ.update(TEMP=str(folder/"tmp"),TMP=str(folder/"tmp"),TMPDIR=str(folder/"tmp"))
    os.environ.pop("EBOOK_TEST_MOCK_TTS",None)
    if os.environ.get("CUDA_VISIBLE_DEVICES")=="-1":
        raise RuntimeError("CUDA masked; GPU benchmark cannot start")
    sys.path[:0]=[str(PROJECT),str(PROJECT/"synthesis/src")]
    return env

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--folder",required=True,type=Path)
    p.add_argument("--confirm-offline",action="store_true")
    p.add_argument("--fixture-only",action="store_true")
    p.add_argument("--engine-diagnostic",action="store_true",
                   help="capture already-observed host phase boundaries and 1s driver samples; no new CUDA sync")
    p.add_argument("--timeout",type=float,default=600)
    p.add_argument("--codec-batch-size",type=int,choices=range(1,9),default=8)
    p.add_argument("--refill-queue-batches",type=int,choices=range(2,9),default=4,
                   help="isolated logical lookahead cap in physical B32 multiples; does not change physical batch")
    p.add_argument("--async-qc",type=int,choices=(0,1),default=1,help="0: optimized sync QC; 1: bounded async QC/delivery")
    p.add_argument("--queue-items",type=int,choices=range(4,257))
    p.add_argument("--queue-mib",type=int,choices=range(4,129))
    def flag(value):
        key,sep,digit=value.partition("=")
        valid={"duration_sort","incremental_penalty","graph_metrics","adaptive_eos",
               "short_kv","full_sub","codec_sort","codec_trim","real_eos","continuous"}
        if not sep or key not in valid or digit not in ("0","1"):
            raise argparse.ArgumentTypeError("flag must be a known performance key=0|1")
        return key,digit
    p.add_argument("--fixture-count",type=int,choices=(96,128,160,192,576),default=576,
                   help="take a deterministic prefix of the same synthetic mixed fixture")
    p.add_argument("--variants",type=int,choices=(1,2,4),default=4,
                   help="explicit test-only count of audio variants")
    p.add_argument("--flag",type=flag,action="append",default=[],
                   help="explicit performance flag override, repeatable")
    args=p.parse_args()
    if len(dict(args.flag))!=len(args.flag):p.error("duplicate --flag")
    rows=fixtures()[:args.fixture_count];lengths=[len(t) for t in rows]
    geometry=dict(sentences=len(rows),distinct=len(set(rows)),chars=sum(lengths),mean=statistics.mean(lengths),
                  p50=percentile(lengths,.5),p95=percentile(lengths,.95),p99=percentile(lengths,.99),
                  max=max(lengths),short=sum(x<=10 for x in lengths),mid=sum(10<x<=40 for x in lengths),
                  long=sum(x>40 for x in lengths),texts_sha256=hashlib.sha256("\n".join(rows).encode()).hexdigest())
    geometry.update(variants=args.variants, refill_queue_batches=args.refill_queue_batches, flag_overrides=dict(args.flag))
    print("GEOMETRY "+json.dumps(geometry,ensure_ascii=False),flush=True)
    if args.fixture_only:return
    if not args.confirm_offline:raise SystemExit("Root must approve exclusive GPU")
    folder=guard(args.folder);env=env_setup(folder,args)
    import torch,numpy as np
    from novel_tts.engines import registry,performance,lifecycle,engine_observation
    from novel_tts.services import library,pool_corpus,synth,failure_store
    from novel_tts.engines.vram_budget import reserve_bytes
    from novel_tts.config import settings
    from novel_tts.assets.model import VoiceAsset
    from novel_tts.assets import store
    from novel_tts.platform import paths
    from novel_tts.services.sampling import SamplingParams
    from unittest.mock import patch
    assert Path(paths.data_dir()).resolve()==(folder/"data").resolve()
    assert settings.batch_size==32 and library._reader_window_chars()==0 and pool_corpus.enabled()
    assert torch.cuda.is_available()
    free,total=torch.cuda.mem_get_info();reserve=reserve_bytes(total)//2**20
    assert free//2**20>=max(7000,reserve+4096),"GPU free too low before isolated warmup"
    engine=registry.get_engine("qwen3tts")
    assert engine.name=="qwen3tts"
    voice=VoiceAsset("v_ultra_vivian","Synthetic benchmark voice","preset",engine_hint="qwen3tts",
        design={"speaker":"Vivian"},content_hash=hashlib.sha256(b"ultra:Vivian:real").hexdigest())
    store.save(voice)
    books={};chapter_text={}
    for n in range((len(rows)+191)//192):
        book=f"ultra-bench-{n+1}"; section=rows[n*192:(n+1)*192]
        chapters=[dict(index=c,title=f"测试章节 {c+1}",sentences=section[c*96:(c+1)*96])
                  for c in range((len(section)+95)//96)]
        library.register(book,book,chapters,total=len(chapters))
        meta=library._read_book(book); got=sum(len(c["sentences"]) for c in meta["chapters"].values())
        assert got==len(section),(book,got); books[book]=got
        chapter_text[book]={int(k):v["sentences"] for k,v in meta["chapters"].items()}
    # Fresh DB ensures all first-time unique assets really derive from this job.
    pool=pool_corpus.get_pool(create=True)
    before=pool.stats();assert before["assets"]==0,before
    report=dict(geometry=geometry,environment=env,books=books,engine=engine.name,
                sampling=SamplingParams.defaults().canonical(),gpu=torch.cuda.get_device_name(),
                reserve_mib=reserve,initial_free_mib=free//2**20,total_mib=total//2**20,
                created=time.time(),fixture_file_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    save_json(folder/"report.json",report)
    save_json(folder/"fixtures.json",chapter_text)
    # 2s independent driver samples, no frame-loop instrumentation.
    driver=[];monitor_stop=threading.Event();stop_reason=[];phase_intervals=[]
    def monitor():
        while not monitor_stop.is_set():
            try:
                query_start=time.perf_counter()
                a=subprocess.run(["nvidia-smi","--query-gpu=utilization.gpu,memory.used,memory.free,memory.total,power.draw,temperature.gpu,utilization.memory",
                    "--format=csv,noheader,nounits"],capture_output=True,text=True,timeout=2,
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                if a.returncode==0:
                    vals=[float(x.strip()) for x in a.stdout.splitlines()[0].split(",")]
                    driver.append(dict(t=time.perf_counter(),query_started=query_start,
                                       util=vals[0],used_mib=vals[1],total_mib=vals[3],
                                       free_mib=vals[2],watts=vals[4],temperature=vals[5],memory_util=vals[6]))
                    if vals[2]<reserve+128 and library.generation_busy():
                        if not stop_reason: stop_reason.append("driver reserve reached")
                        library.stop_batch_job()
            except (OSError,ValueError,IndexError,subprocess.SubprocessError):pass
            monitor_stop.wait(1 if args.engine_diagnostic else 2)
    t_monitor=threading.Thread(target=monitor,daemon=True)
    t_monitor.start()
    calls=[];records=[];qc=[];samples=[]
    try:
        with lifecycle.task(): # retain prewarmed model only through measured batch
            tick=time.perf_counter()
            warm=engine.warmup("custom");torch.cuda.synchronize()
            warm_wall=time.perf_counter()-tick
            info=engine.describe(); print("WARMUP "+json.dumps(dict(wall=warm_wall,result=warm,info=info),default=str),flush=True)
            assert warm.get("custom"),warm
            assert info.get("graph") and not info["graph"].get("disabled"),info.get("graph")
            warm_peak=torch.cuda.max_memory_reserved()//2**20
            os.environ["NOVEL_TTS_WARMUP_SYNTH"]="0"
            for key,value in args.flag:
                assert performance.enabled(key)==(value=="1"), ("flag not effective",key,value)
            performance._rows.clear()
            original_call=engine.synthesize_batch;original_record=performance.record;original_qc=synth.quality.check_audio
            def phase():
                b=library._BATCH
                return (b or {}).get("retry_phase","first_pass")
            def tracked(jobs,**kw):
                tick=time.perf_counter();entry=dict(start=tick,phase=phase(),rows=len(jobs),chars=sum(len(t) for t,v in jobs),
                    seed=getattr(kw.get("sampling"),"seed",None),length_min=min((len(t) for t,v in jobs),default=0),
                    length_max=max((len(t) for t,v in jobs),default=0))
                try:
                    out=original_call(jobs,**kw)
                    entry.update(returned=len(out),returned_audio_sec=sum(len(w) for w in out)/int(kw.get("sample_rate",24000)))
                    return out
                except BaseException as e:
                    entry.update(error=type(e).__name__,indices=list(getattr(e,"indices",[])),partial_rows=len(getattr(e,"partial_pcm",{})))
                    raise
                finally:
                    entry["wall"]=time.perf_counter()-tick;calls.append(entry)
                    print("ENGINE "+json.dumps(entry,default=str),flush=True)
            original_stream=engine.synthesize_batch_stream
            def tracked_stream(jobs,**kw):
                tick=time.perf_counter();callback=kw["on_results"];seen=set()
                entry=dict(start=tick,phase=phase(),rows=len(jobs),chars=sum(len(t) for t,v in jobs),
                    seed=getattr(kw.get("sampling"),"seed",None),stream=True,deliveries=[],returned_audio_sec=0.)
                def delivered(rows,elapsed_ms):
                    ids=[i for i,w,error in rows]
                    assert len(ids)==len(set(ids)) and not (seen & set(ids))
                    seen.update(ids)
                    entry["deliveries"].append(dict(ids=ids,engine_ms=elapsed_ms,errors=[(i,type(e).__name__) for i,w,e in rows if e is not None]))
                    entry["returned_audio_sec"]+=sum(len(w) for i,w,e in rows if w is not None)/int(kw.get("sample_rate",24000))
                    callback(rows,elapsed_ms)
                kw["on_results"]=delivered
                try:
                    result=original_stream(jobs,**kw)
                    entry.update(admitted=result.admitted,returned=result.emitted,interrupted=result.interrupted,reason=result.reason)
                    assert seen==set(range(result.admitted)) and result.admitted==result.emitted
                    return result
                except BaseException as e:
                    entry.update(error=type(e).__name__,message=str(e),partial_rows=len(seen))
                    raise
                finally:
                    entry["wall"]=time.perf_counter()-tick;calls.append(entry)
                    print("STREAM "+json.dumps({k:v for k,v in entry.items() if k!="deliveries"},default=str),flush=True)
            def record(count,elapsed,audio,graph=None,started=None):
                records.append(dict(count=count,elapsed=elapsed,audio=audio,graph=graph))
                return original_record(count,elapsed,audio,graph,started)
            def checked(w,sr,text):
                r=original_qc(w,sr,text)
                qc.append(dict(phase=phase(),ok=r.ok,issues=list(r.issues),sec=len(w)/sr,text=text,
                    quality_report=r.to_dict(),raw_pcm_sha256=hashlib.sha256(np.ascontiguousarray(w,dtype=np.float32).tobytes()).hexdigest()))
                return r
            # Isolated benchmark-only hook, reusing existing explicit host boundary
            # timestamps rather than creating CUDA events or logging per-frame.
            original_switch=engine_observation._switch_locked
            def track_phase(trace,phase,now):
                if trace["phase"]!=phase:
                    phase_intervals.append(dict(id=trace["id"],rows=trace["rows"],
                        stage=trace["phase"],start=trace["phase_at"],end=now))
                return original_switch(trace,phase,now)
            phase_patch=patch.object(engine_observation,"_switch_locked",new=track_phase) if args.engine_diagnostic else nullcontext()
            before_counts=dict(performance._counts)
            torch.cuda.reset_peak_memory_stats()
            with phase_patch,patch.object(engine,"synthesize_batch",side_effect=tracked),patch.object(engine,"synthesize_batch_stream",side_effect=tracked_stream),patch.object(performance,"record",side_effect=record),patch.object(synth.quality,"check_audio",side_effect=checked):
                start=time.perf_counter()
                state=library.start_batch_job([dict(book_id=b) for b in books],voice_id=voice.voice_id,
                    speed=1.,engine="qwen3tts",fmt="opus",bitrate=24000)
                next_snapshot=0.
                while True:
                    state=library.batch_state() or state
                    elapsed=time.perf_counter()-start
                    busy=library.generation_busy()
                    if elapsed>=next_snapshot or not busy:
                        s=performance.snapshot()
                        samples.append(dict(t=elapsed,status=state.get("status"),phase=state.get("retry_phase"),pipeline=s.get("pipeline"),
                            rtf=s.get("rtf"),efficiency=s.get("efficiency"),counts=s.get("counts")))
                        if len(samples)%4==1 or not busy:
                            print("STATUS "+json.dumps(dict(elapsed=round(elapsed,2),status=state.get("status"),percent=state.get("percent"),phase=state.get("retry_phase"),pending=state.get("retry_pending"),attempted=state.get("retry_attempted")),default=str),flush=True)
                        save_json(folder/"telemetry.json",samples);save_json(folder/"driver.json",driver)
                        next_snapshot=elapsed+4
                    if state.get("status")!="running" and not busy:break
                    if elapsed>args.timeout and not stop_reason:
                        stop_reason.append("task timeout");library.stop_batch_job()
                    if elapsed>args.timeout+120:
                        raise TimeoutError("isolated batch did not stop within safety grace")
                    time.sleep(.15)
                torch.cuda.synchronize();observed_wall=time.perf_counter()-start
            snapshot=performance.snapshot();free_end,total=torch.cuda.mem_get_info()
            torch_peak=torch.cuda.max_memory_reserved()//2**20
            s0=driver[:]
        # Untimed verification all physical refs, integer spans, summaries and full materialized WAV.
        verification=[];used_assets={};logical_total=0.;logical_speech=0.
        for book,n in books.items():
            root=library.locate(book); assert root is not None
            seen=set(); completed_chunks=0;audio=0.;speech=0.
            for mf in root.glob("voices/*/chapters/*-*.json"):
                if not re.fullmatch(r"\d+-\d+\.json",mf.name):continue
                m=json.loads(mf.read_text("utf8"));recipe=m["pool"]
                assert pool_corpus.is_virtual(m) and pool_corpus.valid(m),(book,mf)
                assert pool.has_owner(m["pool_owner"],m["pool_generation"]),(book,mf)
                assert recipe["format"]=="opus" and recipe["bitrate"]==24000 and recipe["sample_rate"]==24000
                summary=json.loads(mf.with_name(f"{int(m['chapter']):06d}.json").read_text("utf8"))
                row=summary["chunks"][str(m["chunk"])]
                assert row["pool_generation"]==m["pool_generation"] and row["pool_owner"]==m["pool_owner"]
                prev=0
                for part in recipe["parts"]:
                    assert part["start"]>=prev and part["count"]>0 and part["start"]+part["count"]<=recipe["count"]
                    prev=part["start"]+part["count"]
                    speech+=part["count"]/24000
                    old=used_assets.setdefault(part["asset_id"],part["count"]);assert old==part["count"]
                assert [(int(x["start"]),int(x["count"])) for x in m.get("reusable_parts",[])]==[(x["start"],x["count"]) for x in recipe["parts"]]
                pcm=pool.read(recipe)
                if isinstance(pcm,tuple):pcm,rate=pcm
                else:rate=recipe["sample_rate"]
                assert rate==24000 and len(pcm)==recipe["count"] and np.isfinite(pcm).all()
                for seg in m.get("segments",[]):
                    key=(int(m["chapter"]),int(seg["index"]));assert key not in seen,key;seen.add(key)
                pending=m.get("pending_checkpoint")
                if isinstance(pending,dict):assert not pool.checkpoint_get_all(pending["owner"],pending["generation"])
                audio+=recipe["count"]/24000; completed_chunks+=1
            logical_total+=audio;logical_speech+=speech
            verification.append(dict(book=book,expected=n,published_sentences=len(seen),published_chunks=completed_chunks,
                audio_sec=audio,speech_sec=speech))
        with closing(sqlite3.connect(pool.db_path.as_uri()+"?mode=ro",uri=True)) as db:
            committed_distinct,committed_samples=db.execute("SELECT count(*),coalesce(sum(count),0) FROM assets").fetchone()
            pending_distinct,pending_samples=db.execute("""SELECT count(*),coalesce(sum(count),0) FROM assets a
                WHERE EXISTS(SELECT 1 FROM pending_parts p WHERE p.asset=a.id)
                AND NOT EXISTS(SELECT 1 FROM refs r WHERE r.asset=a.id)""").fetchone()
        new_audio=sum(used_assets.values())/24000;committed_audio=committed_samples/24000
        full_graphs=[x["graph"] for x in records if x["graph"] and x["graph"].get("frames",0)>0]
        slots=sum(g["frames"]*g["batch"] for g in full_graphs); useful=sum(g["useful"] for g in full_graphs)
        actual_engine_wall=sum(x["wall"] for x in calls)
        final_failures=library.list_failures(limit=200)
        post=pool.stats()
        retry_pending=len(failure_store.RetryFailures(library._failure_file()).rows)
        completed=sum(v["published_sentences"] for v in verification)
        warm_plus=warm_wall+observed_wall
        driver_task=[x for x in s0 if x["t"]>=start]
        taskwall=(snapshot.get("pipeline") or {}).get("elapsed_ms")
        pipe=snapshot.get("pipeline") or {};checkpoint=pipe.get("checkpoint") or {};stages=pipe.get("stages") or {}
        report.update(engine_diagnostic=args.engine_diagnostic, engine_phase_intervals=phase_intervals,
            capacity_wait_ms=checkpoint.get("capacity_wait_ms"),drain_wait_ms=checkpoint.get("drain_wait_ms"),
            peak_checkpoint_parts=checkpoint.get("peak_parts"),peak_checkpoint_pcm_bytes=checkpoint.get("peak_pcm_bytes"),
            checkpoint_codec_batch=stages.get("checkpoint_codec_batch_encode"),
            checkpoint_verify_batch=stages.get("checkpoint_codec_batch_verify"),
            checkpoint_tx_batch=stages.get("checkpoint_tx_batch"),
            qc_pipeline=pipe.get("qc"),engine_infer_stage=stages.get("engine_infer"),
            quality_check_stage=stages.get("quality_check"),quality_delivery_stage=stages.get("quality_delivery"),
            warmup=warm,warmup_wall_sec=warm_wall,warmup_peak_reserved_mib=warm_peak,
            warm_task_observed_wall_sec=observed_wall,reported_pipeline_wall_ms=taskwall,
            warm_plus_task_sec=warm_plus,engine_wall_sec=actual_engine_wall,logical_audio_sec=logical_total,
            logical_voiced_sec=logical_speech,new_published_distinct_assets=len(used_assets),
            new_published_audio_sec=new_audio,committed_distinct_assets=committed_distinct,committed_audio_sec=committed_audio,
            pending_only_distinct_assets=pending_distinct,pending_only_audio_sec=pending_samples/24000,
            pure_inference_rtf_new_published=actual_engine_wall/new_audio if new_audio else None,
            e2e_warm_rtf_new_published=observed_wall/new_audio if new_audio else None,
            startup_plus_e2e_rtf_new_published=warm_plus/new_audio if new_audio else None,
            e2e_rtf_logical=observed_wall/logical_total if logical_total else None,
            completed_sentences=completed,final_failures=final_failures["total"],failure_details=final_failures["items"],
            qc_check_attempts=len(qc),qc_check_pass=sum(x["ok"] for x in qc),qc_check_failed=sum(not x["ok"] for x in qc),
            qc_issues=dict(collections.Counter(y for x in qc for y in x["issues"])),
            retry_attempted=state.get("retry_attempted"),retry_pending=retry_pending,status=state["status"],
            physical_graph_batches=len(full_graphs),graph_efficiency_full=useful/slots if slots else None,
            graph_effective_batch_full=useful/sum(g["frames"] for g in full_graphs) if full_graphs else None,
            graph_refills_full=sum(g.get("refilled",0) for g in full_graphs),
            graph_valid_frames_full=useful,graph_replays_full=sum(bool(g.get("replayed")) for g in full_graphs),
            all_engine_records=records,calls=calls,verification=verification,
            stats_before=before,stats_after=post,counts_delta={k:v-before_counts.get(k,0) for k,v in performance._counts.items()},
            engine_snapshot=snapshot,engine_info=info,final_state=state,torch_peak_reserved_mib=torch_peak,
            free_end_mib=free_end//2**20,driver_min_free_mib=min((x["free_mib"] for x in driver_task),default=None),
            driver_util_mean=statistics.mean([x["util"] for x in driver_task]) if driver_task else None,
            driver_util_pct90=sum(x["util"]>=90 for x in driver_task)/len(driver_task) if driver_task else None,
            driver_util_below50=sum(x["util"]<50 for x in driver_task)/len(driver_task) if driver_task else None,
            driver_util_at_most10=sum(x["util"]<=10 for x in driver_task)/len(driver_task) if driver_task else None,
            stop_reason=stop_reason,raw_part_files=len(list((folder/"data").rglob("*.part"))))
        save_json(folder/"report.json",report);save_json(folder/"qc.json",qc)
        concise={k:report[k] for k in ("status","warmup_wall_sec","warm_task_observed_wall_sec","engine_wall_sec","logical_audio_sec",
            "new_published_distinct_assets","new_published_audio_sec","pure_inference_rtf_new_published","e2e_warm_rtf_new_published",
            "startup_plus_e2e_rtf_new_published","e2e_rtf_logical","completed_sentences","final_failures","qc_check_attempts","qc_check_failed",
            "qc_issues","retry_attempted","retry_pending","physical_graph_batches","graph_efficiency_full","graph_effective_batch_full",
             "graph_refills_full","torch_peak_reserved_mib","driver_min_free_mib","driver_util_mean","driver_util_pct90","stop_reason",
            "capacity_wait_ms","drain_wait_ms","peak_checkpoint_parts","peak_checkpoint_pcm_bytes",
            "checkpoint_codec_batch","checkpoint_verify_batch","checkpoint_tx_batch","qc_pipeline",
            "engine_infer_stage","quality_check_stage","quality_delivery_stage","driver_util_below50","driver_util_at_most10")}
        print("RESULT "+json.dumps(concise,ensure_ascii=False,default=str),flush=True)
        print("REPORT "+str(folder/"report.json"),flush=True)
        assert retry_pending==0 and report["raw_part_files"]==0 and state["status"] in ("done","completed_with_failures")
        assert completed>=geometry["sentences"]-10*final_failures["total"]
        assert new_audio>0
    finally:
        monitor_stop.set();t_monitor.join(timeout=3)
        save_json(folder/"driver.json",driver);save_json(folder/"telemetry.json",samples)
if __name__=="__main__":main()

