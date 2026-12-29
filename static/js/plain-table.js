/* A plain table (design/standard.md 4.11 to 4.13, first built by Name matches,
   dev/changelog/2077): rows a script draws from data, inside a card.

   - Its headings sort it: a click sorts by a column its own way, a second click reverses it,
     and an arrow beside the heading in use says which way. On a phone, where the table is
     phone cards with no headings (4.10), the same order is the Sort button (sort-menu.js),
     which shows there only.
   - Its list bar: a search, toggle chips (each on or off by itself, for a switch that changes
     what the list is about, 4.12), and + Filter (filter-bar.js) for a pick of rows by a value.
   - Rows a person ticks: the bulk bar appears once one is ticked and goes when none is (4.13).
     Select all takes every row the search and filters let through, not only the rows drawn,
     and a ticked row stays ticked while a search or a filter hides it. The tick's cell is a
     `.pick-cell` (a click anywhere in it ticks, a shift-click ticks a range) and the ticks
     come back after a Back to the page (util.js, dev/changelog/2198).
   - Show more in place of pages: `per` rows, then that many more at a time.

   createPlainTable({
     el,        // the element the table fills (its list bar, bulk bar, table and foot)
     rows,      // the data, one object a row
     key,       // (row) -> a stable key
     cols,      // [{k, label, cls, tip, cell(row) -> HTML, sort(row) -> value (none: not
                //   sortable; null goes last whichever way), start (1 or -1), up, down}]
     sort,      // {k, dir}, the order to start in
     search,    // {hint, text(row) -> what the box finds}; none: no search box
     toggles,   // [{k, label, on, test(row, on), count(row), held(), tip}]: held() counts
                //   rows the page has not loaded yet; onToggle(k, on) is told of a click
     dims,      // createFilterBar's dimensions; none: no + Filter
     filters,   // entries to start + Filter with ([[k, v], ...])
     select,    // {noun, acts: [{act, label, cls}]}: a checkbox a row; onAct(act, rows)
     onAct,
     empty,     // HTML for no rows at all; a search that finds none says so itself
     noun,      // what the foot counts ('channel')
     many,      // its plural when that is not noun + s ('categories')
     per,       // rows drawn before Show more (100)
     tableClass,
     rowCls,    // (row) -> a class for its <tr> ('row-dim' for an inactive one)
     onPaint,   // (visible rows) after every draw: a page's big numbers follow the list
   }) -> { setRows(rows), selected(), clearSelection(), visible(), entries() }

   Cells are HTML the caller has escaped. Depends on util.js (escHtml, icon, counted, nf),
   sort-menu.js and, with `dims`, filter-bar.js. */
