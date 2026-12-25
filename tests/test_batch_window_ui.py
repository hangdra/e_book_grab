import shutil
import subprocess
import unittest
from pathlib import Path

class BatchWindowUITest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node required')
    def test_window_selection_and_chapter_pending(self):
        text=(Path(__file__).resolve().parents[1]/'synthesis/web/batch.html').read_text('utf8')
        qc=text.split('/* QC_WINDOW_BEGIN */',1)[1].split('/* QC_WINDOW_END */',1)[0]
        chap=text.split('/* CHAPTER_PENDING_BEGIN */',1)[1].split('/* CHAPTER_PENDING_END */',1)[0]
        prelude=r'''
const assert=require('node:assert/strict');
class El {
  constructor(tag='div'){this.tag=tag;this.children=[];this.dataset={};this.events={};this.scrollTop=0;this.clientHeight=400;this.value='';this.open=false;this.classList={toggle(){}};}
  append(...x){for(const v of x){this.children.push(v);if(v instanceof El)v.parentElement=this;}}
  replaceChildren(...x){this.children=[];this.append(...x);}
  get firstChild(){return this.children[0];}
  get scrollHeight(){return this.children.length*100;}
  insertBefore(a,b){this.children.unshift(a);a.parentElement=this;}
  setAttribute(k,v){this[k]=v;}
  removeAttribute(k){delete this[k];}
  addEventListener(k,fn){this.events[k]=fn;}
  querySelectorAll(sel){const found=[];function walk(el){for(const x of el.children){if(!(x instanceof El))continue;if(sel.includes('details[open]')&&x.tag==='details'&&x.open)found.push(x);if(sel.includes('input[data-failure-select]')&&x.dataset.failureSelect!=null)found.push(x);walk(x);}}walk(this);return found;}
  fire(k,event={target:this}){return this.events[k]?.(event);}
}
const els=new Map();
const $=id=>{if(!els.has(id))els.set(id,new El());return els.get(id)};
const $$=sel=>sel.startsWith('#qcFailureRows')?$('#qcFailureRows').querySelectorAll(sel):[];
const document={hidden:false,createElement:t=>new El(t)};
const visualCommit=(_key,fn)=>fn(),visualLocked=()=>false;
const stableText=(el,value)=>{el.textContent=String(value??'')};
const stableClass=(el,value)=>{el.className=value};
const stableHidden=(el,value)=>{el.hidden=!!value};
const stableAttr=(el,name,value)=>el.setAttribute(name,value);
const stableSelected=()=>false;
const makeElement=(tag,cls,value)=>{const el=new El(tag);if(cls)el.className=cls;if(value!==undefined)stableText(el,value);return el};
const stableRows=(box,items,create,update)=>{
 const existing=new Map(box.children.map(el=>[el.dataset.stableKey,el]));
 const next=items.map(item=>{const key=String(item.key),el=existing.get(key)||create(item);el.dataset.stableKey=key;update(el,item);return el});
 box.replaceChildren(...next);return true;
};
const S={running:false,voiceId:'voice1',picked:new Map(),collapsedBooks:new Set()};
const window={confirm:()=>true};const refreshAllStatus=async()=>{};const resumeActiveJob=async()=>{};let changingFlag=false;const beginFlagStart=()=>{},finishFlagStart=()=>{},probeFlagJobs=async()=>{};
const fmtInt=n=>String(n);
const readSelected=id=>new Set();
let calls=[], delayed=null, delay=false, total=900,qualityData=null,approveData=null,regenData=null;
const records=(offset,limit,status)=>Array.from({length:Math.max(0,Math.min(total-offset,limit))},(_,i)=>({id:offset+i,book_id:'b',status,actionable:true,chapter:0,sentence_index:offset+i,raw_text:'synthetic'}));
const api=async(path,opts)=>{
  const u=new URL(path,'https://mock'),o=Number(u.searchParams.get('offset')),l=Number(u.searchParams.get('limit')),status=u.searchParams.get('status');
  calls.push({o,l,status,kind:u.searchParams.get('kind'),path:u.pathname,method:opts?.method,body:opts?.body});
  if(opts?.method==='POST'&&u.pathname.endsWith('/approve')){qualityData=approveData;return {approved:true,message:'Approved'};}
  if(opts?.method==='POST'&&u.pathname.endsWith('/regenerate')){qualityData=regenData;return {queued_count:1,message:'Queued'};}
  const result=qualityData||{items:records(o,l,status),total,has_more:o+l<total,actions:{retry:true,delete:true,sync:true}};
  if(delay){delay=false;await new Promise(r=>delayed=r)}
  return result;
};
$('#qcFailurePanel').open=true;$('#qcFailureScope').value='all';$('#qcFailureStatus').value='unresolved';
'''
        checks=r'''
(async()=>{
 await maybeLoadFailures(true);
 assert.equal(failureView.page.length,100);assert.equal($('#qcFailureRows').children.length,100);
 assert.equal($('#qcFailureRange').max,'8');
 $('#qcFailureSelectPage').checked=true;$('#qcFailureSelectPage').fire('change');
 assert.equal(failureView.selected.size,100);
 // Scroll down and up using the actual installed listener.
 const box=$('#qcFailureRows');box.scrollTop=box.scrollHeight-box.clientHeight;box.fire('scroll');
 await new Promise(r=>setImmediate(r));assert.equal(failureView.offset,100);assert.equal(box.children.length,100);
 $('#qcFailureSelectPage').checked=true;$('#qcFailureSelectPage').fire('change');
 assert.equal(failureView.selected.size,200);
 box.scrollTop=1;failureView.scrollTop=30;box.fire('scroll');
 await new Promise(r=>setImmediate(r));assert.equal(failureView.offset,0);assert.equal(failureView.selected.size,200);
 // Jump across hundreds of rows, and never select beyond API action max.
 $('#qcFailureRange').value='7';$('#qcFailureRange').fire('change');
 await new Promise(r=>setImmediate(r));assert.equal(failureView.offset,700);
 assert.equal(selectFailureRecord(failureView.page[0]),false);
 assert.equal(failureView.selected.size,200);assert(box.children.length<=100);
 await maybeLoadFailures(true);assert.equal(failureView.selected.size,200);
 // An in-flight old filter must not replace a newer filter, including after abort.
 delay=true;const previous=maybeLoadFailures(true);await new Promise(r=>setImmediate(r));
 $('#qcFailureStatus').value='resolved';$('#qcFailureStatus').fire('change');
 await new Promise(r=>setImmediate(r));delayed();await previous;
 assert.equal(failureView.offset,0);assert.equal(failureView.selected.size,0);
 assert(failureView.page.every(x=>x.status==='resolved'));
 total=0;await maybeLoadFailures(true);assert.equal(failureView.page.length,0);assert.equal(box.children.length,1);
 // Three types share the same stable result window; pending kinds remain
 // read-only even if an erroneous payload says actionable=true.
 $('#qcFailureKind').value='slow_pending';$('#qcFailureKind').fire('change');await new Promise(r=>setImmediate(r));
 assert.equal(calls.at(-1).kind,'slow_pending');assert.equal(calls.at(-1).path,'/api/v1/reader/batch/quality-issues');
 const terminal={id:'terminal',kind:'terminal',status:'unresolved',label:'Final',actionable:true,audio_available:true,book_id:'b',chapter:0,sentence_index:0};
 const hard={...terminal,id:'hard-x',kind:'hard_pending',status:'pending_retry',label:'Hard',audio_available:false};
 const slow={...terminal,id:'soft-x',kind:'slow_pending',status:'pending_selection',label:'Slow'};
 const player=$('#qcPreviewAudio');let plays=0;player.play=()=>{plays++;return Promise.resolve()};player.pause=()=>{};player.load=()=>{};
 renderFailureRecords({items:[hard,slow,terminal],total:3,has_more:false,counts:{hard_pending:1,slow_pending:1,terminal:1},actions:{retry:true,delete:true,sync:true}});
 assert.equal(box.children.length,3);assert.equal(plays,0);assert.equal(player.src,undefined);
 assert.equal(box.children[0]._parts.badge.textContent,'Hard');assert.equal(box.children[1]._parts.badge.textContent,'Slow');
 assert.equal(box.children[0]._parts.preview.disabled,true);assert.equal(box.children[1]._parts.preview.disabled,false);
 assert.equal(box.children[0]._parts.select.disabled,true);assert.equal(box.children[1]._parts.select.disabled,true);assert.equal(box.children[2]._parts.select.disabled,false);
 $('#qcFailureSelectPage').checked=true;$('#qcFailureSelectPage').fire('change');assert.deepEqual(selectedFailureIds(),['terminal']);
 box.children[0]._parts.preview.fire('click');assert.equal(plays,0);
 box.children[1]._parts.preview.fire('click');assert.equal(plays,1);assert.equal(player.src,'/api/v1/reader/batch/quality-issues/soft-x/audio');
 const before=box.children[1];renderFailureRecords({items:[hard,slow,terminal],total:3,actions:{retry:true,delete:true,sync:true}});
 assert.equal(box.children[1],before);assert.equal(plays,1,'refresh must not replay');
 $('#qcPreviewClose').fire('click');assert.equal($('#qcPreviewPanel').hidden,true);assert.equal(player.src,undefined);clearFailureSelection();
 // Manual acceptance during a live batch must invalidate any already issued list
 // GET. Simulate a slow stale response overtaken by the confirmed POST and new GET.
 const candidate={...slow,approve_available:true,approve_token:'receipt',approve_reason:'captured audio'};
 const accepted={...candidate,id:'approved-a',kind:'manual_approved',status:'manual_approved',resolution:'manual_approved',
   approve_available:false,approve_token:null,regenerate_available:true,regenerate_token:'regen-token',regenerate_status:'idle'};
 const queued={...accepted,regenerate_available:false,regenerate_token:null,regenerate_status:'queued'};
 const resultFor=r=>({items:[r],total:1,counts:{manual_approved:r===candidate?0:1},actions:{retry:true,delete:true,sync:true,regenerate:true}});
 qualityData=resultFor(candidate);approveData=resultFor(accepted);regenData=resultFor(queued);
 $('#qcFailureKind').value='all';$('#qcFailureStatus').value='active_review';S.running=true;
 await maybeLoadFailures(true);
 assert.equal(box.children[0]._parts.select.disabled,true);assert.equal(box.children[0]._parts.approve.disabled,false);
 delay=true;const stale=maybeLoadFailures(true);await new Promise(r=>setImmediate(r));
 await approveQualityRecord(candidate);delayed();await stale;
 assert.equal(failureView.page[0].id,'approved-a','pre-approval GET cannot overwrite authoritative history');
 assert.equal(box.children[0]._parts.approve.textContent,'已标记合格');
 assert.equal(box.children[0]._parts.approve.disabled,true);
 assert.equal(box.children[0]._parts.select.disabled,false);
 assert.equal(selectFailureRecord(failureView.page[0]),true);renderFailureSelection();
 assert.equal($('#qcFailureRegenerate').disabled,false);assert.equal($('#qcFailureDelete').disabled,true);
 await regenerateSelectedApprovals();
 assert.deepEqual(JSON.parse(calls.find(x=>x.path.endsWith('/regenerate')).body),{items:[{id:'approved-a',token:'regen-token'}]});
 assert.equal(failureView.page[0].regenerate_status,'queued');assert.equal(box.children[0]._parts.select.disabled,true);
 assert.equal($('#qcFailureRegenerate').disabled,true);assert.equal($('#qcFailureStatus').value,'manual_approved');
 S.running=false;qualityData=null;clearFailureSelection();
 const e={loading:false,pendingStatusKnown:true,statusVoice:'voice1',chapters:[{index:0,chars:100,done_chars:40,chunks_total:2,chunks_done:1},{index:1,chars:80,done_chars:80,chunks_total:1,chunks_done:1},{index:2,chars:20,done_chars:0,chunks_total:1,chunks_done:0}]};
 let pending=chapterPendingSummary(e,new Set([0,1]));assert.equal(pending.chapters,1);assert.equal(pending.chars,60);
 pending=chapterPendingSummary(e,new Set([1]));assert.equal(pending.chapters,0);assert.equal(pending.chars,0);
 pending=chapterPendingSummary(e,new Set([0,1]),true);assert.equal(pending.chapters,2);assert.equal(pending.chars,180);
 S.voiceId='voice2';assert.equal(chapterPendingSummary(e,new Set([0])).known,false);
 e.loading=true;assert.equal(chapterPendingSummary(e,new Set([0])).known,false);
 e.loading=false;S.voiceId='voice1';S.profileId='opus';e.statusProfile='opus';
 e.chapters=[{index:0,chars:100,sentences:10,done_chars:0,done_sentences:0,chunks_done:0,chunks_total:2,ready:false,coverage_known:true,coverage_chars:60,coverage_sentences:5,checkpoint_chars:60,checkpoint_parts:7}];
 pending=chapterPendingSummary(e,new Set([0]));assert.equal(pending.chars,40);assert.match(chapterBadge(e,e.chapters[0]).label,/60%/);
 assert.match(chapterBadge(e,e.chapters[0]).title,/未发布断点 60 字/);
 e.chapters[0].coverage_chars=100;pending=chapterPendingSummary(e,new Set([0]));assert.equal(pending.chars,0);assert.match(pending.label,/待组装/);assert.match(chapterBadge(e,e.chapters[0]).label,/100% · 待组装发布/);
 e.chapters[0].checkpoint_soft_parts=2;e.chapters[0].checkpoint_soft_chars=30;
 pending=chapterPendingSummary(e,new Set([0]));assert.equal(pending.chars,0);assert.match(pending.label,/已持久待尾部择优（1 章，2 片 \/ 30 字）/);assert.doesNotMatch(pending.label,/待组装/);
 assert.match(chapterBadge(e,e.chapters[0]).label,/100% · 已持久 · 待尾部择优/);assert.doesNotMatch(chapterBadge(e,e.chapters[0]).label,/跳过合成/);assert.match(chapterBadge(e,e.chapters[0]).title,/2 片 \/ 30 字/);
 e.chapters[0].coverage_chars=60;assert.match(chapterBadge(e,e.chapters[0]).label,/60% · 已持久 · 待尾部择优/);
 pending=chapterPendingSummary(e,new Set([0]));assert.equal(pending.chars,40);assert.match(pending.label,/缺失待补齐 40 字/);
 e.chapters[0].checkpoint_soft_parts=0;e.chapters[0].checkpoint_soft_chars=0;e.chapters[0].coverage_chars=100;
 assert.match(chapterBadge(e,e.chapters[0]).label,/100% · 待组装发布/);
 e.chapters[0].ready=true;assert.match(chapterBadge(e,e.chapters[0]).label,/跳过合成/);
 e.chapters[0].ready=false;e.chapters[0].coverage_known=false;assert.equal(chapterPendingSummary(e,new Set([0])).known,false);assert.match(chapterBadge(e,e.chapters[0]).label,/断点未核对/);
 S.profileId='wav';assert.equal(chapterPendingSummary(e,new Set([0])).known,false);
 console.log('ok');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result=subprocess.run(['node','-'],input=(prelude+qc+chap+checks).encode(),capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
        self.assertIn(b'ok',result.stdout)
