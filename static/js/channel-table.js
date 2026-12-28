/* The cells and the table plumbing two pages draw the same way: one channel collection
   (static/js/channel-collection.js) and one category of the IPTV output
   (static/js/iptv-output-category.js). The two meet when a category is built on a collection,
   and a channel then says the same thing on both pages because both ask here. A page-scoped
   shared component like sort-menu.js: loaded by the pages that draw such a table, before their
   own script.

   What a page keeps for itself: its columns, its row's menu and switches, and what a change
   posts. A cell a page words differently takes the difference as an argument, never a copy. */
window.channelTable = (() => {
  const norm = (s) => String(s || '').trim().replace(/\s+/g, ' ').toLowerCase();

  // A badge whose tip is its label and the reason under it.
  const badge = (cls, label, tip) => `<span class="badge ${cls} tip-plain" data-tip="${escHtml(`${label}.\n${tip}`)}">${escHtml(label)}</span>`;
  // `words` is the page's {status: [class, label, ...]}; the row carries its own reason.
  const statusBadge = (words, r) => {
    const [cls, label] = words[r.status];
    return badge(cls, label, r.why);
  };
  // A value that falls short of a category's bar: amber, with the numbers in its tip. `miss`
  // is the sentence, empty when the value is fine or the page has no bar.
  const short = (miss, html) => (miss
    ? `<span class="badge b-warn tip-plain" data-tip="${escHtml(`Under the bar.\n${miss}.`)}">${html}</span>` : html);

  // The Score, Format and Last checked cells, from the facts
  // output_arrangement_view._measured() gives a row on either page. `o.miss` is the part of a
  // bar the value misses, in words.
  function scoreHtml(r, o = {}) {
    if (r.score == null) {
      return `<span class="text-muted tip-plain" data-tip="${escHtml(`No score.\nA score needs at least one completed test or recording${o.noneTip || ''}. A test of an event or team channel counts only during its game.`)}">-</span>`;
    }
    return short(o.miss, `<span class="num hb-text ${healthBandCss(r.score)}">${icon('health-score')}${r.score}</span>`);
  }
  function formatHtml(r, o = {}) {
    if (!r.format) return '<span class="text-muted tip-plain" data-tip="Not measured.&#10;No health check that passed has measured its picture.">-</span>';
    return short(o.miss, escHtml(r.format));
  }
  // `o.whose` names the check that takes never-checked channels first ("This category's").
  // `o.ranBy` adds the line naming another check that ran the test.
  function checkedHtml(r, o = {}) {
    if (!r.checked) {
      const tip = r.checks_off ? 'Health checks are off.\nIts health checks are switched off on its own page, so no check measures it.'
        : `Never checked.\nNo health check has measured it yet. ${o.whose} check takes never-checked channels first.`;
      return `<span class="text-muted tip-plain" data-tip="${escHtml(tip)}">${r.checks_off ? 'Checks off' : 'Never'}</span>`;
    }
    const text = `${escHtml(r.checked)}${r.checked_ok ? '' : ', failed'}`;
    // The check ran on another account's copy of the same stream, which is tested once.
    const on = r.checked_on ? ` <span class="text-faint tip-plain" data-tip="${escHtml(
      `Same stream, tested once.\nThe health check tested this stream on account "${r.checked_on}". What a test learns about the stream is the same on every account that carries it.`)}">on ${escHtml(r.checked_on)}</span>` : '';
    // Another check's result says which: a result belongs to the channel, whichever check ran it.
    const by = o.ranBy && r.ran_by ? `<div class="row-sub">${r.ran_by.url ? `<a href="${escHtml(r.ran_by.url)}">${escHtml(r.ran_by.label)}</a>` : escHtml(r.ran_by.label)}</div>` : '';
    // A failed check is red; one that puts the channel under a bar is the bar's amber instead.
    const shown = o.miss ? short(o.miss, text) : `<span class="${r.checked_ok ? 'text-muted' : 'text-danger'}">${text}</span>`;
    return shown + on + by;
  }

  // The "What it is" filter's values, from the rows.
  const kinds = (items) => [...new Set(items.map((r) => r.kind_label))].sort().map((k) => ({ v: k, label: k }));

  // The rows the search and the filter bar leave, sorted by `value(row)`. A row with nothing to
  // sort on stays at the bottom either way; ties keep the order the page arrived in.
  function sorted(items, { q, bar, value, dir }) {
    const find = norm(q);
    const pos = new Map(items.map((r, i) => [r, i]));
    const rows = items.filter((r) => (!find || r.hay.includes(find)) && (!bar || bar.matches(r)));
    return rows.map((r) => ({ r, v: value(r) })).sort((a, b) => {
      if (a.v == null || b.v == null) return (a.v == null) - (b.v == null) || pos.get(a.r) - pos.get(b.r);
      const c = typeof a.v === 'string' ? a.v.localeCompare(b.v) : a.v - b.v;
      return c * dir || pos.get(a.r) - pos.get(b.r);
    }).map((x) => x.r);
  }

  // The header row: every column sorts but the ones named in `plain` ({key: its th class}),
  // which hold their column's `html`, or nothing.
  // `st` is the page's { sort, dir }; `cls` gives a sortable column a class of its own.
  function headHtml(cols, st, tips, { plain = {}, cls = {} } = {}) {
    return `<tr>${cols.map((c) => {
      if (c.k in plain) return `<th class="${plain[c.k]}">${c.html || ''}</th>`;
      const on = st.sort === c.k;
      const tip = `${tips[c.k] ? `${tips[c.k]} ` : ''}Click to sort by it; click again to reverse.`;
      return `<th class="sortable${on ? ' sorted' : ''}${cls[c.k] ? ` ${cls[c.k]}` : ''}" data-act="sort" data-k="${c.k}" data-tip="${escHtml(`${c.label}.\n${tip}`)}">${escHtml(c.label)}<span class="arr">${on ? ` ${icon(st.dir < 0 ? 'sort-desc' : 'sort-asc')}` : ''}</span></th>`;
    }).join('')}</tr>`;
  }

  // The count beside the heading, the "Showing" line and "Show more", for a page whose ids are
  // `<prefix>-count`, `-foot`, `-shown` and `-more`. `total` is every row the page holds,
  // `found` what the search and filters left, `drawn` how many of those are on screen.
  function drawFoot(prefix, { total, found, drawn, page }) {
    const el = (tail) => document.getElementById(`${prefix}-${tail}`);
    const filtered = found !== total;
    el('count').textContent = filtered ? `${found} of ${total}` : String(total);
    el('foot').toggleAttribute('hidden', drawn === total);
    el('shown').textContent = `Showing ${drawn} of ${found}${filtered ? ` (${total} in all)` : ''}`;
    el('more').innerHTML = found > drawn
      ? `<button type="button" class="fold-row more" data-act="more">Show ${Math.min(page, found - drawn)} more of ${found - drawn}</button>` : '';
  }
  const emptyRow = (cols) => `<tr><td colspan="${cols.length}" class="gd-empty pc-main">No channels match.</td></tr>`;

  // One swap of the page at a time: a refresh that left before a later change was saved would
  // otherwise come back after that change's own refresh and draw the older rows over it. Each
  // waits for the one before it, so the last to finish is the last that asked.
  function swapQueue() {
    let swaps = Promise.resolve();
    return (swap) => {
      const run = swaps.then(swap);
      swaps = run.catch(() => {});
      return run;
    };
  }

  return { norm, badge, statusBadge, scoreHtml, formatHtml, checkedHtml, kinds, sorted, headHtml, drawFoot, emptyRow, swapQueue };
})();
