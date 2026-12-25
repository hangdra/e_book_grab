/* Keyboard and pointer navigation switch already-rendered views; never fetch on tab changes. */
(() => {
  const root = document.querySelector('#progressCard');
  const tabs = Array.from(root.querySelectorAll('[role="tab"]'));
  function activate(tab, focus = false) {
    for (const item of tabs) {
      const selected = item === tab;
      item.setAttribute('aria-selected', String(selected));
      item.tabIndex = selected ? 0 : -1;
      document.getElementById(item.getAttribute('aria-controls')).hidden = !selected;
    }
    document.dispatchEvent(new CustomEvent("batch:diagnostic-view", {detail:document.getElementById(tab.getAttribute("aria-controls"))}));
    if (focus) tab.focus();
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
