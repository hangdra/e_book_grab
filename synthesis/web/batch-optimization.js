/* Static, explicitly scoped A/B evidence. Never infer counterfactual time from runtime hit counters. */
(() => {
  'use strict';
  const kinds={measured:'实测',estimated:'估算',bound:'条件上界',unknown:'未单测'};
  const number=n=>typeof n==='number'&&Number.isFinite(n);
  const validDuration=n=>number(n)&&n>=0;
  function time(n,upper=false){
    const x=Math.abs(n);
    const round=(v,places)=>upper?Math.ceil((v-1e-10)*10**places)/10**places:v;
    if(x>0&&x<.1){const digits=x<.001?3:1;return round(x*1000,digits).toFixed(digits)+' ms';}
    return round(x,2).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})+' s';
  }
  function pct(n,upper=false){const x=Math.abs(n);return upper?(Math.ceil((x-1e-10)*100)/100).toFixed(2)+'%':x>0&&x<.01?'<0.01%':x.toFixed(2)+'%';}
  function comparison(raw={},whole=false){
    const entry=raw&&typeof raw==='object'?raw:{};
    const kind=Object.hasOwn(kinds,entry.kind)?entry.kind:'unknown';
    const paired=validDuration(entry.disabled_sec)&&validDuration(entry.enabled_sec);
    const delta=paired?entry.disabled_sec-entry.enabled_sec:number(entry.saved_sec)?entry.saved_sec:null;
    const base=validDuration(entry.disabled_sec)&&entry.disabled_sec>0?entry.disabled_sec:null;
    const providedShare=whole&&['estimated','bound'].includes(kind)&&number(entry.share_pct)&&entry.share_pct>=0&&entry.share_pct<=100?entry.share_pct:null;
    // A measured value requires two actual comparable times, not a feature count.
    if(kind==='unknown'||(delta===null&&providedShare===null)||(kind==='measured'&&!paired))
      return {kind:'unknown',value:'—',ratio:'—',badge:kinds.unknown,detail:entry.note||'缺少同任务、同条件开关两态对照。',baseline:'—'};
    // An upper bound can describe at most a positive potential reduction, not a fabricated slowdown bound.
    if(kind==='bound'&&delta!==null&&delta<0)return {kind:'unknown',value:'—',ratio:'—',badge:kinds.unknown,detail:entry.note||'当前证据不足以给出可信上界。',baseline:'—'};
    const verb=delta!==null&&delta<0?'增加 ':'节省 ';
    const pref=kind==='estimated'?'约 ':kind==='bound'?'≤ ':'';
    const share=base!==null&&delta!==null?delta/base*100:providedShare;
    const ratio=share!==null?(kind==='estimated'?'≈ ':kind==='bound'?'≤ ':'')+pct(share,kind==='bound'):'—';
    const value=verb+(delta===null?'—':pref+time(delta,kind==='bound'))+(whole?' · '+ratio:'');
    const baseline=paired?'关闭 '+time(entry.disabled_sec)+' → 开启 '+time(entry.enabled_sec):
      base!==null?'关闭基准 '+time(base):'没有可用的关闭基准';
    return {kind,value,ratio,badge:kinds[kind],baseline,detail:entry.note||'限定于已说明的对照环境，不可直接套用当前任务。'};
  }
  function toggleLabel(known,checked,saving,editable){
    if(saving)return '正在提交开关状态…';
    if(!known)return '状态不可用 · 仅供基准参考';
    return (checked?'已开启 · 参照节省':'已关闭 · 开启时预期节省')+(editable?'':'（只读）');
  }
  function stringify(value,missing='暂无记录。'){
    if(Array.isArray(value))return value.filter(v=>typeof v==='string'&&v.trim()).join('\n')||missing;
    return typeof value==='string'&&value.trim()?value:missing;
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={comparison,toggleLabel};
  if(typeof document==='undefined')return;
  const root=document.querySelector('#progressCard'), rows=Array.from(root.querySelectorAll('[data-opt-row]'));
  if(!rows.length)return;
  const evidence=window.BATCH_OPTIMIZATION_EVIDENCE||{};
  const popup=document.getElementById('optInfoPopover'),popupTitle=document.getElementById('optInfoTitle'),
    body=document.getElementById('optInfoBody'),close=document.getElementById('optInfoClose');
  let current=null,pinned=false,suppressFocus=false,dismissedAnchor=null,timeout=null,raf=null;
  const clearClose=()=>{if(timeout!==null){clearTimeout(timeout);timeout=null;}};
  function rowData(row){return evidence[row.dataset.optRow]||{};}
  function updateMetric(cell,data,whole){
    const v=comparison(data,whole);
    cell.dataset.kind=v.kind;
    cell.querySelector('b').textContent=v.value;
    cell.querySelector('small').textContent=v.badge+(v.kind==='bound'?' · 非实测':'')+(whole&&v.kind!=='unknown'&&v.ratio==='—'?' · 全流程比例未知':'');
    cell.setAttribute('aria-label',(whole?'全流程节省与比例：':'单流程缩短：')+v.value+'，'+v.badge);
    cell.title=v.baseline==='—'?v.detail:v.baseline+'。'+v.detail;
  }
  function updateState(row){
    const input=row.querySelector('[data-perf]');
    const known=input.dataset.known==='true',saving=input.dataset.saving==='true';
    row.dataset.state=saving?'saving':!known?'unknown':input.checked?'on':'off';
    const state=row.querySelector('[data-opt-state]'),label=toggleLabel(known,input.checked,saving,input.dataset.flagEditable==='true');
    if(state.textContent!==label)state.textContent=label;
  }
  for(const row of rows) {
    const data=rowData(row);
    updateMetric(row.querySelector('[data-opt-metric="stage"]'),data.stage,false);
    updateMetric(row.querySelector('[data-opt-metric="total"]'),data.total,true);
    updateState(row);
  }
  document.addEventListener('batch:flags-rendered',()=>rows.forEach(updateState));
  function hide(restore=false,dismiss=false){
    clearClose();
    if(!current)return;
    const anchor=current;
    if(restore||dismiss)dismissedAnchor=anchor;
    current=null;pinned=false;popup.hidden=true;anchor.setAttribute('aria-expanded','false');
    if(restore&&anchor.isConnected){
      suppressFocus=true;anchor.focus({preventScroll:true});suppressFocus=false;
    }
  }
  function appendSection(title,description,className=''){
    const section=document.createElement('section'),h=document.createElement('h5'),p=document.createElement('p');
    if(className)section.className=className;
    h.textContent=title;p.textContent=description;section.append(h,p);body.append(section);
  }
  function comparisonText(raw,whole){
    const v=comparison(raw,whole);
    return v.badge+'：'+v.value+(v.baseline!=='—'?'\n'+v.baseline:'')+'\n'+v.detail;
  }
  function position(){
    raf=null;
    if(!current||popup.hidden)return;
    const viewport=window.visualViewport, vw=viewport?.width||innerWidth,vh=viewport?.height||innerHeight;
    const ox=viewport?.offsetLeft||0,oy=viewport?.offsetTop||0,gap=10,pad=12;
    const anchor=current.getBoundingClientRect(),pane=current.closest('[role="tabpanel"]')?.getBoundingClientRect();
    const clipTop=Math.max(oy,pane?.top??oy),clipBottom=Math.min(oy+vh,pane?.bottom??oy+vh);
    const clipLeft=Math.max(ox,pane?.left??ox),clipRight=Math.min(ox+vw,pane?.right??ox+vw);
    // An anchor scrolled out of the independent tab viewport must not leave a floating orphan.
    if(anchor.bottom<=clipTop||anchor.top>=clipBottom||anchor.right<=clipLeft||anchor.left>=clipRight||!current.getClientRects().length){hide(false);return;}
    const anchorTop=Math.max(anchor.top,clipTop),anchorBottom=Math.min(anchor.bottom,clipBottom);
    popup.style.width=Math.max(160,Math.min(440,vw-2*pad))+'px';
    popup.style.maxHeight=Math.max(100,Math.min(600,vh-2*pad))+'px';
    const box=popup.getBoundingClientRect();
    const above=anchorTop-oy-gap-pad,below=oy+vh-anchorBottom-gap-pad;
    const possibleBelow=below>=box.height||below>=above;
    const top=possibleBelow?anchorBottom+gap:anchorTop-gap-box.height;
    popup.style.left=Math.max(ox+pad,Math.min(anchor.left,ox+vw-box.width-pad))+'px';
    popup.style.top=Math.max(oy+pad,Math.min(top,oy+vh-box.height-pad))+'px';
  }
  function queuePosition(){
    if(current&&raf===null)raf=requestAnimationFrame(position);
  }
  function show(anchor,pin=false,focusPanel=false){
    // Escape/explicit close may reveal the hovered button under the popover.
    // Ignore synthetic re-entry until the pointer really leaves or the user explicitly opens it.
    if(dismissedAnchor===anchor&&!pin)return;
    if(pin)dismissedAnchor=null;
    clearClose();
    if(pinned&&current!==anchor&&!pin)return;
    if(current!==anchor) {
      hide(false);
      current=anchor;
      const row=anchor.closest('[data-opt-row]'),data=rowData(row);
      popupTitle.textContent=data.title||row.querySelector('label span').textContent;
      body.replaceChildren();
      appendSection('优化原理',stringify(data.mechanism,'暂无已验证的实现说明。'));
      appendSection('触发条件',stringify(data.trigger));
      appendSection('限制、依赖与回退',stringify(data.limits));
      appendSection('单流程缩短时间',comparisonText(data.stage,false),'opt-evidence-section');
      appendSection('全流程节省及比例',comparisonText(data.total,true),'opt-evidence-section');
      appendSection('对照证据、样本与口径',stringify(data.evidence,'没有可复核的单开关对照；不会按命中率推算。'));
      appendSection('项目实现定位',stringify(data.code),'opt-code-section');
      appendSection('读数说明','开启相比关闭；显示的是标明样本的对照值。某个开关的作用阶段与另一个开关可重叠，不能把节省时间相加；关闭时为开启后的参照预期，不代表当前已经节省。');
      popup.scrollTop=0;body.scrollTop=0;
    }
    if(pin)pinned=true;
    current.setAttribute('aria-expanded','true');popup.hidden=false;position();
    if(focusPanel)close.focus({preventScroll:true});
  }
  function scheduleClose(){
    clearClose();
    if(pinned)return;
    timeout=setTimeout(()=>{
      const active=document.activeElement;
      if(!pinned&&!popup.matches(':hover')&&!current?.matches(':hover')&&!popup.contains(active)&&active!==current)hide(false);
    },200);
  }
  for(const row of rows){
    const help=row.querySelector('[data-opt-help]');
    help.addEventListener('pointerenter',e=>{if(e.pointerType==='mouse')show(help);});
    help.addEventListener('pointerleave',scheduleClose);
    help.addEventListener('focus',()=>{if(!suppressFocus)show(help);});
    help.addEventListener('blur',()=>{if(dismissedAnchor===help)dismissedAnchor=null;scheduleClose();});
    help.addEventListener('keydown',e=>{
      if(e.key!=='Enter'&&e.key!==' '&&e.key!=='Spacebar')return;
      e.preventDefault();
      if(e.repeat)return;
      if(current===help&&pinned){hide(true);return;}
      show(help,true,true);
    });
    help.addEventListener('click',e=>{
      if(current===help&&pinned){hide(e.detail===0,true);return;}
      show(help,true,e.detail===0);
    });
  }
  popup.addEventListener('pointerenter',clearClose);
  popup.addEventListener('pointerleave',scheduleClose);
  popup.addEventListener('focusin',clearClose);
  popup.addEventListener('focusout',scheduleClose);
  close.addEventListener('click',()=>hide(popup.contains(document.activeElement),true));
  document.addEventListener('pointermove',e=>{
    if(!dismissedAnchor)return;
    const r=dismissedAnchor.getBoundingClientRect();
    if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)dismissedAnchor=null;
  },{capture:true,passive:true});
  document.addEventListener('pointerdown',e=>{
    if(current&&!popup.contains(e.target)&&!current.contains(e.target)){
      // Clicking a different question-mark still opens that question in its click handler.
      hide(false);
    }
  });
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape'&&current){e.preventDefault();hide(true);}
  });
  document.addEventListener('batch:diagnostic-view',event=>{if(event.detail?.id!=='pane-flags')hide(false);});
  document.querySelector('#diagnostics').addEventListener('toggle',e=>{if(!e.currentTarget.open)hide(false);});
  window.addEventListener('resize',queuePosition,{passive:true});
  window.addEventListener('scroll',queuePosition,{passive:true,capture:true});
  window.visualViewport?.addEventListener('resize',queuePosition,{passive:true});
  window.visualViewport?.addEventListener('scroll',queuePosition,{passive:true});
})();
