const Narrator = (() => {
  const byId = id => document.getElementById(id);
  const bar = byId("speechBar"), play = byId("speechPlay"), fill = byId("speechFill");
  const status = byId("speechStatus"), rate = byId("speechRate");
  const player = new Audio();
  let generation = 0;

  function stop() {
    generation++;
    player.onended = player.onerror = null;
    player.pause();
    play.textContent = "朗读";
    fill.textContent = "补齐本章";
    play.disabled = fill.disabled = false;
  }

  function close() {
    stop();
    bar.hidden = true;
    play.onclick = fill.onclick = null;
  }

  rate.onchange = () => { player.playbackRate = parseFloat(rate.value); };

  async function open({ url, edition, body, requestJson, autoplay, next, onListen }) {
    const post = fields => requestJson(url, {
      method: "POST", body: JSON.stringify({ edition, ...fields }),
    });
    const initial = generation;
    bar.hidden = false;
    play.disabled = fill.disabled = true;
    status.textContent = "检查本地音频…";
    let plan;
    try {
      plan = await post({});
      if (plan.body !== body) throw new Error("章节已更新，请重新打开");
    } catch (error) {
      if (initial === generation) status.textContent = error.message;
      return;
    }
    if (initial !== generation) return;
    const { items, revision } = plan;
    if (!items.length) {
      status.textContent = "没有可朗读的内容";
      return;
    }
    const ready = new Set(items.filter(x => x.ready).map(x => x.key));
    const paragraphs = document.querySelectorAll("#chapterReaderPane article p");
    const lines = body.split(/\r\n?|\n/).map(line => line.trim());
    const nodes = [];
    let paragraph = 0, cursor = 0;
    lines.forEach((line, n) => {
      if (!line) return;
      const p = paragraphs[paragraph++];
      if (!p) return;
      let offset = 0;
      p.replaceChildren();
      while (cursor < items.length && items[cursor].line === n) {
        const i = cursor++, text = items[i].text;
        const start = line.indexOf(text, offset);
        if (start < 0) continue;
        const span = document.createElement("span");
        span.className = "speechSentence";
        span.textContent = text;
        span.title = "从这句开始听";
        span.onclick = () => {
          if (!window.getSelection()?.toString()) begin(i);
        };
        nodes[i] = span;
        p.append(line.slice(offset, start), span);
        offset = start + text.length;
      }
      p.append(line.slice(offset));
    });

    let position = autoplay ? 0 : plan.position, active;
    function report() {
      const missing = new Set(items.filter(x => !ready.has(x.key)).map(x => x.key));
      status.textContent = `${plan.voice || "未配置音色"} · 第 ${position+1}/${items.length} 句 · ${missing.size ? "待合成 " + missing.size + " 句" : "已全部缓存"}`;
    }
    function fail(token, error) {
      if (token !== generation) return;
      stop();
      status.textContent = error.message;
    }
    async function ensure(i, mark, token) {
      const result = await post({ revision, position: i, mark });
      if (token !== generation) return false;
      if (result.key !== items[i].key) throw new Error("音频版本已变化，请重新打开");
      ready.add(result.key);
      report();
      return true;
    }
    async function speak(i, token) {
      if (token !== generation) return;
      if (i >= items.length) {
        stop();
        position = 0;
        status.textContent = "本章播放完毕";
        if (next && byId("speechNext").checked) next();
        return;
      }
      position = i;
      active?.classList.remove("speaking");
      active = nodes[i];
      active?.classList.add("speaking");
      active?.scrollIntoView({ block: "center", behavior: "smooth" });
      report();
      try {
        if (!await ensure(i, true, token)) return;
        onListen();
        player.src = "/api/speech/" + items[i].key;
        player.playbackRate = parseFloat(rate.value);
        player.onerror = () => fail(token, new Error("音频无法播放，请检查本地缓存"));
        player.onended = () => setTimeout(() => speak(i+1, token),
          PauseSettings.pauseMs(items[i].text) / player.playbackRate);
        await player.play();
        if (token === generation && items[i+1] && !ready.has(items[i+1].key)) {
          // A failed prefetch will be retried when the sentence is reached.
          ensure(i+1, false, token).catch(() => {});
        }
      } catch (error) { fail(token, error); }
    }
    function begin(i) {
      stop();
      play.textContent = "停止";
      fill.disabled = true;
      speak(i, generation);
    }
    play.onclick = () => fill.disabled ? stop() : begin(position);
    fill.onclick = async () => {
      if (play.disabled) { stop(); return; }
      const token = ++generation;
      play.disabled = true;
      fill.textContent = "停止补齐";
      try {
        for (let i = 0; i < items.length; i++) {
          if (!ready.has(items[i].key) && !await ensure(i, false, token)) return;
        }
        if (token === generation) stop();
      } catch (error) { fail(token, error); }
    };
    play.disabled = fill.disabled = false;
    report();
    if (autoplay) begin(0);
  }
  return { open, close };
})();
