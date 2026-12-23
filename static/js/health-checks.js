/* The Health checks page (templates/channels/health_checks.html, mockup 111,
   dev/docs/DESIGN-collections.md 9, dev/changelog/2263). The rows are the server's: this finds,
   filters and sorts them, starts one, and swaps in a fresh render when a check starts, ends or
   lands a result. Nothing is made here.

   Depends on util.js, filter-bar.js and sort-menu.js. */
(() => {
  const B = readBootJson('hc-boot', null);
  if (!B) return;
  const byId = (id) => document.getElementById(id);
  const lists = () => byId('hc-lists');
  const rows = () => Array.from(lists().querySelectorAll('.band-row'));
  const search = byId('hc-q');

  const DIMS = [['kind', 'Belongs to'], ['sched', 'Schedule'], ['result', 'Last result'], ['now', 'Right now']]
    .map(([k, label]) => ({
      k, label, values: B.dims[k].map(([v, word]) => ({ v, label: word })), match: (row, v) => row.dataset[k] === v,
    }));

  let bar = null;
  function apply() {
    if (!bar) return;
    const q = search.value.trim().toLowerCase();
    let shown = 0;
    lists().querySelectorAll('[data-section]').forEach((sec) => {
      let here = 0;
      sec.querySelectorAll('.band-row').forEach((row) => {
        row.hidden = !((!q || row.dataset.find.includes(q)) && bar.matches(row));
        if (!row.hidden) here += 1;
      });
      sec.hidden = !here;
      sec.querySelector('.band-n').textContent = `${here} ${here === 1 ? 'check' : 'checks'}`;
      shown += here;
    });
    byId('hc-count').textContent = String(shown);
    byId('hc-none').hidden = shown > 0;
  }

  bar = createFilterBar({
    chipsEl: byId('hc-chips'), menuEl: byId('hc-filter-menu'), dims: DIMS, rows,
    note: 'Choices inside one filter are an "or"; different filters are an "and".',
    onChange: apply,
    saved: { chipEl: byId('hc-saved-chip'), menuEl: byId('hc-saved-menu'), list: B.saved.list,
      prefUrl: `/api/user-prefs/${B.saved.key}` },
  });
  search.addEventListener('input', apply);

  function clearAll() {
    search.value = '';
    bar.clear();
    bar.apply();
  }
  byId('hc-clear').addEventListener('click', clearAll);

  /* A big number puts the filter for what it counts on the bar (design/standard.md 4.6), and
     takes it off when it is already just that. */
  document.addEventListener('click', (e) => {
    const tile = e.target.closest('#hc-stats .mtile');
    if (!tile) return;
    if ('clear' in tile.dataset) { clearAll(); return; }
    const k = tile.dataset.dim;
    if (!k) return;
    const want = tile.dataset.vals.split(',');
    const on = Array.from(bar.selected(k));
    const same = on.length === want.length && want.every((v) => bar.has(k, v));
    on.forEach((v) => bar.toggle(k, v, bar.opOf(k, v)));
    if (!same) want.forEach((v) => bar.toggle(k, v));
    bar.apply();
  });

  // Each band sorts inside itself. A row with no such time stays last either way round.
  const KEYS = {
    name: (row) => row.dataset.name,
    n: (row) => Number(row.dataset.n),
    failed: (row) => Number(row.dataset.failed),
    last: (row) => row.dataset.last || null,
    next: (row) => row.dataset.next || null,
  };
  let sorter = null;
  function sort() {
    const { k, dir } = sorter.get();
    lists().querySelectorAll('[data-section]').forEach((sec) => {
      sortChildren(sec, '.band-row', KEYS.name);
      sortChildren(sec, '.band-row', (row) => KEYS[k](row) ?? '', dir < 0 ? 'desc' : 'asc');
      Array.from(sec.querySelectorAll(':scope > .band-row')).filter((row) => KEYS[k](row) === null)
        .forEach((row) => sec.appendChild(row));
    });
  }
  sorter = createSortMenu({
    btnEl: byId('hc-sort-btn'), menuEl: byId('hc-sort-menu'), state: { k: 'name', dir: 1 },
    keys: [
      { k: 'name', label: 'Name', start: 1, up: 'A to Z', down: 'Z to A' },
      { k: 'next', label: 'Next run', start: 1, up: 'soonest first', down: 'latest first' },
      { k: 'last', label: 'Last run', start: -1, up: 'oldest first', down: 'newest first' },
      { k: 'failed', label: 'Failed', start: -1, up: 'fewest first', down: 'most first' },
      { k: 'n', label: 'Channels', start: -1, up: 'fewest first', down: 'most first' },
    ],
    onChange: sort,
  });
  sort();
  apply();

  /* The list and the big numbers are swapped for the server's own render, then the sort and the
     filters are put back on the new rows. */
  let busy = false;
  function refresh() {
    if (busy) return Promise.resolve();
    busy = true;
    return swapFromServer(['#hc-lists', '#hc-stats'])
      .then(() => { sort(); bar.apply(); })
      .catch((err) => console.warn('Health checks refresh failed; the next poll retries.', err))
      .finally(() => { busy = false; });
  }
  // base.html's /api/nav-status poll hands over channel_tester.health_check_signature(). It
  // waits while a menu or a dialog is open, and the next poll asks again.
  window.__applyHealthCheck = (hc) => {
    if (!hc || typeof hc.sig !== 'string' || overlayOpen() || hc.sig === lists().dataset.hcSig) return;
    refresh();
  };

  function test(btn, original) {
    const row = (original || btn).closest('.band-row');
    startCheckNow({ jobId: row.dataset.job, name: row.dataset.label, onceAt: row.dataset.once, done: refresh });
  }
  // A row's menu on a phone is the bottom sheet, drawn from the row's own menu.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#hc-lists .row-menu [data-menu]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: btn.closest('.band-row').dataset.label, onAct: (act, copy, original) => test(copy, original),
    });
  }, true);
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#hc-lists [data-act="test"]');
    if (!btn) return;
    closeMenus();
    test(btn);
  });
  // A row opens what owns the check, like a link: its menu does not.
  bindNavClicks(document.body, (e) => {
    const row = e.target.closest('#hc-lists .band-row[data-href]');
    return row && !e.target.closest('button, a, .menu, [data-menu]') ? row.dataset.href : null;
  });
})();
