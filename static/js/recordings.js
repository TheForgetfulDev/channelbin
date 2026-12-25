/* The Recordings list (templates/index.html) - design/standard.md 4.8 to 4.15, rebuilt to it
   in dev/changelog/1966: one card holding a band list (Now, Coming up, a band a day), a table
   that a phone draws as the phone card.

   KEEPING ITSELF CURRENT (dev/changelog/1144). Two writers, on two scales, and they never
   write the same node:

     - the ROW SET - #rec-sig, the big numbers (#rec-stats) and the whole table (#rec-list) -
       is swapped for a fresh server render when /api/nav-status's recording_signature
       differs from the one #rec-sig was rendered at, and after this page's own actions;
     - the CLOCK CELLS inside each row (the day, the relative line, a progress bar, a day
       band's heading) are rewritten once a minute from /api/recordings/times, because
       re-rendering every row to move "in 5 min" to "in 4 min" costs ~1.3 ms and 1.7 KB per
       recording.

   Everything the person chose lives outside the swapped markup - sort, search text, the
   filter chips, columns, the list's sideways scroll - and is re-applied after each
   swap. Handlers are delegated to the document for the same reason: a listener bound to a row
   goes with the row.

   escHtml/jsonFetch/swapFromServer/bindNavClicks/buildModal/showToast/openLightbox and the
   delete-confirm helpers come from util.js; createFilterBar from filter-bar.js;
   createColumnPicker from column-picker.js; createSortMenu from sort-menu.js; openModal from
   guide.js. */