function createPlainTable(o) {
  const el = o.el;
  const per = o.per || 100;
  const noun = o.noun || 'row';
  const sel = o.select || null;
  const keyOf = (r) => String(o.key(r));
  const sortable = o.cols.filter((c) => c.sort);
  const first = sortable[0];
  const st = {
    sort: { ...(o.sort || (first ? { k: first.k, dir: first.start || 1 } : {})) },
    q: '',
    on: new Set((o.toggles || []).filter((t) => t.on).map((t) => t.k)),
    picked: new Set(),
    shown: per,
  };
  let rows = o.rows || [];
  // Ticks come back after a Back from a row's page (util.js::pickMemory, dev/changelog/2198).
  const picks = sel ? pickMemory(`table:${el.id || 'list'}`) : null;
  if (picks) (picks.restore() || []).forEach((k) => st.picked.add(String(k)));

  el.classList.add('ptable');
  el.innerHTML = plainTableHtml(o, sortable);
  const $ = (s) => el.querySelector(s);

  const cmp = (a, b) => (typeof a === 'number' && typeof b === 'number' ? a - b
    : String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: 'base' }));
  // The rows the search, the chips and the filters let through, in the table's order.
  function visible() {
    const q = st.q.trim().toLowerCase();
    const list = rows.filter((r) => (o.toggles || []).every((t) => t.test(r, st.on.has(t.k)))
      && (!q || String(o.search.text(r)).toLowerCase().includes(q))
      && (!fb || fb.matches(r)));
    const col = o.cols.find((c) => c.k === st.sort.k && c.sort);
    if (!col) return list;
    const by = (a, b) => {
      const x = col.sort(a);
      const y = col.sort(b);
      if (x == null || y == null) return (x == null) - (y == null);
      return cmp(x, y) * st.sort.dir;
    };
    return list.map((r, i) => [r, i]).sort((a, b) => by(a[0], b[0]) || a[1] - b[1]).map((x) => x[0]);
  }

  function paint() {
    const list = visible();
    const drawn = list.slice(0, st.shown);
    const picked = (r) => st.picked.has(keyOf(r));
    const span = o.cols.length + (sel ? 1 : 0);
    // Rows a chip has not loaded yet still count, so the foot and the empty state tell the truth.
    const total = rows.length + (o.toggles || []).reduce((n, t) => n + (t.held ? t.held() : 0), 0);
    $('tbody').innerHTML = drawn.map((r) => `<tr data-key="${escHtml(keyOf(r))}"${o.rowCls && o.rowCls(r) ? ` class="${escHtml(o.rowCls(r))}"` : ''}>` +
      (sel ? `<td class="pt-sel pc-lead pick-cell"><input type="checkbox" autocomplete="off" data-pt-pick${picked(r) ? ' checked' : ''} aria-label="Select"></td>` : '') +
      o.cols.map((c) => `<td class="${c.cls || ''}">${c.cell(r)}</td>`).join('') + '</tr>').join('')
      || `<tr><td colspan="${span}">${total ? '<div class="empty-state"><b>Nothing matches</b><span>Clear the search, a chip or a filter.</span></div>'
        : (o.empty || '')}</td></tr>`;
    el.querySelectorAll('th[data-pt-sort]').forEach((th) => {
      const on = th.dataset.ptSort === st.sort.k;
      th.classList.toggle('sorted', on);
      th.setAttribute('aria-sort', on ? (st.sort.dir > 0 ? 'ascending' : 'descending') : 'none');
      th.querySelector('.sort-ind').innerHTML = on ? ` ${icon(st.sort.dir > 0 ? 'sort-asc' : 'sort-desc')}` : '';
    });
    (o.toggles || []).forEach((t) => {
      const b = Array.from(el.querySelectorAll('[data-pt-toggle]')).find((x) => x.dataset.ptToggle === t.k);
      b.classList.toggle('active', st.on.has(t.k));
      b.setAttribute('aria-pressed', String(st.on.has(t.k)));
      b.querySelector('.chip-n').textContent = nf(rows.filter(t.count).length + (t.held ? t.held() : 0));
    });
    $('[data-pt-count]').textContent = list.length === total ? counted(total, noun, o.many)
      : `${nf(list.length)} of ${counted(total, noun, o.many)} shown`;
    const more = $('[data-pt-more]');
    more.hidden = list.length <= drawn.length;
    more.textContent = `Show ${nf(Math.min(per, list.length - drawn.length))} more`;
    if (sel) {
      // A key no row holds any more (accepted, then gone from the list) is not ticked.
      const live = new Set(rows.map(keyOf));
      st.picked.forEach((k) => { if (!live.has(k)) st.picked.delete(k); });
      const n = st.picked.size;
      picks.save(Array.from(st.picked));
      $('[data-pt-bulk]').hidden = !n;
      // A ticked row a search or a filter hides is still acted on, so the bar says so.
      const shownKeys = new Set(list.map(keyOf));
      const hidden = Array.from(st.picked).filter((k) => !shownKeys.has(k)).length;
      $('[data-pt-n]').textContent = `${nf(n)} selected${hidden ? `, ${nf(hidden)} of them hidden by the search or a filter` : ''}`;
      const all = $('[data-pt-all]');
      all.textContent = `Select all ${nf(list.length)}`;
      all.disabled = !list.length || list.every(picked);
      const page = $('[data-pt-page]');
      page.checked = drawn.length > 0 && drawn.every(picked);
    }
    if (o.onPaint) o.onPaint(list);
  }

  const fbEl = $('[data-pt-filter]');
  const fb = fbEl ? createFilterBar({
    chipsEl: fbEl, menuEl: fbEl.querySelector('[data-pt-fmenu]'), dims: o.dims, rows: () => rows,
    note: 'Choices inside one filter are an "or"; different filters are an "and".',
    onChange: () => { st.shown = per; paint(); },
  }) : null;
  if (fb && o.filters && o.filters.length) { fb.setFrom(o.filters); fb.render(); }
  const sb = $('.sort-btn');
  const sm = sb ? createSortMenu({
    btnEl: sb, menuEl: sb.nextElementSibling,
    keys: sortable.map((c) => ({ k: c.k, label: c.sortLabel || c.label, start: c.start || 1, up: c.up || 'A to Z', down: c.down || 'Z to A' })),
    state: st.sort,
    onChange: (s) => { st.sort = s; paint(); },
  }) : null;

  el.addEventListener('click', (e) => {
    const th = e.target.closest('th[data-pt-sort]');
    if (th) { sm.set(th.dataset.ptSort); return; }
    const tg = e.target.closest('[data-pt-toggle]');
    if (tg) {
      const k = tg.dataset.ptToggle;
      if (st.on.has(k)) st.on.delete(k); else st.on.add(k);
      st.shown = per;
      paint();
      if (o.onToggle) o.onToggle(k, st.on.has(k));
      return;
    }
    if (e.target.closest('[data-pt-more]')) { st.shown += per; paint(); return; }
    if (e.target.closest('[data-pt-all]')) { visible().forEach((r) => st.picked.add(keyOf(r))); paint(); return; }
    if (e.target.closest('[data-pt-none]')) { st.picked.clear(); paint(); return; }
    const act = e.target.closest('[data-pt-act]');
    if (act && o.onAct) {
      const keys = st.picked;
      o.onAct(act.dataset.ptAct, rows.filter((r) => keys.has(keyOf(r))), act);
    }
  });
  el.addEventListener('change', (e) => {
    if (e.target.matches('[data-pt-pick]')) {
      const k = e.target.closest('tr').dataset.key;
      if (e.target.checked) st.picked.add(k); else st.picked.delete(k);
      paint();
    } else if (e.target.matches('[data-pt-page]')) {
      const drawn = visible().slice(0, st.shown);
      drawn.forEach((r) => (e.target.checked ? st.picked.add(keyOf(r)) : st.picked.delete(keyOf(r))));
      paint();
    }
  });
  const q = $('[data-pt-q]');
  if (q) q.addEventListener('input', () => { st.q = q.value; st.shown = per; paint(); });

  paint();
  return {
    // New data, the search, the chips, the filters, the order and what is ticked kept.
    setRows: (next) => { rows = next || []; paint(); },
    selected: () => rows.filter((r) => st.picked.has(keyOf(r))),
    clearSelection: () => { st.picked.clear(); paint(); },
    visible,
    // The + Filter entries now on, [[k, v] or [k, v, 'not'], ...] (a page's numbers follow them).
    entries: () => (fb ? fb.entries() : []),
  };
}

