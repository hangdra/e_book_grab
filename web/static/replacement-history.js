(() => {
  const panel = document.querySelector('[data-settings-panel="replace"]');
  const form = panel.querySelector('form'), dialog = panel.querySelector('dialog');
  const rows = dialog.querySelector('tbody'), status = dialog.querySelector('[role=status]');
  const more = dialog.querySelector('[data-more]');
  dialog.addEventListener('keydown', event => { if (event.key === 'Escape' || event.key === 'Tab') event.stopPropagation(); });
  let cursor, generation = 0;
  async function post(action, payload) {
    const res = await fetch('/api/text/replacement-history/' + action, { method: 'POST',
      headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload) });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '读取失败');
    return data;
  }
  function append(row) {
    const tr = rows.insertRow();
    for (const text of [row.mode === 'regex' ? '正则表达式' : '文字', row.pattern, row.replacement || '（空：删除匹配内容）']) {
      const cell = tr.insertCell(); cell.textContent = text; cell.style.whiteSpace = 'pre-wrap'; cell.style.overflowWrap = 'anywhere';
    }
    const note = document.createElement('input');
    note.value = row.note; note.maxLength = 1000; note.placeholder = '添加说明'; note.setAttribute('aria-label','备注');
    const save = document.createElement('button'); save.type = 'button'; save.textContent = '保存备注';
    save.onclick = async () => {
      const value = note.value; save.disabled = true;
      try { await post('note', {id:row.id, note:value}); status.textContent = '备注已保存。'; }
      catch (e) { status.textContent = '备注未保存：' + e.message; }
      finally { save.disabled = false; }
    };
    tr.insertCell().append(note, save);
    const apply = document.createElement('button'); apply.type = 'button'; apply.textContent = '应用';
    apply.onclick = () => {
      for (const key of ['mode','pattern','replacement']) form.elements[key].value = row[key];
      form.dispatchEvent(new Event('input', {bubbles:true})); dialog.close(); form.elements.pattern.focus();
    };
    tr.insertCell().append(apply);
    tr.title = '最近使用：' + row.last_used;
  }
  async function load() {
    const current = generation; more.disabled = true; status.textContent = '正在读取…';
    try {
      const data = await post('list', {before:cursor});
      if (generation !== current) return;
      data.items.forEach(append); cursor = data.next; more.hidden = !cursor;
      status.textContent = rows.rows.length ? '按最近实际替换时间排序，共已显示 ' + rows.rows.length + ' 条。' : '暂无历史。实际替换正文成功后，规则会出现在这里。';
    } catch(e) { if (current === generation) { more.hidden = false; status.textContent = e.message; } }
    finally { if (current === generation) more.disabled = false; }
  }
  panel.querySelector('[data-history-open]').onclick = () => {
    generation++; cursor = null; rows.replaceChildren(); more.hidden = true; dialog.showModal(); load();
  };
  more.onclick = load; dialog.querySelector('[data-close]').onclick = () => dialog.close();
})();
