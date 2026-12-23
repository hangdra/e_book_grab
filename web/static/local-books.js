(() => {
  const box = document.querySelector("[data-local-books]");
  if (!box) return;
  const target = box.dataset.localBooks;
  const names = {clean: "清洗书库", reader: "阅读库", tts: "合成书库"};
  const list = box.querySelector("div");
  const status = box.querySelector("p");
  const refresh = box.querySelector("button");
  const action = target === "tts" ? "加入并选中" : "加入" + names[target];
  const label = book => names[book.id.split(":")[0]] + " · " + book.title;
  async function catalog() {
    const res = await fetch("/api/local-books", {cache: "no-store"});
    if (!res.ok) return [];
    return (await res.json()).books.filter(book => !book.id.startsWith(target + ":"));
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
  }
  refresh.onclick = () => load().catch(err => status.textContent = err.message);
  load().catch(() => { box.hidden = true; });
})();
