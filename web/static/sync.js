(() => {
  const el = id => document.getElementById(id);
  const address = el("address"), status = el("status"), books = el("books");
  const source = location.host;
  el("source").textContent = source;
  let connection = null, busy = false;
  // Keep only the exact, valid LAN IPv4 address the user entered. Never
  // persist credentials, token-bearing URLs, connection objects or requests.
  const lastTargetKey = "syncLastTarget";
  function validTarget(raw) {
    const value = String(raw || "").trim();
    const m = /^(?:http:\/\/)?(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?::(\d+))?\/?$/i.exec(value);
    if (!m) return "";
    const octets = m.slice(1, 5).map(Number);
    if (octets.some((n, i) => n > 255 || String(n) !== m[i + 1])) return "";
    const [a, b] = octets;
    if (!(a === 10 || a === 127 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168))) return "";
    if (m[5] && (+m[5] < 1 || +m[5] > 65535)) return "";
    return value;
  }
  function rememberTarget(raw) {
    const value = validTarget(raw);
    if (!value) return false;
    try { localStorage.setItem(lastTargetKey, value); } catch { /* Storage disabled. */ }
    return true;
  }
  function recent(base) {
    try {
      const previous = JSON.parse(localStorage.getItem("syncTargets") || "[]");
      const targets = [...new Set([base, ...(Array.isArray(previous) ? previous : [])].map(validTarget).filter(Boolean))].slice(0, 8);
      el("history").replaceChildren(...targets.map(value => new Option(value, value)));
      if ((base && validTarget(base)) || JSON.stringify(previous) !== JSON.stringify(targets)) localStorage.setItem("syncTargets", JSON.stringify(targets));
      return targets;
    } catch { return []; }
  }
  const historyTargets = recent();
  try {
    const saved = localStorage.getItem(lastTargetKey), valid = validTarget(saved);
    if (saved && !valid) localStorage.removeItem(lastTargetKey);
    address.value = valid || historyTargets[0] || "";
  } catch { address.value = historyTargets[0] || ""; }


  async function api(path, data) {
    const response = await fetch("/api/sync/" + path, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.error) throw new Error(result.error || "请求失败，请检查服务版本。");
    return result;
  }


  function newPanel(op, heading, action, owner) {
    const node = el("direction").content.firstElementChild.cloneNode(true);
    node.id = op + "-panel";
    el("directions").append(node);
    const q = key => node.querySelector(key);
    const p = {op, owner, node, action, rows:[], filter:q(".filter"), all:q(".all"), list:q(".entries"),
      count:q(".count"), summary:q(".summary"), progress:q("progress"), button:q(".transfer"), route:q(".route")};
    q("h2").textContent = heading;
    p.button.id = op;
    p.button.textContent = action;
    p.filter.addEventListener("input", () => {
      const query = p.filter.value.trim().toLowerCase();
      for (const row of p.rows) row.label.hidden = !row.book.title.toLowerCase().includes(query);
      update(p);
    });
    p.all.addEventListener("change", () => {
      for (const r of p.rows) if (!r.label.hidden && !r.box.disabled) r.box.checked = p.all.checked;
      update(p);
    });
    p.button.onclick = () => transfer(p);
    return p;
  }
  const upload = newPanel("send", "本服务的电子书", "上传本服务电子书到目标服务", "远端已经拥有");
  const download = newPanel("pull", "目标服务的电子书", "下载目标服务电子书到本地", "本地已经拥有");
  const panels = [upload, download];

  function update(p) {
    const visible = p.rows.filter(r => !r.label.hidden && !r.book.blocked && !r.book.owned);
    const selected = p.rows.filter(r => r.box.checked && !r.book.blocked && !r.book.owned);
    p.all.disabled = busy || !visible.length;
    p.all.checked = !!visible.length && visible.every(r => r.box.checked);
    p.all.indeterminate = !p.all.checked && visible.some(r => r.box.checked);
    p.button.disabled = busy || !connection || !selected.length;
    p.count.textContent = "已选 " + selected.length + " / " + p.rows.length + " 本 · " + p.owner + " " + p.rows.filter(r => r.book.owned).length + " 本";
  }

  function render(p, catalog, old = []) {
    const saved = new Map(old.map(r => [JSON.stringify([r.book.kind,r.book.id,r.book.book_md5]), r]));
    const frag = document.createDocumentFragment();
    p.rows = [...catalog].sort((a,b) => Number(a.owned)-Number(b.owned)).map(book => {
      const label = document.createElement("label"), box = document.createElement("input");
      const details = document.createElement("span"), title = document.createElement("b");
      const info = document.createElement("small"), result = document.createElement("strong");
      const prev = saved.get(JSON.stringify([book.kind,book.id,book.book_md5]));
      const disabled = book.blocked || book.owned;
      box.type = "checkbox"; box.checked = !disabled && !!prev?.box.checked;
      box.disabled = busy || !!disabled; box.onchange = () => update(p);
      details.className = "details"; title.textContent = book.title;
      info.textContent = (book.kind === "reader" ? "阅读书库" : "清洗书库") + " · book_md5: " + (book.book_md5 || "待章节齐全后计算");
      result.textContent = book.owned ? p.owner : book.blocked || prev?.error || "可同步";
      if (book.owned) label.className = "owned";
      if (!disabled && prev?.error) result.className = "error";
      label.hidden = !book.title.toLowerCase().includes(p.filter.value.trim().toLowerCase());
      details.append(title, info); label.append(box, details, result); frag.append(label);
      return {book, label, box, result, error:!disabled && prev?.error || ""};
    });
    p.list.replaceChildren(frag);
    if (!p.rows.length) p.list.textContent = "此服务暂无电子书";
    update(p);
  }
  function showCatalog(result, preserve) {
    if (!Array.isArray(result.books) || !Array.isArray(result.remote_books))
      throw new Error("本服务尚未启用双向同步，请更新并重启服务。");
    for (const p of panels) {
      if (!preserve) {p.filter.value = p.summary.textContent = ""; p.progress.hidden = true;}
      p.route.textContent = p === upload ? source + " → " + connection.address : connection.address + " → " + source;
      render(p, p === upload ? result.books : result.remote_books, preserve ? p.rows : []);
    }
  }
  function lock(value) {
    busy = value; address.disabled = el("handshake").disabled = busy;
    for (const p of panels) {
      p.filter.disabled = busy;
      for (const r of p.rows) r.box.disabled = busy || !!r.book.blocked || !!r.book.owned;
      update(p);
    }
  }
  address.oninput = () => {rememberTarget(address.value); connection = null; books.hidden = true; status.textContent = "";};
  address.onchange = () => rememberTarget(address.value);
  el("connect").onsubmit = async event => {
    event.preventDefault(); if (busy) return;
    address.oninput(); lock(true); status.className = ""; status.textContent = "正在连接并比对两端正文…";
    try {
      connection = await api("connect", {address: address.value, bidirectional:true});
      showCatalog(connection, false); if (!rememberTarget(address.value)) rememberTarget(connection.address); recent(connection.address);
      status.textContent = "已比对 · " + connection.address; books.hidden = false;
    } catch (error) {
      connection = null; status.className = "error"; status.textContent = error.message;
    } finally {lock(false);}
  };
  async function transfer(p) {
    const queue = p.rows.filter(r => r.box.checked && !r.book.owned && !r.book.blocked);
    if (!connection || busy || !queue.length ||
        !confirm(p.action + "？共 " + queue.length + " 本。\n" + p.route.textContent)) return;
    lock(true); p.progress.hidden = false; p.progress.max = queue.length; p.progress.value = 0;
    let added = 0, skipped = 0, failed = 0;
    try {
      for (const r of queue) {
        p.summary.textContent = "正在处理 " + (p.progress.value+1) + " / " + queue.length + " · " + r.book.title;
        r.result.className = ""; r.result.textContent = p === upload ? "上传中…" : "下载中…";
        try {
          const reply = await api(p.op, {token:connection.token, kind:r.book.kind, id:r.book.id, book_md5:r.book.book_md5});
          if (typeof reply.created !== "boolean") throw new Error("未收到有效的同步结果，请重新比对。");
          if (reply.created) added++; else skipped++;
          r.box.checked = false; r.book.owned = true; r.result.textContent = p.owner; r.error = "";
        } catch (error) {
          failed++; r.error = "失败 · " + error.message; r.result.className = "error"; r.result.textContent = r.error;
        }
        p.progress.value++;
      }
      p.summary.textContent = "已处理 " + queue.length + " 本 · 新增 " + added + " · 已有跳过 " + skipped + " · 失败 " + failed;
      // Refresh both catalogs: the receiving side now has a new source row too.
      try {showCatalog(await api("refresh", {token:connection.token}), true);}
      catch (error) {
        // Never operate on unverified metadata again. Keep per-row receipts visible.
        connection = null; status.className = "error";
        status.textContent = "同步结果见下方。目录未能重新比对，请重新连接：" + error.message;
      }
    } finally {lock(false);}
  }
})();
