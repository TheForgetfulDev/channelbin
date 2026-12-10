// The Channel groups list (design/standard.md 3.3, 4.8 to 4.15; dev/changelog/1967): one
// card, a band per section (in the TV Guide or not), a row per group. Rows are
// server-rendered (channels/groups.html); this file adds the search, the quick chips, the
// shared filter bar, the sort, the row's link and its menu's actions, and the live refresh.
(() => {
  'use strict';
  const CFG = window.GROUPS_CONFIG;
  let creatingGroup = false;

  // Re-collected after a live refresh swaps the list (refreshList below).
  let allItems = Array.from(document.querySelectorAll('.band-row[data-group]'));
  const searchInput = document.getElementById('grp-search');
  const searchWrap = document.getElementById('search-wrap');
  const searchClear = document.getElementById('search-clear');
  const noResults = document.getElementById('grp-no-results');
  const chipsWrap = document.getElementById('filter-chips');
  const filterMenu = document.getElementById('filter-menu');

  // A row carries its own health class plus its check's (data-healths), so one row
  // matches if EITHER does.
  const hasToken = (row, attr, v) => (row.dataset[attr] || '').split(' ').includes(v);

  // The quick chips (4.12) and the big numbers that open them. Each ANDs with the + Filter
  // chips. Both flags are the route's (`attention`, `check_only`), so a chip's count and what
  // it shows are one answer: Needs attention is the row's health class or a failure in its
  // last check, Health check only a group with channels and none recording.
  const QUICK = {
    all: () => true,
    guide: (row) => row.dataset.guide === 'in',
    attn: (row) => row.dataset.attn === '1',
    check: (row) => row.dataset.checkOnly === '1',
  };
  let quick = 'all';

  // The dimension registry for the shared filter bar (static/js/filter-bar.js,
  // DESIGN.md 3.11). `row` is the server-rendered .band-row, so every match reads its
  // data attributes.
  const FILTER_DIMS = [
    { k: 'purpose', label: 'Purpose', values: [
      { v: 'recording', label: 'Records' },
      { v: 'check_only', label: 'Health check only' },
    ], match: (row, v) => (v === 'check_only'
      ? row.dataset.records === '0'
      : row.dataset.records === '1') },
    { k: 'health', label: 'Health', values: [
      { v: 'st-bad', label: 'Failing' },
      { v: 'st-warn', label: 'Warning' },
      { v: 'st-ok', label: 'Healthy' },
      { v: 'st-run', label: 'Running now' },
      { v: 'st-none', label: 'Unknown' },
    ], match: (row, v) => hasToken(row, 'healths', v) },
    // Values are the accounts actually present across every row, not a fixed list - read
    // from the rows each time, so a refresh that changes them changes the menu too.
    { k: 'account', label: 'Account', values: () => [...new Set(allItems.flatMap(r => (r.dataset.accounts || '').split('|').filter(Boolean)))]
      .sort().map(a => ({ v: a, label: a })), match: (row, v) => (row.dataset.accounts || '').split('|').includes(v) },
    // Every value here is a word that follows the chip's "<Field> is" / "is not" as a
    // sentence (dev/changelog/1207); the stored `v` never changes, only the label does.
    { k: 'guide', label: 'Guide row', values: [
      { v: 'in', label: 'Present' },
      { v: 'out', label: 'Absent' },
    ], match: (row, v) => row.dataset.guide === v },
    // The group's OWN check, which every group has (dev/changelog/1077) - so the buckets
    // are what its schedule is, not whether one exists. `_check_dimension` computes it.
    { k: 'check', label: 'Health check', values: [
      { v: 'recur', label: 'Recurring' },
      { v: 'once', label: 'One time' },
      { v: 'none', label: 'No schedule' },
    ], match: (row, v) => row.dataset.check === v },
    { k: 'issue', label: 'Issue', values: [
      { v: 'mismatch', label: 'Mixed format' },
      { v: 'unmon', label: 'Unmonitored' },
      { v: 'empty', label: 'Empty' },
      { v: 'untested', label: 'Untested channels' },
    ], match: (row, v) => (row.dataset.issues || '').split(' ').includes(v) },
  ];

  const filterBar = createFilterBar({
    chipsEl: chipsWrap,
    menuEl: filterMenu,
    dims: FILTER_DIMS,
    rows: () => allItems,
    note: 'Choices inside one filter are an "or"; different filters are an "and". '
      + 'Filtering matches groups, never single channels.',
    onChange: () => applyFilter(),
  });

  const setSearchTerm = (v, writeInput) => {
    if (writeInput) searchInput.value = v;
    applyFilter();
  };
  searchInput.addEventListener('input', () => applyFilter());
  searchClear.addEventListener('click', () => { setSearchTerm('', true); searchInput.focus(); });
  searchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && e.target.value) { setSearchTerm('', true); e.stopPropagation(); }
  });

  function setQuick(key) {
    quick = QUICK[key] ? key : 'all';
    document.querySelectorAll('#grp-quick [data-quick]').forEach((c) => {
      const on = c.dataset.quick === quick;
      c.classList.toggle('active', on);
      c.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    applyFilter();
  }
  // The chips and the big numbers both say which quick filter they are; the list bar is
  // swapped by a live refresh, so the click is delegated.
  document.body.addEventListener('click', (e) => {
    const q = e.target.closest('#grp-quick [data-quick], #grp-stats [data-quick]');
    if (q) setQuick(q.dataset.quick);
  });

  function applyFilter() {
    const q = searchInput.value.trim().toLowerCase();
    searchWrap.classList.toggle('has-text', searchInput.value.length > 0);
    let visible = 0;
    allItems.forEach(row => {
      const show = (!q || (row.dataset.search || '').includes(q)) && QUICK[quick](row)
        && filterBar.matches(row);
      row.hidden = !show;
      if (show) visible++;
    });
    document.querySelectorAll('#grp-lists [data-section]').forEach((sec) => {
      const shown = sec.querySelectorAll('.band-row[data-group]:not([hidden])').length;
      sec.hidden = !shown;
      const n = sec.querySelector('.band-n');
      if (n) n.textContent = `${shown} ${shown === 1 ? 'group' : 'groups'}`;
    });
    // "No channel groups yet" answers an empty list, never a filtered one.
    const emptyEl = document.getElementById('grp-empty');
    if (emptyEl) emptyEl.hidden = allItems.length > 0;
    noResults.hidden = !(allItems.length && visible === 0);
    const count = document.getElementById('grp-count');
    if (count) count.textContent = allItems.length ? String(visible) : '';
    syncUrl();
  }

  document.getElementById('grp-clear-filters')?.addEventListener('click', () => {
    filterBar.clear();
    filterBar.render();
    searchInput.value = '';
    setQuick('all');
  });

  // ── Sort (design/standard.md 4.15) ───────────────────────────────────
  // Inside each band: the bands are the list's sections, never an order.
  const HEALTH_RANK = { 'st-bad': 0, 'st-run': 1, 'st-warn': 2, 'st-ok': 3, 'st-none': 4 };
  const SORT_KEYS = [
    { k: 'name', label: 'Group name', start: 1, up: 'A to Z', down: 'Z to A', get: (r) => r.dataset.name },
    { k: 'members', label: 'Channels', start: -1, up: 'fewest first', down: 'most first',
      get: (r) => parseInt(r.dataset.membersCount || '0', 10) },
    { k: 'health', label: 'Health', start: 1, up: 'worst first', down: 'best first',
      get: (r) => HEALTH_RANK[r.dataset.health] },
    { k: 'activity', label: 'Last tested', start: -1, up: 'oldest first', down: 'newest first',
      get: (r) => r.dataset.activity || null },
  ];
  const keyOf = (k) => SORT_KEYS.find((x) => x.k === k);
  const DEFAULT_SORT = { k: 'name', dir: 1 };

  // ── URL-persisted state (search, quick chip, filter, sort) ─────────────
  // Purely client-side (query string only): restores what a reload would otherwise reset,
  // and makes the current view bookmarkable.
  let sorter = null;
  function syncUrl() {
    const params = new URLSearchParams();
    const q = searchInput.value.trim();
    if (q) params.set('q', q);
    if (quick !== 'all') params.set('quick', quick);
    // `x` carries the "is not" ones, the channel search's own f./x. split (dev/changelog/1207).
    filterBar.entries().forEach(([k, v, op]) => params.append(op === 'not' ? 'x' : 'f', `${k}:${v}`));
    const st = sorter ? sorter.get() : DEFAULT_SORT;
    if (st.k !== DEFAULT_SORT.k || st.dir !== DEFAULT_SORT.dir) params.set('sort', `${st.k}:${st.dir}`);
    const qs = params.toString();
    history.replaceState(null, '', qs ? `${window.location.pathname}?${qs}` : window.location.pathname);
  }
  function initFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const q = params.get('q');
    if (q) searchInput.value = q;
    const pairsOf = (name, op) => params.getAll(name).map(entry => {
      const i = entry.indexOf(':');
      if (i === -1) return null;
      const pair = [entry.slice(0, i), entry.slice(i + 1)];
      return op ? pair.concat(op) : pair;
    }).filter(Boolean);
    filterBar.setFrom(pairsOf('f').concat(pairsOf('x', 'not')));
    // `sort=<key>:<dir>`, or the old list's `sort=groups:<key>:<dir>`, which a saved link
    // may still carry. Its Number of channels and Last tested started most and newest
    // first, so its 1 is this list's -1 for those two.
    const raw = (params.get('sort') || '').split(':');
    const old = raw[0] === 'groups';
    const parts = old ? raw.slice(1) : raw;
    let sort = { ...DEFAULT_SORT };
    if (keyOf(parts[0])) {
      const dir = parts[1] === '-1' ? -1 : 1;
      sort = { k: parts[0], dir: old && ['members', 'activity'].includes(parts[0]) ? -dir : dir };
    }
    return { quick: params.get('quick') || 'all', sort };
  }

  // Nulls stay last whichever way round, and ties fall back to the name.
  function applySort() {
    const st = sorter.get();
    const key = keyOf(st.k);
    document.querySelectorAll('#grp-lists [data-section]').forEach((sec) => {
      const rows = Array.from(sec.querySelectorAll(':scope > .band-row[data-group]'));
      rows.sort((a, b) => {
        const av = key.get(a), bv = key.get(b);
        const aNull = av === null || av === undefined || av === '';
        const bNull = bv === null || bv === undefined || bv === '';
        if (aNull && bNull) return a.dataset.name.localeCompare(b.dataset.name);
        if (aNull) return 1;
        if (bNull) return -1;
        const c = typeof av === 'string' ? av.localeCompare(bv) : (av < bv ? -1 : (av > bv ? 1 : 0));
        if (c) return c * st.dir;
        return a.dataset.name.localeCompare(b.dataset.name);
      });
      rows.forEach((el) => sec.appendChild(el));
    });
    syncUrl();
  }

  const start = initFromUrl();
  sorter = createSortMenu({
    btnEl: document.getElementById('grp-sort-btn'),
    menuEl: document.getElementById('grp-sort-menu'),
    keys: SORT_KEYS.map(({ k, label, start: s, up, down }) => ({ k, label, start: s, up, down })),
    state: start.sort,
    onChange: applySort,
  });
  filterBar.render();
  applySort();
  setQuick(start.quick);

  // ── A row opens its group (4.9) ──────────────────────────────────────
  // A control inside the row (its menu, its Test button, a link) does its own thing.
  bindNavClicks(document.body, (e) => {
    const row = e.target.closest('.band-row[data-href]');
    if (!row) return null;
    if (e.target.closest('.menu, [data-menu], [data-act], a, button')) return null;
    return row.dataset.href;
  });

  // ── The row's actions ────────────────────────────────────────────────
  function payloadFor(groupId) {
    const item = document.querySelector(`.band-row[data-group="${groupId}"]`);
    return item ? JSON.parse(item.dataset.payload) : null;
  }

  function reload() { window.location.reload(); }

  // Deleting a group takes its row out at once, then swaps in a fresh render of the list,
  // the big numbers and the quick chips' counts, so no number still counts the group. Search,
  // filter, sort and scroll position stay as they were (dev/changelog/570).
  function removeGroupRow(groupId) {
    const item = document.querySelector(`.band-row[data-group="${groupId}"]`);
    if (!item) return;
    const idx = allItems.indexOf(item);
    if (idx !== -1) allItems.splice(idx, 1);
    item.remove();
    applyFilter();
    refreshList().catch((err) => console.warn('Groups list refresh failed; the next poll retries.', err));
  }

  // A row's menu on a phone is the bottom sheet (design/standard.md 4.26), copied from the
  // row's own .menu so the two can never offer different actions. Capture phase: stopping
  // here means util.js's document-level handler never opens the dropdown as well.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.band-row .row-menu [data-menu]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    const row = btn.closest('.band-row');
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: row.querySelector('.row-name').textContent.trim(),
      onAct: (act, copy, original) => runAct(original || copy),
    });
  }, true);

  document.body.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-act]');
    if (btn) runAct(btn);
  });

  function runAct(btn) {
    const act = btn.dataset.act;
    const gid = parseInt(btn.dataset.group, 10);

    if (act === 'guide-toggle') {
      jsonFetch(CFG.guideToggleUrlBase + gid + '/guide-toggle', { method: 'POST' })
        .then(reload).catch(err => showToast(err.message, { type: 'error' }));
      return;
    }
    if (act === 'run-check') {
      const jobId = btn.dataset.job;
      const startRun = (body) => jsonFetch(CFG.startJobUrlBase + jobId + '/start',
                                           { method: 'POST', body: JSON.stringify(body) })
        .then(() => { showToast('Health check started.'); reload(); })
        .catch(err => showToast(err.message, { type: 'error' }));
      // A check scheduled once for later asks, as its own page does: starting it by hand
      // would use that schedule up (the route drops it unless told to keep it).
      if (btn.dataset.once === '1') {
        // Named for the group: this list never names a check (DESIGN.md 14.5).
        const grpName = document.querySelector(`.band-row[data-group="${gid}"] .row-name`);
        runCheckNowPrompt({
          name: grpName ? `the health check of "${grpName.textContent.trim()}"` : null,
          nextRun: btn.dataset.nextRun,
          onRun: (keep) => startRun({ keep_schedule: keep }),
        });
        return;
      }
      startRun({});
      return;
    }
    if (act === 'clone') {
      openCloneModal(gid, {
        existingNames: CFG.groupNames || [],
        resolutionOptions: CFG.resolutionOptions || [],
        fpsOptions: CFG.fpsOptions || [],
        onDone: reload,
      });
      return;
    }
    if (act === 'delete') { openDeleteModal(gid); }
  }

  // ── New group ────────────────────────────────────────────────────────
  document.getElementById('btn-new-group').addEventListener('click', openNewGroupModal);

  function openNewGroupModal() {
    const body = document.createElement('div');
    body.innerHTML =
      `<div class="form-group"><label>Name</label><input class="form-control" id="ng-name" placeholder="e.g. Fox Sports 2"></div>` +
      `<div class="notice notice-info">You will add channels next, from Search or from this
        group's page. Every channel starts with <strong>Health check on</strong> and
        <strong>Recording off</strong>: run a check first, then turn Recording on for the
        channels you want to record from.</div>`;

    return buildModal({
      title: 'New group',
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (close) => close() },
        { label: 'Create', class: 'btn btn-primary', onClick: () => {
          const name = body.querySelector('#ng-name').value.trim();
          if (!name) { showToast('Give the group a name first.', { type: 'error' }); return false; }
          if (creatingGroup) return false;   // one request per click
          creatingGroup = true;
          jsonFetch(CFG.createGroupUrl, { method: 'POST', body: JSON.stringify({ name }) })
            .then((resp) => {
              showToast(`Created "${name}".`);
              if (resp && resp.detail_url) window.location = resp.detail_url;  // nav-ok: redirect after creating a group
              else reload();
            })
            .catch(err => showToast(err.message, { type: 'error' }))
            .finally(() => { creatingGroup = false; });
          return true;
        } },
      ],
    });
  }

  // No entry point here creates a health check: a group is minted with its one check
  // (DESIGN-channel-groups-model.md DECIDED 2, dev/changelog/1077). Scheduling it is the
  // menu's `Schedule health check`, a link into the group's own Settings.

  // ── Live refresh (dev/changelog/1158) ────────────────────────────────
  // Driven by base.html's /api/nav-status poll, which hands over
  // channel_tester.health_check_signature(). When it differs from the one the list was
  // rendered at - a check started or finished, a channel's result landed - the list, the
  // big numbers and the quick chips' counts are swapped for a fresh server render, so the
  // Running chip and the check bars never outlive the run that set them. The swap throws
  // away the state held on the old nodes, so the sort, the quick chip and the filter are
  // put back. It waits while a menu or a dialog is open, and the next poll asks again.
  let hcInFlight = false;

  function refreshList() {
    return swapFromServer(['#grp-lists', '#grp-stats', '#grp-quick']).then(() => {
      allItems = Array.from(document.querySelectorAll('.band-row[data-group]'));
      applySort();
      setQuick(quick);
      filterBar.apply();
    });
  }

  window.__applyHealthCheck = (hc) => {
    const list = document.getElementById('grp-lists');
    if (!list || !hc || typeof hc.sig !== 'string' || hcInFlight || overlayOpen()) return;
    if (hc.sig === list.dataset.hcSig) return;
    hcInFlight = true;
    refreshList()
      .catch((err) => console.warn('Groups list refresh failed; the next poll retries.', err))
      .finally(() => { hcInFlight = false; });
  };

  // The dialog itself is group-delete.js, shared with the group's page: the same action,
  // the same copy, and the same handling of a delete the server refuses because the group
  // is recording or has recordings scheduled.
  function openDeleteModal(groupId) {
    const g = payloadFor(groupId);
    openDeleteGroupModal({
      groupName: g.name,
      deleteUrl: CFG.deleteUrlBase + groupId + '/delete',
      attachedChecks: g.attached_checks || [],
      attachedRules: g.auto_rules || [],
      onDeleted: () => { showToast(`"${g.name}" deleted.`); removeGroupRow(groupId); },
      onError: (msg) => showToast(msg, { type: 'error' }),
    });
  }
})();
