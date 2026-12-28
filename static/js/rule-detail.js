/* One auto-record rule's page (templates/rule_detail.html, mockup 100).

   Thin wiring over the actions every Rules surface shares (auto-rule-modal.js). After an
   action the header, the notices and the tabs are swapped for a fresh server render
   (swapFromServer), so the template is the one renderer and the badge, the counts and every
   tab follow it. Three things are drawn or wired here, and all are redone after every swap:

   * The tab strip (util.js initTabs): each tab is its own address, ?tab=.
   * The Settings tab's form: auto-rule-modal.js draws the rule's settings as a Settings list
     into #rule-settings from the data-dialog on #rule-notices, which arrives with the swap.
   * History's filter chips and "Show more" are the shared history filter
     (util.js::bindHistoryChips over app/history_filter.py): links to this page with ?hist=
     and ?shown=, swapped in place on a plain click. Coming up's "Show more" is the same
     behavior, with ?coming=. */
(() => {
  const CFG = window.RULE_CONFIG || {};
  // Read from the notices region each time: a swap replaces it with the rule as it is now.
  const bar = () => document.getElementById('rule-notices');
  const dialog = () => JSON.parse(bar().dataset.dialog);
  const rule = () => {
    const d = dialog();
    return { id: d.id, name: d.name, scheduled: Number(bar().dataset.scheduled) || 0 };
  };

  function showTab(id) {
    document.querySelectorAll('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; });
  }

  function wireTabs() {
    const strip = document.getElementById('rule-tabs');
    if (!strip) return;
    const current = (strip.querySelector('.tab.active') || {}).dataset;
    initTabs(strip, { param: 'tab', onSelect: (id) => showTab(id) });
    if (current) showTab(current.tab);
  }

  function drawSettings() {
    const host = document.getElementById('rule-settings');
    if (!host) return;
    openAutoRuleModal({
      host, rule: dialog(), apiBase: CFG.apiBase,
      profiles: CFG.profiles, defaultCap: CFG.defaultCap, phrases: CFG.phrases,
      sportsLeagues: CFG.sportsLeagues, sportsUrl: CFG.sportsUrl, onSaved: refresh,
    });
  }

  /* After an action. A failed re-render still leaves the action done, so it falls back to a
     full load rather than leaving the page showing the rule as it was. */
  async function refresh() {
    try {
      await swapFromServer(['.page-head', '#rule-notices', '#rule-panels']);
    } catch (e) {
      window.location.reload();
      return;
    }
    wireTabs();
    drawSettings();
  }

  bindHistoryChips('#rule-history');
  bindHistoryChips('#rule-coming');

  document.addEventListener('click', (e) => {
    const act = e.target.closest('[data-act]');
    if (!act || act.disabled) return;
    closeMenus();
    const name = act.dataset.act;
    if (name === 'pause') autoRulePause(rule(), CFG, refresh);
    else if (name === 'resume') autoRuleResume(rule(), CFG, refresh);
    else if (name === 'check') autoRuleCheck(rule(), CFG, refresh);
    else if (name === 'delete') {
      openAutoRuleDelete(rule(), CFG, () => {
        window.location.href = CFG.rulesUrl;  // nav-ok: the rule this page showed is gone
      });
    }
  });

  wireTabs();
  drawSettings();
})();
