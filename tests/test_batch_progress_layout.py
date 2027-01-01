"""Optional real Chromium layout/interaction regression. Isolated temp data; no GPU, production API or user profile."""
import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
BROWSER = shutil.which("chromium") or shutil.which("google-chrome") or next((str(x) for x in (
    Path(os.environ.get("PROGRAMFILES",""))/"Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("PROGRAMFILES(X86)",""))/"Microsoft/Edge/Application/msedge.exe") if x.is_file()),None)
def sample(active=True,legacy=False,incomplete=False,handoff=False,qcwait=False,options=False):
    d= {"editable":False,"batches":12,"graph_batches":12,"updated":time.time(),"count":128,"batch":32,"batch_size":32,
        "graph_hits":12,"graph_metrics":True,"full_batches":11,"rtf":.031,"mean_rtf":.032,"rtf_p50":.030,"rtf_p95":.038,"rtf_samples":12,
        "effective_batch":25.4,"efficiency":.806,"counts":{"parts":260,"retried":3,"abnormal":1,"reused":140},
        "gpu":{"name":"测试 GPU","util":94,"total":16384,"used":9613,"free_mib":6771,"watts":172,"temp":62,"memory_controller_util":58,"sampled_at":time.time()},
        "stages":{"sub":.43,"talk":.40,"decode":.15},"absolute_stage_ms":{"sub":4.89,"talk":3.21,"decode":1.87},
        "absolute_stage_coverage":{"samples":48,"frames":480,"ratio":.1,"batches":10},"kv_tier_frames":{"256":320,"512":128,"768":32},
        "flags":{"graph_metrics":True,"continuous":True},"lifecycle":{"active_scopes":1,"resident_backends":["qwen3tts"],"loaded":{"base":True}},
        "pipeline":{"active":active,"queue_peak":8,"queue_capacity":32,"current_queue_depth":0,"window_events":12,"parallel":True,
            "phases":{"producer":{"phase":"engine_qc","elapsed_ms":4300},"writer":{"phase":"waiting_queue","elapsed_ms":1200}},
            "checkpoint":{"inflight_tasks":62,"task_limit":64,"inflight_parts":64,"part_limit":64,
                "inflight_pcm_bytes":round(9.56*1048576),"pcm_byte_limit":32*1048576,"encoder_workers":2,
                "produced_parts":7920,"committed_parts":7858,"uncommitted_parts":62,"durable_not_consumed_parts":2,
                "peak_parts":64,"peak_tasks":64,"peak_pcm_bytes":10737418,"producer_wait_ms":109071.5,"failed_tasks":0,
                "produced_parts_per_sec":19.7,"committed_parts_per_sec":19.7,"qc_generated_parts_per_sec":18.9,"window_sec":10},
            "stages":{k:{"calls":i+1,"elapsed_ms":(i+1)*14.8,"bytes":(i+1)*3791,"items":i*3+5} for i,k in enumerate(
                ["frontend","scan","history_lookup","pool_lookup","producer_blocked","writer_busy","checkpoint_encode","checkpoint_verify","checkpoint_tx","checkpoint_reuse","checkpoint_enqueue_wait","save_chunk","assemble","pool_prepare","legacy_encode","manifest_publish","writer_drain"])}}}
    if not legacy:
        producer=d['pipeline']['phases']['producer']
        producer['phase']='quality_delivery' if handoff else 'engine_infer'
        producer['elapsed_ms']=1300 if handoff else 4300
        if handoff:d['gpu']['util']=5
        mb=lambda x:round(x*1048576)
        d['pipeline']['engine_detail']={"available":True,"source":"host_exclusive_wall",
            "current":{"id":6,"rows":128,"phase":"codec_decode","phase_ms":415,"elapsed_ms":2500,"gap_ms":43},
            "last":{"id":5,"rows":128,"elapsed_ms":5000,"gap_ms":120,"status":"ok",
                "stages":{"tokenize_h2d":{"calls":1,"elapsed_ms":90},"autoregression":{"calls":2,"elapsed_ms":3000},"codec_decode":{"calls":1,"elapsed_ms":1500}},
                "codec":{"group_sizes":{"1":3,"8":2},"groups":5,"items":19,"valid_frames":900,"padded_frames":1000,"max_batch":8,
                    "d2h_copies":5,"d2h_bytes":1048576,"model_host_ms":1240,"tokenizer_wall_ms":1490,"cuda_ms":255,"cuda_samples":2,"cuda_expected":5},
                "counters":{"actual_cuda_cache_releases":1}},
            "completed":5,"totals":{"autoregression":{"calls":10,"elapsed_ms":15000},"graph_setup":{"calls":5,"elapsed_ms":500}},
            "recent":[{"id":4,"rows":128,"elapsed_ms":5100,"status":"ok","gap_ms":None},{"id":5,"rows":128,"elapsed_ms":5000,"status":"ok","gap_ms":120}]}
        d['pipeline']['elapsed_ms']=10000
        d['pipeline']['phases']['qc']={"phase":"checkpoint_wait" if qcwait else "quality_delivery","elapsed_ms":5000 if qcwait else 800}
        if qcwait:producer.update(phase="qc_capacity_wait",elapsed_ms=1200)
        d['pipeline']['qc']={"enabled":True,"pending_windows":2,"window_limit":2,"pending_parts":256,
            "active_windows":1,"pending_pcm_bytes":mb(40),"slow_parts":2,"slow_pcm_bytes":mb(8),"pcm_byte_limit":mb(64),
            "ram_available_mib":5120,"peak_windows":2,"peak_parts":256,"peak_pcm_bytes":mb(44),
            "peak_slow_pcm_bytes":mb(9),"generation_reserved_bytes":mb(32),"peak_generation_reserved_bytes":mb(48),
            "returned_pcm_bytes":mb(12),"peak_returned_pcm_bytes":mb(20),"combined_pcm_bytes":mb(68),
            "peak_combined_pcm_bytes":mb(85),"combined_reserved_bytes":mb(100),"peak_combined_reserved_bytes":mb(128),
            "generated_rows":640,"admitted_windows":5,"admitted_parts":640,"completed_windows":3,"completed_parts":384,
            "failed_windows":0,"failed_window_rows":0,"undelivered_rows":0,"sync_fallback_windows":0,"gpu_qc_overlap_ms":2000,
            "delivery_latency_ms":4500,"delivery_max_latency_ms":2000,
            "capacity_wait_ms":99,"capacity_waits":1,"drain_wait_ms":12,"drain_waits":2,"slow_wait_ms":3,"slow_waits":1}

        new_stages={
            'engine_infer':{'calls':18,'elapsed_ms':164000,'items':2200},
            'quality_check':{'calls':18,'elapsed_ms':28400,'items':2196},
            'quality_delivery':{'calls':18,'elapsed_ms':31200,'items':2200},
            'retry_result_delivery':{'calls':1,'elapsed_ms':10,'items':4},
            'soft_resume_pending':{'calls':1,'elapsed_ms':0,'items':4},
            'soft_candidate_commit':{'calls':13,'elapsed_ms':0,'items':13},
            'soft_tail_attempt':{'calls':2,'elapsed_ms':1700,'items':3},
            'soft_tail_finalized':{'calls':2,'elapsed_ms':0,'items':6},
            'soft_tail_replaced':{'calls':1,'elapsed_ms':0,'items':2}}
        d['pipeline']['stages'].update(new_stages)
        d['pipeline']['window_stages']={
            'engine_infer':{'calls':2,'elapsed_ms':18100,'items':256},
            'quality_check':{'calls':2,'elapsed_ms':3100,'items':254},
            'quality_delivery':{'calls':2,'elapsed_ms':3700,'items':256}}
        q=d['pipeline']['checkpoint']
        q.update(capacity_wait_ms=100000,drain_wait_ms=9071.5,window_wait_complete=not incomplete,window_wait_ms=None if incomplete else 2250,
                 window_wait_ratio=None if incomplete else .225,
                 codec_batch_leader_limit=8,staged_leaders=3,ram_available_mib=3800,
                 configured_pcm_byte_limit=64*1048576)
        d['pipeline']['stages'].update(
            checkpoint_encode={"calls":32,"items":32,"elapsed_ms":340.1,"bytes":129480},
            checkpoint_verify={"calls":32,"items":32,"elapsed_ms":115.0,"bytes":0},
            checkpoint_tx={"calls":56,"items":56,"elapsed_ms":101.5,"bytes":0},
            checkpoint_codec_batch_encode={"calls":5,"items":32,"elapsed_ms":172.4,"bytes":0},
            checkpoint_codec_batch_verify={"calls":5,"items":32,"elapsed_ms":100.6,"bytes":0},
            checkpoint_tx_batch={"calls":7,"items":56,"elapsed_ms":82.5,"bytes":0},
            checkpoint_codec_batch_fallback={"calls":2,"items":2,"elapsed_ms":12.1,"bytes":0},
            checkpoint_tx_batch_fallback={"calls":1,"items":1,"elapsed_ms":3.5,"bytes":0},
            checkpoint_drain_wait={"calls":3,"items":0,"elapsed_ms":9071.5,"bytes":0})
    if options:
        d['editable']=True
        d['flags'].update({"continuous":True,"duration_sort":False,"incremental_penalty":True,
                           "adaptive_eos":True,"short_kv":True,"full_sub":True,
                           "real_eos":True,"graph_metrics":True,"codec_trim":None})
    return d
def fixtures(path,case):
    b={"book_id":"layout-demo","name":"测试书 · 星河漫游","ready":True,"complete":True,"status":"running","chapters":[0],
       "pending_chars":5000,"done_chars":3120,"percent":62.4}
    if path.endswith("/performance"):
        if case=="idle":return {}
        d=sample(legacy=case=="legacy",incomplete=case=="partial",handoff=case=="handoff",qcwait=case=="qcwait",options=case in ("options","flag_guard"))
        if case in ("options","flag_guard"):
            d["editable"]=True;d["editable_reason"]=None;d["pipeline"]["active"]=False;d["lifecycle"]["active_scopes"]=0
        if case.startswith("live_internal"):
            events=10 if case.endswith("progress") else 3
            codec=dict(group_sizes={2:1},groups=1,items=2,max_batch=2,frame_budget=1200,valid_frames=120,
                       padded_frames=150,d2h_bytes=4096,d2h_copies=1,model_host_ms=15,tokenizer_wall_ms=20,
                       cuda_ms=6,cuda_samples=1,cuda_expected=1)
            total={k:(v if k in ("max_batch","frame_budget") else v*events) for k,v in codec.items() if k!="group_sizes"}
            total["group_sizes"]={2:events}
            stages={"tokenize_h2d":{"calls":1,"elapsed_ms":90},"autoregression":{"calls":events,"elapsed_ms":events*200},
                    "codec_decode":{"calls":events,"elapsed_ms":events*20}}
            decode_recent=[dict(id=i,call_id=1,at_ms=300*i,codec=codec) for i in range(max(1,events-7),events+1)]
            d["pipeline"]["engine_detail"]=dict(available=True,source="host_exclusive_wall",stage_totals_scope="completed_intervals_including_current",
                codec_scope="completed_decode_deliveries",current=dict(id=1,rows=512,phase="autoregression",phase_ms=125,elapsed_ms=events*300+125,
                gap_ms=None,stages=stages,codec=total,counters={"actual_cuda_cache_releases":1}),last=None,completed=0,
                recent=[],totals=stages,unreturned=None,codec_recent=decode_recent,codec_completed=events,codec_last=decode_recent[-1],codec_totals=total)
        return d
    if path.endswith("/pool/stats/summary"):
        if case=="idle":return {"enabled":True,"available":False,"sampled_at":None,"age_sec":None,"stale":True,"refreshing":True,"refresh_failed":False}
        return {"enabled":True,"storage_mode":"per-segment","available":True,"sampled_at":time.time()-2,"age_sec":2,
                "stale":False,"refreshing":False,"refresh_failed":False,"assets":42,"references":67,"packs":2,
                "bytes":1048576,"db_physical_bytes":4*1048576,"pending_chunks":5,"pending_refs":20,"pending_soft_refs":7}
    if path.endswith("/jobs/active"):
        if case=="idle":return {}
        batch={"id":"sample","status":"done" if case in ("options","flag_guard") else "running" if case!="failed" else "completed_with_failures","items":[b],"voice_id":"demo",
            "current":{"book_name":b["name"],"title":"第七章","chunk":2},"task_chars_total":5000,"task_chars_done":3120,
            "task_sentences_total":160,"task_sentences_done":98,"rtf_audio_ms":3000000,"rtf_synth_ms":96510,"rtf":.03217,"elapsed_sec":136,
            "eta_sec":82,"failure_count":1 if case=="failed" else 0,"qc_failures":3,"retry_phase":"first_pass"}
        if case!="legacy":
            batch.update(sense_retries=2,qc_retries=4,sense_after=True,pronounce_count=9,sense_failures=5)
            batch.update(retry_pending=1,retry_attempted=0,retry_soft_pending=7 if case!="failed" else 0,
                         retry_soft_attempted=3,retry_soft_finalized=2 if case!="failed" else 7)
        b["status"]=batch["status"];return {"batch":batch}
    if path.endswith("/books"):return {"books":[b]}
    if path.endswith("/chapters"):
        status=fixtures(path.rsplit("/",1)[0]+"/status",case)
        return {"book_id":status["book_id"],"directory_only":True,"chapters":[{k:r[k] for k in ("index","title","chars","sentences")} for r in status["chapters"]]}
    if path.endswith("/status"):
        status={"book_id":b["book_id"],"voice_id":"demo","variant_id":"demo-s0100","speed":1.0,
            "coverage_variant_id":"demo-s0100","coverage_profile":"",
            "chapters":[
              {"index":0,"title":"第七章","chars":5000,"sentences":160,"done_chars":0,"done_sentences":0,
               "chunks_done":0,"chunks_total":20,"ready":False,"coverage_known":True,"coverage_chars":730,
               "coverage_sentences":20,"checkpoint_chars":730,"checkpoint_parts":23},
              {"index":1,"title":"第八章","chars":100,"sentences":4,"done_chars":0,"done_sentences":0,
               "chunks_done":0,"chunks_total":1,"ready":False,"coverage_known":True,"coverage_chars":100,
               "coverage_sentences":4,"checkpoint_chars":100,"checkpoint_parts":4},
              {"index":2,"title":"第九章","chars":80,"sentences":3,"done_chars":0,"done_sentences":0,
               "chunks_done":0,"chunks_total":1,"ready":False,"coverage_known":True,"coverage_chars":80,
               "coverage_sentences":3,"checkpoint_chars":80,"checkpoint_parts":3}]}
        if case!="legacy":
            status["chapters"][0].update(checkpoint_soft_parts=2,checkpoint_soft_chars=60)
            status["chapters"][1].update(checkpoint_soft_parts=0,checkpoint_soft_chars=0)
            status["chapters"][2].update(checkpoint_soft_parts=3,checkpoint_soft_chars=80)
        return status

    if path.endswith("/voices"):return {"voices":[{"voice_id":"demo","name":"测试音色","status":"active"}]}
    if path.endswith("/failures"):return {"total":1,"items":[{"id":"f1","book_id":b["book_id"],"book_name":b["name"],"chapter":0,"chapter_title":"第七章","sentence_index":3,"raw_text":"测试句子","reason":"duration_too_long","status":"unresolved"}]}
    if path.endswith("/quality-issues"):
        base=dict(book_id=b["book_id"],book_name=b["name"],chapter=0,chapter_title="第七章",sentence_index=3,raw_text="测试句子")
        return {"total":3,"counts":{"hard_pending":1,"slow_pending":1,"terminal":1,"manual_approved":0},"actions":{"retry":True,"delete":True,"sync":True,"regenerate":True},
                "items":[dict(base,id="hard-test",kind="hard_pending",label="硬质检不合格",status="pending_retry",actionable=False,audio_available=False,audio_note="未返回有效PCM，无法试听",approve_available=False,approve_reason="没有可人工认可的音频"),
                         dict(base,id="soft-test",kind="slow_pending",label="语速不合格",status="pending_selection",actionable=False,audio_available=True,
                              raw_text="实际问题片段，后半句尚未合成。",part_text="实际问题片段，",part_index=0,part_count=2,part_text_verified=True,preview_scope="part",
                              reason="speech_too_slow",message="候选 0.440 秒/字；实际择优通过阈值 ≤ 0.400 秒/字，超出 0.040 秒/字（10.0%）。",
                              detail={"best_rate":.44},approve_available=True,approve_token="a"*64,approve_reason="保留当前候选"),
                         dict(base,id="f1",kind="terminal",label="最终质检失败",status="unresolved",actionable=True,audio_available=True,
                              part_text="测试句子",part_index=0,part_count=1,part_text_verified=True,preview_scope="sentence")]}
    return {}
class CDP:
    def __init__(self,ws):self.ws=ws;self.seq=0;self.errors=[]
    def call(self,method,**params):
        self.seq+=1;seq=self.seq;self.ws.send(json.dumps({"id":seq,"method":method,"params":params}))
        while True:
            m=json.loads(self.ws.recv(timeout=12))
            if m.get("method")=="Runtime.exceptionThrown":self.errors.append(m["params"]["exceptionDetails"])
            if m.get("id")==seq:
                if "error" in m:raise AssertionError(m["error"])
                return m.get("result",{})
    def js(self,expr):
        v=self.call("Runtime.evaluate",expression=expr,returnByValue=True,awaitPromise=True)
        if "exceptionDetails" in v:raise AssertionError(v["exceptionDetails"])
        return v["result"].get("value")
    def until(self,expr):
        stop=time.monotonic()+15
        while time.monotonic()<stop:
            if self.js(expr):return
            time.sleep(.06)
        raise AssertionError("timed out: "+expr)
    def shot(self,path):path.write_bytes(base64.b64decode(self.call("Page.captureScreenshot",format="png")["data"]))
@unittest.skipUnless(BROWSER,"Chromium not installed")
class BatchProgressBrowserTest(unittest.TestCase):
    def test_layout(self):
        # Separate interpreter: don't bind other tests' singleton model paths to this temporary fixture.
        r=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--isolated"],encoding="utf8",errors="replace",capture_output=True,timeout=110)
        if r.returncode==77:self.skipTest(r.stdout.strip())
        self.assertEqual(r.returncode,0,r.stdout+"\n"+r.stderr)
def exercise():
    try:
        import uvicorn
        from websockets.sync.client import connect
        from starlette.responses import JSONResponse,Response
    except ImportError as exc:
        print(str(exc));return 77
    with tempfile.TemporaryDirectory(prefix="batch-ui-test-") as work:
        work=Path(work)
        for key in ("DATA_DIR","CACHE_DIR","TMP","BACKUPS","EXPORTS"):os.environ["NOVEL_TTS_"+key]=str(work/key.lower())
        os.environ.update(NOVEL_TTS_HOME=str(ROOT/"synthesis"),NOVEL_TTS_PRELOAD="none",NOVEL_TTS_ENGINE="mock",EBOOK_DATA_DIR=str(work/"books"))
        sys.path.insert(0,str(ROOT/"synthesis/src"));from novel_tts.api.app import app
        state={"case":"idle","flag_overrides":{},"bump":0,"flag_phase":"idle"};calls=[];posted_flags=[];status_queries=[]
        approval_id="approved-"+"b"*64;approval_post=[];regenerate_post=[]
        async def isolated(scope,receive,send):
            path=scope["path"]
            if path.startswith(("/tts/static/","/static/")) or path in ("/tts/batch","/favicon.ico"):
                return await app(scope,receive,send)
            if scope["method"]=="POST" and path.endswith("/quality-issues/soft-test/approve"):
                raw=b""
                while True:
                    m=await receive();raw+=m.get("body",b"")
                    if not m.get("more_body"):break
                body=json.loads(raw);assert body=={"token":"a"*64}
                calls.append(path);approval_post.append(body)
                if state.pop("approve_conflict_once",False):
                    state["approval_claimed"]=True
                    return await JSONResponse({"detail":"候选已经开始自动处理，请稍后刷新"},status_code=409)(scope,receive,send)
                state["manual_approved"]=True
                return await JSONResponse({"approved":True,"message":"本句已手工标记合格并持久保存"})(scope,receive,send)
            if scope["method"]=="POST" and path.endswith("/quality-issues/regenerate"):
                raw=b""
                while True:
                    m=await receive();raw+=m.get("body",b"")
                    if not m.get("more_body"):break
                body=json.loads(raw);regenerate_post.append(body)
                assert body=={"items":[{"id":approval_id,"token":"c"*64}]},body
                assert state["regenerate_status"] not in ("queued","running")
                state["regenerate_status"]="queued"
                return await JSONResponse({"queued_count":1,"message":"已安排在任务尾部"})(scope,receive,send)
            if scope["method"]=="POST" and state["case"]=="flag_guard" and path.endswith("/batch/job"):
                state["flag_phase"]="running"
                await asyncio.sleep(1.5)
                return await JSONResponse(fixtures("/jobs/active","running")["batch"])(scope,receive,send)
            if scope["method"]=="POST" and state["case"]=="flag_guard" and path.endswith("/batch/job/stop"):
                state["flag_phase"]="stopping"
                await asyncio.sleep(.35)
                batch=fixtures("/jobs/active","running")["batch"];batch["stop_requested"]=True
                return await JSONResponse({"batch":batch})(scope,receive,send)
            if scope["method"]=="POST":
                assert state["case"] in ("options","flag_guard") and path.endswith("/system/performance"),(scope["method"],path)
                raw=b""
                while True:
                    m=await receive();raw+=m.get("body",b"")
                    if not m.get("more_body"):break
                request=json.loads(raw);posted_flags.append(request)
                if state["case"]=="flag_guard":
                    if state["flag_phase"]!="idle" or state.get("force_flag_conflict"):
                        state["flag_phase"]="draining"
                        return await JSONResponse({"detail":"任务停止收尾中，结束后可修改"},status_code=409)(scope,receive,send)
                    await asyncio.sleep(.35)
                if state["case"]=="options" and request["key"]=="duration_sort":
                    return await JSONResponse({"detail":"模拟拒绝"},status_code=400)(scope,receive,send)
                state["flag_overrides"][request["key"]]=request["value"]
                flags=sample(options=True)["flags"]
                flags.update(state["flag_overrides"])
                return await JSONResponse(flags)(scope,receive,send)
            assert scope["method"]=="GET",scope["method"]
            calls.append(path)
            if path.endswith("/quality-issues/soft-test/reference"):
                second=bool(scope["query_string"])
                return await JSONResponse(dict(id=("2" if second else "1")*32,book_name="测试书",
                    raw_text="这是一句随机抽取的真实合格测试句二。" if second else "这是一句随机抽取的真实合格测试句一。",
                    spoken_units=18,duration_sec=4.5,sec_per_char=.25,same_book=True,exact_config=True,
                    audio_url="/api/v1/reader/batch/quality-references/"+("2" if second else "1")*32+"/audio"))(scope,receive,send)
            if any(path.endswith("/quality-issues/"+id+"/audio") for id in ("soft-test","f1","hard-test",approval_id)) or "/quality-references/" in path:
                # Existing synthetic silent WAV fixture; browser is muted and
                # this path is reachable only after clicking the audition.
                import io,wave
                data=io.BytesIO()
                with wave.open(data,"wb") as wav:
                    wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(24000);wav.writeframes(b"\0"*4800)
                return await Response(data.getvalue(),media_type="audio/wav",headers={"Cache-Control":"no-store"})(scope,receive,send)
            if path.endswith("/pool/stats/summary") and state["case"]=="legacy":
                return await JSONResponse({"detail":"Not Found"},status_code=404)(scope,receive,send)
            data=fixtures(path,state["case"])
            if state["case"]=="flag_guard":
                phase=state["flag_phase"]
                if path.endswith("/jobs/active"):
                    if state.get("hold_initial_jobs"):await asyncio.sleep(.8)
                    if phase in ("running","stopping"):
                        data=fixtures(path,"running")
                        if phase=="stopping":data["batch"]["stop_requested"]=True
                    else:
                        data=fixtures(path,"options")
                        if phase=="draining":data["batch"]["status"]="stopped"
                if path.endswith("/system/performance"):
                    data=fixtures(path,"flag_guard")
                    data["editable"]=phase=="idle"
                    data["editable_reason"]=None if phase=="idle" else "任务停止收尾中，结束后可修改" if phase in ("draining","stopping") else "任务运行中，结束后可修改"
                    data["flags"].update(state["flag_overrides"])
                    legacy=state.get("legacy_permission")
                    if legacy:
                        data.pop("editable_reason",None)
                        if legacy=="missing":data.pop("editable",None)
                        elif legacy=="busy":data["editable"]=True;data["pipeline"]["active"]=True;data["lifecycle"]["active_scopes"]=1
                    if state.pop("hold_next_perf",False):
                        state["held_seen"]=True
                        await asyncio.sleep(1.0)
            if path.endswith("/quality-issues"):
                params=parse_qs(scope["query_string"].decode());filter_status=params.get("status",["active_review"])[0];filter_kind=params.get("kind",["all"])[0]
                candidate=next(r for r in data["items"] if r["id"]=="soft-test")
                if state.get("unknown_preview"):
                    unknown=next(r for r in data["items"] if r["id"]=="hard-test")
                    unknown.update(audio_available=True,part_text_verified=False,part_text=None,part_count=None,preview_scope="unknown",audio_note="诊断音频范围未核实")
                if state.get("approval_claimed"):
                    candidate.update(approve_available=False,approve_token=None,approve_reason="已接入自动重试任务，暂不能人工确认")
                if state.get("manual_approved"):
                    regen=state.setdefault("regenerate_status","idle")
                    marked=dict(candidate,id=approval_id,kind="manual_approved",status="manual_approved",label="已标记合格",
                                resolution="manual_approved",approve_available=False,approve_token=None,approve_reason="已人工确认",
                                audio_url="/api/v1/reader/batch/quality-issues/"+approval_id+"/audio",
                                regenerate_available=regen not in ("queued","running"),regenerate_status=regen,
                                regenerate_token="c"*64 if regen not in ("queued","running") else None,
                                regenerate_reason={"queued":"已预约到任务尾部","running":"已开始专项生成","failed":"新候选质检失败，保留原已认可音频","succeeded":"新语料已成功替换"}.get(regen,"允许预约"))
                    data["items"]=[marked]+[r for r in data["items"] if r["id"]!="soft-test"]
                    data["counts"].update(slow_pending=0,manual_approved=1)
                if filter_status=="unresolved":data["items"]=[r for r in data["items"] if r["status"] not in ("resolved","manual_approved")]
                elif filter_status=="manual_approved":data["items"]=[r for r in data["items"] if r["status"]=="manual_approved"]
                elif filter_status=="resolved":data["items"]=[r for r in data["items"] if r["status"] in ("resolved","manual_approved")]
                if filter_kind!="all":data["items"]=[r for r in data["items"] if r["kind"]==filter_kind]
                data["total"]=len(data["items"])
            if path.endswith("/status"):
                status_queries.append(scope["query_string"].decode())
                if state["bump"]:data["chapters"][0].update(coverage_chars=1000,coverage_sentences=28,checkpoint_chars=1000)
            if path.endswith("/system/performance") and state["case"]=="running" and state["bump"]:
                bump=state["bump"]
                data["pipeline"]["stages"]["frontend"]["elapsed_ms"]=777.7+(bump-1)*1000
                data["pipeline"]["stages"]["scan"]["elapsed_ms"]=888.8+(bump-1)*1000
                data["pipeline"]["stages"]["history_lookup"]["elapsed_ms"]=999.9+(bump-1)*1000
                data["count"]=5
                data["pipeline"]["phases"]["producer"]["elapsed_ms"]=987654
            if path.endswith("/jobs/active") and state["case"]=="running" and state["bump"]:
                data["batch"]["task_chars_done"]=4000
                data["batch"]["retry_soft_pending"]=7+state["bump"]
                data["batch"]["current"]["title"]="这是变长的章节描述"*18
            if state["case"]=="options" and path.endswith("/system/performance"):
                data["flags"].update(state["flag_overrides"])
            return await JSONResponse(data)(scope,receive,send)
        sk=socket.socket();sk.bind(("127.0.0.1",0));port=sk.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(isolated,lifespan="off",log_level="error",access_log=False))
        th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
        host="http://127.0.0.1:"+str(port)
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        profile=work/"chrome"
        proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server","--mute-audio","--autoplay-policy=no-user-gesture-required","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        ws=None;ws_context=None;cdp=None
        try:
            until=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<until:time.sleep(.05)
            p=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            page=next(v for v in json.load(opener.open("http://127.0.0.1:"+p+"/json/list",timeout=4)) if v["type"]=="page")
            ws_context=connect(page["webSocketDebuggerUrl"],proxy=None,max_size=16000000);ws=ws_context.__enter__();cdp=CDP(ws)
            cdp.call("Page.enable");cdp.call("Runtime.enable")
            def viewport(w,h):cdp.call("Emulation.setDeviceMetricsOverride",width=w,height=h,deviceScaleFactor=1,mobile=False)
            def nav(mode):
                state["case"]=mode;cdp.call("Page.navigate",url=host+"/tts/batch")
                cdp.until("document.readyState==='complete' && !!document.querySelector('#tab-write') && document.querySelector('#qcFinalCount').textContent!==''")
            def shot(name):
                out=os.environ.get("BATCH_PROGRESS_SHOTS")
                if out:cdp.shot(Path(out)/name)
            viewport(1280,960);nav("idle");cdp.until("document.querySelector('#bottleneckHints').textContent.includes('无活跃')")
            assert cdp.js("senseRetries.valueAsNumber===1 && qcRetries.valueAsNumber===3")
            cdp.until("document.querySelector('#poolSummaryStatus').textContent.includes('后台采样中')")
            assert cdp.js("document.querySelector('#poolScope').textContent.includes('独立资产 —')")
            assert cdp.js("document.querySelector('#qcAsyncContent').hidden")
            cdp.js("document.querySelector('#tab-write').click()")
            cdp.until("!!document.querySelector('#pipelineRows .table-empty')")
            nav("running");cdp.until("document.querySelector('#percent').textContent==='62.4%' && document.querySelector('#pipelineRows').rows.length===32")
            cdp.until("senseRetries.disabled && qcRetries.disabled && senseRetries.valueAsNumber===2 && qcRetries.valueAsNumber===4 && senseAfterBatch.checked")
            cdp.until("document.querySelector('#log').textContent.includes('纠音替换 9 句 · SenseVoice 不通过 5 次 · 质检失败 3 次')")
            assert cdp.js("document.querySelector('#rtfValue').textContent")== "0.0322"
            assert cdp.js("!document.querySelector('#softRetryPanel').hidden && document.querySelector('#softRetryPending').textContent==='7' && document.querySelector('#softRetryAttempted').textContent==='3' && document.querySelector('#softRetryFinalized').textContent==='2'")
            assert cdp.js("document.querySelector('#retryProgress').textContent.includes('硬失败待重试 1') && document.querySelector('#retryProgress').textContent.includes('硬失败已实际重试 0') && document.querySelector('#checkpointProgress').textContent.includes('已定稿合格语料')")
            cdp.js("document.querySelector('#softRetryPanel').scrollIntoView({block:'center'})");shot("soft-retry-desktop.png")
            assert cdp.js("document.querySelector('#taskRtfValue').textContent")== "0.0453"
            cdp.until("document.querySelector('#endToEnd').textContent.includes('0.0453')")
            cdp.js("document.querySelector('#progressCard').scrollIntoView({block:'start'});");shot("overview-desktop.png")
            perf0=calls.count("/api/v1/system/performance");ts=time.monotonic()
            for id in ("gpu","graph","quality","flags","write"):
                assert cdp.js(f"document.querySelector('#tab-{id}').click(); !document.querySelector('#pane-{id}').hidden && document.querySelectorAll('.dash-pane:not([hidden])').length===1")
            assert calls.count("/api/v1/system/performance")-perf0<=1+int((time.monotonic()-ts)/4)
            assert cdp.js("document.querySelector('#engineDetailPhase').textContent.includes('Codec 解码 · 415.0 ms') && document.querySelector('#engineDetailGap').textContent==='43.0 ms'")
            assert cdp.js("document.querySelector('#engineCurrentDetail').textContent.includes('Codec 解码') && document.querySelector('#gpuEngineDetailHint').textContent.includes('独立于GPU硬件采样')")
            assert cdp.js("document.querySelector('#engineDetailCodec').textContent.includes('padding 10.0%') && document.querySelector('#engineDetailEvent').textContent.includes('2 / 5（40.0%）')")
            cdp.js("document.querySelector('#tab-graph').click();document.querySelector('#engineDetailContent').scrollIntoView({block:'start'});")
            shot("engine-detail-desktop.png")
            cdp.js("document.querySelector('#tab-write').click()")
            assert cdp.js("document.querySelectorAll('#stageBars tr').length===6 && document.querySelectorAll('#tierRows tr').length===3")
            assert cdp.js("document.querySelector('#producerPhase').textContent.includes('引擎窗口')")
            assert cdp.js("document.querySelector('#bottleneckPhase').textContent.includes('不等于纯 GPU')")
            assert cdp.js("(()=>{let r=[...document.querySelector('#handoffWindowRows').rows].find(r=>r.cells[0].textContent.includes('PCM'));return r.cells[1].textContent==='2' && r.cells[2].textContent==='254' && r.cells[3].textContent==='3100.0 ms' && r.cells[4].textContent==='1550.0 ms'})()")
            assert cdp.js("document.querySelector('#handoffWindowScope').textContent.includes('非固定时间窗') && !document.querySelector('#handoffWindowTable').hidden")
            cdp.until("document.querySelector('#poolSummaryStatus').textContent.includes('缓存样本')")
            assert cdp.js("document.querySelector('#poolScope').textContent.includes('独立资产 42 / 引用 67') && document.querySelector('#poolPendingScope').textContent.includes('5 块')")
            assert cdp.js("document.querySelector('#poolSoftScope').textContent.includes('全库待尾部择优的持久候选位置 7') && document.querySelector('#poolSoftScope').textContent.includes('不等于本任务')")
            assert cdp.js("""(()=>{const rows=[...document.querySelector('#pipelineRows').rows],find=s=>rows.find(r=>r.cells[0].textContent.startsWith(s));
                const event=find('新持久慢速候选位置'),gpu=find('尾部换种子'),done=find('尾部择优定稿位置');
                return event.cells[2].textContent==='—'&&event.cells[3].textContent==='13'&&
                    gpu.cells[2].textContent==='1700.0 ms'&&gpu.cells[3].textContent==='3'&&done.cells[3].textContent==='6';})()""")
            assert cdp.js("!document.querySelector('#qcAsyncContent').hidden && document.querySelector('#qcWindowDepth').textContent==='2 / 2（100.0%）'")
            assert cdp.js("document.querySelector('#qcRawOccupancy').textContent==='48.00 / 64.00 MiB（75.0%）' && document.querySelector('#qcMemoryTotal').textContent==='68.00 MiB / 100.00 MiB'")
            assert cdp.js("document.querySelector('#qcOverlapValue').textContent==='2.00 s / 20.0%任务墙时' && document.querySelector('#qcWorkerPhase').textContent.includes('CPU 质检')")
            assert cdp.js("document.querySelector('#qcLiveWait').textContent.includes('未观测到主生产者') && document.querySelector('#qcCapacityMs').textContent==='99.0 ms'")
            cdp.js("document.querySelector('#qcAsyncStatus').scrollIntoView({block:'start'})");shot("async-qc-desktop.png")
            assert cdp.js("document.querySelector('#queueNow').textContent==='0 / 32（0.0%）'")
            assert cdp.js("document.querySelector('#checkpointInflight').textContent==='64 / 64（100.0%）'")
            assert cdp.js("document.querySelector('#checkpointTasks').textContent==='62 / 64（96.9%）'")
            assert cdp.js("document.querySelector('#checkpointPcm').textContent==='9.56 / 32.00 MiB（29.9%）'")
            assert cdp.js("document.querySelector('#checkpointUncommitted').textContent==='62 片' && document.querySelector('#checkpointNotConsumed').textContent==='2 片'")
            assert cdp.js("document.querySelector('#checkpointPressure').classList.contains('warn') && !document.querySelector('#checkpointPressure').classList.contains('danger')")
            assert cdp.js("document.querySelector('#checkpointWindowWait').textContent==='2.25 s / 22.5%'")
            assert cdp.js("document.querySelector('#checkpointStaged').textContent==='3 / 8'")
            assert cdp.js("document.querySelector('#checkpointRAM').textContent==='3.71 GiB'")
            assert cdp.js("document.querySelector('#checkpointPcmLimitDetail').textContent.includes('64.00 MiB') && document.querySelector('#checkpointPcmLimitDetail').textContent.includes('32.00 MiB')")
            assert cdp.js("document.querySelector('#checkpointHighWater').textContent.includes('累计容量背压 100000.0 ms') && document.querySelector('#checkpointHighWater').textContent.includes('累计冲刷/收尾等待 9071.5 ms')")
            assert cdp.js("document.querySelector('#checkpointBatchAverages').textContent.includes('压缩 6.4') && document.querySelector('#checkpointBatchAverages').textContent.includes('SQL 8.0')")
            assert cdp.js("(()=>{const r=[...document.querySelector('#pipelineRows').rows].find(r=>r.cells[0].textContent==='批量 SQL 事务（子集）');return r.cells[1].textContent==='7' && r.cells[3].textContent==='56' && r.cells[4].textContent==='8.0' && r.cells[5].textContent==='—'})()")
            cdp.js("document.querySelector('#diagnostics').scrollIntoView({block:'start'});");shot("queue-pressure-desktop.png")
            cdp.js("document.querySelector('#pipelineRows').closest('table').scrollIntoView({block:'start'});")
            expr="(()=>{const rows=document.querySelector('#pipelineRows').rows;const color=i=>getComputedStyle(rows[i].cells[0]).backgroundColor;const r=rows[1].cells[0].getBoundingClientRect();return {z:color(0)!==color(1),x:r.x+7,y:r.y+6,normal:color(1),right:getComputedStyle(rows[1].cells[1]).textAlign,hright:getComputedStyle(rows[1].closest('table').tHead.rows[0].cells[1]).textAlign,title:rows[1].title};})()"
            v=cdp.js(expr);assert v["z"] and v["right"]==v["hright"]=="right" and "累计墙时" in v["title"],v
            cdp.call("Input.dispatchMouseEvent",type="mouseMoved",x=v["x"],y=v["y"])
            assert cdp.js("(()=>{let r=document.querySelector('#pipelineRows').rows[1];return r.matches(':hover') && [...r.cells].every(c=>getComputedStyle(c).backgroundColor==='rgb(220, 238, 224)')})()")
            shot("pipeline-desktop.png")
            # Live coverage follows the matching voice/profile and partial durable assets, not only published blocks.
            cdp.until("document.querySelector('[data-chapter-pct=\"0\"]').textContent.includes('14.6%')")
            assert cdp.js("document.querySelector('[data-chapter-pct=\"1\"]').textContent.includes('100% · 待组装发布')")
            assert cdp.js("document.querySelector('[data-chapter-pct=\"0\"]').textContent.includes('待尾部择优') && document.querySelector('[data-chapter-pct=\"0\"]').title.includes('2 片 / 60 字')")
            assert cdp.js("document.querySelector('[data-chapter-pct=\"2\"]').textContent.includes('100% · 已持久 · 待尾部择优') && !document.querySelector('[data-chapter-pct=\"2\"]').textContent.includes('跳过合成')")
            assert cdp.js("document.querySelector('.chapter-book-head .hint').textContent.includes('已持久待尾部择优')")
            cdp.js("document.querySelector('#chapterList').scrollIntoView({block:'center'});");shot("soft-chapters-desktop.png")
            assert any("include_checkpoints=true" in q and "profile=" in q and "voice=demo-s0100" in q for q in status_queries),status_queries
            # True mouse down before range creation freezes *all* visual poll writes and geometry.
            cdp.js("document.querySelector('#tab-speed').click()")
            assert cdp.js("document.querySelector('#batchShape').textContent==='128' && document.querySelector('#graphBatchWidth').textContent==='32' && document.querySelector('#configuredBatchWidth').textContent==='32'")
            assert cdp.js("document.querySelector('#batchShapeDetail').textContent.includes('不是同时运行 128')")
            cdp.js("document.querySelector('#tab-write').click();document.querySelector('#pipelineRows').rows[0].scrollIntoView({block:'center'})")
            points=cdp.js("""(()=>{const rows=document.querySelector('#pipelineRows').rows;
              window.__savedRow=rows[0];window.__savedCell=rows[0].cells[2].firstChild;window.__savedBadge=document.querySelector('[data-chapter-pct="0"]');window.__savedBookRow=document.querySelector('.book-progress-row');
              function point(cell,end){const r=document.createRange();r.selectNodeContents(cell);const q=r.getBoundingClientRect();return {x:end?q.right-.1:q.left+1,y:q.y+q.height/2}}
              window.__layout=()=>[...['#progressCard','#diagnostics','#producerPhase','#pipelineRows']].map(s=>{const r=document.querySelector(s).getBoundingClientRect();return [r.x,r.y,r.width,r.height]});
              window.__beforeLayout=JSON.stringify(window.__layout());window.__textBefore=rows[2].cells[2].textContent;window.__beforePhase=document.querySelector('#phaseLine').textContent;
              return {start:point(rows[0].cells[0],false),end:point(rows[1].cells[2],true)};})()""")
            st,en=points["start"],points["end"]
            hit=cdp.js(f"(()=>{{const e=document.elementFromPoint({st['x']},{st['y']});return {{tag:e?.tagName,text:e?.textContent,select:getComputedStyle(e).userSelect}}}})()")
            assert hit["tag"]=="TD" and "清洗" in hit["text"],hit
            cdp.js("window.__dragEvents=[];for(const type of ['mousedown','mousemove','mouseup','selectstart','selectionchange'])document.addEventListener(type,e=>{if(window.__dragEvents.length<100)window.__dragEvents.push([type,e.buttons,e.target?.tagName,getSelection().toString().slice(0,40),e.defaultPrevented])},true)")
            cdp.call("Input.dispatchMouseEvent",type="mouseMoved",x=st["x"],y=st["y"])
            cdp.call("Input.dispatchMouseEvent",type="mousePressed",button="left",buttons=1,clickCount=1,x=st["x"],y=st["y"])
            assert cdp.js("window.BatchStableDOM.locked() && getSelection().isCollapsed")
            old_calls=calls.count("/api/v1/system/performance");state["bump"]=1
            deadline=time.monotonic()+9
            while calls.count("/api/v1/system/performance")<=old_calls and time.monotonic()<deadline:time.sleep(.1)
            assert calls.count("/api/v1/system/performance")>old_calls
            time.sleep(.2)
            assert cdp.js("JSON.stringify(window.__layout())===window.__beforeLayout && document.querySelector('#pipelineRows').rows[2].cells[2].textContent===window.__textBefore && document.querySelector('#phaseLine').textContent===window.__beforePhase && document.querySelector('#softRetryPending').textContent==='7'")
            for i in range(1,13):
                j=i/12
                cdp.call("Input.dispatchMouseEvent",type="mouseMoved",button="left",buttons=1,x=st["x"]+(en["x"]-st["x"])*j,y=st["y"]+(en["y"]-st["y"])*j)
                time.sleep(.02)
            cdp.call("Input.dispatchMouseEvent",type="mouseReleased",button="left",buttons=0,clickCount=1,x=en["x"],y=en["y"])
            selected=cdp.js("getSelection().toString()")
            assert "清洗 / 分句" in selected and "断点索引扫描" in selected,(selected,points,hit,cdp.js("window.__dragEvents"))
            assert cdp.js("window.BatchStableDOM.locked() && !getSelection().isCollapsed")
            old_calls=calls.count("/api/v1/system/performance");state["bump"]=2
            deadline=time.monotonic()+9
            while calls.count("/api/v1/system/performance")<=old_calls and time.monotonic()<deadline:time.sleep(.1)
            assert calls.count("/api/v1/system/performance")>old_calls
            time.sleep(.2)
            assert cdp.js("JSON.stringify(window.__layout())===window.__beforeLayout")
            assert cdp.js("getSelection().toString()")==selected
            assert cdp.js("document.querySelector('#pipelineRows').rows[0]===window.__savedRow && document.querySelector('#pipelineRows').rows[0].cells[2].firstChild===window.__savedCell")
            # Intercept real copy, preserving user's system clipboard.
            cdp.call("Page.bringToFront")
            cdp.js("document.addEventListener('copy',event=>{window.__copied=getSelection().toString();event.preventDefault()},{once:true})")
            cdp.call("Input.dispatchKeyEvent",type="rawKeyDown",key="c",code="KeyC",windowsVirtualKeyCode=67,nativeVirtualKeyCode=67,modifiers=2)
            cdp.call("Input.dispatchKeyEvent",type="keyUp",key="c",code="KeyC",windowsVirtualKeyCode=67,modifiers=2)
            cdp.until("typeof window.__copied==='string'")
            assert cdp.js("window.__copied")==selected
            assert cdp.js("window.BatchStableDOM.locked()")
            cdp.js("getSelection().removeAllRanges()")
            cdp.until("!window.BatchStableDOM.locked() && document.querySelector('#pipelineRows').rows[0].cells[2].textContent==='1777.7 ms' && document.querySelector('#pipelineRows').rows[1].cells[2].textContent==='1888.8 ms'")
            assert cdp.js("document.querySelector('#pipelineRows').rows[2].cells[2].textContent==='1999.9 ms' && document.querySelector('#batchShape').textContent==='5' && document.querySelector('#graphBatchWidth').textContent==='32' && document.querySelector('#batchShapeDetail').textContent.includes('尾窗') && document.querySelector('#softRetryPending').textContent==='9'")
            # Manual freeze differs from selection, remains across view-tab navigation; explicit resume coalesces.
            cdp.js("document.querySelector('#dashCopyBtn').click()")
            assert cdp.js("window.BatchStableDOM.locked() && document.querySelector('#dashCopyBtn').getAttribute('aria-pressed')==='true'")
            cdp.js("document.querySelector('#tab-gpu').click()")
            assert cdp.js("window.BatchStableDOM.locked() && !document.querySelector('#pane-gpu').hidden")
            old_calls=calls.count("/api/v1/system/performance");state["bump"]=3
            deadline=time.monotonic()+9
            while calls.count("/api/v1/system/performance")<=old_calls and time.monotonic()<deadline:time.sleep(.1)
            assert calls.count("/api/v1/system/performance")>old_calls
            assert cdp.js("document.querySelector('#pipelineRows').rows[0].cells[2].textContent==='1777.7 ms'")
            cdp.js("document.querySelector('#tab-write').click();document.querySelector('#dashCopyBtn').click()")
            cdp.until("!window.BatchStableDOM.locked() && document.querySelector('#pipelineRows').rows[0].cells[2].textContent==='2777.7 ms'")
            # Cancellation / lost pointer must release even with no selection.
            cancelpoint=cdp.js("""(()=>{const cell=document.querySelector('#pipelineRows').rows[0].cells[0];cell.scrollIntoView({block:'center'});
              const r=cell.getBoundingClientRect();document.addEventListener('pointerdown',e=>window.__pid=e.pointerId,{once:true,capture:true});
              return {x:r.x+15,y:r.y+r.height/2};})()""")
            cdp.call("Input.dispatchMouseEvent",type="mousePressed",button="left",buttons=1,clickCount=1,x=cancelpoint["x"],y=cancelpoint["y"])
            assert cdp.js("window.BatchStableDOM.locked()")
            cdp.js("document.dispatchEvent(new PointerEvent('pointercancel',{pointerId:window.__pid,bubbles:true}))")
            cdp.call("Input.dispatchMouseEvent",type="mouseReleased",button="left",buttons=0,clickCount=1,x=cancelpoint["x"],y=cancelpoint["y"])
            cdp.until("!window.BatchStableDOM.locked()")
            # An actual action control click releases manual copy protection before the click handler.
            cdp.js("document.querySelector('#dashCopyBtn').click();document.querySelector('#stopBtn').scrollIntoView({block:'center'})")
            assert cdp.js("window.BatchStableDOM.locked()")
            # Intercept this fixture click only; no user task action nor actual stop request is dispatched.
            cdp.js("document.querySelector('#stopBtn').addEventListener('click',e=>{window.__stopUnlocked=!window.BatchStableDOM.locked();e.stopImmediatePropagation();e.preventDefault()},{once:true,capture:true})")
            stoppt=cdp.js("(()=>{const r=document.querySelector('#stopBtn').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()")
            cdp.call("Input.dispatchMouseEvent",type="mousePressed",button="left",buttons=1,clickCount=1,x=stoppt["x"],y=stoppt["y"])
            cdp.call("Input.dispatchMouseEvent",type="mouseReleased",button="left",buttons=0,clickCount=1,x=stoppt["x"],y=stoppt["y"])
            assert cdp.js("window.__stopUnlocked===true")
            # The stable topology path also defers re-order/add/remove while selected, then applies without replacing retained rows.
            assert cdp.js("""(()=>{const test=document.createElement('table'),body=document.createElement('tbody');test.append(body);document.body.append(test);
              const patch=rows=>window.BatchStableDOM.tableRows(body,rows);
              patch([{key:'a',values:['A old']},{key:'b',values:['B old']}]);
              const a=body.rows[0],b=body.rows[1],r=document.createRange();r.selectNodeContents(a.cells[0]);
              const sel=getSelection();sel.removeAllRanges();sel.addRange(r);
              patch([{key:'b',values:['B new']},{key:'c',values:['C']},{key:'a',values:['A new']}]);
              window.__stableTest={test,body,a,b,patch};
              return body.rows.length===2&&body.rows[0]===a&&sel.toString()==='A old'&&b.cells[0].textContent==='B new';})()""")
            cdp.js("getSelection().removeAllRanges()")
            cdp.until("window.__stableTest.body.rows.length===3")
            assert cdp.js("(()=>{const {body,a,b,patch}=window.__stableTest;const valid=body.rows[0]===b&&body.rows[2]===a&&a.cells[0].textContent==='A new';patch([{key:'a',values:['A latest']}]);return valid&&body.rows.length===1&&body.rows[0]===a})()")
            cdp.js("window.__stableTest.test.remove()")
            # Status polling is rate-limited to 10s; persistent coverage updates its exact existing badge node.
            cdp.until("document.querySelector('[data-chapter-pct=\"0\"]').textContent.includes('20%')")
            assert cdp.js("document.querySelector('[data-chapter-pct=\"0\"]')===window.__savedBadge && document.querySelector('.book-progress-row')===window.__savedBookRow")
            cdp.js("document.querySelector('#tab-write').focus()");cdp.call("Input.dispatchKeyEvent",type="keyDown",key="ArrowRight");cdp.call("Input.dispatchKeyEvent",type="keyUp",key="ArrowRight")
            assert cdp.js("document.activeElement.id==='tab-quality' && !document.querySelector('#pane-quality').hidden")
            viewport(390,844);cdp.js("document.querySelector('#tab-write').click();document.querySelector('#progressCard').scrollIntoView();")
            assert cdp.js("document.querySelector('#progressCard').getBoundingClientRect().right<=innerWidth && document.querySelector('#progressCard').scrollWidth<=document.querySelector('#progressCard').clientWidth+1")
            shot("overview-mobile.png");cdp.js("document.querySelector('#softRetryPanel').scrollIntoView({block:'center'})")
            assert cdp.js("document.querySelector('#softRetryPanel').scrollWidth<=document.querySelector('#softRetryPanel').clientWidth+1")
            shot("soft-retry-mobile.png");cdp.js("document.querySelector('#checkpointPressure').scrollIntoView({block:'center'})")
            shot("queue-pressure-mobile.png");cdp.js("document.querySelector('#pipelineRows').closest('table').scrollIntoView({block:'start'})")
            assert cdp.js("(()=>{let e=document.querySelector('#pipelineRows').closest('.dash-table-wrap');e.scrollLeft=90;return e.scrollLeft>0 && e.scrollWidth>e.clientWidth})()")
            shot("pipeline-mobile.png")
            state["bump"]=0;viewport(1280,960);nav("handoff");cdp.until("document.querySelector('#producerPhase').textContent.includes('CPU 质检')")
            cdp.js("document.querySelector('#tab-write').click();document.querySelector('#diagnostics').scrollIntoView({block:'start'});")
            assert cdp.js("document.querySelector('#bottleneckPhase').textContent.includes('引擎窗口已经返回') && document.querySelector('#gpuUtil').textContent==='5%'")
            shot("cpu-handoff-desktop.png");viewport(390,844)
            nav("qcwait");cdp.until("document.querySelector('#qcLiveWait').textContent.includes('容量 / 内存准入 1.2 s')")
            assert cdp.js("document.querySelector('#qcWorkerPhase').textContent.includes('句级容量准入等待') && document.querySelector('#checkpointPressure').textContent.includes('不能直接认定 GPU')")
            assert cdp.js("document.querySelector('#qcLiveWait').classList.contains('warn')")
            nav("legacy");cdp.until("document.querySelector('#checkpointWindowWaitDetail').textContent.includes('未提供')")
            cdp.js("document.querySelector('#tab-write').click()")
            assert cdp.js("document.querySelector('#checkpointWindowWait').textContent==='—' && document.querySelector('#checkpointStaged').textContent==='— / —' && document.querySelector('#checkpointRAM').textContent==='—'")
            cdp.until("document.querySelector('#poolSummaryStatus').textContent.includes('未提供轻量摘要接口')")
            assert cdp.js("document.querySelector('#poolScope').textContent.includes('独立资产 —') && document.querySelector('#qcAsyncContent').hidden")
            assert cdp.js("document.querySelector('#engineDetailContent').hidden && document.querySelector('#engineDetailState').textContent.includes('旧版本')")
            assert cdp.js("document.querySelector('#producerPhase').textContent.includes('旧口径') && document.querySelector('#handoffWindowTable').hidden")
            assert cdp.js("document.querySelector('#bottleneckPhase').textContent.includes('不能判断')")
            assert cdp.js("document.querySelector('#checkpointBatchAverages').textContent.includes('暂无批处理')")
            assert cdp.js("document.querySelector('#softRetryPanel').hidden && document.querySelector('#poolSoftScope').textContent.includes('候选位置 —') && !document.querySelector('#pipelineRows').textContent.includes('尾部换种子')")
            assert cdp.js("!document.querySelector('[data-chapter-pct=\"0\"]').textContent.includes('待尾部择优')")
            nav("partial");cdp.until("document.querySelector('#checkpointWindowWaitDetail').textContent.includes('不完整')")
            assert cdp.js("document.querySelector('#checkpointWindowWait').textContent==='—'")
            nav("failed");cdp.until("document.querySelector('#phaseLine').classList.contains('danger') && document.querySelector('#qcFinalCount').textContent==='1'")
            assert cdp.js("document.querySelector('#softRetryPending').textContent==='0' && document.querySelector('#softRetryFinalized').textContent==='7' && document.querySelector('#qcFinalCount').textContent==='1'")
            cdp.js("document.querySelector('#qcFailurePanel').open=true;");cdp.until("document.querySelectorAll('#qcFailureRows .qc-record').length===3")
            assert not any("/quality-issues/" in path and path.endswith("/audio") for path in calls)
            assert cdp.js("document.querySelector('[data-failure-id=hard-test] input').disabled && document.querySelector('[data-failure-id=soft-test] input').disabled && !document.querySelector('[data-failure-id=f1] input').disabled")
            assert cdp.js("document.querySelector('[data-failure-id=soft-test] .qc-kind-badge').textContent==='语速不合格' && document.querySelector('#qcFailurePanel>summary').textContent.includes('质检不合格清单')")
            assert cdp.js("(()=>{const r=document.querySelector('[data-failure-id=soft-test]');return r.querySelector('.qc-part-text').textContent==='实际问题片段，'&&r.querySelector('.qc-part-label').textContent.includes('片段 1/2')&&!r.querySelector('.qc-original-context').hidden&&r.querySelector('.qc-original-context p').textContent==='实际问题片段，后半句尚未合成。'&&r.querySelector('.qc-record-actions button').textContent==='试听片段 1/2'})()")
            cdp.js("document.querySelector('[data-failure-id=soft-test] .qc-original-context summary').click()")
            assert cdp.js("document.querySelector('[data-failure-id=soft-test] .qc-original-context').open")
            assert cdp.js("document.querySelector('[data-failure-id=hard-test] .qc-part-label').textContent.includes('音频范围未核实') && document.querySelector('[data-failure-id=f1] .qc-original-context').hidden && document.querySelector('[data-failure-id=f1] .qc-record-actions button').textContent==='试听'")
            assert cdp.js("document.querySelector('[data-failure-id=soft-test]').textContent.includes('0.440 秒/字') && document.querySelector('[data-failure-id=soft-test]').textContent.includes('0.400 秒/字') && document.querySelector('[data-failure-id=soft-test]').textContent.includes('10.0%') && document.querySelector('[data-failure-id=hard-test]').textContent.includes('未返回有效PCM')")
            point=cdp.js("(()=>{document.querySelector('#qcPreviewAudio').muted=true;const b=document.querySelector('[data-failure-id=soft-test] .qc-record-actions button');b.scrollIntoView({block:'center'});const r=b.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()")
            cdp.call("Input.dispatchMouseEvent",type="mousePressed",x=point["x"],y=point["y"],button="left",clickCount=1)
            cdp.call("Input.dispatchMouseEvent",type="mouseReleased",x=point["x"],y=point["y"],button="left",clickCount=1)
            cdp.until("!document.querySelector('#qcPreviewPanel').hidden && document.querySelector('#qcPreviewAudio').src.endsWith('/quality-issues/soft-test/audio')")
            try:cdp.until("document.querySelector('#qcPreviewAudio').readyState>=2")
            except AssertionError:
                print("preview debug",cdp.js("(()=>{const a=document.querySelector('#qcPreviewAudio');return {src:a.src,ready:a.readyState,network:a.networkState,error:a.error?.message,paused:a.paused}})()"),[path for path in calls if 'quality-issues' in path])
                raise
            assert any(path.endswith('/quality-issues/soft-test/audio') for path in calls)
            assert cdp.js("document.querySelector('#qcPreviewScopeText').textContent.includes('音频仅覆盖片段 1/2') && document.querySelector('#qcPreviewScopeText').textContent.includes('实际片段：实际问题片段，')")
            cdp.js("document.querySelector('#qcPreviewClose').click();document.querySelector('[data-failure-id=f1] .qc-record-actions button').click()")
            cdp.until("document.querySelector('#qcPreviewAudio').src.endsWith('/quality-issues/f1/audio') && document.querySelector('#qcPreviewAudio').readyState>=2")
            assert cdp.js("document.querySelector('#qcPreviewScopeText').textContent.includes('已核实的完整原句')")
            cdp.js("document.querySelector('#qcPreviewClose').click()")
            state["unknown_preview"]=True;cdp.js("document.querySelector('#qcFailureRefresh').click()")
            cdp.until("document.querySelector('[data-failure-id=hard-test] .qc-record-actions button').textContent==='试听（范围未知）'")
            cdp.js("document.querySelector('[data-failure-id=hard-test] .qc-record-actions button').click()")
            cdp.until("document.querySelector('#qcPreviewAudio').src.endsWith('/quality-issues/hard-test/audio') && document.querySelector('#qcPreviewAudio').readyState>=2")
            assert cdp.js("document.querySelector('#qcPreviewScopeText').textContent.includes('不能断言为整句')")
            cdp.js("document.querySelector('#qcPreviewClose').click()");state["unknown_preview"]=False
            cdp.js("document.querySelector('#qcFailureRefresh').click()")
            cdp.until("document.querySelector('[data-failure-id=hard-test] .qc-record-actions button').disabled")
            assert cdp.js("document.querySelector('#qcPreviewPanel').hidden && !document.querySelector('#qcPreviewAudio').hasAttribute('src')")
            assert cdp.js("document.querySelector('[data-failure-id=hard-test] .qc-record-actions button:last-child').disabled && !document.querySelector('[data-failure-id=soft-test] .qc-record-actions button:last-child').disabled")
            assert not any('/quality-references/' in path for path in calls)
            cdp.js("document.querySelector('[data-failure-id=soft-test] .qc-record-actions button:nth-of-type(2)').click()")
            cdp.until("!document.querySelector('#qcReferencePanel').hidden && document.querySelector('#qcReferenceInfo').textContent.includes('0.250 秒/字') && document.querySelector('#qcReferenceInfo').textContent.includes('+0.190 秒/字')")
            assert cdp.js("document.querySelector('#qcReferenceAudio').paused && document.querySelector('#qcReferenceText').textContent.includes('测试句一')")
            cdp.js("document.querySelector('#qcReferenceAgain').click()")
            cdp.until("document.querySelector('#qcReferenceText').textContent.includes('测试句二')")
            cdp.js("(()=>{const a=document.querySelector('#qcReferenceAudio');a.muted=true;a.play().catch(()=>{});return true})()")
            cdp.until("document.querySelector('#qcReferenceAudio').readyState>=2")
            assert any('/quality-references/' in path and path.endswith('/audio') for path in calls)
            # The key regression: a persisted candidate can be confirmed while another GPU batch is running.
            nav("running");cdp.until("document.querySelector('#percent').textContent==='62.4%'")
            cdp.js("document.querySelector('#qcFailurePanel').open=true")
            cdp.until("document.querySelectorAll('#qcFailureRows .qc-record').length===3")
            soft="[data-failure-id=soft-test]"
            marked="[data-failure-id='"+approval_id+"']"
            def row(selector):
                return "document.querySelector("+json.dumps(selector)+")"
            soft_row,mark_row=row(soft),row(marked)
            assert cdp.js("document.querySelector('#qcFailureStatus').value==='active_review'")
            assert cdp.js(soft_row+".querySelector('input').disabled && !"+soft_row+".querySelector('button:last-child').disabled")
            assert cdp.js("document.querySelector('[data-failure-id=hard-test] button:last-child').disabled && document.querySelector('[data-failure-id=hard-test] .qc-row-state').textContent.includes('没有可人工认可')")
            assert cdp.js("document.querySelector('#qcFailureActionInfo').textContent.includes('任务运行中')")
            # Cancel is local-only; no request. A server-side CAS rejection is shown, not converted into an approval.
            cdp.js("window.confirm=()=>false;"+soft_row+".querySelector('button:last-child').click()")
            assert not approval_post
            state["approve_conflict_once"]=True
            cdp.js("window.confirm=()=>true;"+soft_row+".querySelector('button:last-child').click()")
            cdp.until("document.querySelector('#qcFailureResult').textContent.includes('标记未完成') && "+soft_row+".querySelector('button:last-child').disabled")
            assert len(approval_post)==1 and not state.get("manual_approved")
            assert cdp.js(soft_row+".querySelector('.qc-row-state').textContent.includes('已接入自动重试')")
            state["approval_claimed"]=False
            cdp.js("document.querySelector('#qcFailureRefresh').click()")
            cdp.until("!"+soft_row+".querySelector('button:last-child').disabled")
            cdp.js(soft_row+".querySelector('button:last-child').click()")
            cdp.until("document.querySelector('#qcFailureResult').textContent.includes('手工标记合格') && !!"+mark_row+" && !"+soft_row)
            assert len(approval_post)==2
            assert cdp.js(mark_row+".querySelector('button:last-child').textContent==='已标记合格'&&"+mark_row+".querySelector('button:last-child').disabled&&!"+mark_row+".querySelector('input').disabled")
            assert cdp.js(mark_row+".querySelector('.qc-kind-badge').textContent==='已标记合格'&&document.querySelector('#qcFailureInfo').textContent.includes('人工认可 1')")
            # Original approved audio remains a separate on-demand stream; no implicit audio request when approval history appears.
            assert not any(path.endswith('/quality-issues/'+approval_id+'/audio') for path in calls)
            point=cdp.js("(()=>{document.querySelector('#qcPreviewAudio').muted=true;const b="+mark_row+".querySelector('.qc-record-actions button');b.scrollIntoView({block:'center'});const r=b.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()")
            cdp.call("Input.dispatchMouseEvent",type="mousePressed",x=point["x"],y=point["y"],button="left",clickCount=1)
            cdp.call("Input.dispatchMouseEvent",type="mouseReleased",x=point["x"],y=point["y"],button="left",clickCount=1)
            cdp.until("document.querySelector('#qcPreviewAudio').src.endsWith('/quality-issues/"+approval_id+"/audio')")
            cdp.until("document.querySelector('#qcPreviewAudio').readyState>=2")
            cdp.js("document.querySelector('#qcPreviewClose').click()")
            assert any(path.endswith('/quality-issues/'+approval_id+'/audio') for path in calls)
            # Explicit history filter and return preserve server-side classification.
            cdp.js("(()=>{const el=document.querySelector('#qcFailureStatus');el.value='unresolved';el.dispatchEvent(new Event('change'))})()")
            cdp.until("!"+mark_row)
            cdp.js("(()=>{const el=document.querySelector('#qcFailureStatus');el.value='active_review';el.dispatchEvent(new Event('change'))})()")
            cdp.until("!!"+mark_row)
            # Selection is independent of old failure retry/delete, even when normal failed records are mixed in.
            cdp.js(mark_row+".querySelector('input').click();document.querySelector('[data-failure-id=f1] input').click()")
            assert cdp.js("document.querySelector('#qcFailureRegenerate').disabled&&document.querySelector('#qcFailureRetry').disabled&&document.querySelector('#qcFailureDelete').disabled")
            cdp.js("document.querySelector('[data-failure-id=f1] input').click()")
            assert cdp.js("!document.querySelector('#qcFailureRegenerate').disabled&&document.querySelector('#qcFailureRetry').disabled&&document.querySelector('#qcFailureDelete').disabled")
            cdp.js("window.confirm=()=>false;document.querySelector('#qcFailureRegenerate').click()")
            assert not regenerate_post
            cdp.js("window.confirm=()=>true;document.querySelector('#qcFailureRegenerate').click()")
            cdp.until("document.querySelector('#qcFailureResult').textContent.includes('已预约 1 / 1 条') && "+mark_row+".querySelector('.qc-row-state').textContent.includes('已预约')")
            assert len(regenerate_post)==1 and cdp.js(mark_row+".querySelector('input').disabled && "+mark_row+".querySelector('button:last-child').disabled && document.querySelector('#qcFailureRegenerate').disabled")
            assert cdp.js("document.querySelector('#qcFailureScope').value==='all' && document.querySelector('#qcFailureStatus').value==='manual_approved'")
            for status,expected in (("running","正在重新生成"),("failed","重新生成未通过"),("succeeded","已重新生成成功")):
                state["regenerate_status"]=status
                cdp.js("document.querySelector('#qcFailureRefresh').click()")
                cdp.until(mark_row+".querySelector('.qc-row-state').textContent.includes("+json.dumps(expected)+")")
                assert cdp.js(mark_row+".querySelector('input').disabled")== (status=="running")
            assert len(regenerate_post)==1
            viewport(1280,960);nav("options")
            cdp.until("document.querySelector('[data-perf=continuous]').dataset.known==='true' && !document.querySelector('[data-perf=continuous]').disabled")
            cdp.js("document.querySelector('#tab-flags').click();document.querySelector('#pane-flags').scrollIntoView({block:'start'});")
            assert cdp.js("document.querySelectorAll('[data-opt-row]').length===9 && document.querySelectorAll('[data-opt-help]').length===9")
            assert cdp.js("!document.querySelector('[data-opt-row=continuous] [data-opt-metric=stage] b').textContent.startsWith('—')")
            assert cdp.js("document.querySelector('[data-opt-row=continuous] [data-opt-metric=total] b').textContent.length>0")
            assert cdp.js("document.querySelector('[data-opt-row=continuous] [data-opt-state]').textContent.includes('已开启')")
            assert cdp.js("document.querySelector('[data-perf=codec_trim]').disabled && document.querySelector('[data-opt-row=codec_trim] [data-opt-state]').textContent.includes('状态不可用')")
            shot("optimization-desktop.png")
            hover=cdp.js("(()=>{let b=document.querySelector('[data-opt-help=continuous]');b.scrollIntoView({block:'center'});let r=b.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()")
            cdp.call("Input.dispatchMouseEvent",type="mouseMoved",x=hover["x"],y=hover["y"])
            cdp.until("!document.querySelector('#optInfoPopover').hidden && document.querySelector('#optInfoTitle').textContent.includes('连续补位')")
            assert cdp.js("document.querySelector('#optInfoBody').textContent.includes('触发条件') && document.querySelector('#optInfoBody').textContent.includes('项目实现定位') && document.querySelector('#optInfoBody').textContent.includes('全流程节省及比例')")
            assert cdp.js("(()=>{const r=document.querySelector('#optInfoPopover').getBoundingClientRect();return r.x>=0&&r.y>=0&&r.right<=innerWidth&&r.bottom<=innerHeight})()")
            shot("optimization-help-desktop.png")
            cdp.js("document.querySelector('[data-opt-help=continuous]').focus()")
            cdp.call("Input.dispatchKeyEvent",type="keyDown",key="Enter",code="Enter",windowsVirtualKeyCode=13,nativeVirtualKeyCode=13);cdp.call("Input.dispatchKeyEvent",type="keyUp",key="Enter")
            cdp.until("document.activeElement.id==='optInfoClose'")
            cdp.call("Input.dispatchKeyEvent",type="keyDown",key="Escape");cdp.call("Input.dispatchKeyEvent",type="keyUp",key="Escape")
            cdp.js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))")
            assert cdp.js("document.querySelector('#optInfoPopover').hidden && document.activeElement.dataset.optHelp==='continuous'"),cdp.js("(()=>({hidden:document.querySelector('#optInfoPopover').hidden,active:document.activeElement.outerHTML.slice(0,220),help:document.querySelector('[data-opt-help=continuous]').getBoundingClientRect().toJSON(),pane:document.querySelector('#pane-flags').getBoundingClientRect().toJSON(),hover:document.querySelector('[data-opt-help=continuous]').matches(':hover')}))()")
            # ESC must stay dismissed with the pointer still over the question mark.
            # A genuine re-hover works; scrolling the independent pane past the
            # anchor closes the floating explanation instead of orphaning it.
            hover=cdp.js("(()=>{const r=document.querySelector('[data-opt-help=continuous]').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()")
            cdp.call("Input.dispatchMouseEvent",type="mouseMoved",x=3,y=3)
            cdp.call("Input.dispatchMouseEvent",type="mouseMoved",x=hover["x"],y=hover["y"])
            cdp.until("!document.querySelector('#optInfoPopover').hidden")
            # At the shorter viewport the eighth optimization row can really
            # leave the pane when scrolling back to its top. Pin the explanation
            # and move the mouse off it to avoid a competing hover.
            viewport(1280,540)
            cdp.until("document.querySelector('#pane-flags').clientHeight<=221")
            cdp.js("document.querySelector('#pane-flags').scrollTop=0;document.querySelector('[data-opt-help=continuous]').scrollIntoView({block:'center'})")
            cdp.js("document.querySelector('[data-opt-help=continuous]').click()")
            cdp.until("!document.querySelector('#optInfoPopover').hidden")
            cdp.call("Input.dispatchMouseEvent",type="mouseMoved",x=3,y=3)
            cdp.js("document.querySelector('#pane-flags').scrollTop=0")
            cdp.js("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))")
            clip=cdp.js("(()=>{const p=document.querySelector('#pane-flags'),a=document.querySelector('[data-opt-help=continuous]');return {scroll:p.scrollTop,scrollHeight:p.scrollHeight,client:p.clientHeight,anchorTop:a.getBoundingClientRect().top,paneBottom:p.getBoundingClientRect().bottom,hidden:document.querySelector('#optInfoPopover').hidden}})()")
            assert clip["anchorTop"]>=clip["paneBottom"],clip
            cdp.until("document.querySelector('#optInfoPopover').hidden")
            viewport(1280,960)
            cdp.js("document.querySelector('#pane-flags').scrollTop=0")
            cdp.js("document.querySelector('[data-perf=continuous]').click()")
            cdp.until("document.querySelector('[data-opt-row=continuous] [data-opt-state]').textContent.includes('开启时预期节省') && !document.querySelector('[data-perf=continuous]').disabled")
            assert posted_flags[-1]=={"key":"continuous","value":False},posted_flags
            assert cdp.js("document.querySelector('[data-perf=codec_trim]').disabled")
            cdp.js("document.querySelector('[data-perf=duration_sort]').click()")
            cdp.until("document.querySelector('#flagNote').textContent.includes('模拟拒绝')")
            assert posted_flags[-1]=={"key":"duration_sort","value":True}
            assert cdp.js("!document.querySelector('[data-perf=duration_sort]').checked && document.querySelector('[data-perf=codec_trim]').disabled")
            viewport(390,844);cdp.js("document.querySelector('#pane-flags').scrollIntoView({block:'start'});")
            assert cdp.js("document.querySelector('#progressCard').scrollWidth<=document.querySelector('#progressCard').clientWidth+1")
            shot("optimization-mobile.png")
            cdp.js("document.querySelector('[data-opt-help=continuous]').scrollIntoView({block:'center'});document.querySelector('[data-opt-help=continuous]').click()")
            cdp.until("!document.querySelector('#optInfoPopover').hidden")
            assert cdp.js("(()=>{const r=document.querySelector('#optInfoPopover').getBoundingClientRect();return r.x>=0&&r.y>=0&&r.right<=innerWidth&&r.bottom<=innerHeight})()")
            shot("optimization-help-mobile.png")
            cdp.js("document.querySelector('#optInfoClose').click()")
            assert cdp.js("document.querySelector('#optInfoPopover').hidden")
            # Production permissions are authoritative and the page interlock
            # must lock before the start/stop POST returns, including a stale GET race.
            state.update(flag_phase="idle",flag_overrides={},hold_initial_jobs=True)
            viewport(1280,960);nav("flag_guard")
            cdp.js("document.querySelector('#tab-flags').click()")
            assert cdp.js("[...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            state["hold_initial_jobs"]=False
            cdp.until("document.querySelector('#flagAccess').dataset.state==='editable' && !document.querySelector('[data-perf=continuous]').disabled && !document.querySelector('#startBtn').disabled")
            cdp.js("localStorage.setItem('tts.dubbing.templates.v1', JSON.stringify([{plan:{pronunciation:false},pipeline:{name:'测试管道',engine_retries:2,checks:{speaker:{minimum:.8,retries:1,fallback:'last'},final:{retries:3,fallback:'previous'}}}}]));document.querySelector('#pipelineBtn').click()")
            assert cdp.js("pipelineDialog.open && pipelineInfo.textContent.includes('参考声纹 ≥ 0.8') && pipelineInfo.textContent.includes('保留上一步')")
            cdp.js("document.querySelector('#dismissPipeline').click()")
            baseline_posts=len(posted_flags)
            cdp.js("document.querySelector('[data-perf=continuous]').click();document.querySelector('[data-perf=duration_sort]').click()")
            assert cdp.js("[...document.querySelectorAll('[data-perf]')].every(x=>x.disabled) && document.querySelector('#startBtn').disabled")
            cdp.until("document.querySelector('#flagAccess').dataset.state==='editable' && !document.querySelector('[data-perf=continuous]').disabled")
            assert len(posted_flags)==baseline_posts+1 and not posted_flags[-1]["value"]
            # Race: an external job has begun but its status has not reached this page.
            state["force_flag_conflict"]=True
            current_before=cdp.js("document.querySelector('[data-perf=duration_sort]').checked")
            cdp.js("document.querySelector('[data-perf=duration_sort]').click()")
            cdp.until("document.querySelector('#flagAccessText').textContent.includes('停止收尾') && [...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            assert cdp.js("document.querySelector('[data-perf=duration_sort]').checked")==current_before
            assert cdp.js("!document.querySelector('#perfBody').hidden && document.querySelector('#flagNote').textContent.includes('未修改')")
            state["force_flag_conflict"]=False;state["flag_phase"]="idle"
            cdp.until("document.querySelector('#flagAccess').dataset.state==='editable'")
            # Hold a real in-flight pre-start GET showing editable=true.
            state["hold_next_perf"]=True;state["held_seen"]=False
            deadline=time.monotonic()+8
            while not state["held_seen"] and time.monotonic()<deadline:time.sleep(.02)
            assert state["held_seen"]
            cdp.js("document.querySelector('#startBtn').click()")
            assert cdp.js("document.querySelector('#flagAccessText').textContent.includes('创建合成') && [...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            time.sleep(1.1)
            assert cdp.js("[...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            cdp.until("document.querySelector('#flagAccessText').textContent.includes('任务运行中') && !document.querySelector('#stopBtn').disabled")
            n=len(posted_flags);cdp.js("(()=>{const x=document.querySelector('[data-perf=duration_sort]');x.click();x.checked=true;x.dispatchEvent(new Event('change',{bubbles:true}))})()")
            assert len(posted_flags)==n and cdp.js("!document.querySelector('[data-perf=duration_sort]').checked")
            cdp.js("document.querySelector('[data-opt-help=continuous]').scrollIntoView({block:'center'});document.querySelector('[data-opt-help=continuous]').click()")
            cdp.until("!document.querySelector('#optInfoPopover').hidden")
            cdp.js("document.querySelector('#optInfoClose').click();document.querySelector('#stopBtn').click()")
            assert cdp.js("document.querySelector('#flagAccessText').textContent.includes('停止收尾') && [...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            time.sleep(.5);state["flag_phase"]="draining"
            cdp.until("document.querySelector('#flagAccessText').textContent.includes('停止收尾') && document.querySelector('#stopBtn').disabled")
            assert cdp.js("[...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            state["flag_phase"]="idle"
            cdp.until("document.querySelector('#flagAccess').dataset.state==='editable' && !document.querySelector('[data-perf=continuous]').disabled")
            state["legacy_permission"]="missing"
            cdp.until("document.querySelector('#flagAccess').dataset.state==='checking' && [...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            state["legacy_permission"]="allowed"
            cdp.until("document.querySelector('#flagAccess').dataset.state==='editable'")
            state["legacy_permission"]="busy"
            cdp.until("document.querySelector('#flagAccessText').textContent.includes('旧版服务仍报告活跃任务') && [...document.querySelectorAll('[data-perf]')].every(x=>x.disabled)")
            state["legacy_permission"]=None
            assert "/api/v1/reader/pool/stats" not in calls,calls
            assert "/api/v1/reader/pool/stats/summary" in calls
            assert not cdp.errors,cdp.errors
            print("PASS: real /tts/batch; idle, running, terminal QC, active manual approval/CAS denial/history/tail queue/preview, legacy schema, incomplete wait window; RAM limits, standalone async QC/worker waits, lightweight pool summary, exclusive engine phases/decoder detail, engine/CPU handoff event window, batch calls/items/averages, optimization A/B ledger, toggle recovery and popovers, six tabs, keyboard, row hover + title, zebra, align and responsive scroll; no production requests")
        finally:
            if ws:
                try:ws.send(json.dumps({"id":98765,"method":"Browser.close"}))
                except Exception:pass
                ws_context.__exit__(None,None,None)
            try:proc.wait(8)
            except subprocess.TimeoutExpired:proc.terminate();proc.wait(5)
            server.should_exit=True;th.join(6);sk.close()
    return 0
if __name__=="__main__":
    if "--isolated" in sys.argv:raise SystemExit(exercise())
    unittest.main()
