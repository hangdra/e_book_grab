const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const html=fs.readFileSync(path.join(__dirname,'../synthesis/web/batch.html'),'utf8');
const start=html.indexOf('  function checkpointQuota(');
const end=html.indexOf('  function renderCheckpointQueue(',start);
assert.ok(start>=0 && end>start);
const context=vm.createContext({measured:n=>n!==null && n!==undefined && n!=='' && Number.isFinite(Number(n))});
vm.runInContext(html.slice(start,end),context);
const status=context.checkpointPressureStatus;
const q=(parts=0,tasks=0,pcm=0,extra={})=>({inflight_parts:parts,part_limit:64,capacity_wait_ms:0,drain_wait_ms:0,inflight_tasks:tasks,task_limit:64,inflight_pcm_bytes:pcm*1048576,pcm_byte_limit:32*1048576,...extra});
test('current pressure ignores historical waits and peaks after queue recovers',()=>{
  assert.equal(status(true,q(38,15,9,{peak_parts:64,peak_tasks:64,producer_wait_ms:60000}),{phase:'engine_qc',elapsed_ms:120000}).color,'');
  assert.equal(status(true,q(38,10,8),{phase:'checkpoint_wait',elapsed_ms:279}).color,'');
  assert.equal(status(false,q(64,64,32),{phase:'checkpoint_wait',elapsed_ms:60000}).color,'');
});
test('capacity high water and directly sampled producer waiting are independent',()=>{
  const full=status(true,q(64,62,9.56),{phase:'engine_qc',elapsed_ms:5000});
  assert.equal(full.color,'warn');
  assert.match(full.label,/语料片段 64 \/ 64（100.0%）/);
  assert.match(full.label,/编码提交任务 62 \/ 64（96.9%）/);
  assert.doesNotMatch(full.label,/原 PCM/);
  assert.match(full.label,/未观测到生产者当前等待/);
  const waiting=status(true,q(0,1,1),{phase:'checkpoint_wait',elapsed_ms:4000});
  assert.equal(waiting.color,'danger');
  assert.match(waiting.label,/当前等待持久提交 4.0 秒/);
  assert.doesNotMatch(waiting.label,/高水位/);
  const both=status(true,q(0,64,32),{phase:'checkpoint_wait',elapsed_ms:4500});
  assert.equal(both.color,'danger');
  assert.match(both.label,/编码提交任务 64 \/ 64/);
  assert.match(both.label,/原 PCM 32.00 \/ 32.00 MiB（100.0%）/);
  assert.equal(status(true,q(48,0,0),{}).color,'warn');
  assert.equal(status(true,{},{}).color,'');
  assert.equal(status(true,{inflight_parts:100,part_limit:0},{}).color,'');
  assert.match(status(true,q(0,0,0),{}).label,/未接近已知限额/);
});

