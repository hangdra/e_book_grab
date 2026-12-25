/* Keyboard and pointer navigation switch already-rendered views; never fetch on tab changes. */
(() => {
  const root = document.querySelector('#progressCard');
  const tabs = Array.from(root.querySelectorAll('[role="tab"]'));
  const paneFor = tab => document.getElementById(tab.getAttribute('aria-controls'));
  const positions = new WeakMap();
  let active = tabs.find(tab => tab.getAttribute('aria-selected') === 'true');
  function activate(tab, focus = false) {
    const focusWithinTabs = tabs.includes(document.activeElement);
    if (tab === active) {
      if (focus) tab.focus({preventScroll:true});
      return;
    }
    if (active) {
      const previous = paneFor(active);
      if (!previous.hidden) positions.set(previous, previous.scrollTop);
    }
    for (const item of tabs) {
      const selected = item === tab;
      item.setAttribute('aria-selected', String(selected));
      item.tabIndex = selected ? 0 : -1;
      paneFor(item).hidden = !selected;
    }
    active = tab;
    const pane = paneFor(tab);
    pane.scrollTop = positions.get(pane) ?? 0;
    document.dispatchEvent(new CustomEvent("batch:diagnostic-view", {detail:pane}));
    // Keep focus on the visible tab without implicitly scrolling the whole page.
    if (focus || focusWithinTabs) tab.focus({preventScroll:true});
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => activate(tab));
    tab.addEventListener('keydown', event => {
      const next = {ArrowRight:(index+1)%tabs.length,ArrowLeft:(index+tabs.length-1)%tabs.length,Home:0,End:tabs.length-1}[event.key];
      if (next === undefined || event.altKey || event.ctrlKey || event.metaKey) return;
      event.preventDefault(); activate(tabs[next], true);
    });
  });
})();
