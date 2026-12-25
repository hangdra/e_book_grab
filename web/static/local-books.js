(() => {
  // Same-origin tabs receive invalidation only (not book contents). The server
  // remains authoritative, and clients re-read their compatible list endpoint.
  const bus=typeof BroadcastChannel==='function'?new BroadcastChannel('ebook-canonical-catalog-v1'):null;
  const emit=detail=>window.dispatchEvent(new CustomEvent('book-catalog-changed',{detail:detail||{}}));
  if(bus)bus.onmessage=event=>emit(event.data);
  window.notifyBookCatalogChanged=detail=>{
    const message={work_id:String(detail?.work_id||detail?.canonical_ref||''),book_md5:String(detail?.book_md5||''),at:Date.now()};
    if(bus)bus.postMessage(message);
    else {try{localStorage.setItem('ebook-canonical-catalog-event',JSON.stringify(message));}catch(e){}}
  };
  window.addEventListener('storage',event=>{
    if(!bus && event.key==='ebook-canonical-catalog-event' && event.newValue){
      try{emit(JSON.parse(event.newValue));}catch(e){}
    }
  });
  const box = document.querySelector("[data-local-books]");
  if (!box) return;
  const target = box.dataset.localBooks;
  const names = {clean: "清洗书库", reader: "阅读库", tts: "合成书库"};
  const list = box.querySelector("div");
  const status = box.querySelector("p");
  const refresh = box.querySelector("button");
  const action = target === "tts" ? "加入并选中" : "加入" + names[target];
  const sourceOrder=["clean","reader","tts"];
  const sourceOf=book=>String(book.id||"").split(":")[0];
  const identityOf=book=>String(book.book_id||"").trim();
  const digestOf=book=>/^[0-9a-f]{32}$/i.test(book.book_md5||"")?book.book_md5.toLowerCase():"";
  const label=group=>group.sources.map(source=>source==="tts"&&(group.legacyAliases.length||group.expiredRevisions.length)&&!group.currentTts?"合成书库(历史)":names[source]||source).join("/")+" · "+group.title;
  // Exact IDs join ordinarily. A differing old-format ID may join only with the
  // server's verified ordered-chapter/sentence proof and unique current clean row.
  function groupCatalog(rows){
    const digests=new Map(),cleanByMd5=new Map(),cleanById=new Map();
    for(const book of rows){const id=identityOf(book),md5=digestOf(book);if(!id||!md5)continue;
      if(!digests.has(id))digests.set(id,new Set());digests.get(id).add(md5);
      if(sourceOf(book)==="clean"&&book.historical!==true){if(!cleanByMd5.has(md5))cleanByMd5.set(md5,[]);cleanByMd5.get(md5).push(book);if(!cleanById.has(id))cleanById.set(id,[]);cleanById.get(id).push(book);}}
    const groups=new Map();
    for(const book of rows){
      const id=identityOf(book),md5=digestOf(book),conflict=!!id&&(digests.get(id)?.size||0)>1;
      const candidate=md5&&cleanByMd5.get(md5)?.length===1?cleanByMd5.get(md5)[0]:null;
      const candidateId=identityOf(candidate||{}),candidateWork=String(candidate?.work_id||candidate?.canonical_ref||"");
      const proven=book.historical===true&&book.retired!==true&&sourceOf(book)==="tts"&&!conflict&&
        id==="bk_"+md5&&!!candidateId&&candidateId!==id&&!!candidateWork&&(digests.get(candidateId)?.size||0)===1&&
        book.same_content_evidence==="legacy_id_geometry_v1"&&book.same_current_book_id===candidateId&&book.same_current_work_id===candidateWork;
      const nextId=String(book.superseded_by_book_id||""),next=cleanById.get(nextId)?.length===1?cleanById.get(nextId)[0]:null;
      const nextWork=String(next?.work_id||next?.canonical_ref||"");
      const expired=book.historical===true&&sourceOf(book)==="tts"&&!conflict&&book.superseded===true&&
        !!next&&nextId!==id&&!!nextWork&&book.superseded_by_work_id===nextWork&&book.canonical_ref===nextWork&&
        (digests.get(nextId)?.size||0)===1;
      const groupId=proven?candidateId:expired?nextId:id;
      const key=groupId&&!conflict?"book:"+groupId:"row:"+book.id;
      if(!groups.has(key))groups.set(key,{key,bookId:groupId,rows:[],conflict});
      groups.get(key).rows.push(book);
    }
    return Array.from(groups.values(),group=>{
      const rows=group.rows.slice().sort((a,b)=>sourceOrder.indexOf(sourceOf(a))-sourceOrder.indexOf(sourceOf(b)));
      const clean=rows.find(b=>sourceOf(b)==="clean"&&b.historical!==true);
      const sources=sourceOrder.filter(source=>rows.some(b=>sourceOf(b)===source));
      const preferred=clean||rows.find(b=>b.historical!==true)||rows[0];
      const historical=rows.length>0&&rows.every(b=>b.historical===true);
      const md5=rows.map(digestOf).find(Boolean)||"";
      // A shared digest without actual geometry proof is only a related hint,
      // never an assertion of membership or a reason to merge IDs.
      const relatedMd5=!clean&&!!md5&&!!cleanByMd5.get(md5)?.length;
      const membership=group.conflict?"unknown":clean?"present":relatedMd5?"unknown":group.bookId?"absent":"unknown";
      const legacyAliases=clean?rows.filter(b=>b.historical===true&&identityOf(b)!==group.bookId&&b.same_content_evidence==="legacy_id_geometry_v1"&&b.same_current_book_id===group.bookId):[];
      const expiredRevisions=clean?rows.filter(b=>b.historical===true&&identityOf(b)!==group.bookId&&!legacyAliases.includes(b)&&b.superseded===true&&b.superseded_by_book_id===group.bookId):[];
      const registrationSync=clean?.registration_sync||rows.find(b=>b.historical!==true&&b.registration_sync)?.registration_sync;
      const currentTts=rows.some(b=>sourceOf(b)==="tts"&&identityOf(b)===group.bookId&&b.historical!==true);
      const retired=historical&&rows.every(b=>b.retired===true);
      const actionBook=rows.find(b=>sourceOf(b)!==target&&b.historical!==true&&b.complete!==false);
      return {...group,rows,sources,clean,preferred,actionBook,historical,membership,relatedMd5,legacyAliases,expiredRevisions,registrationSync,currentTts,retired,
        title:preferred.title||preferred.name||preferred.id,md5};
    }).sort((a,b)=>({absent:0,unknown:1,present:2}[a.membership]-{absent:0,unknown:1,present:2}[b.membership])||
      a.title.localeCompare(b.title,"zh-CN")||a.key.localeCompare(b.key));
  }
  const md5s = window.localBookMd5s = new Map();
  let canonicalCatalog=false;
  let scanning = false;
  let rescan = false;
  function applyHashes(hashes) {
    // Origin snapshots intentionally omit pending/invalidated clean and reader IDs.
    for (const key of md5s.keys()) {
      if (!key.startsWith("tts:") && !(key in hashes)) md5s.delete(key);
    }
    for (const [id, md5] of Object.entries(hashes)) {
      if (/^[0-9a-f]{32}$/i.test(md5 || "")) md5s.set(id, md5.toLowerCase());
    }
    paintHashes();
  }
  function paintHashes() {
    document.querySelectorAll("[data-local-book-md5]").forEach(node => {
      const digest = node.dataset.canonicalMd5 || md5s.get(node.dataset.localBookMd5);
      node.textContent = "book_md5: " + (digest || (node.dataset.empty === "1" ? "暂无正文" : "待核对"));
      node.title = digest || "整书内容 MD5";
    });
  }
  window.refreshLocalBookMd5s = function (mode = "start") {
    if (canonicalCatalog) return;
    if (scanning) {
      if (mode === "start") rescan = true;
      return;
    }
    scanning = true;
    (async () => {
      try {
        while (true) {
          const res = await fetch("/api/local-books/origins?mode=" + mode, {cache:"no-store"});
          if (!res.ok) return;
          const data = await res.json();
          if (data.failed) return;
          applyHashes(data.book_md5s || {});
          if (!data.remaining) return;
          mode = "poll";
          await new Promise(resolve => setTimeout(resolve, 600));
        }
      } finally {
        scanning = false;
        if (rescan) { rescan = false; window.refreshLocalBookMd5s(); }
      }
    })().catch(() => {});
  };
  let catalogPromise=null;
  function catalog(){
    if(catalogPromise)return catalogPromise;
    catalogPromise=(async()=>{
      const res=await fetch("/api/local-books",{cache:"no-store"});
      if(res.status===403)return null;
      if(!res.ok)throw new Error("共享目录读取失败（HTTP "+res.status+"）");
      const data=await res.json(),rows=Array.isArray(data.books)?data.books:[];
      // A mixed current/historical canonical response is still the modern protocol.
      canonicalCatalog=rows.some(b=>Object.hasOwn(b,"historical")&&Object.hasOwn(b,"book_id"))||rows.some(b=>b.work_id||b.canonical_ref);
      if(canonicalCatalog){
        for(const b of rows)if(digestOf(b))md5s.set(b.id,digestOf(b));
        paintHashes();
      }else{
        applyHashes(data.book_md5s||{});
        if(data.remaining)window.refreshLocalBookMd5s("poll");
      }
      return groupCatalog(rows);
    })().finally(()=>{catalogPromise=null;});
    return catalogPromise;
  }
  function visibleGroups(groups){
    if(target==="clean")return groups; // include current clean membership and historical-only versions
    // The current unified catalog is already in the batch selector. The separate
    // history list there explicitly identifies non-selectable versions.
    if(target==="tts"&&canonicalCatalog)return [];
    return groups.filter(group=>!group.sources.includes(target)&&!group.historical);
  }
  window.localBookOptions=async()=>{
    const groups=await catalog()||[];
    return groups.filter(group=>!group.clean&&!group.historical&&!group.conflict&&group.actionBook&&(!canonicalCatalog||group.bookId))
      .map(group=>({id:group.actionBook.id,title:label(group)}));
  };
  function membershipBadge(group){
    const badge=document.createElement("span");badge.className="shared-book-membership";
    badge.dataset.cleanMembership=group.membership;
    badge.textContent=group.membership==="present"?"已在清洗书库":group.membership==="absent"?"未在清洗书库":group.relatedMd5&&!group.conflict?"同MD5正文已收录 · 旧ID待核对":"清洗书库归属待核对";
    return badge;
  }
  function workbenchLink(group){
    const link=document.createElement("a");link.className="btn btn-secondary btn-sm";link.textContent="定位正文";
    const p=new URLSearchParams({book_id:group.bookId,work_id:String(group.clean?.work_id||group.clean?.canonical_ref||group.clean?.id?.slice(6)||"")});
    link.href="/#library?"+p.toString();
    link.onclick=event=>{if(event.button===0&&!event.ctrlKey&&!event.shiftKey&&!event.metaKey&&!event.altKey&&location.hash==="#library?"+p.toString()){
      event.preventDefault();window.dispatchEvent(new CustomEvent("library-refocus"));}};
    return link;
  }
  let loading=false,loadAgain=false,pendingTimer=null;
  function watchPending(groups){clearTimeout(pendingTimer);pendingTimer=null;
    if(target!=="clean"||!groups.some(group=>group.registrationSync))return;
    pendingTimer=setTimeout(async()=>{
      if(document.hidden||(box.tagName==="DETAILS"&&!box.open)){watchPending(groups);return;}
      try{const res=await fetch("/api/local-books/registration-sync",{cache:"no-store"});if(!res.ok)throw new Error("status");
        const current=(await res.json()).pending||{};
        const previous=groups.filter(group=>group.registrationSync).map(group=>[group.clean?.work_id||group.preferred?.work_id,group.registrationSync]);
        const changed=previous.some(([work,old])=>!current[work]||current[work].generation!==old.generation||current[work].attempts!==old.attempts);
        if(changed){await load();return;}
      }catch(e){}watchPending(groups);
    },10000);
  }
  async function load(){
    if(loading){loadAgain=true;return;}
    loading=true;
    try{
      const groups=await catalog();
      if(groups===null){box.hidden=true;return;}
      const books=visibleGroups(groups);box.hidden=!books.length;list.replaceChildren();
      if(target==="clean"){
        const n=books.filter(b=>b.membership==="present").length;
        const missing=books.filter(b=>b.membership==="absent").length,unknown=books.length-n-missing;
        const aliases=books.reduce((sum,b)=>sum+b.legacyAliases.length,0),expired=books.reduce((sum,b)=>sum+b.expiredRevisions.length,0);
        status.textContent="共 "+books.length+" 个正文版本 · 未在清洗库 "+missing+" · 已在清洗库 "+n+(unknown?" · 待核对 "+unknown:"")+(aliases?" · 已核实同正文旧ID "+aliases:"")+(expired?" · 同源过期修订 "+expired:"")+"。仅按 book_id 或已核实证据归组；历史版本不自动导入。";
      }
      for(const group of books){
        const book=group.preferred;
        const row=document.createElement("div");row.className="shared-row";row.dataset.sharedBookId=group.bookId;row.dataset.sharedHistory=String(group.historical);
        const name=document.createElement("span");name.className="shared-book-main";
        const heading=document.createElement("span");heading.className="shared-book-heading";
        const title=document.createElement("strong");title.textContent=label(group);heading.append(title);
        if(target==="clean")heading.append(membershipBadge(group));
        if(group.historical||group.conflict){const tag=document.createElement("span");tag.className="shared-book-history";
          tag.textContent=group.conflict?"ID/MD5 冲突 · 独立核对":group.retired?"正文已退役 · 历史语料":"历史语料版本";heading.append(tag);}
        if(group.legacyAliases.length){const tag=document.createElement("span");tag.className="shared-book-alias-tag";tag.textContent="同正文旧ID语料 "+group.legacyAliases.length;heading.append(tag);}
        if(group.expiredRevisions.length){const tag=document.createElement("span");tag.className="shared-book-history";tag.textContent="同源过期修订 "+group.expiredRevisions.length;heading.append(tag);}
        if(group.registrationSync){const tag=document.createElement("span");tag.className="shared-book-alias-tag";tag.textContent=group.registrationSync.attempts?"新版本登记待重试":"新版本登记待同步";tag.title=group.registrationSync.last_error||"正文已更新，后台登记新ID，不影响正在合成的原版本。";heading.append(tag);}
        name.append(heading);
        const badge=document.createElement("code");badge.dataset.localBookMd5=book.id;
        if(group.md5)badge.dataset.canonicalMd5=group.md5;
        badge.style.display="block";badge.style.overflowWrap="anywhere";badge.style.userSelect="all";badge.style.fontSize="11px";
        name.append(badge);
        if(group.bookId){const id=document.createElement("code");id.className="shared-book-id";id.textContent="book_id: "+group.bookId;name.append(id);}
        for(const alias of group.legacyAliases){const legacy=document.createElement("div");legacy.className="shared-book-legacy-id";legacy.dataset.legacyBookId=identityOf(alias);
          legacy.textContent="旧合成语料 book_id: "+identityOf(alias)+"（同正文，保留独立语料身份，不参与合成选择）";name.append(legacy);}
        for(const old of group.expiredRevisions){const legacy=document.createElement("div");legacy.className="shared-book-legacy-id";legacy.dataset.expiredBookId=identityOf(old);
          legacy.textContent="已过期修订语料 book_md5: "+digestOf(old)+" · book_id: "+identityOf(old)+"（保留历史语料及ID，不可导入旧正文）";name.append(legacy);}
        row.append(name);
        if(target==="clean"&&group.clean&&group.bookId&&!group.conflict){row.append(workbenchLink(group));list.append(row);continue;}
        const button=document.createElement("button");button.className="btn btn-secondary btn-sm";button.type="button";
        const candidate=(!canonicalCatalog||group.bookId)?group.actionBook:null;
        button.textContent=group.historical?"仅历史语料":group.conflict||(canonicalCatalog&&!group.bookId)?"身份待核对":!candidate?"暂无可用正文":action;
        button.disabled=group.historical||group.conflict||!candidate||(target==="clean"&&!!group.clean);
        if(group.historical)button.title="不属于当前统一正文目录；不会自动导入或合成旧版本。";
        if(candidate&&!button.disabled)button.onclick=async()=>{
          if(target==="clean"&&!confirm("将《"+group.title+"》加入清洗书库？按当前统一正文身份复用，不自动替换不同版本。"))return;
          status.textContent="正在读取《"+group.title+"》…";refresh.disabled=true;
          const disabled=new Map(Array.from(list.querySelectorAll("button"),el=>[el,el.disabled]));
          disabled.forEach((_,el)=>{el.disabled=true;});
          try{
            const res=await fetch("/api/local-books/open",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:candidate.id,target})});
            const data=await res.json();if(!res.ok)throw new Error(data.error||"读取失败");
            await window.onLocalBookAdded(data);window.notifyBookCatalogChanged(data);
            button.dataset.done="1";button.textContent="已加入";status.textContent="《"+group.title+"》已加入"+names[target]+"。";
            if(target==="clean")void load().catch(err=>{status.textContent=err.message;});
          }catch(err){status.textContent=err.message;}
          finally{refresh.disabled=false;disabled.forEach((wasDisabled,el)=>{el.disabled=wasDisabled||!!el.dataset.done;});}
        };
        row.append(button);list.append(row);
      }
      paintHashes();watchPending(groups);
    }finally{
      loading=false;if(loadAgain){loadAgain=false;void load().catch(err=>{status.textContent=err.message;});}
    }
  }
  refresh.onclick = () => load().catch(err => status.textContent = err.message);
  if(target==="clean"){
    const reload=()=>{if(!document.hidden)void load().catch(err=>{status.textContent=err.message;});};
    window.addEventListener("book-catalog-changed",reload);
    window.addEventListener("local-book-catalog-refresh",reload);
  }
  load().catch(() => { box.hidden = true; });
})();
