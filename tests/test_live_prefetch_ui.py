"""CPU/Node mocked browser tests; does not touch a book, network or TTS service."""
from pathlib import Path
import shutil
import subprocess
import unittest


class LivePrefetchUITest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required")
    def test_window_rollover_cancellation_and_dedup(self):
        html=(Path(__file__).resolve().parents[1]/"reader_app/ds2V2.html").read_text("utf8")
        block=html.split("/* LIVE_PREFETCH_BEGIN:",1)[1].split("*/",1)[1].split("/* LIVE_PREFETCH_END */",1)[0]
        prelude=r"""
const assert=require('node:assert/strict');
const tts={livePrefetch:null,prefetchSentence:false,sentencePauseTimer:0};
const svc={base:'http://mock',speed:1};
const state={bookId:'synthetic',libraryId:null,current:0,revision:'revision1',
  sentences:Array.from({length:75},(_,i)=>({text:'test '+i+'.'}))};
const LIVE_TTS_TIMEOUT_MAX_MS=180000;
const setModeLine=()=>{}, selectedLiveVoiceId=()=> 'voice-a';
const serviceTransportBase=base=>base;
let nextLocal=null;
const probeCurrentLocal=async(chapter,start,voice,end)=>({first_local:nextLocal!=null&&nextLocal>=start&&nextLocal<end?nextLocal:null,checked_until:end});
const ensureLiveAudioLegacy=()=>{throw new Error('unexpected legacy path')};
let serial=0, calls=[], windows=new Map(), delayPost=false, releasePost=null, coldPost=false;
const response=(body,code=200)=>({ok:code<400,status:code,statusText:'mock',
  json:async()=>body,blob:async()=>new Blob(['existing test bytes'])});
globalThis.fetch=async(raw,opts={})=>{
  const u=new URL(raw),method=opts.method||'GET',parts=u.pathname.split('/');
  calls.push({method,path:u.pathname,body:opts.body?JSON.parse(opts.body):null,query:Object.fromEntries(u.searchParams)});
  if(method==='POST'){
    const body=JSON.parse(opts.body),id='window'+(++serial);
    const payload={window_id:id,status:'active',complete:false,items:body.items.map((r,i)=>({id:r.id,status:i===0?'ready':'queued',cached:i===0&&!coldPost,available_immediately:i===0&&!coldPost}))};
    windows.set(id,payload);
    if(delayPost)await new Promise(resolve=>releasePost=resolve);
    return response(payload);
  }
  const id=parts[5];
  if(method==='DELETE')return response({window_id:id,status:'cancelled',items:[]});
  if(parts.at(-1)==='audio')return response({});
  return response(windows.get(id));
};
"""
        checks=r"""
(async()=>{
  let first=await getPrefetchedAudio(0,0,'voice-a');
  assert(first.url);
  const initial=calls[0];
  assert.equal(initial.method,'POST');assert.equal(initial.body.items.length,32);
  assert.equal(initial.body.items[0].id,'0');
  assert.equal(initial.body.context_after,'test 32.');
  assert.equal(initial.body.voice_id,'voice-a');assert.equal(initial.body.revision,'revision1');
  assert.equal(calls.filter(c=>c.method==='POST').length,1);
  assert.equal(calls.filter(c=>c.path.endsWith('/audio')).length,1); // no WAV prefetch
  const ctx=first.ctx, win=first.win;
  // All of the first server window finished before its half-buffer boundary.
  const complete={window_id:win.id,status:'done',items:win.indices.map(idx=>({id:String(idx),status:'ready'}))};
  updateWindowStatus(win,complete);windows.set(win.id,complete);
  let n=calls.filter(c=>c.path.endsWith('/audio')).length;
  const [a,b]=await Promise.all([getPrefetchedAudio(0,1,'voice-a'),getPrefetchedAudio(0,1,'voice-a')]);
  assert.equal(a.url,b.url);
  assert.equal(calls.filter(c=>c.path.endsWith('/audio')).length,n+1);
  await getPrefetchedAudio(0,16,'voice-a');
  const second=ctx.windows.find(w=>w.start===32);
  assert(second);await second.openPromise;
  assert.equal(calls.filter(c=>c.method==='POST').length,2);
  assert.equal(calls.filter(c=>c.method==='POST')[1].body.items[0].id,'32');
  assert.equal(calls.filter(c=>c.method==='POST')[1].body.context_before,'test 31.');
  assert.equal(calls.filter(c=>c.method==='POST')[1].body.session_id,initial.body.session_id);
  // The cancelled old handle retains ready audio until consumption; next window can coexist.
  await getPrefetchedAudio(0,17,'voice-a');
  await getPrefetchedAudio(0,32,'voice-a');
  assert(calls.some(c=>c.method==='DELETE' && c.path.endsWith('/'+win.id)));
  cancelLivePrefetch();
  assert(ctx.cancelled);assert.equal(ctx.entries.size,0);
  // Fresh current audio must not play while any remaining item is queued.
  coldPost=true;
  n=calls.filter(c=>c.path.endsWith('/audio')).length;
  const cold=getPrefetchedAudio(0,0,'voice-a');
  await new Promise(r=>setImmediate(r));
  const coldWin=tts.livePrefetch.windows[0];
  assert.equal(windows.get(coldWin.id).items[0].status,'ready');
  assert.equal(calls.filter(c=>c.path.endsWith('/audio')).length,n);
  // A terminal unrelated failure must NOT prevent current successful audio.
  const coldComplete={window_id:coldWin.id,status:'done',complete:true,
    items:coldWin.indices.map((i,j)=>({id:String(i),status:j===3?'failed':'ready',cached:false,available_immediately:false}))};
  windows.set(coldWin.id,coldComplete);
  const coldEntry=await cold;
  assert(coldEntry.url);assert(coldWin.complete);
  assert.equal(calls.filter(c=>c.path.endsWith('/audio')).length,n+1);
  await assert.rejects(getPrefetchedAudio(0,3,'voice-a'),e=>e instanceof Error);
  await getPrefetchedAudio(0,4,'voice-a'); // one failed row does not invalidate later rows
  cancelLivePrefetch();
  coldPost=false;
  // A stop during POST may leave an allocated handle. On late response DELETE
  // that exact handle, never retrieve or play its audio.
  delayPost=true;
  n=calls.filter(c=>c.path.endsWith('/audio')).length;
  const late=getPrefetchedAudio(0,40,'voice-a');
  await new Promise(r=>setImmediate(r));
  const old=tts.livePrefetch;cancelLivePrefetch();releasePost();
  await assert.rejects(late,e=>e.name==='AbortError');
  assert(old.cancelled);
  assert(calls.some(c=>c.method==='DELETE' && c.query.session_id===old.sessionId));
  assert.equal(calls.filter(c=>c.path.endsWith('/audio')).length,n);
  // Managed reader: don't generate known local audio in a 32-sentence
  // remote prefetch. Truncate at first verified local occurrence and never
  // submit a POST when that very first requested sentence is locally ready.
  delayPost=false;state.libraryId='managed';nextLocal=3;
  const beforeGap=calls.filter(c=>c.method==='POST').length;
  const gap=await getPrefetchedAudio(0,0,'voice-a');
  const generated=calls.filter(c=>c.method==='POST').at(-1);
  assert.equal(calls.filter(c=>c.method==='POST').length,beforeGap+1);
  assert.deepEqual(generated.body.items.map(i=>i.id),['0','1','2']);
  assert.equal(generated.body.context_after,'test 3.');
  cancelLivePrefetch();
  const beforeLocal=calls.filter(c=>c.method==='POST').length;
  await assert.rejects(getPrefetchedAudio(0,3,'voice-a'),e=>e.localAvailable===true);
  assert.equal(calls.filter(c=>c.method==='POST').length,beforeLocal);
  cancelLivePrefetch();
  console.log('ok');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result=subprocess.run(["node","-"],input=(prelude+block+checks).encode(),
                              capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors="replace"))
        self.assertIn(b"ok",result.stdout)

