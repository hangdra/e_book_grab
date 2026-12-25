/* 听书工坊前端：朗读台 + 音色工坊（随机 / 录制 / 上传） */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // 测试用输出类型：按压缩率从高到低（体积从小到大）排列。
  const AUDIO_FORMATS = [
    { id: "opus", api: "opus", ext: "ogg", label: "Opus", desc: "最小 · Mac Safari 不支持" },
    { id: "m4a", api: "aac", ext: "m4a", label: "M4A/AAC", desc: "Win/Mac 通用" },
    { id: "mp3", api: "mp3", ext: "mp3", label: "MP3", desc: "Win/Mac 通用" },
    { id: "flac", api: "flac", ext: "flac", label: "FLAC", desc: "无损 · 体积约 55%" },
    { id: "wav", api: "wav", ext: "wav", label: "WAV", desc: "无损 · 原始 PCM" },
  ];
  const FORMAT_STORAGE_KEY = "novel.outputFormats";
  const formatResultStore = new WeakMap();

  const state = {
    voices: [],
    options: null,
    seed: null,
    session: null,
    mediaRecorder: null,
    stream: null,
    chunks: [],
    audioCtx: null,
    analyser: null,
    raf: 0,
    recStart: 0,
    previewAudio: null,
    formats: loadSavedFormats(),
    formatAudio: null,
    formatPlayingBtn: null,
    markupSpec: null,
    trainingUrl: "",
  };

  // 朗读调度：首组 1 句（最快出声），之后 3 句、再之后每组 6 句。
  // 批量合成是这台机器上最有效的加速手段，实测（5070 Ti，同机同模型）：
  //   1 句 RTF≈1.5 · 2 句 RTF≈1.0 · 4 句 RTF≈0.47 · 6 句 RTF≈0.35
  // RTF>1 就是"合成比播放慢"，逐句流式必然句间等待；6 句一批才有 2~3 倍余量。
  const READER_GROUP_RAMP = [1, 3, 6];
  const READER_PREFETCH = 2;

  const reader = {
    active: false,
    stopFlag: false,
    sentences: [],
    groups: [],
    gi: 0,
    urls: [],
    prefetched: new Map(),
    formatBusy: false,
  };

  const SOURCE_LABEL = { recorded: "录制", uploaded: "上传", random: "随机", designed: "设计", preset: "预置" };
  const ATTR_LABEL = {
    male: "男声", female: "女声", neutral: "中性",
    child: "儿童", teen: "少年", young: "青年", adult: "成年", middle: "中年", senior: "老年",
    low: "低沉", mid: "中音", high: "高亢",
    slow: "偏慢", normal: "正常", fast: "偏快",
    narration: "旁白", dialogue: "对白", storytelling: "评书", news: "新闻",
    magnetic: "磁性", bright: "清亮", husky: "沙哑", warm: "温柔", deep: "浑厚", sharp: "尖锐",
  };

  async function request(path, options = {}) {
    const res = await fetch(path, options);
    if (!res.ok) {
      let msg = `${res.status} ${res.statusText}`;
      try {
        const data = await res.json();
        msg = data.detail || data.message || msg;
        if (Array.isArray(msg)) msg = msg.map((m) => m.msg || m).join("; ");
      } catch (_) { /* ignore */ }
      throw new Error(msg);
    }
    return res;
  }

  async function json(path, options = {}) {
    return (await request(path, options)).json();
  }

  function postJson(path, body) {
    return json(path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  function toast(msg, ms = 2600) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), ms);
  }

  function status(el, msg, isError = false) {
    el.textContent = msg || "";
    el.classList.toggle("err", !!isError);
  }

  function statusTicker(el, base) {
    const t0 = performance.now();
    status(el, base);
    const timer = setInterval(() => {
      status(el, `${base} ${((performance.now() - t0) / 1000).toFixed(0)}s`);
    }, 500);
    return () => clearInterval(timer);
  }

  function setBusy(btn, busy, text) {
    btn.disabled = busy;
    if (text !== undefined) btn.textContent = text;
  }

  function formatTime(sec) {
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function stopPreview() {
    if (state.previewAudio) {
      state.previewAudio.pause();
      state.previewAudio = null;
    }
    if (state.formatAudio) {
      state.formatAudio.pause();
      state.formatAudio = null;
    }
    state.formatPlayingBtn = null;
    $$(".format-row button[data-act='play']").forEach((b) => {
      b.textContent = "▶ 开始朗读";
    });
  }

  function playUrl(url) {
    stopPreview();
    const audio = new Audio(url);
    state.previewAudio = audio;
    audio.play().catch(() => toast("播放失败：请先点一下页面（浏览器自动播放限制）"));
  }

  /* ---------------- 多格式测试 ---------------- */

  function loadSavedFormats() {
    try {
      const raw = JSON.parse(localStorage.getItem(FORMAT_STORAGE_KEY) || "null");
      if (Array.isArray(raw)) {
        const valid = raw.filter((id) => AUDIO_FORMATS.some((f) => f.id === id));
        if (valid.length) return new Set(valid);
      }
    } catch (_) { /* ignore */ }
    return new Set(["wav"]);
  }

  function selectedFormatSpecs() {
    return AUDIO_FORMATS.filter((f) => state.formats.has(f.id));
  }

  function saveFormatSelection() {
    try {
      localStorage.setItem(FORMAT_STORAGE_KEY, JSON.stringify(Array.from(state.formats)));
    } catch (_) { /* ignore */ }
  }

  function renderFormatList(el) {
    if (!el) return;
    el.innerHTML = "";
    for (const fmt of AUDIO_FORMATS) {
      const label = document.createElement("label");
      label.className = "format-option";
      label.title = `${fmt.label}：${fmt.desc}`;
      const input = document.createElement("input");
      input.type = "checkbox";
      input.dataset.format = fmt.id;
      input.checked = state.formats.has(fmt.id);
      const badge = document.createElement("span");
      badge.className = "format-badge";
      badge.textContent = fmt.label;
      const note = document.createElement("small");
      note.textContent = fmt.desc;
      label.append(input, badge, note);
      el.appendChild(label);
    }
  }

  function syncFormatCheckboxes() {
    $$(".format-list input[data-format]").forEach((input) => {
      input.checked = state.formats.has(input.dataset.format);
    });
  }

  function renderFormatPickers() {
    renderFormatList($("#readerFormatList"));
    renderFormatList($("#studioFormatList"));
    syncFormatCheckboxes();
    updateDownloadLabel();
  }

  function updateDownloadLabel() {
    const btn = $("#downloadBtn");
    if (!btn) return;
    const specs = selectedFormatSpecs();
    btn.textContent = specs.length === 1 ? `下载 ${specs[0].label}` : "下载所选格式";
  }

  function clearFormatResults(el) {
    if (!el) return;
    const old = formatResultStore.get(el);
    if (old) {
      old.forEach((entry) => {
        try { URL.revokeObjectURL(entry.url); } catch (_) { /* ignore */ }
      });
    }
    formatResultStore.delete(el);
    el.innerHTML = "";
  }

  function makeResultEntry(spec, blob, meta) {
    return {
      spec,
      blob,
      url: URL.createObjectURL(blob),
      meta: meta || `${(blob.size / 1024).toFixed(1)} KB`,
    };
  }

  function renderFormatResults(el, entries) {
    if (!el) return;
    clearFormatResults(el);
    formatResultStore.set(el, entries);
    for (const [idx, entry] of entries.entries()) {
      const row = document.createElement("div");
      row.className = "format-row";
      row.dataset.idx = String(idx);
      row.innerHTML = `
        <span class="format-badge">${escapeHtml(entry.spec.label)}</span>
        <span class="format-meta">${escapeHtml(entry.meta || "")}</span>
        <button class="btn" data-act="play">▶ 开始朗读</button>
        <button class="mini" data-act="download">下载</button>`;
      el.appendChild(row);
    }
  }

  function playFormatEntry(entry, btn) {
    if (state.formatAudio && state.formatPlayingBtn === btn) {
      stopPreview();
      return;
    }
    stopPreview();
    const audio = new Audio(entry.url);
    state.formatAudio = audio;
    state.formatPlayingBtn = btn;
    btn.textContent = "■ 停止";
    audio.addEventListener("ended", () => {
      if (state.formatAudio === audio) {
        state.formatAudio = null;
        state.formatPlayingBtn = null;
        btn.textContent = "▶ 开始朗读";
      }
    });
    audio.play().catch(() => toast("播放失败：请先点一下页面（浏览器自动播放限制）"));
  }

  function downloadFormatEntry(entry) {
    const a = document.createElement("a");
    a.href = entry.url;
    a.download = `novel-tts-${entry.spec.id}.${entry.spec.ext}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function onFormatChange(e) {
    const input = e.target.closest("input[data-format]");
    if (!input) return;
    const id = input.dataset.format;
    if (input.checked) {
      state.formats.add(id);
    } else {
      state.formats.delete(id);
      if (!state.formats.size) {
        state.formats.add(id);
        input.checked = true;
        toast("至少保留一种输出格式");
        return;
      }
    }
    saveFormatSelection();
    syncFormatCheckboxes();
    updateDownloadLabel();
    stopPreview();
    clearFormatResults($("#readerFormatResults"));
    clearFormatResults($("#studioFormatResults"));
  }

  function onFormatResultsClick(container, e) {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const row = btn.closest(".format-row");
    const entries = formatResultStore.get(container);
    if (!row || !entries) return;
    const entry = entries[Number(row.dataset.idx)];
    if (!entry) return;
    if (btn.dataset.act === "play") playFormatEntry(entry, btn);
    else if (btn.dataset.act === "download") downloadFormatEntry(entry);
  }

  function bindFormats() {
    renderFormatPickers();
    for (const sel of ["#readerFormatList", "#studioFormatList"]) {
      const el = $(sel);
      if (el) el.addEventListener("change", onFormatChange);
    }
    for (const sel of ["#readerFormatResults", "#studioFormatResults"]) {
      const el = $(sel);
      if (el) el.addEventListener("click", (e) => onFormatResultsClick(el, e));
    }
  }

  /* ---------------- tabs ---------------- */

  function switchView(view, updateHash = true) {
    $$(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
    $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
    if (updateHash && location.hash !== `#${view}`) {
      history.replaceState(null, "", `#${view}`);
    }
  }

  function bindTabs() {
    $$(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const view = btn.dataset.view;
        switchView(view);
        if (view === "studio") loadVoices();
      });
    });
    $$(".subtab").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".subtab").forEach((b) => b.classList.toggle("active", b === btn));
        $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${btn.dataset.tab}`));
      });
    });
  }

  /* ---------------- reader ---------------- */

  function splitSentences(text) {
    if (!window.SentenceSplitter || window.SentenceSplitter.SPLITTER_VERSION !== 5) {
      throw new Error('分句模块未加载或版本不一致，请刷新页面。');
    }
    return window.SentenceSplitter.splitTextToStrings(text).filter(s => s.trim());
  }

  function readerStatus(text, isError = false) {
    status($("#readerStatus"), text, isError);
  }

  async function fetchSpeech(text, spec = null) {
    const voice = $("#voiceSelect").value;
    const speed = Number($("#speed").value);
    const fmt = spec || selectedFormatSpecs()[0] || AUDIO_FORMATS[AUDIO_FORMATS.length - 1];
    const t0 = performance.now();
    const res = await fetch("/v1/audio/speech", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        model: "novel-tts",
        input: text,
        voice: voice || null,
        response_format: fmt.api,
        speed,
        // 调用方已经通过 /api/v1/tts/markup/annotate 得到标记后文本，
        // 这里必须原样合成同一份文本，不能再让服务端换一个上下文重标。
        auto_markup: false,
      }),
    });
    if (!res.ok) {
      let msg = `${res.status} ${res.statusText}`;
      try {
        const data = await res.json();
        msg = data.detail || msg;
      } catch (_) { /* ignore */ }
      throw new Error(msg);
    }
    const blob = await res.blob();
    return {
      blob,
      engine: res.headers.get("x-tts-engine") || "?",
      cache: res.headers.get("x-tts-cache") || "?",
      duration: Number(res.headers.get("x-tts-duration") || 0),
      elapsed: Number(res.headers.get("x-tts-elapsed-ms") || Math.round(performance.now() - t0)),
      spec: fmt,
    };
  }

  /* ---------------- inline markup ---------------- */

  async function annotateMarkup(text) {
    return postJson("/api/v1/tts/markup/annotate", { text, auto_markup: true });
  }

  function markupKindLabel(sentence) {
    if (sentence.kind === "narration") return "旁白";
    return sentence.emotion ? "对白情绪" : "对白·自然语气";
  }

  function renderMarkupResult(result, outputSelector, detailsSelector, panelSelector) {
    const panel = panelSelector ? $(panelSelector) : null;
    if (panel) panel.classList.remove("hidden");
    const output = $(outputSelector);
    if (output) output.textContent = result.annotated_text || result.marked_text || "";
    const details = $(detailsSelector);
    if (!details) return;
    details.innerHTML = "";
    for (const sentence of result.sentences || []) {
      const row = document.createElement("div");
      row.className = `markup-sentence${sentence.kind === "narration" ? " is-narration" : ""}`;
      const head = document.createElement("b");
      head.textContent = `${Number(sentence.index) + 1}. ${markupKindLabel(sentence)}`;
      row.appendChild(head);
      row.appendChild(document.createTextNode(" "));
      const tag = document.createElement("span");
      tag.className = "markup-tag";
      tag.textContent = sentence.emotion
        ? `[${sentence.emotion}]`
        : (sentence.kind === "dialogue" ? "无标记" : "不标记");
      row.appendChild(tag);
      row.appendChild(document.createTextNode(` · ${sentence.text || ""}`));
      if (sentence.reason) {
        const reason = document.createElement("div");
        reason.textContent = `判断：${sentence.reason}`;
        row.appendChild(reason);
      }
      details.appendChild(row);
    }
  }

  async function prepareReaderMarkup(text) {
    const result = await annotateMarkup(text);
    renderMarkupResult(result, "#readerMarkupOutput", "#readerMarkupDetails", "#readerMarkupPanel");
    return result;
  }

  async function showReaderMarkup() {
    const text = $("#readerText").value.trim();
    if (!text) { toast("先输入要读的文本"); return; }
    const btn = $("#readerMarkupBtn");
    setBusy(btn, true, "分析中…");
    try {
      const result = await prepareReaderMarkup(text);
      const tags = (result.tags || []).map((tag) => `[${tag}]`).join(" ");
      readerStatus(
        `已生成内联标记 · ${result.sentences.length} 段 · ${tags || "未发现明确情绪，全部自然朗读"}`,
      );
    } catch (err) {
      readerStatus(`分析失败：${err.message}`, true);
    } finally {
      setBusy(btn, false, "查看内联标记后文本");
    }
  }

  function releaseReader(clearStatus = true) {
    const player = $("#player");
    player.onended = null;
    player.pause();
    player.removeAttribute("src");
    player.load();
    player.hidden = true;
    reader.urls.forEach((u) => URL.revokeObjectURL(u));
    reader.urls = [];
    reader.prefetched.clear();
    reader.active = false;
    reader.stopFlag = true;
    $("#playBtn").textContent = "▶ 开始朗读";
    if (clearStatus) readerStatus("");
  }

  /** 把句子列表切成"合成组"：1 / 3 / 6 / 6 …（首组小=快出声，后面大=吞吐高）。 */
  function buildGroups(sentences) {
    const groups = [];
    let i = 0;
    while (i < sentences.length) {
      const size = READER_GROUP_RAMP[Math.min(groups.length, READER_GROUP_RAMP.length - 1)];
      const chunk = sentences.slice(i, i + size);
      groups.push({
        from: i,
        to: i + chunk.length - 1,
        count: chunk.length,
        text: chunk.join(""),
      });
      i += chunk.length;
    }
    return groups;
  }

  function groupLabel(g, total) {
    return g.count === 1 ? `第 ${g.from + 1}/${total} 句` : `第 ${g.from + 1}–${g.to + 1}/${total} 句`;
  }

  /** 立刻发出某一组的合成请求（不 await）。 */
  function prefetchGroup(gi) {
    if (gi >= reader.groups.length || reader.prefetched.has(gi)) return;
    const task = fetchSpeech(reader.groups[gi].text).catch((err) => ({ error: err }));
    reader.prefetched.set(gi, task);
  }

  /** 预取当前组之后的若干组：让 GPU 在播放期间持续干活，而不是等播完再合成。 */
  function prefetchAhead(gi) {
    for (let k = 1; k <= READER_PREFETCH; k += 1) prefetchGroup(gi + k);
  }

  async function playGroup(gi) {
    if (!reader.active || reader.stopFlag) return;
    const n = reader.sentences.length;
    if (gi >= reader.groups.length) {
      releaseReader(false);
      readerStatus(`朗读完成 · 共 ${n} 句 · ${reader.groups.length} 次合成`);
      return;
    }
    reader.gi = gi;
    const g = reader.groups[gi];
    let entry = reader.prefetched.get(gi);
    if (entry) {
      reader.prefetched.delete(gi);
      entry = await entry;
    } else {
      const stopTick = statusTicker($("#readerStatus"), `${groupLabel(g, n)} 合成中…`);
      try {
        entry = await fetchSpeech(g.text);
      } finally {
        stopTick();
      }
    }
    if (!reader.active || reader.stopFlag) return;
    if (entry.error) throw entry.error;

    const url = URL.createObjectURL(entry.blob);
    reader.urls.push(url);
    const player = $("#player");
    player.src = url;
    player.hidden = false;
    try {
      await player.play();
    } catch (_) {
      /* 浏览器自动播放限制：仍把音频挂上，用户可手动点播放 */
    }
    const ahead = reader.groups.length - gi - 1;
    readerStatus(
      `播放中 ${groupLabel(g, n)} · 合成 ${(entry.elapsed / 1000).toFixed(1)}s · `
      + `音频 ${entry.duration.toFixed(1)}s · ${entry.cache}`
      + (ahead > 0 ? ` · 剩余 ${ahead} 组` : ""),
    );
    // 边播边把后面的组排进队列，避免"第一句读完第二句还在合成"
    prefetchAhead(gi);
  }

  async function speak() {
    if (reader.formatBusy) {
      toast("正在合成所选格式，请稍候");
      return;
    }
    if (reader.active) {
      releaseReader();
      return;
    }
    const text = $("#readerText").value.trim();
    if (!text) { toast("先输入要读的文本"); return; }
    const specs = selectedFormatSpecs();
    if (specs.length > 1) {
      await speakFormats(text, specs);
      return;
    }
    let sentences;
    try {
      const result = await prepareReaderMarkup(text);
      sentences = Array.isArray(result.sentences)
        ? result.sentences.map(row => row.marked_text).filter(s => typeof s === "string" && s.trim())
        : splitSentences(result.annotated_text || text);
    } catch (err) {
      readerStatus(`分析失败：${err.message}`, true);
      return;
    }
    reader.active = true;
    reader.stopFlag = false;
    reader.sentences = sentences;
    reader.groups = buildGroups(sentences);
    reader.gi = 0;
    reader.urls = [];
    reader.prefetched.clear();
    $("#playBtn").textContent = "■ 停止";
    readerStatus(
      `准备合成 · 共 ${sentences.length} 句 · 分 ${reader.groups.length} 组`
      + "（每组 1/3/6 句，边播边合成）",
    );
    // 只先把第 1 组发出去：后两组要等第 1 组的音频时长出来再排队，
    // 这样「第一批」在服务端的串行队列里一定排最前面。
    prefetchGroup(0);
    const player = $("#player");
    player.onended = () => {
      if (reader.active && !reader.stopFlag) {
        playGroup(reader.gi + 1).catch((err) => {
          releaseReader();
          readerStatus(`失败：${err.message}`, true);
        });
      }
    };
    try {
      await playGroup(0);
    } catch (err) {
      releaseReader();
      readerStatus(`失败：${err.message}`, true);
    }
  }

  async function speakFormats(text, specs) {
    let markedText = text;
    try {
      const result = await prepareReaderMarkup(text);
      markedText = result.annotated_text || text;
    } catch (err) {
      readerStatus(`分析失败：${err.message}`, true);
      return;
    }
    reader.formatBusy = true;
    releaseReader(false);
    stopPreview();
    const btn = $("#playBtn");
    const container = $("#readerFormatResults");
    const entries = [];
    setBusy(btn, true, "合成中…");
    container.innerHTML = '<p class="hint">正在生成所选格式…</p>';
    try {
      for (const spec of specs) {
        const stopTick = statusTicker($("#readerStatus"), `合成 ${spec.label}…`);
        let entry;
        try {
          entry = await fetchSpeech(markedText, spec);
        } finally {
          stopTick();
        }
        entries.push(makeResultEntry(
          spec,
          entry.blob,
          `${(entry.blob.size / 1024).toFixed(1)} KB · 音频 ${entry.duration.toFixed(1)}s`,
        ));
      }
      renderFormatResults(container, entries);
      readerStatus(`已生成 ${specs.length} 种格式，点每行「▶ 开始朗读」分别试听`);
    } catch (err) {
      if (entries.length) renderFormatResults(container, entries);
      else clearFormatResults(container);
      readerStatus(`失败：${err.message}`, true);
    } finally {
      reader.formatBusy = false;
      setBusy(btn, false, "▶ 开始朗读");
    }
  }

  async function downloadAll() {
    const text = $("#readerText").value.trim();
    if (!text) { toast("先输入要读的文本"); return; }
    const specs = selectedFormatSpecs();
    const btn = $("#downloadBtn");
    let markedText = text;
    try {
      const result = await prepareReaderMarkup(text);
      markedText = result.annotated_text || text;
    } catch (err) {
      readerStatus(`分析失败：${err.message}`, true);
      return;
    }
    setBusy(btn, true, specs.length > 1 ? `合成 ${specs.length} 种格式…` : "整段合成中…");
    const stopTick = statusTicker(
      $("#readerStatus"),
      specs.length > 1 ? "按所选格式逐个合成（长文比逐句快）…" : "整段合成中（批量，长文比逐句快）…",
    );
    try {
      for (const spec of specs) {
        const entry = await fetchSpeech(markedText, spec);
        const url = URL.createObjectURL(entry.blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `novel-tts-${spec.id}.${spec.ext}`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
        if (specs.length > 1) await new Promise((resolve) => setTimeout(resolve, 300));
      }
      stopTick();
      readerStatus(`下载完成 · 共 ${specs.length} 种格式`);
    } catch (err) {
      stopTick();
      readerStatus(`下载失败：${err.message}`, true);
    } finally {
      setBusy(btn, false, specs.length === 1 ? `下载 ${specs[0].label}` : "下载所选格式");
    }
  }

  function bindReader() {
    $("#speed").addEventListener("input", (e) => {
      $("#speedVal").textContent = `${Number(e.target.value).toFixed(2)}×`;
    });
    $("#playBtn").addEventListener("click", () => {
      if (reader.active) releaseReader();
      else speak();
    });
    $("#stopBtn").addEventListener("click", () => releaseReader());
    $("#downloadBtn").addEventListener("click", downloadAll);
    $("#readerMarkupBtn").addEventListener("click", showReaderMarkup);
    $("#readerMarkupClose").addEventListener("click", () => {
      $("#readerMarkupPanel").classList.add("hidden");
    });
    $("#voiceSelect").addEventListener("change", () => highlightQuick());
    $("#readerText").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) speak();
    });
  }

  /* ---------------- 读音训练场 ---------------- */

  function trainingStopPlayback(clearStatus = false) {
    const player = $("#trainingPlayer");
    player.pause();
    player.removeAttribute("src");
    player.load();
    player.hidden = true;
    if (state.trainingUrl) {
      URL.revokeObjectURL(state.trainingUrl);
      state.trainingUrl = "";
    }
    if (clearStatus) status($("#trainingStatus"), "");
  }

  async function annotateTraining() {
    const text = $("#trainingText").value.trim();
    if (!text) throw new Error("先输入要练习的文本");
    const result = await annotateMarkup(text);
    renderMarkupResult(
      result,
      "#trainingMarkupOutput",
      "#trainingMarkupDetails",
      "#trainingMarkupPanel",
    );
    const tags = (result.tags || []).map((tag) => `[${tag}]`).join(" ") || "未发现明确情绪";
    $("#trainingMeta").textContent = `共 ${result.sentences.length} 段 · ${tags}`;
    return result;
  }

  async function showTrainingMarkup() {
    const btn = $("#trainingMarkupBtn");
    setBusy(btn, true, "分析中…");
    status($("#trainingStatus"), "分析上一句 / 本句 / 下一句…");
    try {
      const result = await annotateTraining();
      const tags = (result.tags || []).map((tag) => `[${tag}]`).join(" ");
      status(
        $("#trainingStatus"),
        `已生成内联标记 · ${tags || "全部自然朗读"}`,
      );
    } catch (err) {
      status($("#trainingStatus"), `分析失败：${err.message}`, true);
    } finally {
      setBusy(btn, false, "查看内联标记后文本");
    }
  }

  async function playTraining() {
    const btn = $("#trainingPlayBtn");
    setBusy(btn, true, "处理中…");
    trainingStopPlayback();
    status($("#trainingStatus"), "分析并生成标记后文本…");
    try {
      const result = await annotateTraining();
      const markedText = result.annotated_text || result.marked_text || "";
      if (!markedText.trim()) throw new Error("标记后文本为空");
      const voice = $("#trainingVoiceSelect").value;
      if (!voice) throw new Error("没有可用音色，请先到音色工坊生成音色");
      const speed = Number($("#trainingSpeed").value);
      status($("#trainingStatus"), "按标记后文本合成中…");
      const res = await fetch("/v1/audio/speech", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          model: "novel-tts",
          input: markedText,
          voice,
          response_format: "wav",
          speed,
          // 与上方展示的 markedText 完全一致：不再二次自动标记。
          auto_markup: false,
        }),
      });
      if (!res.ok) {
        let message = `${res.status} ${res.statusText}`;
        try {
          const data = await res.json();
          message = data.detail || data.message || message;
        } catch (_) { /* ignore */ }
        throw new Error(message);
      }
      const blob = await res.blob();
      trainingStopPlayback();
      state.trainingUrl = URL.createObjectURL(blob);
      const player = $("#trainingPlayer");
      player.src = state.trainingUrl;
      player.hidden = false;
      try {
        await player.play();
      } catch (_) {
        /* 浏览器自动播放限制：保留播放器，可手动点播放 */
      }
      const engine = res.headers.get("x-tts-engine") || "?";
      const cache = res.headers.get("x-tts-cache") || "?";
      const duration = Number(res.headers.get("x-tts-duration") || 0);
      status(
        $("#trainingStatus"),
        `完成 · ${engine} · ${cache} · 音频 ${duration.toFixed(1)}s`,
      );
    } catch (err) {
      trainingStopPlayback();
      status($("#trainingStatus"), `失败：${err.message}`, true);
    } finally {
      setBusy(btn, false, "▶ 按标记文本朗读");
    }
  }

  async function loadMarkupSpec() {
    try {
      const data = await json("/api/v1/tts/markup/spec");
      state.markupSpec = data;
      const wrap = $("#trainingTagList");
      if (!wrap) return;
      wrap.innerHTML = "";
      for (const tag of data.tags || []) {
        const chip = document.createElement("span");
        chip.className = "tag-chip";
        chip.textContent = `[${tag.id}]`;
        chip.title = `${tag.label}：${tag.description}`;
        wrap.appendChild(chip);
      }
    } catch (err) {
      const wrap = $("#trainingTagList");
      if (wrap) wrap.textContent = `标签加载失败：${err.message}`;
    }
  }

  function bindTraining() {
    $("#trainingMarkupBtn").addEventListener("click", showTrainingMarkup);
    $("#trainingPlayBtn").addEventListener("click", playTraining);
    $("#trainingStopBtn").addEventListener("click", () => trainingStopPlayback(true));
    $("#trainingSpeed").addEventListener("input", (e) => {
      $("#trainingSpeedVal").textContent = `${Number(e.target.value).toFixed(2)}×`;
    });
    $("#trainingText").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) showTrainingMarkup();
    });
  }

  /* ---------------- voices ---------------- */

  async function loadVoices() {
    try {
      const data = await json("/api/v1/voices");
      state.voices = data.voices || [];
      $("#voiceCount").textContent = String(data.count ?? state.voices.length);
      renderVoiceList();
      renderVoiceSelect();
      renderQuick();
    } catch (err) {
      toast(`加载音色失败：${err.message}`);
    }
  }

  function fillVoiceSelect(select, emptyLabel) {
    if (!select) return;
    const current = select.value;
    select.innerHTML = "";
    if (!state.voices.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = emptyLabel;
      select.appendChild(opt);
      return;
    }
    for (const v of state.voices) {
      const opt = document.createElement("option");
      opt.value = v.voice_id;
      opt.textContent = `${v.name} · ${SOURCE_LABEL[v.source] || v.source}`;
      select.appendChild(opt);
    }
    if (current && state.voices.some((v) => v.voice_id === current)) select.value = current;
  }

  function renderVoiceSelect() {
    fillVoiceSelect($("#voiceSelect"), "（还没有音色，去工坊录一个）");
    fillVoiceSelect($("#trainingVoiceSelect"), "（还没有音色，去工坊录一个）");
  }

  function voiceCard(v) {
    const attrs = [ATTR_LABEL[v.attributes.gender], ATTR_LABEL[v.attributes.age], ATTR_LABEL[v.attributes.pitch], ATTR_LABEL[v.attributes.pace]]
      .filter(Boolean).join(" · ");
    const timbre = (v.attributes.timbre || []).map((t) => ATTR_LABEL[t] || t).join(" / ");
    const card = document.createElement("div");
    card.className = "voice-card";
    card.innerHTML = `
      <div class="voice-title">
        <b>${escapeHtml(v.name)}</b>
        <span class="src ${v.source}">${SOURCE_LABEL[v.source] || v.source}</span>
        ${v.status === "draft" ? '<span class="badge warn">草稿</span>' : ""}
        ${v.engine_hint === "mock" ? '<span class="badge warn">占位音</span>' : ""}
      </div>
      <div class="voice-attrs">${escapeHtml(attrs)}${timbre ? " · " + escapeHtml(timbre) : ""}${v.duration_sec ? " · " + v.duration_sec.toFixed(1) + "s" : ""}</div>
      <div class="voice-actions">
        <button class="mini" data-act="preview" data-id="${v.voice_id}">试听</button>
        <button class="mini" data-act="use" data-id="${v.voice_id}">用于朗读</button>
        <button class="mini" data-act="export" data-id="${v.voice_id}">导出</button>
        <button class="mini danger" data-act="delete" data-id="${v.voice_id}">删除</button>
      </div>`;
    return card;
  }

  function renderVoiceList() {
    const list = $("#voiceList");
    list.innerHTML = "";
    if (!state.voices.length) {
      list.innerHTML = '<p class="hint">还没有音色。先摇一个，或录一段。</p>';
      return;
    }
    for (const v of state.voices) list.appendChild(voiceCard(v));
  }

  function renderQuick() {
    const wrap = $("#voiceQuick");
    wrap.innerHTML = "";
    for (const v of state.voices.slice(0, 6)) {
      const chip = document.createElement("button");
      chip.className = "chip";
      chip.textContent = v.name;
      chip.dataset.voiceId = v.voice_id;
      chip.title = `${v.name}（${SOURCE_LABEL[v.source] || v.source}）`;
      chip.addEventListener("click", () => {
        $("#voiceSelect").value = v.voice_id;
        highlightQuick();
        speak();
      });
      wrap.appendChild(chip);
    }
    highlightQuick();
  }

  function highlightQuick() {
    const current = $("#voiceSelect").value;
    $$("#voiceQuick .chip").forEach((chip) => chip.classList.toggle("active", chip.dataset.voiceId === current));
  }

  function bindVoiceList() {
    $("#voiceList").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn) return;
      const { act, id } = btn.dataset;
      const voice = state.voices.find((v) => v.voice_id === id);
      if (!voice) return;
      if (act === "preview") {
        await previewVoiceFormats(voice, btn);
      } else if (act === "use") {
        $("#voiceSelect").value = id;
        switchView("reader");
        highlightQuick();
        toast(`已选择：${voice.name}`);
      } else if (act === "export") {
        window.open(`/api/v1/voices/${id}/export`, "_blank");
      } else if (act === "delete") {
        if (!confirm(`删除音色「${voice.name}」？文件与缓存会一起删除。`)) return;
        try {
          await request(`/api/v1/voices/${id}`, { method: "DELETE" });
          toast("已删除");
          await loadVoices();
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    });
  }

  async function previewVoiceFormats(voice, btn) {
    const container = $("#studioFormatResults");
    const specs = selectedFormatSpecs();
    const text = (state.options && state.options.preview_text)
      || "他重新拾起那柄重剑，抬头看了看天。";
    const entries = [];
    if (btn) btn.disabled = true;
    if (container) container.innerHTML = '<p class="hint">正在生成所选格式…</p>';
    try {
      for (const spec of specs) {
        const res = await request("/v1/audio/speech", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            model: "novel-tts",
            input: text,
            voice: voice.voice_id,
            response_format: spec.api,
            speed: 1,
          }),
        });
        const blob = await res.blob();
        entries.push(makeResultEntry(spec, blob));
      }
      renderFormatResults(container, entries);
      if (container) container.scrollIntoView({ behavior: "smooth", block: "nearest" });
      toast(`已生成 ${specs.length} 种格式`);
    } catch (err) {
      if (entries.length) renderFormatResults(container, entries);
      else clearFormatResults(container);
      toast(`试听失败：${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* ---------------- options ---------------- */

  async function loadOptions() {
    try {
      const data = await json("/api/v1/studio/options");
      state.options = data;
      const fill = (id, key) => {
        const select = $(id);
        const first = select.firstElementChild;
        select.innerHTML = "";
        if (first) select.appendChild(first);
        for (const [value, label] of data.attributes[key] || []) {
          const opt = document.createElement("option");
          opt.value = value;
          opt.textContent = label;
          select.appendChild(opt);
        }
      };
      fill("#fGender", "gender");
      fill("#fAge", "age");
      fill("#fPitch", "pitch");
      fill("#fPace", "pace");
      fill("#fTimbre", "timbre");
      fill("#fUse", "use");
      if (data.recording_script) $("#recordingScript").textContent = data.recording_script;
    } catch (err) {
      toast(`加载选项失败：${err.message}`);
    }
  }

  /* ---------------- random ---------------- */

  function bindRandom() {
    $("#shakeBtn").addEventListener("click", shake);
    $("#candidates").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn) return;
      const cid = btn.dataset.cid;
      const candidate = (state.candidates || []).find((c) => c.candidate_id === cid);
      if (!candidate) return;
      if (btn.dataset.act === "preview") {
        await previewCandidateFormats(candidate, btn);
      } else if (btn.dataset.act === "keep") {
        await keepCandidate(candidate, btn);
      }
    });
  }

  async function previewCandidateFormats(candidate, btn) {
    const container = $("#studioFormatResults");
    const specs = selectedFormatSpecs();
    const entries = [];
    if (btn) btn.disabled = true;
    if (container) container.innerHTML = '<p class="hint">正在生成所选格式…</p>';
    try {
      for (const spec of specs) {
        const res = await request(
          `/api/v1/studio/candidates/${encodeURIComponent(candidate.candidate_id)}?format=${encodeURIComponent(spec.api)}`,
        );
        const blob = await res.blob();
        entries.push(makeResultEntry(
          spec,
          blob,
          `${(blob.size / 1024).toFixed(1)} KB`
            + (candidate.duration_sec ? ` · 音频 ${Number(candidate.duration_sec).toFixed(1)}s` : ""),
        ));
      }
      renderFormatResults(container, entries);
      if (container) container.scrollIntoView({ behavior: "smooth", block: "nearest" });
      toast(`已生成 ${specs.length} 种格式`);
    } catch (err) {
      if (entries.length) renderFormatResults(container, entries);
      else clearFormatResults(container);
      toast(`试听失败：${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function shake() {
    const attrs = {};
    for (const [id, key] of [["#fGender", "gender"], ["#fAge", "age"], ["#fPitch", "pitch"], ["#fPace", "pace"], ["#fUse", "use"]]) {
      const value = $(id).value;
      if (value) attrs[key] = value;
    }
    const timbre = $("#fTimbre").value;
    if (timbre) attrs.timbre = [timbre];
    const btn = $("#shakeBtn");
    setBusy(btn, true, "摇号中…");
    const t0 = performance.now();
    const timer = setInterval(() => {
      btn.textContent = `摇号中… ${((performance.now() - t0) / 1000).toFixed(0)}s`;
    }, 500);
    try {
      const body = { attrs, count: 3 };
      if (state.seed != null) body.seed = state.seed;
      const data = await postJson("/api/v1/voices/random", body);
      state.candidates = data.candidates || [];
      state.seed = data.next_seed;
      $("#seedLabel").textContent = `seed ${data.seed ?? "随机"} → 下一批 ${data.next_seed}`;
      renderCandidates();
    } catch (err) {
      toast(`摇号失败：${err.message}`);
    } finally {
      clearInterval(timer);
      setBusy(btn, false, "🎲 摇一摇");
    }
  }

  function renderCandidates() {
    const wrap = $("#candidates");
    wrap.innerHTML = "";
    if (!state.candidates || !state.candidates.length) {
      wrap.innerHTML = '<p class="hint">点上方「摇一摇」，生成 3 个候选音色；试听后保留喜欢的。</p>';
      return;
    }
    for (const c of state.candidates) {
      const card = document.createElement("div");
      card.className = "candidate";
      const attrs = [ATTR_LABEL[c.attributes.gender], ATTR_LABEL[c.attributes.age], ATTR_LABEL[c.attributes.pitch], ATTR_LABEL[c.attributes.pace]]
        .filter(Boolean).join(" · ");
      card.innerHTML = `
        <b>${escapeHtml(c.name)}</b>
        <div class="desc">${escapeHtml(attrs)}${c.description ? " · " + escapeHtml(c.description) : ""}${c.engine === "mock" ? "（占位音）" : ""}</div>
        <div class="row">
          <button class="btn" data-act="preview" data-cid="${c.candidate_id}">▶ 试听</button>
          <button class="btn primary" data-act="keep" data-cid="${c.candidate_id}">保留</button>
        </div>`;
      wrap.appendChild(card);
    }
  }

  async function keepCandidate(candidate, btn) {
    const name = prompt("给这个音色起个名字", candidate.name);
    if (!name) return;
    setBusy(btn, true, "保存中…");
    try {
      const data = await postJson("/api/v1/voices", {
        candidate_id: candidate.candidate_id,
        name,
        consent: { type: "synthetic" },
      });
      toast(`已保存：${data.voice.name}`);
      state.candidates = (state.candidates || []).filter((c) => c.candidate_id !== candidate.candidate_id);
      renderCandidates();
      await loadVoices();
    } catch (err) {
      toast(`保存失败：${err.message}`);
    } finally {
      setBusy(btn, false, "保留");
    }
  }

  /* ---------------- record ---------------- */

  function bindRecord() {
    $("#recordBtn").addEventListener("click", () => {
      if (state.mediaRecorder && state.mediaRecorder.state === "recording") stopRecording();
      else startRecording();
    });
  }

  function pickMime() {
    const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4"];
    for (const type of candidates) {
      if (window.MediaRecorder && MediaRecorder.isTypeSupported(type)) return type;
    }
    return "";
  }

  async function startRecording() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast("浏览器不支持录音；请改用「上传音频」");
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, sampleRate: 48000, echoCancellation: false, noiseSuppression: false, autoGainControl: false },
      });
      const mime = pickMime();
      state.stream = stream;
      state.chunks = [];
      state.mediaRecorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
      state.mediaRecorder.addEventListener("dataavailable", (e) => {
        if (e.data && e.data.size) state.chunks.push(e.data);
      });
      state.mediaRecorder.addEventListener("stop", () => finishRecording(mime));
      state.mediaRecorder.start(200);

      state.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      const source = state.audioCtx.createMediaStreamSource(stream);
      const analyser = state.audioCtx.createAnalyser();
      analyser.fftSize = 1024;
      source.connect(analyser);
      state.analyser = analyser;

      state.recStart = Date.now();
      $("#recordBtn").classList.add("on");
      $("#recordBtn").textContent = "■ 停止录制";
      status($("#recordStatus"), "录音中…");
      tickLevel();
    } catch (err) {
      const msg = String(err && err.message ? err.message : err);
      toast(`无法使用麦克风：${msg}`);
      status($("#recordStatus"), "麦克风不可用：请允许权限，或改用「上传音频」。", true);
    }
  }

  function tickLevel() {
    if (!state.mediaRecorder || state.mediaRecorder.state !== "recording") return;
    const sec = (Date.now() - state.recStart) / 1000;
    $("#recTimer").textContent = formatTime(sec);
    if (state.analyser) {
      const buf = new Uint8Array(state.analyser.fftSize);
      state.analyser.getByteTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i += 1) {
        const x = (buf[i] - 128) / 128;
        sum += x * x;
      }
      const rms = Math.sqrt(sum / buf.length);
      $("#levelBar").style.width = `${Math.min(100, rms * 320)}%`;
    }
    state.raf = requestAnimationFrame(tickLevel);
  }

  function stopRecording() {
    if (state.mediaRecorder && state.mediaRecorder.state === "recording") state.mediaRecorder.stop();
    if (state.stream) state.stream.getTracks().forEach((t) => t.stop());
    if (state.audioCtx) state.audioCtx.close().catch(() => {});
    cancelAnimationFrame(state.raf);
    state.audioCtx = null;
    state.analyser = null;
    $("#recordBtn").classList.remove("on");
    $("#recordBtn").textContent = "● 开始录制";
    $("#levelBar").style.width = "0";
  }

  async function finishRecording(mime) {
    const blob = new Blob(state.chunks, { type: mime || "audio/webm" });
    if (blob.size < 2000) {
      status($("#recordStatus"), "录音太短，请重试。", true);
      return;
    }
    const ext = (mime || "").includes("mp4") ? "mp4" : "webm";
    const fd = new FormData();
    fd.append("audio", blob, `rec.${ext}`);
    fd.append("prompt_text", $("#recordingScript").textContent.trim());
    fd.append("consent", "self");
    const btn = $("#recordBtn");
    setBusy(btn, true, "上传中…");
    status($("#recordStatus"), "上传与质检…");
    try {
      const meta = await json("/api/v1/voices/record", { method: "POST", body: fd });
      renderSession(meta, "record");
      status($("#recordStatus"), "");
    } catch (err) {
      status($("#recordStatus"), `失败：${err.message}`, true);
    } finally {
      setBusy(btn, false, "● 开始录制");
    }
  }

  /* ---------------- upload ---------------- */

  function bindUpload() {
    $("#uploadBtn").addEventListener("click", async () => {
      const file = $("#uploadFile").files[0];
      if (!file) { toast("先选一个音频文件"); return; }
      const fd = new FormData();
      fd.append("audio", file, file.name);
      const btn = $("#uploadBtn");
      setBusy(btn, true, "上传中…");
      status($("#uploadStatus"), "上传与质检…");
      try {
        const meta = await json("/api/v1/voices/upload", { method: "POST", body: fd });
        renderSession(meta, "upload");
        status($("#uploadStatus"), "");
      } catch (err) {
        status($("#uploadStatus"), `失败：${err.message}`, true);
      } finally {
        setBusy(btn, false, "上传并质检");
      }
    });
  }

  /* ---------------- session result ---------------- */

  function renderSession(meta, kind) {
    state.session = { id: meta.session_id, kind };
    const box = $("#resultArea");
    box.classList.remove("hidden");
    const quality = meta.quality || {};
    const badge = $("#qualityBadge");
    badge.textContent = quality.passed ? `通过 · ${(quality.duration_sec || 0).toFixed(1)}s` : "需要调整";
    badge.className = `quality ${quality.passed ? "ok" : "bad"}`;
    const notes = $("#qualityNotes");
    notes.innerHTML = "";
    for (const note of quality.notes || []) {
      const li = document.createElement("li");
      li.textContent = note;
      notes.appendChild(li);
    }
    const player = $("#sessionPlayer");
    player.src = meta.preview_url;
    player.load();
    clearFormatResults($("#studioFormatResults"));
    $("#voiceName").value = kind === "record" ? "我的音色" : "导入音色";
    box.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function previewSessionFormats() {
    if (!state.session) { toast("没有可试听的录音"); return; }
    const container = $("#studioFormatResults");
    const specs = selectedFormatSpecs();
    const entries = [];
    if (container) container.innerHTML = '<p class="hint">正在生成所选格式…</p>';
    try {
      for (const spec of specs) {
        const res = await request(
          `/api/v1/studio/sessions/${encodeURIComponent(state.session.id)}?format=${encodeURIComponent(spec.api)}`,
        );
        const blob = await res.blob();
        entries.push(makeResultEntry(spec, blob));
      }
      renderFormatResults(container, entries);
      if (container) container.scrollIntoView({ behavior: "smooth", block: "nearest" });
      toast(`已生成 ${specs.length} 种格式`);
    } catch (err) {
      if (entries.length) renderFormatResults(container, entries);
      else clearFormatResults(container);
      toast(`试听失败：${err.message}`);
    }
  }

  function bindSave() {
    $("#sessionFormatBtn").addEventListener("click", previewSessionFormats);
    $("#saveVoiceBtn").addEventListener("click", async () => {
      if (!state.session) { toast("没有待保存的录音"); return; }
      const name = $("#voiceName").value.trim();
      if (!name) { toast("给音色起个名字"); return; }
      const btn = $("#saveVoiceBtn");
      setBusy(btn, true, "保存中…");
      try {
        const data = await postJson("/api/v1/voices", {
          session_id: state.session.id,
          name,
          consent: { type: state.session.kind === "record" ? "self" : "authorized" },
        });
        toast(`已保存：${data.voice.name}`);
        state.session = null;
        $("#resultArea").classList.add("hidden");
        $("#sessionPlayer").pause();
        await loadVoices();
      } catch (err) {
        toast(`保存失败：${err.message}`);
      } finally {
        setBusy(btn, false, "保存为音色");
      }
    });
  }

  /* ---------------- boot ---------------- */

  async function loadInfo() {
    try {
      const info = await json("/api/v1/system/info");
      const engines = info.engines || [];
      const active = engines.find((e) => e.name === info.default_engine) || engines[0] || { name: "?" };
      const isMock = active.name === "mock";
      const badge = $("#engineBadge");
      badge.textContent = `引擎：${active.name}${isMock ? "（占位）" : "（已就绪）"}`;
      badge.className = `badge ${isMock ? "warn" : "ok"}`;
      const cBadge = $("#cBadge");
      const bad = info.c_drive_paths || [];
      cBadge.textContent = bad.length ? `C 盘：${bad.join(",")}` : "C 盘：零写入";
      cBadge.className = `badge ${bad.length ? "warn" : "ok"}`;
    } catch (err) {
      $("#engineBadge").textContent = "引擎：未知";
    }
  }

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  async function boot() {
    bindTabs();
    bindFormats();
    bindReader();
    bindTraining();
    bindVoiceList();
    bindRandom();
    bindRecord();
    bindUpload();
    bindSave();
    const initial = (location.hash || "").replace("#", "");
    if (initial === "studio" || initial === "reader" || initial === "training") {
      switchView(initial, false);
    }
    const sub = new URLSearchParams(location.search).get("tab");
    if (sub) {
      const button = $(`.subtab[data-tab="${sub}"]`);
      if (button) button.click();
    }
    await Promise.all([loadInfo(), loadVoices(), loadOptions(), loadMarkupSpec()]);
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