/* The markup createPlainTable() fills its element with: the list bar, the bulk bar, the table
   with its headings, and the foot. The menus in it are util.js's to open. */
function plainTableHtml(o, sortable) {
  const sel = o.select || null;
  const tip = (t) => (t ? ` data-tip="${escHtml(t)}"` : '');
  const search = o.search ? '<span class="search-wrap"><input type="search" class="search" data-pt-q ' +
    `placeholder="${escHtml(o.search.hint)}" aria-label="${escHtml(o.search.hint)}"></span>` : '';
  const toggles = (o.toggles || []).length ? `<div class="chips">${o.toggles.map((t) =>
    `<button type="button" class="chip${t.tip ? ' tip-plain' : ''}" data-pt-toggle="${escHtml(t.k)}"${tip(t.tip)}>` +
    `${escHtml(t.label)} <span class="chip-n"></span></button>`).join('')}</div>` : '';
  const filter = o.dims ? '<div class="chips" data-pt-filter><div class="menu-wrap">' +
    `<button type="button" class="chip chip-add" data-menu>${icon('add')} Filter</button>` +
    '<div class="menu pop-left" data-pt-fmenu></div></div></div>' : '';
  const sortBtn = sortable.length ? '<div class="list-bar-r pt-sort"><div class="menu-wrap">' +
    '<button type="button" class="btn btn-sm sort-btn" data-menu></button><div class="menu"></div></div></div>' : '';
  const bulk = sel ? '<div class="bulk-bar" data-pt-bulk hidden><b data-pt-n></b>' +
    '<button type="button" class="btn btn-sm" data-pt-all></button>' +
    '<button type="button" class="btn btn-sm" data-pt-none>Deselect all</button>' +
    `<span class="bulk-acts">${sel.acts.map((a) => `<button type="button" class="btn btn-sm ${a.cls || ''}" data-pt-act="${escHtml(a.act)}">${escHtml(a.label)}</button>`).join('')}</span></div>` : '';
  const heads = (sel ? `<th class="pt-sel"><input type="checkbox" data-pt-page aria-label="Select every ${escHtml(sel.noun)} shown"></th>` : '') +
    o.cols.map((c) => (c.sort
      ? `<th class="sortable ${c.cls || ''}${c.tip ? ' tip-plain' : ''}" data-pt-sort="${escHtml(c.k)}"${tip(c.tip)} aria-sort="none">${escHtml(c.label)}<span class="sort-ind"></span></th>`
      : `<th class="${c.cls || ''}">${escHtml(c.label)}</th>`)).join('');
  return (search || toggles || filter || sortBtn
    ? `<div class="toolbar list-bar${search || toggles || filter ? '' : ' pt-sort-only'}">${search}${toggles}${filter}${sortBtn}</div>` : '') +
    `${bulk}<div class="table-scroll"><table class="tbl pcard${o.tableClass ? ` ${o.tableClass}` : ''}">` +
    `<thead><tr>${heads}</tr></thead><tbody></tbody></table></div>` +
    '<div class="card-foot"><span data-pt-count></span><button type="button" class="btn btn-sm" data-pt-more hidden></button></div>';
}
