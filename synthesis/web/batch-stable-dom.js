/* Live dashboard DOM patches: only mutate changed leaf text, retain row identity and text selections. */
(() => {
 'use strict';
 const pendingText=new Map(),pendingHidden=new Map(),pendingStructure=new Map(),pendingVisual=new Map(),pendingAttr=new Map(),pendingClass=new Map();
 let scheduled=false,manual=false,pointer=null,flushing=false;
 const progress=()=>document.getElementById('progressCard');
 const toolbar=()=>document.getElementById('dashCopyToolbar');
 function locked(){return manual||pointer!==null||selectedIn(progress());}
 function protectedNode(node){return !flushing&&node?.isConnected&&Boolean(progress()&&node.closest?.('.wrap'))&&!toolbar()?.contains(node)&&locked();}
 function cue(){
   const card=progress(),button=document.getElementById('dashCopyBtn'),status=document.getElementById('dashCopyStatus');
   if(!card||!button||!status)return;
   const on=locked();
   card.classList.toggle('copy-protected',on);
   const label=on?'恢复看板刷新':'暂停看板刷新';
   const message=manual?'复制模式：已手动暂停':on?'框选保护中 · 显示暂定格':'实时展示 · 框选自动保护';
   if(button.textContent!==label)button.textContent=label;
   if(status.textContent!==message)status.textContent=message;
   if(button.getAttribute('aria-pressed')!==String(manual))button.setAttribute('aria-pressed',String(manual));
 }
 function visualCommit(key,fn){
   if(!flushing&&locked()){pendingVisual.set(key,fn);return;}
   pendingVisual.delete(key);return fn();
 }
 function selectedIn(node){
   try {
     const s=document.getSelection();
     if(!s||s.isCollapsed||!s.rangeCount||!node?.isConnected)return false;
     for(let i=0;i<s.rangeCount;i++)if(s.getRangeAt(i).intersectsNode(node))return true;
   }catch{}
   return false;
 }
 function leafText(el,value) {
   const next=value==null?'':String(value);
   if(el.textContent===next){pendingText.delete(el);return;}
   if(protectedNode(el)||selectedIn(el)){pendingText.set(el,next);return;}
   pendingText.delete(el);
   // Preserve the existing Text node rather than replacing its parent/Range boundary.
   if(el.childNodes.length===1&&el.firstChild.nodeType===Node.TEXT_NODE)el.firstChild.nodeValue=next;
   else if(!el.firstChild)el.append(document.createTextNode(next));
   else el.textContent=next;
 }
 function patchKeyed(parent,items,create,update,{force=false}={}){
   const job={items,create,update,force};
   if(protectedNode(parent)){pendingStructure.set(parent,job);return false;}
   const old=Array.from(parent.children);
   const map=new Map(old.filter(n=>n.dataset.stableKey!==undefined).map(n=>[n.dataset.stableKey,n]));
   const desired=items.map(item=>String(item.key));
   const loose=Array.from(parent.childNodes).filter(n=>n.nodeType===Node.TEXT_NODE&&n.nodeValue.trim());
   const same=!loose.length&&old.length===desired.length&&old.every((el,i)=>el.dataset.stableKey===desired[i]);
   // If a poll adds/removes/reorders rows intersecting a selection, defer topology only;
   // refresh unchanged rows and unselected cells now. Explicit navigation may force replacement.
   if(!same&&!force&&selectedIn(parent)){
     for(let i=0;i<items.length;i++){const row=map.get(desired[i]);if(row)update(row,items[i]);}
     pendingStructure.set(parent,job);return false;
   }
   pendingStructure.delete(parent);
   const top=parent.scrollTop,left=parent.scrollLeft,focus=document.activeElement;
   const restoreFocus=focus&&parent.contains(focus);
   const next=[];
   for(let i=0;i<items.length;i++){
     let row=map.get(desired[i]);
     if(!row){row=create(items[i]);row.dataset.stableKey=desired[i];}
     update(row,items[i]);next.push(row);
   }
   if(!same){
     for(const node of loose)node.remove();
     const keep=new Set(next);
     for(const row of old)if(!keep.has(row))row.remove();
     next.forEach((row,i)=>{
       const before=parent.children[i]||null;
       if(row!==before){
         if(row.parentNode===parent&&typeof parent.moveBefore==='function')parent.moveBefore(row,before);
         else parent.insertBefore(row,before);
       }
     });
     if(restoreFocus&&focus.isConnected&&document.activeElement!==focus)focus.focus({preventScroll:true});
     if(parent.scrollTop!==top)parent.scrollTop=top;
     if(parent.scrollLeft!==left)parent.scrollLeft=left;
   }
   return true;
 }
 function setFacts(el,value){
   const parts=String(value??'').split(' · '),items=[];
   parts.forEach((part,index)=>{
     if(index)items.push({key:'sep-'+index,sep:true,text:' · '});
     items.push({key:'fact-'+index,sep:false,text:part});
   });
   patchKeyed(el,items,item=>{
     const span=document.createElement('span');
     span.className=item.sep?'fact-sep':'fact';
     return span;
   },(span,item)=>leafText(span,item.text));
 }
 function setText(el,value){
   if(!el)return;
   if(el.hasAttribute('data-facts')){setFacts(el,value);return;}
   leafText(el,value);
 }
 function setHidden(el,hidden){
   if(!el)return;
   hidden=Boolean(hidden);
   if(el.hidden===hidden){pendingHidden.delete(el);return;}
   if(protectedNode(el)||(hidden&&selectedIn(el))){pendingHidden.set(el,hidden);return;}
   pendingHidden.delete(el);el.hidden=hidden;
 }
 function setAttr(el,name,value){
   const next=String(value);
   if(protectedNode(el)){
      const m=pendingAttr.get(el)||new Map();m.set(name,next);pendingAttr.set(el,m);return;
   }
   const m=pendingAttr.get(el);if(m){m.delete(name);if(!m.size)pendingAttr.delete(el);}
   if(el.getAttribute(name)!==next)el.setAttribute(name,next);
 }
 function setClass(el,value){
   if(protectedNode(el)){pendingClass.set(el,value);return;}
   pendingClass.delete(el);if(el.className!==value)el.className=value;
 }
 function tableRows(body,items){
   const header=body.closest('table')?.tHead?.rows[0];
   patchKeyed(body,items,()=>document.createElement('tr'),(row,item)=>{
     const values=item.values;
     while(row.cells.length<values.length)row.insertCell();
     while(row.cells.length>values.length)row.deleteCell(-1);
     values.forEach((v,i)=>leafText(row.cells[i],v));
     const span=item.colspan||1;if(row.cells[0].colSpan!==span)row.cells[0].colSpan=span;
     setClass(row.cells[0],item.colspan?'table-empty':'');
     if(header){
       const title=values.map((v,i)=>(header.cells[i]?.textContent||'')+'：'+row.cells[i].textContent).join('；');
       setAttr(row,'title',title);
     }
   });
 }
 function flush(){
   scheduled=false;
   if(locked()){cue();return;}
   flushing=true;
   // Apply one latest render per channel, not every historical tick.
   const jobs=Array.from(pendingVisual.values());pendingVisual.clear();
   try{for(const fn of jobs)try{fn();}catch(err){console.error('dashboard deferred render',err);}}
   finally{flushing=false;}
   // Structure may detach outdated leaf nodes. Drop pending entries for detached nodes.
   for(const [el,job] of Array.from(pendingStructure)){
     if(!el.isConnected){pendingStructure.delete(el);continue;}
     if(!selectedIn(el))patchKeyed(el,job.items,job.create,job.update,{force:job.force});
   }
   for(const [el,value] of Array.from(pendingText)){
     if(!el.isConnected){pendingText.delete(el);continue;}
     if(!selectedIn(el))leafText(el,value);
   }
   for(const [el,m] of Array.from(pendingAttr)){
     if(!el.isConnected){pendingAttr.delete(el);continue;}
     for(const [name,value] of Array.from(m))setAttr(el,name,value);
   }
   for(const [el,value] of Array.from(pendingClass)){
     if(!el.isConnected){pendingClass.delete(el);continue;}
     setClass(el,value);
   }
   for(const [el,value] of Array.from(pendingHidden)){
     if(!el.isConnected){pendingHidden.delete(el);continue;}
     if(!selectedIn(el))setHidden(el,value);
   }
   cue();
 }
 function schedule(){
   cue();
   if(!locked()&&!scheduled&&(pendingVisual.size||pendingText.size||pendingStructure.size||pendingHidden.size||pendingAttr.size||pendingClass.size)){
     scheduled=true;requestAnimationFrame(flush);
   }
 }
 function clearRange(){
   const selection=document.getSelection();
   if(selectedIn(progress()))selection?.removeAllRanges();
 }
 function resume(clear=true){
   manual=false;pointer=null;if(clear)clearRange();cue();if(!locked())flush();
 }
 function isControl(el){return el?.closest?.('button,input,select,textarea,summary,a,[role="tab"],[contenteditable="true"],.help');}
 function viewOnly(el){return el?.matches?.('summary,[role="tab"],[data-opt-help],#optInfoClose,.help')||el?.closest?.('#optInfoPopover');}
 document.addEventListener('pointerdown',event=>{
   const card=progress(),target=event.target?.closest?event.target:null;
   if(!card||!target||event.button!==0||event.isPrimary===false)return;
   if(toolbar()?.contains(target))return;
   const control=isControl(target);
   if(control){
     // Explicit user actions (especially stop/start/delete and switches) use fresh state.
     // A manual copy mode may remain across tab navigation / an explanation popover.
     if(locked()&&(!manual||!viewOnly(control)))resume(true);
     else if(!manual&&selectedIn(card))resume(true);
     return;
   }
   if(card.contains(target)){pointer=event.pointerId;cue();}
 },true);
 function endPointer(event){
   if(pointer!==null&&(event.pointerId===undefined||pointer===event.pointerId)){pointer=null;schedule();}
 }
 window.addEventListener('pointerup',endPointer,true);
 window.addEventListener('pointercancel',endPointer,true);
 window.addEventListener('lostpointercapture',endPointer,true);
 window.addEventListener('pointermove',e=>{if(pointer===e.pointerId&&e.pointerType==='mouse'&&e.buttons===0)endPointer(e);},true);
 window.addEventListener('blur',()=>{pointer=null;schedule();});
 document.addEventListener('visibilitychange',()=>{if(document.hidden)pointer=null;schedule();});
 document.addEventListener('selectionchange',schedule);
 document.addEventListener('keydown',event=>{
   if(event.key==='Escape'&&locked()){resume(true);return;}
   const control=isControl(event.target);
   if(control&&!toolbar()?.contains(control)&&!viewOnly(control)&&locked()&&(event.key==='Enter'||event.key===' '))resume(true);
 },true);
 function init(){
   const button=document.getElementById('dashCopyBtn');
   if(button)button.addEventListener('click',()=>{
     if(locked())resume(true);else {manual=true;cue();}
   });
   cue();
 }
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init,{once:true});else init();
 window.BatchStableDOM={setText,setHidden,setAttr,setClass,patchKeyed,tableRows,selectedIn,visualCommit,locked};
})();
