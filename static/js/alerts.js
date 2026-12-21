(() => {
  /* The Alerts tab of the Alerts page (templates/alerts.html; mockup 106, dev/changelog/2135).
     Rollout: dev/changelog/446.

     Row actions arrive through one delegated listener, because the rows they act on are
     replaced whenever the page re-renders itself. Every request path reports its own failure:
     a failed Dismiss that said nothing left the row standing with no word why (BUGS.md
     2026-08-03). */
  'use strict';

  // The page renders three cards (dev/changelog/932, 1293). Active alerts are problems still
  // happening, which the app clears by itself, so no row there offers Dismiss - and the
  // dismiss routes refuse one anyway, so a stale page cannot hide a live problem either.
  //
  // ── Live refresh (dev/changelog/1131) ─────────────────────────────────────
  // The cards (#al-live), the numbers (#al-tiles), the header's count (#al-unread) and the tab
  // strip's (#al-tabs) have ONE writer: refresh(), which swaps in the server's fresh copy. No
  // action edits a row itself - each asks for a refresh once the server has answered, so a
  // card's rows, its count and the empty state are always the template's.
  // Triggers:
  //   1. base.html's /api/nav-status poll hands over routes/alerts.py::alert_signature(),
  //      and it differs from the one #al-live was rendered at;
  //   2. the render is a minute old, so "4m 10s ago" does not quietly drift. Skipped in a
  //      background tab, where nobody reads it;
  //   3. one of this page's own actions succeeded.
  // A poll-driven refresh waits while a row's menu is open - swapping the row out from under
  // it would close it mid-choice - and the next poll asks again. An open "Show details" does
  // not hold it; the swap re-opens it instead. The search and + Filter are the person's and
  // sit outside the swapped region; applyFilter() runs again over the fresh rows.
  const LIVE_REGIONS = ['#al-live', '#al-tiles', '#al-unread', '#al-tabs'];
  const RERENDER_MS = 60 * 1000;
  const BOOT = readBootJson('al-boot', { sev: {}, order: [] });
  let renderedAt = Date.now();
  let inFlight = false;
  let again = false;

  const menuOpen = () => Boolean(document.querySelector('#al-live .menu.open'));
  const allRows = () => Array.from(document.querySelectorAll('#al-live .al-row'));

  // ── The search and + Filter (4.12): Severity, Kind, and Status, whose one value is Unread
  // ("is not Unread" is the read ones). Unsaved: a visit starts with every alert in view, which
  // is what lets the bell's Show details always land on its alert.
  const qBox = document.getElementById('al-q');
  const chipsEl = document.getElementById('al-fchips');
  const sevWord = (s) => (BOOT.sev[s] || [s])[0];
  const DIMS = [
    { k: 'sev', label: 'Severity',
      values: () => BOOT.order.filter((s) => allRows().some((r) => r.dataset.sev === s))
        .map((s) => ({ v: s, label: sevWord(s) })),
      match: (r, v) => r.dataset.sev === v },
    { k: 'kind', label: 'Kind',
      values: () => {
        const seen = new Map();
        allRows().forEach((r) => seen.set(r.dataset.type, r.dataset.typeLabel));
        return [...seen].map(([v, label]) => ({ v, label })).sort((a, b) => a.label.localeCompare(b.label));
      },
      match: (r, v) => r.dataset.type === v },
    { k: 'status', label: 'Status', values: [{ v: 'unread', label: 'Unread' }],
      match: (r) => r.hasAttribute('data-unread') },
  ];
  const bar = chipsEl ? createFilterBar({
    chipsEl, menuEl: document.getElementById('al-fmenu'), dims: DIMS, rows: allRows,
    onChange: () => applyFilter(),
  }) : null;

  function applyFilter() {
    const q = qBox ? qBox.value.trim().toLowerCase() : '';
    let shown = 0;
    document.querySelectorAll('#al-live .al-card').forEach((card) => {
      let n = 0;
      card.querySelectorAll('.al-row').forEach((r) => {
        const words = `${r.querySelector('.al-t')?.textContent || ''} ${r.dataset.typeLabel} ${r.dataset.type}`.toLowerCase();
        const on = (!q || words.includes(q)) && (!bar || bar.matches(r));
        r.hidden = !on;
        if (on) n += 1;
      });
      card.hidden = n === 0;
      const cnt = card.querySelector('.card-head .cnt');
      if (cnt) cnt.textContent = n;
      shown += n;
    });
    const any = allRows().length > 0;
    const barEl = document.getElementById('al-bar');
    if (barEl) barEl.hidden = !any;
    const none = document.getElementById('al-nomatch');
    if (none) none.hidden = !any || shown > 0;
  }
  if (qBox) {
    qBox.addEventListener('input', applyFilter);
    qBox.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && qBox.value) { qBox.value = ''; applyFilter(); e.stopPropagation(); }
    });
  }

  function refresh() {
    if (inFlight) { again = true; return Promise.resolve(); }
    inFlight = true;
    const open = Array.from(document.querySelectorAll('#al-live .al-detail:not([hidden])'))
      .map((d) => d.closest('.al-row')?.dataset.id).filter(Boolean);
    return swapFromServer(LIVE_REGIONS)
      .then(() => {
        renderedAt = Date.now();
        // Details open exactly where they were before the swap, both ways: the server draws
        // a ?open= alert's open on every fetch of this address, and one the person closed
        // stays closed.
        document.querySelectorAll('#al-live [data-act="detail"]').forEach((btn) => {
          const det = btn.parentElement.querySelector('.al-detail');
          const id = btn.closest('.al-row')?.dataset.id;
          if (det && det.hidden === open.includes(id)) toggleDetail(btn);
        });
        if (bar) bar.render();
        applyFilter();
      })
      .catch((err) => console.warn('Alerts page refresh failed; the next poll retries.', err))
      .finally(() => {
        inFlight = false;
        // An action that landed mid-swap may have been read before the server wrote it.
        if (again) { again = false; refresh(); }
      });
  }

  window.__applyAlertSignature = (sig) => {
    const live = document.getElementById('al-live');
    if (!live || typeof sig !== 'string' || inFlight || menuOpen()) return;
    const changed = sig !== live.dataset.alertSig;
    if (!changed && (Date.now() - renderedAt < RERENDER_MS || document.hidden)) return;
    refresh();
  };

  // The nav counts belong to static/js/nav-alerts.js. Calling ITS updater rather than
  // writing a second one is what keeps one updater per DOM region: this only makes the
  // counts move on the click instead of at the next poll.
  const refreshCount = () => jsonFetch('/api/alerts/unread_count')
    .then((d) => {
      if (window.__applyAlerts) window.__applyAlerts(d);
      if (window.__applyRailTips) window.__applyRailTips();
    })
    .catch(() => { /* cosmetic - the action this followed already reported itself */ });

  const afterAction = () => { refresh(); refreshCount(); };

  function markRead(row) {
    jsonFetch(`/api/alerts/${row.dataset.id}/read`, { method: 'POST' })
      .then(afterAction)
      .catch((e) => showToast(`Could not mark that alert read: ${e.message}`, { type: 'error' }));
  }

  function dismiss(row) {
    jsonFetch(`/api/alerts/${row.dataset.id}/dismiss`, { method: 'POST' })
      .then(() => { afterAction(); showToast('Dismissed. Show dismissed brings it back.'); })
      .catch((e) => showToast(`Could not dismiss that alert: ${e.message}`, { type: 'error' }));
  }

  function hide(row) {
    openHideAlerts({
      id: row.dataset.id,
      title: row.querySelector('.al-t')?.textContent || 'this alert',
      kind: row.dataset.typeLabel,
    }, afterAction);
  }

  function toggleDetail(btn) {
    const detail = btn.parentElement.querySelector('.al-detail');
    if (!detail) return;
    detail.hidden = !detail.hidden;
    btn.textContent = detail.hidden ? 'Show details' : 'Hide details';
    btn.setAttribute('aria-expanded', detail.hidden ? 'false' : 'true');
  }

  function dismissAll() {
    confirmModal({
      title: 'Dismiss all read alerts?',
      message: 'The alerts you have read leave this list. Show dismissed brings them back.',
      consequence: 'An alert that is still happening stays.',
      confirmLabel: 'Dismiss all read',
      danger: true,
    }).then((ok) => {
      if (!ok) return;
      jsonFetch('/api/alerts/dismiss_all', { method: 'POST' })
        .then(afterAction)
        .catch((e) => showToast(`Could not dismiss the read alerts: ${e.message}`, { type: 'error' }));
    });
  }

  function readAll() {
    jsonFetch('/api/alerts/read_all', { method: 'POST' })
      .then(afterAction)
      .catch((e) => showToast(`Could not mark the alerts read: ${e.message}`, { type: 'error' }));
  }

  document.addEventListener('click', (e) => {
    if (e.target.closest('#al-read-all')) { readAll(); return; }
    if (e.target.closest('#al-dismiss-all')) { dismissAll(); return; }
    const btn = e.target.closest('[data-act]');
    if (!btn) return;
    const row = btn.closest('.al-row');
    if (!row) return;
    if (btn.dataset.act === 'detail') toggleDetail(btn);
    else if (btn.dataset.act === 'read') markRead(row);
    else if (btn.dataset.act === 'hide') hide(row);
    else if (btn.dataset.act === 'dismiss') dismiss(row);
  });
  // The Hidden number opens the Hidden tab.
  bindNavClicks(document.getElementById('al-list'), (e) => e.target.closest('.mtile[data-href]')?.dataset.href);

  applyFilter();
})();
