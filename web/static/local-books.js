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
  const label = book => names[book.id.split(":")[0]] + " · " + book.title;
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
  async function catalog() {
    const res = await fetch("/api/local-books", {cache: "no-store"});
    if (!res.ok) return [];
    const data = await res.json();
    const rows=Array.isArray(data.books)?data.books:[];
    canonicalCatalog=rows.length>0 && rows.every(b=>b.work_id||b.canonical_ref);
    if(canonicalCatalog){
      for(const b of rows)if(b.book_md5)md5s.set(b.id,b.book_md5);
      paintHashes();
      // All current books are already represented in the target list. Do not
      // make another copy merely to show a shared source. Older server fallback
      // below keeps its legacy "加入" behaviour.
      return [];
    }
    applyHashes(data.book_md5s || {});
    if (data.remaining) window.refreshLocalBookMd5s("poll");
    return rows.filter(book => !book.id.startsWith(target + ":"));
  }
  window.localBookOptions = async () => (await catalog()).map(b => ({id: b.id, title: label(b)}));
  async function load() {
    const books = await catalog();
    box.hidden = !books.length;
    list.replaceChildren();
    for (const book of books) {
      const row = document.createElement("div");
      row.className = "shared-row";
      const name = document.createElement("span");
      name.textContent = label(book);
      const badge = document.createElement("code");
      badge.dataset.localBookMd5 = book.id;
      badge.style.display = "block";
      badge.style.overflowWrap = "anywhere";
      badge.style.userSelect = "all";
      badge.style.fontSize = "11px";
      name.append(badge);
      const button = document.createElement("button");
      button.className = "btn btn-secondary btn-sm";
      button.type = "button";
      button.textContent = action;
      button.onclick = async () => {
        if (target === "clean" && !confirm("将《" + book.title + "》作为新书加入清洗书库？将按现有上传设置预处理，来源版本不变。")) return;
        status.textContent = "正在读取《" + book.title + "》…";
        refresh.disabled = true;
        list.querySelectorAll("button").forEach(el => el.disabled = true);
        try {
          const res = await fetch("/api/local-books/open", {method:"POST",
            headers:{"Content-Type":"application/json"}, body:JSON.stringify({id:book.id,target})});
          const data = await res.json();
          if (!res.ok) throw new Error(data.error || "读取失败");
          await window.onLocalBookAdded(data);
          window.notifyBookCatalogChanged(data);
          button.dataset.done = "1";
          button.textContent = "已加入";
          status.textContent = "《" + book.title + "》已加入" + names[target] + "。";
        } catch (err) { status.textContent = err.message; }
        finally {
          refresh.disabled = false;
          list.querySelectorAll("button").forEach(el => el.disabled = !!el.dataset.done);
        }
      };
      row.append(name, button);
      list.append(row);
    }
    paintHashes();
  }
  refresh.onclick = () => load().catch(err => status.textContent = err.message);
  load().catch(() => { box.hidden = true; });
})();