(() => {
  'use strict';

  const recSig = () => document.getElementById('rec-sig');
  const recList = () => document.getElementById('rec-list');

  /* Schedule recording asks how (DESIGN.md 9.3, amended 2026-10-31). A desktop opens the
     button's own .menu through util.js; a phone gets the same three links as big tiles in
     the bottom sheet, built from that menu so the two can never offer different choices.
     On the button itself, so it runs before util.js's document-level menu toggle. Bound
     before the empty-page return below: the empty page has the button too. */
  document.querySelectorAll('[data-sched-menu]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      if (!isPhone()) return;
      e.preventDefault();
      e.stopPropagation();
      closeMenus();
      const items = [...btn.closest('.menu-wrap').querySelectorAll('.menu a')].map((a) => ({
        href: a.getAttribute('href'),
        icon: a.querySelector('.icon').dataset.icon,
        label: a.textContent.trim(),
      }));
      openMenuSheet(items, {
        title: 'Schedule a recording', tiles: true,
        note: 'Manual records a channel at a time you choose, with no program attached.',
      });
    });
  });

  /* The empty page has no toolbar and no list, so there is no user state to keep and no
     region to swap into: a recording arriving reloads it, deliberately. The reverse -
     the last recording going - is handled in refresh() below. */
  if (!recList()) {
    window.__applyRecordingSignature = (sig) => {
      const s = recSig();
      if (s && typeof sig === 'string' && sig !== s.dataset.recSig) {
        location.reload();
      }
    };
    return;
  }

  const table = () => recList().querySelector('table');
  // Re-read on every call rather than captured once: the row set is swapped.
  const allRows = () => Array.from(document.querySelectorAll('#rec-list tr.rec-row'));

  // ── Columns: on or off and in order, kept per person (design/standard.md 4.11) ──
  const COLUMNS = ['time', 'duration', 'size', 'health', 'account', 'output'];
  const colStyle = document.createElement('style');
  document.head.appendChild(colStyle);
  let picker = null;

  /* Hidden columns by a stylesheet, so rows swapped in later are hidden with nothing to
     re-apply; order by moving each row's cells, since a table has no CSS order. A hidden
     cell's place does not matter, so only the shown ones are moved, to just before the
     menu, in the chosen order. */
  const applyColumns = () => {
    colStyle.textContent = COLUMNS.filter((k) => !picker.isOn(k))
      .map((k) => `#rec-list [data-col="${k}"] { display: none; }`).join('\n');
    const shown = picker.shown();
    document.querySelectorAll('#rec-list thead tr, #rec-list tr.rec-row').forEach((tr) => {
      const menu = tr.querySelector(':scope > .row-menu');
      shown.forEach((k) => {
        const cell = tr.querySelector(`:scope > [data-col="${k}"]`);
        if (cell) tr.insertBefore(cell, menu);
      });
    });
  };
  picker = createColumnPicker({
    menuEl: document.getElementById('columns-menu'),
    columns: COLUMNS,
    labels: { time: 'Time', duration: 'Duration', size: 'Size', health: 'Health', account: 'Account', output: 'Output file' },
    off: ['account', 'output'],
    stored: readBootJson('rec-col-prefs'),
    prefKey: 'recordings_columns',
    onChange: applyColumns,
  });
  applyColumns();

  // ── Sort (design/standard.md 4.15): by date the bands stay, Now and Coming up first and
  //    the days turned round for oldest first; by anything else the rows are one list, under
  //    one band saying so, because a day's band would split what the sort joined. ──
  const SORT_KEYS = [
    { k: 'date', label: 'Date', start: -1, up: 'oldest first', down: 'newest first', attr: 'start' },
    { k: 'name', label: 'Name', start: 1, up: 'A to Z', down: 'Z to A', attr: 'name' },
    { k: 'duration', label: 'Duration', start: -1, up: 'shortest first', down: 'longest first', attr: 'dur' },
    { k: 'size', label: 'Size', start: -1, up: 'smallest first', down: 'biggest first', attr: 'size' },
    { k: 'health', label: 'Health', start: 1, up: 'worst first', down: 'best first', attr: 'health' },
  ];
  const sortKey = (k) => SORT_KEYS.find((x) => x.k === k);

  /* The sorted band: made once, kept across swaps by being re-made when a swap drops it. */
  function sortedBand() {
    let tb = table().querySelector('tbody[data-band="sorted"]');
    if (!tb) {
      tb = document.createElement('tbody');
      tb.dataset.band = 'sorted';
      tb.innerHTML = '<tr class="band-head"><th colspan="10"><div class="band"><b class="band-name"></b><span class="band-n"></span></div></th></tr>';
      table().querySelector('thead').after(tb);
    }
    return tb;
  }

  function compare(key, dir) {
    const num = key.k !== 'name';
    const val = (r) => r.dataset[key.attr];
    return (a, b) => {
      const va = val(a), vb = val(b);
      // A row with nothing to sort by (a health score never measured) goes last either way.
      if (num && (va === '') !== (vb === '')) return va === '' ? 1 : -1;
      const c = num ? (Number(va) - Number(vb)) : va.localeCompare(vb);
      return (c * dir) || a.dataset.name.localeCompare(b.dataset.name);
    };
  }

  const applySort = () => {
    const { k, dir } = sorter.get();
    const key = sortKey(k);
    const t = table();
    const bodies = Array.from(t.querySelectorAll('tbody[data-band]:not([data-band="sorted"])'));
    if (k === 'date') {
      // Every row back in its own band first, then each band in order.
      const home = {};
      bodies.forEach((tb) => { home[tb.dataset.band] = tb; });
      allRows().forEach((r) => {
        const tb = home[r.dataset.band];
        if (tb && r.parentElement !== tb) tb.appendChild(r);
      });
      const old = t.querySelector('tbody[data-band="sorted"]');
      if (old) old.remove();
      const fixed = bodies.filter((tb) => ['now', 'upcoming'].includes(tb.dataset.band));
      const days = bodies.filter((tb) => !['now', 'upcoming'].includes(tb.dataset.band))
        .sort((a, b) => (a.dataset.band < b.dataset.band ? 1 : -1) * (dir > 0 ? -1 : 1));
      [...fixed, ...days].forEach((tb) => t.appendChild(tb));
      // Now and Coming up always run soonest first, as the server draws them.
      fixed.forEach((tb) => {
        Array.from(tb.querySelectorAll('tr.rec-row')).sort(compare(sortKey('date'), 1))
          .forEach((r) => tb.appendChild(r));
      });
      days.forEach((tb) => {
        Array.from(tb.querySelectorAll('tr.rec-row')).sort(compare(key, dir))
          .forEach((r) => tb.appendChild(r));
      });
    } else {
      const tb = sortedBand();
      tb.querySelector('.band-name').textContent = `Sorted by ${sorter.words().charAt(0).toLowerCase()}${sorter.words().slice(1)}`;
      allRows().sort(compare(key, dir)).forEach((r) => tb.appendChild(r));
    }
    document.querySelectorAll('#rec-list thead th.sortable').forEach((h) => {
      const on = h.dataset.sort === k;
      h.classList.toggle('sorted', on);
      h.querySelector('.sort-ind').innerHTML = on ? ` ${icon(dir > 0 ? 'sort-asc' : 'sort-desc')}` : '';
    });
  };

  const sorter = createSortMenu({
    btnEl: document.getElementById('rec-sort-btn'),
    menuEl: document.getElementById('rec-sort-menu'),
    keys: SORT_KEYS,
    state: { k: 'date', dir: -1 },
    onChange: () => { applySort(); applyFilter(); },
  });
  document.addEventListener('click', (e) => {
    const h = e.target.closest('#rec-list thead th.sortable');
    if (h) sorter.set(h.dataset.sort);
  });

  // ── Search and the filter chips ──
  const searchInput = document.getElementById('rec-search');
  const noResults = document.getElementById('rec-no-results');

  // The dimension registry for the shared filter bar (static/js/filter-bar.js,
  // DESIGN.md 3.11). Values inside one dimension OR together (Channel: FS1 or FS2) while
  // different dimensions AND (Channel: FS1 and Status: Recording). Every value is
  // whatever the rows actually carry, so a filter can never offer a choice that matches
  // nothing.
  const rowValues = (attr, label = (v) => v) => [...new Set(allRows().map((r) => r.dataset[attr]).filter(Boolean))]
    .sort().map((v) => ({ v, label: label(v) }));
  // Where a recording is in its life, the four big numbers' split. A filter, not a chip row
  // of its own beside + Filter, so there is one way to narrow the list (dev/changelog/2200).
  const PROGRESS = [['now', 'Recording now'], ['upcoming', 'Upcoming'], ['done', 'Finished'],
    ['problem', 'Failed or cancelled']];
  const FILTER_DIMS = [
    { k: 'progress', label: 'Progress',
      values: () => PROGRESS.filter(([v]) => allRows().some((r) => r.dataset.quick === v))
        .map(([v, label]) => ({ v, label })),
      match: (row, v) => row.dataset.quick === v },
    { k: 'status', label: 'Status', values: () => rowValues('status', (v) => recStatusLabel(v) || v),
      match: (row, v) => row.dataset.status === v },
    { k: 'channel', label: 'Channel', values: () => rowValues('channel'),
      match: (row, v) => row.dataset.channel === v },
    { k: 'account', label: 'Account', values: () => rowValues('account'),
      match: (row, v) => row.dataset.account === v },
  ];

  let filterBar = null;
  function applyFilter() {
    const q = searchInput.value.trim().toLowerCase();
    let visible = 0;
    allRows().forEach((row) => {
      const searchMatch = !q || row.dataset.name.includes(q) || (row.dataset.channel || '').toLowerCase().includes(q)
        || (row.dataset.member || '').toLowerCase().includes(q);
      const show = searchMatch && filterBar.matches(row);
      row.hidden = !show;
      if (show) visible++;
    });
    table().querySelectorAll('tbody[data-band]').forEach((tb) => {
      const shown = tb.querySelectorAll('tr.rec-row:not([hidden])').length;
      tb.hidden = !shown;
      // The count must track what is actually visible - a band reading "55" above a single
      // search hit states a number the page is contradicting.
      const n = tb.querySelector('.band-n');
      if (n) n.textContent = counted(shown, 'recording');
    });
    table().hidden = visible === 0;
    noResults.hidden = visible !== 0;
  }

  /* A big number opens what it counts (design/standard.md 4.6): it puts its one Progress
     filter on + Filter, where it shows as a chip and comes off like any other; clicked again
     while it is the only Progress filter, it takes it off. Duplicated in shape from
     group-detail.js's showFromTile - each page owns its own filter bar. */
  document.addEventListener('click', (e) => {
    const tile = e.target.closest('#rec-stats .mtile[data-quick]');
    if (!tile) return;
    const v = tile.dataset.quick;
    // A filter on a value no row carries would be dropped as soon as it is applied, so a
    // number at nought says so instead of doing nothing.
    if (!allRows().some((r) => r.dataset.quick === v)) {
      showToast(`No ${tile.querySelector('.m-k').textContent.trim().toLowerCase()} in the list right now.`);
      return;
    }
    const on = filterBar.selected('progress');
    const only = on.size === 1 && on.has(v) && filterBar.opOf('progress', v) === 'is';
    on.forEach((x) => filterBar.toggle('progress', x, filterBar.opOf('progress', x)));
    if (!only) filterBar.toggle('progress', v);
    filterBar.apply();
  });
  searchInput.addEventListener('input', applyFilter);

  filterBar = createFilterBar({
    chipsEl: document.getElementById('filter-chips'),
    menuEl: document.getElementById('filter-menu'),
    dims: FILTER_DIMS,
    rows: allRows,
    note: 'Choices inside one filter are an "or"; different filters are an "and".',
    onChange: applyFilter,
    saved: {
      chipEl: document.getElementById('saved-filters-chip'),
      menuEl: document.getElementById('saved-filters-menu'),
      list: (readBootJson('rec-saved-filters') || {}).list,
      prefUrl: `/api/user-prefs/${(readBootJson('rec-saved-filters') || {}).key}`,
    },
  });
  // A default saved filter is already on the bar by now, and the bar does not notify
  // while it is still being built.
  applySort();
  applyFilter();

  // ── Click targets (DESIGN.md 3.9): row -> its page; picture -> lightbox; the channel,
  //    group and rule are real links; the menu cell swallows its clicks ──
  // The kebab handler is delegated on document (util.js), so nothing inside a row
  // may stopPropagation on the way up - that would swallow the event before it
  // reaches document and the menu would never open. The row guards itself instead.
  // The health pill is the exception among tooltips: its tooltip is a summary of the
  // recording page's "How it went" card, and a tap on a phone opens no tooltip, so a
  // pill that swallowed the tap left the one plain account out of reach (dev/changelog/1270).
  const NO_NAV = '.row-menu, .row-link, .rec-thumb.has-img:not(.gone), .menu, [data-tip]:not(.h-mini)';
  bindNavClicks(document, (e) => {
    const row = e.target.closest('#rec-list tr.rec-row');
    return row && !e.target.closest(NO_NAV) ? row.dataset.href : null;
  });
  document.addEventListener('click', (e) => {
    const thumb = e.target.closest('#rec-list .rec-thumb.has-img:not(.gone)');
    if (thumb) openLightbox(thumb.dataset.shot);
  });

  // ── Live refresh (dev/changelog/1144) ──────────────────────────────────
  const TICK_MS = 60 * 1000;
  let tickedAt = Date.now();
  let ticking = false;
  let inFlight = false;
  let again = false;

  // An open row menu holds a swap - replacing the row would close it mid-choice - and the
  // next poll (or the next action) asks again.
  const busy = () => Boolean(document.querySelector('#rec-list .menu.open'));

  function refresh({ force = false } = {}) {
    if (inFlight) { again = true; return; }
    if (!force && busy()) return;
    const list = recList();
    if (!list) return;
    inFlight = true;
    const scrollX = list.scrollLeft;
    swapFromServer(['#rec-sig', '#rec-stats', '#rec-list'])
      .then((doc) => {
        // The last recording went: the server renders the empty page, which has no list to
        // swap in and none of this page's controls.
        if (!doc.getElementById('rec-list')) { location.reload(); return; }
        recList().scrollLeft = scrollX;
        applyColumns();
        applySort();
        // Re-offers the values the new rows carry and drops a chosen value no row carries
        // any more (DESIGN.md 3.11), then filters the new rows.
        filterBar.apply();
        tickedAt = Date.now();
      })
      .catch((err) => console.warn('Recordings list refresh failed; the next poll retries.', err))
      .finally(() => {
        inFlight = false;
        if (again) { again = false; refresh(); }
      });
  }

  window.__applyRecordingSignature = (sig) => {
    const s = recSig();
    if (!s || typeof sig !== 'string') return;
    if (sig !== s.dataset.recSig) { refresh(); return; }
    tick();
  };

  // A row still recording: its duration and size cells grow with the clock too, and so does
  // the phone card's line that repeats them.
  // duplicated from templates/index.html - the duration and size cells, written by the
  // minute tick into a row the swap rendered, so the row is never re-rendered for them.
  function writeLiveCells(row, c) {
    const dur = row.querySelector('[data-col="duration"]');
    const size = row.querySelector('[data-col="size"]');
    const cardDur = row.querySelector('.rec-dur');
    const cardSize = row.querySelector('.rec-size');
    if (cardDur) cardDur.textContent = c.dur_str || '-';
    if (cardSize) cardSize.textContent = c.size_num ? ` · ${c.size_num} ${c.size_unit}` : '';
    if (dur) {
      const flag = c.dur_flag
        ? `<span class="dur-flag${c.dur_flag === 'stopped' ? ' dur-quiet' : ''} tip-plain" data-tip="${escHtml(c.dur_tip || '')}">${icon('partial')}</span>` : '';
      dur.innerHTML = flag + escHtml(c.dur_str || '-');
    }
    if (size) {
      const rate = c.rate
        ? `<span class="sub tip-plain" data-tip="${escHtml(c.rate_tip || '')}">${escHtml(c.rate)}</span>` : '';
      size.innerHTML = c.size_num
        ? `${escHtml(c.size_num)} <span class="unit">${escHtml(c.size_unit)}</span>${rate}` : '-';
    }
  }

  /* The clock cells. Written by id into rows the swap already rendered, never adding or
     removing one - which rows exist is the swap's job. Skipped in a background tab; the
     first poll after the tab comes back finds the cells a minute stale and ticks then. */
  function tick() {
    if (document.hidden || ticking || Date.now() - tickedAt < TICK_MS) return;
    ticking = true;
    jsonFetch('/api/recordings/times')
      .then((d) => {
        const rows = (d && d.rows) || {};
        allRows().forEach((row) => {
          const t = rows[row.dataset.id];
          if (!t) return;
          row.querySelectorAll('.rec-day').forEach((el) => { el.textContent = t.day; });
          row.querySelectorAll('.rec-rel').forEach((el) => { el.textContent = t.rel; });
          if (typeof t.pct === 'number') {
            const bar = row.querySelector('.row-progress > i');
            const pct = row.querySelector('.rec-pct');
            if (bar) bar.style.width = `${t.pct}%`;
            if (pct) pct.textContent = `${Math.round(t.pct)}%`;
          }
          if (t.cells) writeLiveCells(row, t.cells);
        });
        const bands = (d && d.bands) || {};
        document.querySelectorAll('#rec-list .band-name[data-day]').forEach((el) => {
          if (bands[el.dataset.day]) el.textContent = bands[el.dataset.day];
        });
        tickedAt = Date.now();
      })
      .catch((err) => console.warn('Recordings list time refresh failed; the next poll retries.', err))
      .finally(() => { ticking = false; });
  }

  // Saving an edited schedule from the shared record modal (guide.js).
  window.onScheduleSaved = () => refresh({ force: true });

  // ── Menu actions (confirm anatomy per DESIGN.md section 4) ──
  const ACTIONS = {
    stop: {
      title: 'Stop recording',
      body: (name) => `Capture of "${escHtml(name)}" will end now and its segments will be joined into the final file. It can't be resumed.`,
      verb: 'Stop recording',
      url: (id) => `/recordings/${id}/stop-json`,
    },
    cancel: {
      title: 'Cancel scheduled recording',
      body: (name) => `"${escHtml(name)}" will be removed.`,
      verb: 'Cancel recording',
      url: (id) => `/recordings/${id}/cancel-json`,
      payload: () => ({ expect: statusVocab('REC_STATUS').SCHEDULED }),
    },
    delete: {
      title: 'Delete recording',
      // Complete markup rather than a prose sentence: the delete confirm carries the
      // "delete the files" switch, and a <label> cannot live inside the <p> wrapper the
      // other specs get.
      bodyHtml: (name) => deleteRecordingBody(`"${escHtml(name)}" will be removed from ChannelBin.`),
      verb: 'Delete',
      url: (id) => `/recordings/${id}/delete-json`,
      payload: () => ({ delete_files: deleteRecordingWantsFiles() }),
    },
  };
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#rec-list [data-act]');
    if (!btn) return;
    // Read now: the row this button sits in may be swapped out while its dialog is open.
    const id = btn.dataset.id;
    const name = btn.dataset.recName;
    if (btn.dataset.act === 'edit-schedule') {
      const d = JSON.parse(btn.dataset.edit);
      openModal({
        has_recording: true,
        recording_id: Number(id),
        recording_status: statusVocab('REC_STATUS').SCHEDULED,
        recording_start_time: d.start_iso,
        recording_stop_time: d.stop_iso,
        recording_profile_id: d.profile_id,
        recording_move_when_full: d.move_when_full,
        suggested_name: name,
        title: name,
        stream_url: d.url,
        channel_id: d.channel_id,
        group_id: d.group_id,
        id: null,
        description: null,
      }, null);
      return;
    }
    const spec = ACTIONS[btn.dataset.act];
    if (!spec) return;
    let sent = false;
    buildModal({
      title: spec.title,
      body: spec.bodyHtml
        ? spec.bodyHtml(name)
        : `<p style="font-size:.9rem">${spec.body(name)}</p>`,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (close) => { close(); } },
        { label: spec.verb, class: 'btn btn-danger', onClick: (close) => {
            // Body read before the request goes out; `return false` keeps the modal (and
            // so the delete confirm's switch) mounted while it is in flight.
            // A second press while the first is out would be answered "not found" over a
            // delete that worked.
            if (sent) return false;
            sent = true;
            const opts = { method: 'POST' };
            if (spec.payload) opts.body = JSON.stringify(spec.payload());
            jsonFetch(spec.url(id), opts)
              .then(() => { close(); refresh({ force: true }); })
              .catch((err) => { close(); showToast(err.message, { type: 'error' }); });
            return false;
          } },
      ],
    });
  });
})();
