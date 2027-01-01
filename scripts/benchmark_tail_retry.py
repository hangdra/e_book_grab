"""Isolated real CUDA tail retry smoke test; production must be stopped."""
import json, os, sys, tempfile, time, threading
from pathlib import Path
from unittest.mock import patch
from contextlib import ExitStack
from dataclasses import replace
from benchmark_eos_salvage import require_offline

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"synthesis/src")]

def main():
    if "--confirm-offline" not in sys.argv:
        raise SystemExit("--confirm-offline required")
    require_offline()
    root=Path(tempfile.mkdtemp(prefix="ebook-tail-cuda-")).resolve()
    os.environ.update(dict(EBOOK_DATA_DIR=str(root),EBOOK_TTS_DATA_DIR=str(root),
        NOVEL_TTS_DATA_DIR=str(root),NOVEL_TTS_CACHE_DIR=str(root),
        HF_HOME=str(root),HF_HUB_OFFLINE="1",
        NOVEL_TTS_QWEN_CUSTOM_MODEL=str(ROOT/"data/synthesis/models/qwen3tts-0.6b-custom"),
        NOVEL_TTS_BATCH_SIZE="32",NOVEL_TTS_VRAM_RESERVE_PERCENT="15",
        NOVEL_TTS_VRAM_FLOOR_MB="1536",NOVEL_TTS_GRAPH_MAX_FRAMES="40000",
        NOVEL_TTS_GPU_GRAPH="1",NOVEL_TTS_REFILL_QUEUE_BATCHES="4",
        NOVEL_TTS_GRAPH_METRICS="1",NOVEL_TTS_INCREMENTAL_PENALTY="1",
        NOVEL_TTS_CONTINUOUS="1",NOVEL_TTS_REAL_EOS="1",NOVEL_TTS_GRAPH_PROFILE="0",
        NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_SENTENCE_VARIANTS="4",
        NOVEL_TTS_QC_SEED_RETRIES="1",NOVEL_TTS_QC_SLOW_RETRIES="0"))
    import novel_tts  # Configure GPU caches before torch.
    import torch
    from novel_tts.engines import qwen3tts as q,performance,lifecycle
    from novel_tts.services import library as lib,synth,failure_store
    from tests.test_reader_failures import ReaderFailureTests
    if not torch.cuda.is_available() or synth.settings.batch_size!=32:
        raise RuntimeError("CUDA B32 required")
    helper=ReaderFailureTests()
    helper.root=root;helper.lib=lib;helper.synth=synth
    voice=synth.VoiceAsset("tail-bench","synthetic","preset",engine_hint="qwen3tts",
                            design={"speaker":"Vivian"})
    # Synthetic harmless prose, varied lengths, repeated short sentences.
    alphabet=list("春夏秋冬东西南北早晚晴雨日月星云山河林海红蓝青白茶花风雪江湖鸟鱼")
    rows=[]
    for mark in ("甲","乙"):
        seq=[mark+"看见"+c+"。" for c in alphabet]
        seq += ["你好。"]*8+["谢谢。"]*4
        seq += [mark+"测试标记。",mark+"走到山坡上，望向清澈的小溪，远处的鸟声在安静的山谷中回响。"]
        rows.append(seq)
    contexts=[]
    for i,seq in enumerate(rows):
        ctx=helper.context("book-"+str(i),seq,[(0,ch) for ch in range((len(seq)+1)//2)])
        ctx["job"].update(engine="qwen3tts",sampling={"seed":42+i*60},auto_markup=False)
        contexts.append(ctx)
    batch={"id":"tail-gpu","status":"running","items":[dict(book_id=c["book_id"],status="pending") for c in contexts]}
    engine=q.Qwen3TTSEngine()
    actual=engine.synthesize_batch
    orig_cap=q._max_new_tokens
    qc=synth.quality.check_audio
    calls=[];quality_events=[];published=[]
    def track(jobs,**kw):
        phase=batch.get("retry_phase","first_pass")
        seed=kw["sampling"].seed
        calls.append(dict(phase=phase,seed=seed,texts=[t for t,_ in jobs]))
        return actual(jobs,**kw)
    def cap(text):
        return min(orig_cap(text),120 if batch.get("retry_phase")!="retry" else 240)
    def checked(w,sr,text):
        report=qc(w,sr,text)
        phase=batch.get("retry_phase","first_pass")
        inject=phase=="first_pass" and "测试标记" in text and report.ok
        if inject:
            report=synth.quality.QualityReport(False,["benchmark_injected_hard"],report.metrics)
        quality_events.append((phase,text,report.ok))
        return report
    def save(book,variant,meta,ch,chunk,first,sentences,result,*args,**kw):
        dest=root/book/f"{ch}-{chunk}.complete"
        dest.parent.mkdir(parents=True,exist_ok=True)
        recipe=result.pool_recipe
        shared=lib.pool_corpus.prepare(result,dest,recipe["format"],recipe["bitrate"])
        dest.write_text(json.dumps(shared),encoding="utf8")
        lib.pool_corpus.release_checkpoint(shared["pending_checkpoint"])
        published.append((book,chunk)); return {"bytes":shared["logical_bytes"]}
    profile={"format":"opus","bitrate":24000}
    print("TEMP "+str(root),flush=True)
    with ExitStack() as stack:
        for obj,key,value in [(synth,"_engine_for",engine),
          (lib.estimate_service,"ensure_calibration",None),(lib.estimate_service,"record_manifest",None),
          (lib,"_previous_audio",None),(lib,"locate",root),(lib,"_save_job",None),
          (lib,"_reader_window_chars",220),(lib,"_chapter_status",{"ready":False}),
          (synth.quality,"record_failed_audio",None)]:
            stack.enter_context(patch.object(obj,key,return_value=value))
        stack.enter_context(patch.object(lib,"settings",replace(lib.settings,reader_use_cache=True)))
        stack.enter_context(patch.object(lib,"_save_chunk",side_effect=save))
        stack.enter_context(patch.object(engine,"synthesize_batch",side_effect=track))
        stack.enter_context(patch.object(q,"_max_new_tokens",side_effect=cap))
        stack.enter_context(patch.object(synth.quality,"check_audio",side_effect=checked))
        stack.enter_context(lifecycle.task())
        torch.cuda.reset_peak_memory_stats()
        started=time.perf_counter()
        lib._run_batch(batch,threading.Event(),contexts,voice,1.0,"qwen3tts",profile)
        torch.cuda.synchronize()
        wall=time.perf_counter()-started
        stats=performance.snapshot()
        free,total=torch.cuda.mem_get_info()
        peak=torch.cuda.max_memory_reserved()//2**20
    stages=[c["phase"] for c in calls]
    assert "first_pass" in stages and "retry" in stages, (batch["status"],batch.get("shared_error"))
    assert max(i for i,p in enumerate(stages) if p=="first_pass") < min(i for i,p in enumerate(stages) if p=="retry")
    assert any(c["seed"]<80 for c in calls if c["phase"]=="retry")
    assert any(c["seed"]>80 for c in calls if c["phase"]=="retry")
    assert not failure_store.RetryFailures(lib._failure_file()).rows
    assert batch["status"] in {"done","completed_with_failures"},batch.get("shared_error")
    final=lib.list_failures(limit=200)["items"]
    expected_chunks={(c["book_id"],ch,k) for c in contexts for ch,k in c["tasks"]}
    published_set={(book,0,k) for book,k in published}
    failed_set={(row["book_id"],row["chapter"],row["chunk"]) for row in final}
    assert expected_chunks-published_set==failed_set,(expected_chunks-published_set,failed_set)
    assert len(published)==len(published_set)
    # A unique fresh passing text in each book may never be sent for tail.
    first_ok={t for phase,t,ok in quality_events if phase=="first_pass" and ok and "看见" in t}
    retried={t for c in calls if c["phase"]=="retry" for t in c["texts"]}
    assert not first_ok.intersection(retried),first_ok.intersection(retried)
    assert not list(root.rglob("*.part"))
    print("RESULT "+json.dumps(dict(status=batch["status"],wall_sec=wall,logical_sentences=sum(map(len,rows)),
       first_calls=sum(p=="first_pass" for p in stages),tail_calls=sum(p=="retry" for p in stages),
       submitted_rows=sum(len(c["texts"]) for c in calls),retry_attempted=batch["retry_attempted"],
       retry_pending=batch["retry_pending"],final_failures=lib.list_failures()["total"],
       published_chunks=len(published),total_chunks=sum(len(c["tasks"]) for c in contexts),
       first_qc_pass=sum(p=="first_pass" and ok for p,t,ok in quality_events),
       tail_qc_pass=sum(p=="retry" and ok for p,t,ok in quality_events),
       graph_valid_frames_per_sec=stats.get("kv_valid_audio_frames",0)/wall,
       efficiency=stats.get("efficiency"),effective_batch=stats.get("effective_batch"),
       peak_reserved_mib=peak,free_mib=free//2**20,total_mib=total//2**20,
       counts=stats.get("counts"),calls=[(c["phase"],c["seed"],len(c["texts"])) for c in calls]),ensure_ascii=False),flush=True)

if __name__=="__main__":
    main()