test('normal checkpoint drain and old undifferentiated waits are not capacity alarms',()=>{
  const draining=status(true,q(0,0,0),{phase:'checkpoint_drain',elapsed_ms:15000});
  assert.equal(draining.color,'');assert.match(draining.label,/冲刷缓存 \/ 收尾 15.0 秒/);
  assert.equal(status(true,q(64,60,0),{phase:'checkpoint_drain',elapsed_ms:15000}).color,'warn');
  const old=status(true,{inflight_parts:64,part_limit:64},{phase:'checkpoint_wait',elapsed_ms:15000});
  assert.equal(old.color,'warn');assert.match(old.label,/旧服务未区分容量等待与收尾/);
  assert.match(context.checkpointCumulativeWait({capacity_wait_ms:100,drain_wait_ms:45,producer_wait_ms:145}),/容量背压 100.0 ms.*收尾等待 45.0 ms/);
  assert.match(context.checkpointCumulativeWait({producer_wait_ms:145}),/旧口径合计.*145.0 ms/);
});
test('recent blocked wall time comes only from complete same-window samples',()=>{
  const fn=context.checkpointWaitPresentation;
  assert.equal(fn({window_sec:10,producer_wait_ms:80000},true).value,'—');
  assert.match(fn({window_wait_complete:false,window_wait_ms:9000,window_wait_ratio:.9,window_sec:10},true).detail,/不完整/);
  assert.equal(fn({window_wait_complete:false,window_wait_ms:9000,window_wait_ratio:.9,window_sec:10},true).value,'—');
  assert.equal(fn({capacity_wait_ms:5,drain_wait_ms:9,window_wait_complete:true,window_wait_ms:null,window_wait_ratio:null,window_sec:0},true).value,'—');
  assert.equal(fn({capacity_wait_ms:5,drain_wait_ms:9,window_wait_complete:true,window_wait_ms:0,window_wait_ratio:0,window_sec:10},true).value,'0.00 s / 0.0%');
  assert.equal(fn({capacity_wait_ms:5,drain_wait_ms:9,window_wait_complete:true,window_wait_ms:2250,window_wait_ratio:.225,window_sec:10},true).value,'2.25 s / 22.5%');
  assert.match(fn({capacity_wait_ms:5,drain_wait_ms:9,window_wait_complete:true,window_wait_ms:2250,window_wait_ratio:.225,window_sec:10},false).label,/上次任务末尾/);
});
test('RAM admission shrink is not a queue leak and configured limit is separate',()=>{
  const fn=context.checkpointLimitsPresentation;
  assert.equal(fn({pcm_byte_limit:32*1048576,inflight_pcm_bytes:30*1048576}).reduced,false);
  const limited=fn({configured_pcm_byte_limit:128*1048576,pcm_byte_limit:64*1048576,inflight_pcm_bytes:96*1048576});
  assert.equal(limited.reduced,true);
  assert.match(limited.detail,/硬限额 128.00 MiB.*有效准入 64.00 MiB/);
  assert.match(limited.detail,/96.00 MiB.*排空后再接纳/);
  assert.doesNotMatch(fn({configured_pcm_byte_limit:64*1048576,pcm_byte_limit:64*1048576,inflight_pcm_bytes:70*1048576}).detail,/收紧/);
});

const stagesStart=html.indexOf('  const softTailStages=');
const stagesEnd=html.indexOf('  function renderHandoffWindow(',stagesStart);
vm.runInContext(`const phaseLabels={engine_qc:'推理 / 质检（旧口径）',engine_infer:'引擎窗口',quality_delivery:'CPU 质检 / 结果交接'}; const metric=(n,d=0)=>measured(n)?Number(n).toFixed(d):'—'; const quotient=(a,b)=>measured(a)&&measured(b)&&Number(b)>0?Number(a)/Number(b):null;`,context);
vm.runInContext(html.slice(stagesStart,stagesEnd),context);
test('producer snapshot distinguishes engine, CPU handoff, and legacy combined phase',()=>{
  const fn=context.producerStagePresentation;
  const sample=phase=>({active:true,phases:{producer:{phase,elapsed_ms:1100}}});
  assert.match(fn(sample('engine_infer')).label,/引擎窗口.*1.1 s/);
  assert.match(fn(sample('engine_infer')).detail,/不等于纯 GPU/);
  assert.match(fn(sample('quality_delivery')).label,/CPU 质检/);
  assert.match(fn(sample('quality_delivery')).detail,/引擎窗口已经返回/);
  assert.match(fn(sample('engine_qc')).detail,/不能判断正在 GPU 推理还是 CPU 质检/);
  assert.equal(fn({...sample('quality_delivery'),active:false}).detail,'');
});
test('handoff uses actual bounded event window, never substitutes lifetime cumulative or zero',()=>{
  const fn=context.handoffWindowPresentation;
  assert.equal(fn({}).hasWindow,false);
  assert.match(fn({active:true,phases:{producer:{phase:'engine_qc'}}}).scope,/旧服务/);
  assert.equal(fn({active:true,stages:{engine_infer:{calls:24,elapsed_ms:200000,items:3072}}}).hasWindow,false);
  const v=fn({active:true,window_events:45,window_stages:{engine_infer:{calls:4,elapsed_ms:22000,items:512},quality_check:{calls:4,elapsed_ms:5600,items:500}}});
  assert.equal(v.hasWindow,true);assert.match(v.scope,/45 条流水线事件（非固定时间窗）/);
  assert.equal(v.measuredRows.find(x=>x.key==='quality_check').x.items,500);
  assert.equal(v.measuredRows.find(x=>x.key==='retry_result_delivery').x.elapsed_ms,undefined);
});

