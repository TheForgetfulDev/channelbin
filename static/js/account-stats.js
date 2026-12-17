/* The account stats (templates/_account_stats.html, DESIGN.md §17.7, dev/changelog/1029).

   The section is server-rendered and has exactly one renderer, the template: this file
   never builds a number. It adds three behaviors, every one delegated on document so it
   works on any page that includes the macros:

   1. **The window chips** are real links (`?w=`). A plain click saves the pick to the
      user-prefs store first, so every page that shows these stats opens on it next time,
      then follows the link; a Ctrl/Cmd/middle click is left to the browser.
   2. **The comparison table sorts** on any column, both directions (a second click
      reverses), through the shared Sort (sort-menu.js). The totals rows are the table's
      footing and never move; an account with no pass rate sorts last either way. On a phone
      the header row is gone, so the Sort button drives the same order.
   3. **The trend column tooltip.** util.js's [data-tip] tooltip is plain text by design,
      and this one has to carry each account's color, so it uses the guide's .dot-tooltip
      surface: fixed, above the column, flipped below near the top, clamped to the
      viewport. Hover on a desktop, tap on a phone, focus from the keyboard.

   Depends on util.js (jsonFetch, followHref, wantsNewTab, closeMenus, escHtml, icon) and
   sort-menu.js (createSortMenu; the sort is skipped on a page without it).
*/
(() => {
  'use strict';

  const PREF_KEY = 'account_stats_window';

  // ── 1. The window ─────────────────────────────────────────────────────────
  document.addEventListener('click', (e) => {
    const chip = e.target.closest('.acst-win a[data-win]');
    if (!chip || e.button !== 0 || wantsNewTab(e)) return;
    e.preventDefault();
    const href = chip.getAttribute('href');
    // A failed save still navigates: the link carries the window itself, and only the
    // "open on this next time" half is lost - said in the console, not swallowed.
    jsonFetch(`/api/user-prefs/${PREF_KEY}`, {
      method: 'POST', body: JSON.stringify({ value: chip.dataset.win }),
    })
      .catch((err) => console.warn('Could not save the stats window; the link still applies it.', err))
      .finally(() => followHref(e, href));
  });

})();

// ── 2. The table sort ───────────────────────────────────────────────────────
// Its own unit: it fills the Sort menu and never opens it, which util.js's [data-menu] does.
(() => {
  'use strict';

  // One order, two ways in (design/standard.md 4.11, 4.15): a heading's click on a desktop, the
  // Sort button on a phone, where the table is phone cards with no headings. Names read A to Z
  // first, numbers biggest first; an account with no pass rate sorts last either way.
  function sortValue(tr, key) {
    if (key === 'name') return tr.dataset.name;
    const raw = tr.dataset[key];
    return raw === '' || raw === undefined ? null : Number(raw);
  }

  function applySort(table, { k, dir }) {
    const body = table.tBodies[0];
    const firstTotal = body.querySelector('tr.acst-total');
    const rows = Array.from(body.querySelectorAll('tr[data-id]'));
    rows.sort((x, y) => {
      const a = sortValue(x, k);
      const b = sortValue(y, k);
      if (a === null && b === null) return Number(x.dataset.order) - Number(y.dataset.order);
      if (a === null) return 1;
      if (b === null) return -1;
      if (a !== b) return (a < b ? -1 : 1) * dir;
      return Number(x.dataset.order) - Number(y.dataset.order);
    });
    rows.forEach((tr) => body.insertBefore(tr, firstTotal));
    table.querySelectorAll('th[data-sort]').forEach((th) => {
      const on = th.dataset.sort === k;
      th.classList.toggle('sorted', on);
      th.setAttribute('aria-sort', on ? (dir < 0 ? 'descending' : 'ascending') : 'none');
      th.querySelector('.arr').innerHTML = on ? ' ' + icon(dir < 0 ? 'sort-desc' : 'sort-asc') : '';
    });
  }

  const table = document.getElementById('acst-table');
  if (table && typeof createSortMenu === 'function') {
    const keys = Array.from(table.querySelectorAll('th[data-sort]')).map((th) => {
      const name = th.dataset.sort === 'name';
      return { k: th.dataset.sort, label: th.firstChild.textContent.trim(), start: name ? 1 : -1,
        up: name ? 'A to Z' : 'least first', down: name ? 'Z to A' : 'most first' };
    });
    const sorter = createSortMenu({
      btnEl: document.getElementById('acst-sort-btn'),
      menuEl: document.getElementById('acst-sort-menu'),
      keys,
      state: { k: 'capture', dir: -1 },
      onChange: (st) => { closeMenus(); applySort(table, st); },
    });
    applySort(table, sorter.get());
    table.addEventListener('click', (e) => {
      const th = e.target.closest('th[data-sort]');
      if (th) sorter.set(th.dataset.sort);
    });
  }

})();

(() => {
  'use strict';

  // ── 3. The column tooltip ─────────────────────────────────────────────────
  let tip = null;
  let tipFor = null;

  function hideTip() {
    if (tip) tip.style.display = 'none';
    tipFor = null;
  }

  function showTip(col) {
    const plot = col.closest('.acst-plot');
    let t;
    try {
      t = JSON.parse(plot.dataset.tips)[Number(col.dataset.col)];
    } catch (err) {
      console.warn('Unreadable chart tooltip data', err);
      return;
    }
    if (!t) return;
    if (!tip) {
      tip = document.createElement('div');
      tip.className = 'dot-tooltip acst-tt';
      tip.setAttribute('role', 'tooltip');
      document.body.appendChild(tip);
    }
    const rows = t.rows.length
      ? t.rows.map((r) => '<div class="acst-tt-row">'
        + `<span class="stackbar-dot" style="background:${escHtml(r.color)}"></span>`
        + `<span class="tt-name">${escHtml(r.name)}</span><span class="acst-tt-v">${escHtml(r.value)}</span></div>`
        + (r.detail ? `<div class="tt-detail acst-tt-d">${escHtml(r.detail)}</div>` : '')).join('')
      : '<span class="tt-detail">Nothing</span>';
    const total = t.total
      ? `<div class="acst-tt-row acst-tt-tot"><span></span><span class="tt-name">Total</span><span class="acst-tt-v">${escHtml(t.total)}</span></div>`
      : '';
    tip.innerHTML = `<strong>${escHtml(t.title)}</strong>${rows}${total}`;
    tip.style.display = 'flex';
    const r = col.getBoundingClientRect();
    const left = Math.min(Math.max(8, r.left + r.width / 2 - tip.offsetWidth / 2),
      window.innerWidth - tip.offsetWidth - 8);
    let top = r.top - tip.offsetHeight - 8;
    if (top < 8) top = r.bottom + 8;
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
    tipFor = col;
  }

  document.addEventListener('mouseover', (e) => {
    const col = e.target.closest('.acst-col');
    if (col && col !== tipFor) showTip(col);
    else if (!col && tipFor) hideTip();
  });
  document.addEventListener('focusin', (e) => {
    const col = e.target.closest('.acst-col');
    if (col) showTip(col);
    else if (tipFor) hideTip();
  });
  // A tap shows the column's tooltip; a tap anywhere else closes it.
  document.addEventListener('click', (e) => {
    const col = e.target.closest('.acst-col');
    if (col) showTip(col);
    else if (tipFor) hideTip();
  });
  document.addEventListener('scroll', hideTip, true);
})();
