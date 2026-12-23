/* The Accounts list (templates/accounts.html, mockup 100, dev/changelog/2073).

   Rows are server-rendered (templates/_account_row.html); this file adds what the page does:

   1. **The tabs** (Accounts, Providers, Usage) switch in place and each has its address
      (?tab=), through util.js's initTabs.

   2. **The row opens its account** (design/standard.md 4.9), through bindNavClicks so a
      Ctrl/Cmd/middle click opens a new tab. A control in the row does its own thing, and a
      [data-tip] target shows its tooltip rather than navigating. Nothing in a row may
      stopPropagation on the way up: the menu handler is delegated on document in util.js.

   3. **Every action goes through the shared helpers in account-actions.js**, which the account
      page uses too, so the two surfaces run the same code, the conflict override included.

   4. **On a phone a row's menu is the bottom sheet**, built from the row's own menu, so the
      two list the same actions in the same order. Capture phase, so util.js's own handler
      never opens the popover as well.

   5. **The list bar**: the search, the All / Needs attention / Auto-sync off chips and the
      shared Sort (sort-menu.js). Sort orders the rows inside each provider's band, never
      across them: the bands are the list's sections.

   6. **The list keeps itself current** (dev/changelog/921) by swapping in a fresh server
      render, never by patching rows from JSON. A swap replaces the rows, so the search, the
      chip and the order are applied again after it, and every handler is delegated.

   7. **Sync all** is the sync queue's shared confirm (sync-queue.js).

   8. **Add account** is a dialog (account-modal.js::openAddAccount), opened by its buttons and
      by ?add=1, where /accounts/new sends.

   Depends on util.js, account-actions.js, account-modal.js (openAddAccount), sync-queue.js
   (confirmSyncQueue) and sort-menu.js (createSortMenu).
*/
(() => {
  'use strict';

  const reload = () => window.location.reload();
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  // ── 1. Tabs ──────────────────────────────────────────────────────────────
  const tabStrip = document.getElementById('acct-tabs');
  initTabs(tabStrip, {
    param: 'tab',
    onSelect: (id) => { $$('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; }); },
  });

  // ── 2. A row opens its account ───────────────────────────────────────────
  const NO_NAV = '.row-menu, .menu, a, button, [data-tip]';
  bindNavClicks(document, (e) => {
    const row = e.target.closest('.ac-row[data-href], .prov-acct-row[data-href]');
    return row && !e.target.closest(NO_NAV) ? row.dataset.href : null;
  });

  // ── 3. Actions ───────────────────────────────────────────────────────────
  function run(act, row) {
    const id = row.dataset.acct;
    const hooks = { onDone: reload };
    switch (act) {
      case 'sync':
        confirmAccountSync(id, row.dataset.name, JSON.parse(row.dataset.syncPrompt || 'null'), hooks);
        return;
      case 'cancel-sync':
        accountCancelSync(id, hooks);
        return;
      case 'unqueue-sync':
        accountUnqueueSync(id, hooks);
        return;
      case 'force-epg':
        confirmForceEpgResync(id, hooks);
        return;
      case 'block':
        confirmBlockAccount({ id, name: row.dataset.name, limit: row.dataset.limit, onDone: reload });
        return;
      case 'examples-remove':
        window.removeExamples();
        return;
      case 'hosts-check':
        // One host at a time on the server's line (app/host_checks.py); the live refresh
        // follows it, since each check moves the account signature.
        postHostCheck(`/api/accounts/${id}/hosts/check`);
        return;
      case 'delete':
        confirmDeleteAccount({
          id, name: row.dataset.name, channels: row.dataset.channels, epg: row.dataset.epg, onDone: reload,
        });
        return;
      default:
        // Named rather than ignored: an action the template offers and this file does not
        // handle is a button that does nothing, which must not be silent.
        console.warn('unhandled account row action', act);
    }
  }

  function postHostCheck(url) {
    jsonFetch(url, { method: 'POST' })
      .then((res) => { showToast(res.message || 'Done.', { durationMs: 8000 }); refreshList({ announceEnd: false }); })
      .catch((err) => showToast(err.message || 'Could not start the check.', { type: 'error' }));
  }

  document.addEventListener('click', (e) => {
    const all = e.target.closest('[data-hosts-check-all]');
    if (all && !all.disabled) { closeMenus(); postHostCheck('/api/accounts/hosts/check'); return; }
    const stop = e.target.closest('[data-hosts-check-stop]');
    if (stop) postHostCheck('/api/accounts/hosts/check/stop');
  });

  document.addEventListener('click', (e) => {
    const item = e.target.closest('.ac-row .menu-item[data-act]');
    if (!item || item.disabled) return;
    e.preventDefault();
    closeMenus();
    run(item.dataset.act, item.closest('.ac-row'));
  });

  // ── 4. The phone's bottom sheet ──────────────────────────────────────────
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.ac-row [data-sheet]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    const row = btn.closest('.ac-row');
    const menu = row.querySelector('.menu');
    if (menu) openMenuSheet(menu, { title: row.dataset.name, onAct: (act) => run(act, row) });
  }, true);

  // ── 5. The list bar ──────────────────────────────────────────────────────
  const search = document.getElementById('acct-search');
  let quick = 'all';
  const QUICK = {
    all: () => true,
    attn: (row) => row.dataset.attn === '1',
    syncoff: (row) => row.dataset.syncOff === '1',
  };
  const num = (v) => (v === '' || v === undefined ? null : Number(v));
  const SORT_KEYS = [
    { k: 'added', label: 'Added', start: 1, up: 'oldest first', down: 'newest first', get: (r) => Number(r.dataset.order) },
    { k: 'name', label: 'Name', start: 1, up: 'A to Z', down: 'Z to A', get: (r) => r.dataset.search },
    { k: 'channels', label: 'Channels', start: -1, up: 'fewest first', down: 'most first', get: (r) => Number(r.dataset.channels) },
    { k: 'score', label: 'Average score', start: 1, up: 'lowest first', down: 'highest first', get: (r) => num(r.dataset.score) },
    { k: 'synced', label: 'Last synced', start: -1, up: 'oldest first', down: 'newest first', get: (r) => r.dataset.synced || null },
  ];
  const keyOf = (k) => SORT_KEYS.find((x) => x.k === k);

  function applySort() {
    if (!sorter) return;
    const st = sorter.get();
    const key = keyOf(st.k);
    $$('#acct-live [data-section]').forEach((sec) => {
      const rows = Array.from(sec.querySelectorAll(':scope > .ac-row'));
      rows.sort((a, b) => {
        const av = key.get(a);
        const bv = key.get(b);
        if (av === null && bv === null) return Number(a.dataset.order) - Number(b.dataset.order);
        if (av === null) return 1;
        if (bv === null) return -1;
        const c = typeof av === 'string' ? av.localeCompare(bv) : av - bv;
        return c ? c * st.dir : Number(a.dataset.order) - Number(b.dataset.order);
      });
      rows.forEach((el) => sec.appendChild(el));
    });
  }

  function applyFilter() {
    const wrap = document.getElementById('acct-search-wrap');
    const q = search ? search.value.trim().toLowerCase() : '';
    if (wrap) wrap.classList.toggle('has-text', q.length > 0);
    const rows = $$('#acct-live .ac-row');
    let shown = 0;
    rows.forEach((row) => {
      const show = (!q || row.dataset.search.includes(q)) && QUICK[quick](row);
      row.hidden = !show;
      if (show) shown++;
    });
    $$('#acct-live [data-section]').forEach((sec) => {
      const n = sec.querySelectorAll('.ac-row:not([hidden])').length;
      sec.hidden = !n;
      const count = sec.querySelector('.band-n');
      if (count) count.textContent = `${n} ${n === 1 ? 'account' : 'accounts'}`;
    });
    const none = document.getElementById('acct-no-results');
    if (none) none.hidden = !(rows.length && !shown);
    const count = document.getElementById('acct-count');
    if (count) count.textContent = String(shown);
  }

  function setQuick(k) {
    quick = QUICK[k] ? k : 'all';
    $$('#acct-quick [data-quick]').forEach((c) => {
      const on = c.dataset.quick === quick;
      c.classList.toggle('active', on);
      c.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    applyFilter();
  }

  // The chips and the Needs attention number both say which chip they are; both are swapped
  // by the live refresh, so the click is delegated.
  const pickQuick = (q) => {
    setQuick(q.dataset.quick);
    if (q.closest('#acct-stats-row')) document.getElementById('ac-list').scrollIntoView({ behavior: 'smooth', block: 'start' });
  };
  document.addEventListener('click', (e) => {
    const q = e.target.closest('#acct-quick [data-quick], #acct-stats-row [data-quick]');
    if (q) pickQuick(q);
  });
  // The big number is a role="button" div, so Enter and Space work it as they would a button.
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const q = e.target.closest('#acct-stats-row [data-quick]');
    if (!q) return;
    e.preventDefault();
    pickQuick(q);
  });
  if (search) {
    search.addEventListener('input', applyFilter);
    search.addEventListener('keydown', (e) => { if (e.key === 'Escape') { search.value = ''; applyFilter(); } });
  }
  const clear = document.getElementById('acct-search-clear');
  if (clear) clear.addEventListener('click', () => { search.value = ''; applyFilter(); search.focus(); });

  const sorter = document.getElementById('acct-sort-btn') ? createSortMenu({
    btnEl: document.getElementById('acct-sort-btn'),
    menuEl: document.getElementById('acct-sort-menu'),
    keys: SORT_KEYS.map(({ k, label, start, up, down }) => ({ k, label, start, up, down })),
    state: { k: 'added', dir: 1 },
    onChange: () => { closeMenus(); applySort(); },
  }) : null;
  applySort();
  applyFilter();

  // ── 6. Live refresh (dev/changelog/921) ──────────────────────────────────
  // Driven by base.html's /api/nav-status poll, which hands over accounts.sync_signature().
  // Two triggers: the signature differs from the one #acct-live was rendered at, or the render
  // is a minute old, so "synced 4m ago" does not quietly drift (skipped in a background tab).
  // A refresh waits while a row's menu or phone sheet is open, and the next poll asks again.
  const LIVE_REGIONS = ['#acct-live', '#acct-stats-row', '#acct-quick', '#acct-banners', '#acct-sync-all',
    '#acct-host-check'];
  const RERENDER_MS = 60 * 1000;
  let renderedAt = Date.now();
  let inFlight = false;

  const busy = () => Boolean(document.querySelector('#acct-live .menu.open, .acct-sheet'));
  const queueRunning = () => Boolean(document.querySelector('#acct-sync-all[data-queue-running]'));

  function refreshList({ announceEnd = true } = {}) {
    if (inFlight) return;
    inFlight = true;
    const wasRunning = queueRunning();
    const hadRows = Boolean(document.getElementById('acct-search'));
    swapFromServer(LIVE_REGIONS)
      .then((doc) => {
        // The first account, or the last one gone, changes the page's shape (the tabs, the
        // list bar, Usage), which no region swap brings: load it again, once.
        if (Boolean(doc.getElementById('acct-search')) !== hadRows) {
          reload();
          return;
        }
        renderedAt = Date.now();
        applySort();
        setQuick(quick);
        if (announceEnd && wasRunning && !queueRunning()) {
          showToast('The account syncs have finished. Each row shows how its sync went.');
        }
      })
      .catch((err) => console.warn('Accounts list refresh failed; the next poll retries.', err))
      .finally(() => { inFlight = false; });
  }

  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-sync-all]');
    if (!btn || btn.disabled) return;
    closeMenus();
    confirmSyncQueue({
      url: btn.dataset.url,
      label: 'Sync all accounts',
      alwaysConfirm: true,
      // Starting or stopping says so in its own toast, and the end of a stopped queue is not
      // the queue finishing.
      onSettled: () => refreshList({ announceEnd: false }),
    });
  });

  // ── 8. Add account ───────────────────────────────────────────────────────
  // A dialog (account-modal.js, dev/changelog/2077). /accounts/new sends here with ?add=1, so
  // a link to it opens the dialog; the address drops the flag so a reload does not reopen it.
  const addAccount = () => openAddAccount(readBootJson('acct-add-data', {}));
  document.addEventListener('click', (e) => {
    if (!e.target.closest('[data-add-account]')) return;
    addAccount();
  });
  const here = new URL(window.location.href);
  if (here.searchParams.get('add') === '1') {
    here.searchParams.delete('add');
    window.history.replaceState(null, '', here.pathname + here.search + here.hash);
    addAccount();
  }

  window.__applyAccountSync = (sig) => {
    const live = document.getElementById('acct-live');
    if (!live || typeof sig !== 'string' || inFlight || busy()) return;
    const changed = sig !== live.dataset.syncSig;
    if (!changed && (Date.now() - renderedAt < RERENDER_MS || document.hidden)) return;
    refreshList();
  };
// The call parens go OUTSIDE the wrapper: `(() => {}())` is a syntax error that would take the
// whole file with it.
})();
