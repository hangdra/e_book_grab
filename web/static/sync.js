(() => {
  const el = id => document.getElementById(id);
  const address = el("address"), status = el("status"), list = el("list");
  const filter = el("filter"), all = el("all"), send = el("send");
  const summary = el("summary"), progress = el("progress");
  const source = location.host;
  el("source").textContent = source;
  let connection, rows = [], busy = false;

  function recent(base) {
    try {
      const previous = JSON.parse(localStorage.getItem("syncTargets") || "[]");
      const targets = [...new Set([base, ...previous].filter(Boolean))].slice(0, 8);
      el("history").replaceChildren(...targets.map(value => new Option(value, value)));
      if (base) localStorage.setItem("syncTargets", JSON.stringify(targets));
    } catch { /* Browser storage may be disabled. */ }
  }
  recent();

  async function api(path, data) {
    const response = await fetch("/api/sync/" + path, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.error) throw new Error(result.error || "请求失败，请检查服务版本。");
    return result;
  }

  function update() {
    const visible = rows.filter(row => !row.label.hidden && !row.book.blocked);
    const selected = rows.filter(row => row.box.checked);
    all.disabled = busy || !visible.length;
    all.checked = !!visible.length && visible.every(row => row.box.checked);
    all.indeterminate = !all.checked && visible.some(row => row.box.checked);
    send.disabled = busy || !selected.length;
    el("count").textContent = "已选 " + selected.length + " / " + rows.length + " 本";
  }

  function render(books) {
    list.replaceChildren();
    filter.value = summary.textContent = "";
    progress.hidden = true;
    rows = books.map(book => {
      const label = document.createElement("label"), box = document.createElement("input");
      const title = document.createElement("span"), info = document.createElement("small");
      const result = document.createElement("strong");
      box.type = "checkbox";
      box.disabled = !!book.blocked;
      box.onchange = update;
      title.textContent = book.title;
      info.textContent = (book.kind === "reader" ? "书籍管理" : "爬虫与清洗 · 预处理书籍") + " / " + book.version;
      result.textContent = book.blocked || "";
      label.append(box, title, info, result);
      list.append(label);
      return {book, label, box, result};
    });
    if (!rows.length) list.textContent = "当前书屋暂无书籍";
    update();
  }

  filter.oninput = () => {
    for (const row of rows) row.label.hidden = !row.book.title.toLowerCase().includes(filter.value.trim().toLowerCase());
    update();
  };
  all.onchange = () => {
    for (const row of rows) if (!row.label.hidden && !row.book.blocked) row.box.checked = all.checked;
    update();
  };
  address.oninput = () => {
    connection = null;
    el("books").hidden = true;
    status.textContent = "";
  };
  el("connect").onsubmit = async event => {
    event.preventDefault();
    if (busy) return;
    address.oninput();
    address.disabled = el("handshake").disabled = true;
    status.className = "";
    status.textContent = "正在握手…";
    try {
      connection = await api("connect", {address: address.value});
      render(connection.books);
      recent(connection.address);
      status.textContent = "握手成功 · " + connection.address;
      el("books").hidden = false;
    } catch (error) {
      status.className = "error";
      status.textContent = error.message;
    } finally {
      address.disabled = el("handshake").disabled = false;
    }
  };

  send.onclick = async () => {
    const queue = rows.filter(row => row.box.checked);
    if (!connection || busy || !queue.length ||
        !confirm("从 " + source + " 将已勾选的 " + queue.length + " 本书发送到 " + connection.address + "？")) return;
    busy = address.disabled = el("handshake").disabled = filter.disabled = true;
    for (const row of rows) row.box.disabled = true;
    filter.value = "";
    filter.oninput();
    progress.hidden = false;
    progress.max = queue.length;
    progress.value = 0;
    let added = 0, skipped = 0, failed = 0;
    for (const {book, result, box} of queue) {
      summary.textContent = "正在发送 " + (progress.value + 1) + " / " + queue.length + " · " + book.title;
      result.className = "";
      result.textContent = "发送中…";
      try {
        const reply = await api("send", {token: connection.token, kind: book.kind, id: book.id});
        if (reply.created) added++; else skipped++;
        result.textContent = reply.created ? "已同步" : "相同版本，已跳过";
        box.checked = false;
      } catch (error) {
        failed++;
        result.className = "error";
        result.textContent = "失败 · " + error.message;
      }
      progress.value++;
    }
    summary.textContent = "已处理 " + queue.length + " 本 · 新增 " + added + " · 跳过 " + skipped + " · 失败 " + failed;
    busy = address.disabled = el("handshake").disabled = filter.disabled = false;
    for (const row of rows) row.box.disabled = !!row.book.blocked;
    update();
  };
})();