const poolStart=html.indexOf('/* POOL_SUMMARY_BEGIN */');
const poolEnd=html.indexOf('/* POOL_SUMMARY_END */',poolStart);
vm.runInContext(html.slice(poolStart,poolEnd),context);
test('pool summary single flight, success cadence, stale and failure cache; never fake zero',async()=>{
  let t=100000,requests=0,resolve,last;
  const request=()=>{requests++;return new Promise(r=>resolve=r)};
  const controller=context.createPoolSummaryController({now:()=>t,request,draw:x=>last=x});
  const a=controller.refresh(),b=controller.refresh();
  assert.equal(a,b);
  await Promise.resolve();
  assert.equal(requests,1);assert.match(last.status,/后台采样中/);assert.match(last.scope,/独立资产 —/);
  resolve({available:false,refreshing:true,enabled:true,stale:true});await a;
  assert.match(last.status,/后台采样中/);
  t+=3000;await controller.refresh();assert.equal(requests,1);
  t+=1000;const fresh=controller.refresh();await Promise.resolve();
  assert.equal(requests,2);resolve({available:true,enabled:true,sampled_at:103,age_sec:1,stale:false,assets:0,references:12,bytes:1048576});await fresh;
  assert.match(last.scope,/独立资产 0 \/ 引用 12/);
  assert.match(last.scope,/资产包 —/);assert.match(last.scope,/压缩 BLOB 1.00 MiB/);
  assert.match(last.status,/缓存样本/);assert.equal(last.stale,false);
  t+=29000;await controller.refresh();assert.equal(requests,2);assert.equal(last.stale,true);
  t+=1000;const stale=controller.refresh();await Promise.resolve();
  resolve({available:false,refresh_failed:true,stale:true});await stale;
  assert.match(last.status,/陈旧/);assert.match(last.status,/刷新失败/);assert.match(last.scope,/独立资产 0/);
  t+=9000;await controller.refresh();assert.equal(requests,3);
});
test('old server 404 is explicit; no retry flood and no expensive exact URL',async()=>{
  let t=0,calls=0,last;
  const err=new Error('not found');err.status=404;
  const c=context.createPoolSummaryController({now:()=>t,request:async()=>{calls++;throw err;},draw:x=>last=x});
  await c.refresh();
  assert.match(last.status,/未提供轻量摘要接口/);assert.match(last.scope,/独立资产 —/);
  t=30000;await c.refresh();assert.equal(calls,1);
  t=60000;await c.refresh();assert.equal(calls,2);
  assert.doesNotMatch(html,/api\(['"]\/api\/v1\/reader\/pool\/stats['"]/);
});
const qcStart=html.indexOf('/* QC_ASYNC_BEGIN */');
const qcEnd=html.indexOf('/* QC_ASYNC_END */',qcStart);
vm.runInContext(html.slice(qcStart,qcEnd),context);
test('independent async QC is not SQL backpressure; account raw, returned and reserved separately',()=>{
  const fn=context.qcAsyncPresentation,mb=n=>n*1048576;
  assert.equal(fn({active:true}).enabled,false);
  assert.equal(fn({qc:{enabled:false,pending_windows:0}}).enabled,false);
  const q={enabled:true,pending_windows:2,window_limit:2,pending_parts:256,active_windows:1,pending_pcm_bytes:mb(40),slow_pcm_bytes:mb(8),pcm_byte_limit:mb(64),combined_pcm_bytes:mb(68),combined_reserved_bytes:mb(100),generation_reserved_bytes:mb(32),returned_pcm_bytes:mb(12),peak_generation_reserved_bytes:mb(48),gpu_qc_overlap_ms:2000,completed_windows:3,delivery_latency_ms:4500,delivery_max_latency_ms:2000,capacity_waits:1,capacity_wait_ms:99,drain_waits:2,drain_wait_ms:12,slow_waits:1,slow_wait_ms:3};
  let p={active:true,elapsed_ms:10000,qc:q,phases:{producer:{phase:'engine_infer',elapsed_ms:1000},qc:{phase:'checkpoint_wait',elapsed_ms:5000}}};
  let v=fn(p);
  assert.equal(v.enabled,true);assert.equal(v.capacityLive,false);assert.match(v.live,/未观测到主生产者/);
  assert.equal(v.window,'2 / 2（100.0%）');assert.equal(v.raw,'48.00 / 64.00 MiB（75.0%）');assert.equal(v.memory,'68.00 MiB / 100.00 MiB');
  assert.equal(v.overlap,'2.00 s / 20.0%任务墙时');
  assert.match(v.values.qcLatency,/4500.0 ms \/ 均值 1500.0 ms \/ 最长 2000.0 ms/);
  assert.equal(v.values.qcPeakGenerationBytes,'48.00 MiB');
  const local=status(true,{...q,capacity_wait_ms:0,drain_wait_ms:0},{phase:'checkpoint_wait',elapsed_ms:5000},'QC 工作线程');
  assert.equal(local.color,'danger');assert.match(local.label,/不能直接认定 GPU/);
  p.phases.producer={phase:'qc_capacity_wait',elapsed_ms:1100};v=fn(p);assert.equal(v.capacityLive,true);assert.match(v.live,/容量 \/ 内存准入 1.1 s/);
  p.phases.producer={phase:'qc_drain',elapsed_ms:2000};assert.equal(fn(p).capacityLive,false);assert.match(fn(p).live,/正常排空收尾/);
  p.phases.producer={phase:'qc_slow_wait',elapsed_ms:100};assert.match(fn(p).live,/慢速候选择优/);
  const missing=fn({active:true,qc:{enabled:true}});assert.equal(missing.window,'— / —');assert.equal(missing.overlap,'—');
});

const engineStart=html.indexOf('/* ENGINE_DETAIL_BEGIN */');
const engineEnd=html.indexOf('/* ENGINE_DETAIL_END */',engineStart);
vm.runInContext(html.slice(engineStart,engineEnd),context);
test('exclusive host engine detail distinguishes recent, lifetime, current and event coverage',()=>{
  const fn=context.engineDetailPresentation;
  assert.equal(fn(undefined,true,true).available,false);
  assert.match(fn({available:false,source:'host_exclusive_wall'},true,false).status,/关闭/);
  const d={available:true,source:'host_exclusive_wall',current:{id:2,rows:128,phase:'codec_decode',phase_ms:415,elapsed_ms:2500,gap_ms:43},
    last:{id:1,rows:128,elapsed_ms:5000,gap_ms:null,status:'ok',stages:{autoregression:{calls:2,elapsed_ms:3000}},codec:{group_sizes:{1:3,8:2},groups:5,items:19,valid_frames:900,padded_frames:1000,max_batch:8,d2h_copies:5,d2h_bytes:1048576,cuda_ms:255,cuda_samples:2,cuda_expected:5},counters:{}},
    completed:1,totals:{autoregression:{calls:2,elapsed_ms:3000}}};
  const x=fn(d,true,true);assert.equal(x.available,true);assert.match(x.phase,/Codec 解码 · 415.0 ms/);
  assert.equal(x.gap,'43.0 ms');assert.match(x.codec,/1条\/组 × 3组 \/ 8条\/组 × 2组/);assert.match(x.codec,/padding 10.0%/);
  assert.match(x.events,/2 \/ 5（40.0%）/);assert.match(x.stages[0].values[2],/3000.0 ms/);
  assert.match(x.last,/缓存释放 — 次/);
  const old=fn({...d,current:null},false,true);assert.equal(old.now,null);assert.match(old.status,/上次任务/);
  const noCodec=fn({...d,last:{id:1,rows:1,status:'ok',elapsed_ms:10,stages:{}}},true,true);assert.match(noCodec.codec,/解码分组 —/);
});


test('active first engine call exposes closed intervals and real decode deliveries, without faking returned calls or double-counting',()=>{
  const fn=context.engineDetailPresentation;
  const codec={group_sizes:{2:1},groups:1,items:2,max_batch:2,frame_budget:1000,valid_frames:90,padded_frames:100,d2h_copies:1,d2h_bytes:4096,model_host_ms:12,cuda_samples:1,cuda_expected:2};
  const stages={autoregression:{calls:3,elapsed_ms:600},codec_decode:{calls:2,elapsed_ms:40}};
  const events=Array.from({length:8},(_,i)=>({id:3+i,call_id:1,at_ms:200+i*100,codec}));
  const d={available:true,source:'host_exclusive_wall',stage_totals_scope:'completed_intervals_including_current',codec_scope:'completed_decode_deliveries',
    current:{id:1,rows:512,phase:'autoregression',phase_ms:80,elapsed_ms:800,stages,codec:{items:20},counters:{actual_cuda_cache_releases:1}},
    completed:0,last:null,recent:[],totals:stages,codec_completed:10,codec_recent:events,codec_last:events.at(-1),
    codec_totals:{...codec,items:20,groups:10,group_sizes:{2:10},d2h_copies:10,d2h_bytes:40960,valid_frames:900,padded_frames:1000}};
  const x=fn(d,true,true);
  assert.match(x.status,/已结束引擎调用 0 次 · 已完成解码交付 10 次/);
  assert.match(x.stageSource,/运行中 #1.*不重复相加/);
  assert.match(x.stageSource,/缓存释放 1 次/);
  const ar=x.stages.find(r=>r.key==='autoregression');
  assert.deepEqual(Array.from(ar.values.slice(1)),['3','600.0 ms','3','600.0 ms']);
  assert.match(x.recent[0].values[0],/暂无已结束窗口/);
  assert.equal(x.codecRecent.length,8);assert.equal(x.codecRecent[0].values[0],'#3');assert.equal(x.codecRecent.at(-1).values[0],'#10');
  assert.match(x.codecScope,/最新解码交付 #10 · 调用 #1/);
  assert.match(x.codec,/条目 2/);assert.match(x.codecTotals,/20 条解码输入 \/ 10 组/);
  const empty=fn({...d,current:{...d.current,stages:{}},last:{stages:{autoregression:{calls:99,elapsed_ms:999}}}},true,true);
  assert.equal(empty.stages.find(r=>r.key==='autoregression').values[1],'—');
  assert.equal(empty.stages.find(r=>r.key==='autoregression').values[3],'3');
  const frozen=fn({...d,current:null,unreturned:{...d.current,state:'observation_frozen'}},false,true);
  assert.match(frozen.stageSource,/未返回 · 冻结观测 #1/);assert.match(frozen.phase,/冻结/);
  assert.match(frozen.recent[0].values[0],/暂无已结束窗口/);
  assert.equal(frozen.now,null);
  const old=fn({...d,current:{id:4,phase:'codec_decode'},last:{id:3,stages:{autoregression:{calls:2,elapsed_ms:300}},codec},
     codec_recent:undefined,codec_last:undefined,codec_completed:undefined,stage_totals_scope:undefined},true,true);
  assert.equal(old.decodeEvents,false);assert.match(old.codecScope,/最近已返回调用.*旧版/);assert.match(old.stageSource,/旧版任务累计仅含已返回/);
});

const retryStart=html.indexOf('  const validRetryCount=');
const retryEnd=html.indexOf('  function schedulePoll()',retryStart);
assert.ok(retryStart>=0 && retryEnd>retryStart);
const fields=new Map();
const renderContext=vm.createContext({
  fmtInt:n=>Number(n||0).toLocaleString('zh-CN'),fmtTime:n=>n==null?'—':String(n),
  $:selector=>{if(!fields.has(selector)) fields.set(selector,{style:{}});return fields.get(selector);},
  visualCommit:(_key,fn)=>fn(),visualLocked:()=>false,
  stableText:(el,v)=>{el.textContent=String(v??'');},stableHidden:(el,v)=>{el.hidden=!!v;},
  currentFailureSource:()=>{},progressSource:()=>null,renderJobRtf:()=>{},
  selectedPendingSentences:()=>10,selectedPendingChars:()=>100,
  completionLabel:status=>status,window:{}
});
vm.runInContext(html.slice(retryStart,retryEnd),renderContext);
const render=renderContext.renderJob;
const retryPresentation=renderContext.retryProgressPresentation;
test('retry stage, pending parts and actual attempts are distinct and compatible',()=>{
  assert.match(retryPresentation(null),/空闲.*待重试 —.*已实际重试 —/);
  assert.match(retryPresentation({status:'running',qc_failures:5}),/无阶段数据.*待重试 —.*已实际重试 —/);
  assert.match(retryPresentation({retry_phase:'first_pass',retry_pending:7,retry_attempted:0}),/首轮合成.*待重试 7.*已实际重试 0/);
  assert.match(retryPresentation({retry_phase:'retry',retry_pending:0,retry_attempted:9}),/集中重试.*待重试 0.*已实际重试 9/);
  assert.match(retryPresentation({retry_phase:'idle',retry_pending:2,retry_attempted:null}),/空闲.*待重试 2.*已实际重试 —/);
});
test('batch regeneration counts remaining occurrences separately from attempts',()=>{
  const job={status:'running',retry_phase:'retry',retry_total:10,retry_pending:2,retry_soft_pending:1,
    retry_attempted:12,retry_soft_attempted:2,task_chars_total:10000,task_chars_done:9900};
  render(job);
  assert.match(fields.get('#phaseLine').textContent,/本批次重生成.*已处理 7\/10.*剩余 3 个片段.*已尝试 14 次/);
  render({...job,retry_pending:0,retry_soft_pending:0});
  assert.match(fields.get('#phaseLine').textContent,/已处理 10\/10.*剩余 0/);
  render({...job,retry_total:undefined});
  assert.doesNotMatch(fields.get('#phaseLine').textContent,/已处理|NaN/);
});
test('rendered passing progress excludes pending retries and terminal failures',()=>{
  const progress={task_chars_total:100,task_sentences_total:10,task_chars_done:60,task_sentences_done:6,qc_failures:8};
  render({...progress,status:'running',retry_phase:'first_pass',retry_pending:4,retry_attempted:0});
  assert.match(fields.get('#retryProgress').textContent,/首轮合成.*待重试 4/);
  assert.equal(fields.get('#percent').textContent,'60.0%');
  assert.equal(fields.get('#qcFailStat').textContent,'8');
  render({...progress,status:'completed_with_failures',retry_phase:'idle',retry_pending:0,retry_attempted:4});
  assert.equal(fields.get('#percent').textContent,'60.0%');
  assert.match(fields.get('#sentenceLine').textContent,/6 \/ 10/);
  assert.match(fields.get('#retryProgress').textContent,/空闲.*待重试 0.*已实际重试 4/);
  render({...progress,status:'done',task_sentences_done:0,task_chars_done:0});
  assert.equal(fields.get('#percent').textContent,'0.0%');
  render(null,true);
  assert.match(fields.get('#retryProgress').textContent,/空闲.*待重试 —/);
  assert.equal(fields.get('#qcFailStat').textContent,'—');
});

test('slow candidate telemetry is separate from hard retries and finalized main progress',()=>{
  const view=renderContext.softRetryPresentation;
  const soft={retry_soft_pending:3,retry_soft_attempted:7,retry_soft_finalized:2};
  assert.equal(view({}).known,false);
  const knownZero=view({retry_soft_pending:0});
  assert.equal(knownZero.known,true);assert.equal(knownZero.pending,'0');assert.equal(knownZero.attempted,'—');
  assert.equal(view({retry_soft_pending:'0',retry_soft_attempted:-1,retry_soft_finalized:null}).known,false);
  const job={status:'running',task_chars_total:100,task_chars_done:70,task_sentences_total:10,task_sentences_done:7,
    retry_phase:'first_pass',retry_pending:1,retry_attempted:0,...soft};
  render(job);
  assert.equal(fields.get('#percent').textContent,'70.0%');
  assert.equal(fields.get('#softRetryPanel').hidden,false);
  assert.equal(fields.get('#softRetryPending').textContent,'3');
  assert.equal(fields.get('#softRetryAttempted').textContent,'7');
  assert.equal(fields.get('#softRetryFinalized').textContent,'2');
  assert.match(fields.get('#retryProgress').textContent,/硬失败待重试 1.*硬失败已实际重试 0/);
  assert.match(fields.get('#checkpointProgress').textContent,/已定稿合格语料 7.*待择优慢速候选/);
  render({...job,status:'stopped',retry_phase:'idle'});
  assert.match(fields.get('#softRetryScope').textContent,/上次任务/);
  assert.match(fields.get('#softRetryDetail').textContent,/续跑时恢复/);
  render({...job,retry_soft_pending:undefined,retry_soft_attempted:undefined,retry_soft_finalized:undefined});
  assert.equal(fields.get('#softRetryPanel').hidden,true);
  assert.match(fields.get('#retryProgress').textContent,/未提供独立慢速候选/);
  render(null,true);
  assert.equal(fields.get('#softRetryPanel').hidden,true);
});
test('soft tail pipeline only reports engine wall and event-only occurrences without fabricated milliseconds',()=>{
  const stageRows=context.softTailStageRows({soft_tail_attempt:{calls:2,items:3,elapsed_ms:1700},
    soft_candidate_commit:{calls:7,items:7,elapsed_ms:0},soft_tail_finalized:{calls:1,items:8,elapsed_ms:0}});
  const row=key=>stageRows.find(r=>r.key===key).values;
  assert.deepEqual(Array.from(row('soft_tail_attempt').slice(1)),['2','1700.0','3','1.5','—']);
  assert.deepEqual(Array.from(row('soft_candidate_commit').slice(1)),['7','—','7','—','—']);
  assert.deepEqual(Array.from(row('soft_tail_finalized').slice(1)),['1','—','8','—','—']);
  assert.deepEqual(Array.from(row('soft_tail_replaced').slice(1)),['—','—','—','—','—']);
});
test('pool global pending slow references are a measured subset, not task count or inferred zero',()=>{
  const state={sample:{sampled_at:1,pending_refs:30,pending_soft_refs:5},baseAge:0,receivedAt:1000};
  const fn=context.poolSummaryPresentation;
  assert.match(fn(state,1000).soft,/候选位置 5.*子集/);
  assert.match(fn({...state,sample:{...state.sample,pending_soft_refs:0}},1000).soft,/候选位置 0/);
  assert.match(fn({...state,sample:{...state.sample,pending_soft_refs:null}},1000).soft,/候选位置 —/);
});
