(() => {
  const tabs = [...document.querySelectorAll(".dashboard-tab")];
  if (!tabs.length) return;

  const selectTab = (name, {focus = false, updateHash = true} = {}) => {
    const selected = tabs.find((tab) => tab.dataset.tab === name) || tabs[0];
    for (const tab of tabs) {
      const active = tab === selected;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      document.querySelector(`#${tab.getAttribute("aria-controls")}`).hidden = !active;
    }
    if (focus) selected.focus();
    if (updateHash) window.history.replaceState(null, "", `#${selected.dataset.tab}`);
  };

  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => selectTab(tab.dataset.tab));
    tab.addEventListener("keydown", (event) => {
      let target = null;
      if (event.key === "ArrowRight") target = (index + 1) % tabs.length;
      if (event.key === "ArrowLeft") target = (index - 1 + tabs.length) % tabs.length;
      if (event.key === "Home") target = 0;
      if (event.key === "End") target = tabs.length - 1;
      if (target === null) return;
      event.preventDefault();
      selectTab(tabs[target].dataset.tab, {focus: true});
    });
  });

  window.addEventListener("hashchange", () => {
    selectTab(window.location.hash.slice(1), {updateHash: false});
  });
  selectTab(window.location.hash.slice(1), {updateHash: false});
})();
