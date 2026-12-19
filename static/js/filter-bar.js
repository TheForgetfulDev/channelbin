/* The one list-page filter bar (DESIGN.md 3.11).

   "search input + '+ Filter' chip + Columns" is the approved list-page toolbar, and
   the middle control is this: one chip that opens a list of DIMENSIONS, each of which
   opens its own values, and every chosen value comes back as a removable chip. The bar
   therefore costs one control when nothing is filtered, and every filter that IS on is
   on screen as its own chip rather than hidden inside a control whose label has to
   summarize it.

   It exists because three pages had already written it three times - the recordings
   list inline in its template, the Groups tab, and the group detail page's four
   permanently-visible controls. A fourth surface is a registry entry, not a fourth
   implementation.

   A dimension is:
     { k:      'account',                     // stable key; what the URL carries
       label:  'Account',                     // chip prefix and menu row
       values: [{v, label}] | () => [...],    // a function when they come from the rows
       match:  (row, v) => bool,              // the ONE predicate for this dimension
       available: () => bool,                 // optional; false hides it from the menu
       multi:  true }                         // optional; a row can carry several values

   The number beside a value counts rows. A page whose list entry stands for several rows
   (a channel on several accounts) passes `opts.tally(pred)`: how many of its entries have
   a row `pred` accepts.

   Values are strings - they make a round trip through a `data-` attribute, which has no
   other type. Values inside one dimension OR together and different dimensions AND,
   which is the only sensible reading of "Status is Fail, Warn" beside "Account is A".

   EVERY VALUE IS OFF, "is" OR "is not" - never two at once. A dimension passes a row when
   it has no "is" values or one of them matches, AND none of its "is not" values match.
   That is the channel search's three-state rule (app/channel_search.py `Dimension`) and
   its chip wording, lifted rather than redesigned so the control means the same thing on
   every page that draws one (dev/changelog/1207).

   `row` is whatever the caller filters: a DOM node on a server-rendered list, a plain
   object on a JS-rendered one. Nothing here ever reads a row itself - `match` does - so
   the component does not care which.

   SAVED FILTERS are opt-in (opts.saved, below): a named chip combination, loadable, one
   of which may be the default applied as the page opens. Stored through the generic
   /api/user-prefs row so they follow the user across browsers (DESIGN.md 3.11).

   A `multi` dimension (a program's tags) can ask for a row carrying ANY of its "is" values,
   the bar's own rule, or ALL of them, chosen at the top of its values and said on one chip
   that names them all ("Tag is Live and New"). The choice lives with the bar, not in
   entries(), so a bar that saves its filters (opts.saved) refuses a multi dimension rather
   than restore a different filter than the one saved; a page that writes entries() to its
   URL must not offer one either.

   A CHIP IS TWO TARGETS: its words open that filter's values in the popover, where it is
   changed, and only its x, a target of its own, removes it. A click anywhere but the x never
   removes a filter (dev/changelog/2115).

   Rollout: dev/changelog/767; saved filters dev/changelog/1156; is / is not dev/changelog/1207;
   any / all and the two-target chip dev/changelog/2115. */

function createFilterBar(opts) {
  const chipsEl = opts.chipsEl;
  const menuEl = opts.menuEl;
  const dims = opts.dims || [];
  const rowsOf = opts.rows || (() => []);
  const tally = opts.tally || ((pred) => (rowsOf() || []).filter(pred).length);
  const onChange = opts.onChange || (() => {});
  if (opts.saved && dims.some(d => d.multi)) {
    console.error('filter-bar: a saved filter cannot carry any / all; multi dimension refused');
    dims.forEach(d => { d.multi = false; });
  }
  // The popover is as wide as its rows need, between two bounds (style.css .menu.fb-menu).
  if (menuEl) menuEl.classList.add('fb-menu');

  // { dimKey: Map(value -> 'is' | 'not') }. Empty is the nothing-active state, and it is also what the
  // server renders, so JS only ever upgrades this page - it is never required to calm
  // one down. An "all values checked means no filter" reading would light the bar on
  // every page load, which is why nothing here has one.
  const active = {};
  // The drilled-into dimension; null is the dimension list. Held here rather than read
  // back off the popover's own markup, which is rewritten on every click.
  let openKey = null;
  // { dimKey: 'all' } for a `multi` dimension asking for every "is" value; absent is 'any'.
  const modes = {};
  const modeOf = (k) => modes[k] || 'any';
  function setMode(k, m) {
    const d = dimByKey(k);
    if (!d || !d.multi) return;
    if (m === 'all') modes[k] = 'all'; else delete modes[k];
  }

  const dimByKey = (k) => dims.find(d => d.k === k) || null;
  const valuesOf = (d) => (typeof d.values === 'function' ? (d.values() || []) : (d.values || []));
  const isOffered = (d) => (d.available ? !!d.available() : true);
  const labelOf = (d, v) => {
    const o = valuesOf(d).find(x => x.v === v);
    return o ? o.label : v;
  };

  const selected = (k) => new Set(active[k] ? active[k].keys() : []);
  // null when the value is off. `has` stays "is this value included", which is what its
  // callers asked before "is not" existed.
  const opOf = (k, v) => (active[k] && active[k].get(v)) || null;
  const has = (k, v) => opOf(k, v) === 'is';
  const count = () => Object.keys(active).reduce((n, k) => n + active[k].size, 0);

  /* The is / is-not control: pressing the operator already on turns the value off, pressing
     the other one switches it. No op is a tap on the value itself, which presses "is" -
     exactly the channel search's toggleValue(), so an excluded value tapped there and here
     does the same thing. */
  function toggle(k, v, op = 'is') {
    if (!dimByKey(k)) return;
    if (!active[k]) active[k] = new Map();
    const cur = active[k].get(v) || null;
    const next = cur === op ? null : op;
    if (next) active[k].set(v, next); else active[k].delete(v);
    // A filter that goes takes its any / all with it: picked again, it starts at "any".
    if (!active[k].size) { delete active[k]; delete modes[k]; }
  }

  function clear() {
    Object.keys(active).forEach(k => delete active[k]);
    Object.keys(modes).forEach(k => delete modes[k]);
  }

  // Flat pairs, the same shape setFrom() takes, so a caller that persists the bar to the
  // URL reads and writes one format: [key, value] for "is", [key, value, 'not'] for "is
  // not". The two-element spelling is the only one there was before "is not", so every
  // saved filter and URL written then still reads as what it meant.
  function entries() {
    const out = [];
    dims.forEach(d => {
      if (active[d.k]) active[d.k].forEach((op, v) => out.push(op === 'not' ? [d.k, v, 'not'] : [d.k, v]));
    });
    return out;
  }

  function setFrom(pairs) {
    (pairs || []).forEach(pair => {
      const k = pair[0], v = String(pair[1]);
      if (!dimByKey(k)) return;
      if (!active[k]) active[k] = new Map();
      active[k].set(v, pair[2] === 'not' ? 'not' : 'is');
    });
  }

  function matches(row) {
    return Object.keys(active).every(k => {
      const d = dimByKey(k);
      if (!d) return true;
      const all = d.multi && modeOf(k) === 'all';
      let anyIs = false, hitIs = false;
      for (const [v, op] of active[k]) {
        if (op === 'not') { if (d.match(row, v)) return false; }
        else {
          anyIs = true;
          const hit = d.match(row, v);
          if (all && !hit) return false;
          if (hit) hitIs = true;
        }
      }
      return !anyIs || hitIs;
    });
  }

  // A filter the user cannot SEE is the one state this must never come to rest in. Rows
  // move under a live list - an account's last member leaves, a value stops occurring -
  // so a selection whose dimension is no longer offered, or whose value no longer
  // exists, is dropped rather than left hiding rows from behind a chip that is gone.
  function prune() {
    Object.keys(active).forEach(k => {
      const d = dimByKey(k);
      if (!d || !isOffered(d)) { delete active[k]; delete modes[k]; return; }
      const live = new Set(valuesOf(d).map(o => o.v));
      Array.from(active[k].keys()).forEach(v => { if (!live.has(v)) active[k].delete(v); });
      if (!active[k].size) { delete active[k]; delete modes[k]; }
    });
  }

  function chipEl(d, words, remove, label, neg) {
    const chip = document.createElement('span');
    chip.className = `chip active active-filter fb-chip${neg ? ' neg' : ''}`;
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.className = 'fb-chip-edit';
    edit.innerHTML = words;
    edit.setAttribute('aria-label', `Change filter ${label}`);
    // Stopped here: util.js's outside-click close would otherwise shut the popover this opens.
    edit.addEventListener('click', (e) => { e.stopPropagation(); openAt(d.k, chip); });
    const x = document.createElement('button');
    x.type = 'button';
    x.className = 'fb-chip-x';
    x.innerHTML = icon('close');
    x.setAttribute('aria-label', `Remove filter ${label}`);
    // Left to bubble, as a chip's click always has: util.js closes an open popover on it.
    x.addEventListener('click', () => { remove(); apply(); });
    chip.append(edit, x);
    return chip;
  }

  function renderChips() {
    chipsEl.querySelectorAll('.chip.active-filter').forEach(el => el.remove());
    const anchor = chipsEl.querySelector('.menu-wrap');
    // Chip order follows the registry, never the order they were clicked in: a bar that
    // reshuffles itself as you add a filter is one the eye has to re-read every time.
    dims.forEach(d => {
      if (!active[d.k]) return;
      const isVals = [...active[d.k]].filter(([, op]) => op === 'is').map(([v]) => v);
      const together = d.multi && isVals.length > 1;
      if (together) {
        const join = modeOf(d.k) === 'all' ? 'and' : 'or';
        const names = isVals.map(v => labelOf(d, v));
        chipsEl.insertBefore(chipEl(d,
          `${escHtml(d.label)} <span class="fb-op">is</span> ` +
            names.map(escHtml).join(` <span class="fb-op">${join}</span> `),
          () => isVals.forEach(v => toggle(d.k, v, 'is')),
          `${d.label} is ${names.join(` ${join} `)}`), anchor);
      }
      active[d.k].forEach((op, v) => {
        if (op === 'is' && together) return;
        const word = op === 'not' ? 'is not' : 'is';
        // Its own operator, so removing an "is not" chip is never pressing "is".
        chipsEl.insertBefore(chipEl(d,
          `${escHtml(d.label)} <span class="fb-op">${word}</span> ${escHtml(labelOf(d, v))}`,
          () => toggle(d.k, v, op), `${d.label} ${word} ${labelOf(d, v)}`, op === 'not'), anchor);
      });
    });
  }

  // Opens the popover on one filter's values, under the chip that asked. util.js's
  // closeMenus / positionMenu / syncScrollLock are what its own [data-menu] click runs;
  // positionMenu also records the trigger and its baseline, which its scroll-close reads.
  function openAt(k, under) {
    if (typeof closeMenus === 'function') closeMenus();
    menuEl.classList.add('open');
    openKey = k;
    renderMenu();
    if (typeof positionMenu === 'function') positionMenu(menuEl, under);
    if (typeof syncScrollLock === 'function') syncScrollLock();
  }

  function homeHtml() {
    const offered = dims.filter(isOffered);
    if (!offered.length) {
      return '<div class="pop-title">Filter</div>' +
        '<div class="pop-note">Nothing on this list can be filtered yet.</div>';
    }
    return '<div class="pop-title">Add a filter</div>' +
      offered.map(d => {
        const n = selected(d.k).size;
        return `<button class="menu-item fb-dim" type="button" data-fdim="${escHtml(d.k)}">` +
          `<span class="fb-lbl">${escHtml(d.label)}</span>${n ? `<span class="fb-n">${n}</span>` : ''}` +
          `<span class="fb-more" aria-hidden="true">${icon('expand')}</span></button>`;
      }).join('') +
      (opts.note ? `<div class="pop-note">${escHtml(opts.note)}</div>` : '');
  }

  function dimHtml(d) {
    const vals = valuesOf(d);
    const back = `<button class="pop-back" type="button" data-fback>${icon('back')} All filters</button>` +
      `<div class="pop-title">${escHtml(d.label)}</div>`;
    if (!vals.length) return back + '<div class="pop-note">No values to filter by.</div>';
    const mode = d.multi ? `<div class="fb-mode"><span>${escHtml(opts.multiWord || 'Rows')} with</span><span class="tri">` +
      ['any', 'all'].map(m => `<button type="button" data-fmode="${m}" class="${modeOf(d.k) === m ? 'on-inc' : ''}" ` +
        `aria-pressed="${modeOf(d.k) === m}">${m}</button>`).join('') +
      '</span><span>of the ones picked</span></div>' : '';
    // Counted against every row the caller owns, not against what the other filters have
    // already hidden: the number says how many rows carry this value, which is the
    // question being asked while choosing one.
    return back + mode + vals.map(o => {
      const op = opOf(d.k, o.v);
      const n = tally(r => d.match(r, o.v));
      return `<div class="fb-val-row"><button class="menu-item fb-val${op ? ` on${op === 'not' ? ' neg' : ''}` : ''}" ` +
        `type="button" data-fdim="${escHtml(d.k)}" data-fval="${escHtml(o.v)}" aria-pressed="${!!op}">` +
        `<span class="fb-tick" aria-hidden="true">${op === 'is' ? icon('ok') : ''}</span>` +
        `<span class="fb-lbl">${escHtml(o.label)}</span>` +
        `<span class="fb-n">${n}</span></button>${opHtml(d.k, o.v, o.label)}</div>`;
    }).join('');
  }

  /* The is / is-not control for one value: the channel search's three-state `.tri`
     (style.css), worded rather than drawn as + and a minus sign, because a minus is not in
     the app's glyph set (DESIGN.md 4) and the words are the ones the chip then says.
     Returned to callers too, so a page that draws the same values somewhere else - the
     group page's phone sheet - draws this control rather than a second one. A click on it
     is `toggle(k, v, op)`. */
  function opHtml(k, v, label) {
    const op = opOf(k, v);
    const at = `data-fdim="${escHtml(k)}" data-fval="${escHtml(v)}"`;
    return `<span class="tri">` +
      `<button type="button" ${at} data-fop="is" class="${op === 'is' ? 'on-inc' : ''}" ` +
      `aria-pressed="${op === 'is'}" aria-label="${escHtml(`Only ${label}`)}">is</button>` +
      `<button type="button" ${at} data-fop="not" class="${op === 'not' ? 'on-exc' : ''}" ` +
      `aria-pressed="${op === 'not'}" aria-label="${escHtml(`Everything but ${label}`)}">is not</button></span>`;
  }

  function renderMenu() {
    const d = openKey ? dimByKey(openKey) : null;
    if (d && isOffered(d)) menuEl.innerHTML = dimHtml(d);
    else { openKey = null; menuEl.innerHTML = homeHtml(); }
    // The popover changes height every time it is drilled into, so it is re-clamped
    // against the viewport instead of being left at the size it opened at. positionMenu
    // owns that rule app-wide (util.js); this only re-asks for it.
    if (typeof positionMenu === 'function' && menuEl._menuTrigger) {
      positionMenu(menuEl, menuEl._menuTrigger);
    }
  }

  // The chips, the popover and the caller's own list are redrawn from one state on every
  // change, so a filter can never be on in one of the three and off in another.
  function apply() {
    prune();
    renderChips();
    renderMenu();
    renderSavedChip();
    onChange();
  }

  function render() {
    prune();
    renderChips();
    renderMenu();
    renderSavedChip();
  }

  /* ── Saved filters (opts.saved) ─────────────────────────────────────
     opts.saved = { chipEl, menuEl, list, prefUrl }: the chip that opens the saved-filter
     popover, the popover itself, the list the server rendered into the page, and the
     /api/user-prefs URL the whole list is written back to. A record is
     { name, filters: [[k, v], [k, v, 'not'], ...], is_default } - `filters` is entries()'s
     own shape, so there is one spelling of a selection, not two.

     A saved filter holds the chips only: not the page's search text, not its sort. */
  const sv = opts.saved || null;
  let savedList = [];
  let loadedName = null;   // the one last loaded or saved; what "(edited)" is relative to
  let sfName = '';         // the name box, kept out of the DOM so a redraw cannot lose it
  // Set only when a write actually failed, so the popover says so for as long as it is
  // the truth rather than for a toast's five seconds. Cleared by the next good write.
  let sfError = '';

  // User-written JSON from the server: anything not shaped like a record is skipped
  // rather than allowed to throw on a page it only decorates. At most one default.
  function sanitize(list) {
    const out = [];
    let sawDefault = false;
    (Array.isArray(list) ? list : []).forEach(r => {
      if (!r || typeof r.name !== 'string' || !r.name.trim() || !Array.isArray(r.filters)) return;
      const filters = r.filters
        .filter(p => Array.isArray(p) && (p.length === 2 || (p.length === 3 && p[2] === 'not')))
        .map(p => (p.length === 3 ? [String(p[0]), String(p[1]), 'not'] : [String(p[0]), String(p[1])]));
      const isDefault = !!r.is_default && !sawDefault;
      if (isDefault) sawDefault = true;
      out.push({ name: r.name.trim(), filters, is_default: isDefault });
    });
    return out;
  }

  // What makes two selections "the same one": the same pairs with the same is / is not,
  // in any order.
  const pairsKey = (pairs) => JSON.stringify(
    (pairs || []).map(p => JSON.stringify([String(p[0]), String(p[1]), p[2] === 'not'])).sort());
  const savedByName = (name) => savedList.find(s => s.name === name) || null;

  /* DERIVED from the chips on screen, never a flag each handler must remember to set -
     one missed call site and a changed filter reads as unedited. */
  function savedStatus() {
    const key = pairsKey(entries());
    const loaded = loadedName && savedByName(loadedName);
    // The one just loaded wins over an identical twin saved under another name.
    if (loaded && pairsKey(loaded.filters) === key) return { name: loaded.name, dirty: false };
    if (count()) {
      const match = savedList.find(s => pairsKey(s.filters) === key);
      if (match) return { name: match.name, dirty: false };
    }
    return loaded ? { name: loaded.name, dirty: true } : { name: '', dirty: false };
  }

  function renderSavedChip() {
    if (!sv || !sv.chipEl) return;
    const st = savedStatus();
    sv.chipEl.innerHTML = st.name
      ? `Saved: <span class="fb-saved-cur">${escHtml(st.name)}</span>` +
        `${st.dirty ? ' <span class="fb-saved-dirty">(edited)</span>' : ''} ${icon('dropdown')}`
      : `Saved ${icon('dropdown')}`;
  }

  function savedHtml() {
    const rows = savedList.map((s, i) => `<div class="fb-saved-row">` +
      `<button class="menu-item fb-saved-load" type="button" data-fsload="${i}">` +
      `<span class="fb-saved-nm">${escHtml(s.name)}</span>` +
      `${s.is_default ? ' <span class="badge b-auto">default</span>' : ''}</button>` +
      `<button class="btn btn-sm" type="button" data-fsdef="${i}" data-tip="${s.is_default
        ? 'Stop applying this filter when the page opens.'
        : 'Apply this filter every time the page opens.'}">${s.is_default ? 'Clear default' : 'Set default'}</button>` +
      `<button class="btn btn-sm btn-icon" type="button" data-fsdel="${i}" ` +
      `aria-label="Delete saved filter ${escHtml(s.name)}">${icon('close')}</button></div>`).join('');
    return '<div class="pop-title">Saved filters</div>' +
      (rows || '<div class="fb-saved-empty">Nothing saved yet. Add filters, then name them here.</div>') +
      '<div class="fb-saved-foot">' +
      `<input class="fb-saved-input" type="text" data-fsname value="${escHtml(sfName)}" ` +
      'placeholder="Name these filters" autocomplete="off" aria-label="Saved filter name">' +
      '<button class="btn btn-sm btn-primary" type="button" data-fssave>Save</button></div>' +
      (sfError ? `<div class="fb-saved-err">${escHtml(sfError)}</div>` : '') +
      '<div class="pop-note">Saved to the server - follows you across browsers. A saved ' +
      'filter keeps the filter chips, not the search text.</div>';
  }

  function renderSavedMenu() {
    if (!sv || !sv.menuEl) return;
    sv.menuEl.innerHTML = savedHtml();
    if (typeof positionMenu === 'function' && sv.menuEl._menuTrigger &&
        sv.menuEl.classList.contains('open')) {
      positionMenu(sv.menuEl, sv.menuEl._menuTrigger);
    }
  }

  const toast = (msg, type) => { if (typeof showToast === 'function') showToast(msg, { type }); };

  /* Every change is painted first and written second, so a failed write has to undo the
     paint too - an in-memory list claiming what the server never stored is the one
     outcome this must not leave behind. */
  function persistSaved(rollback) {
    return jsonFetch(sv.prefUrl, { method: 'POST', body: JSON.stringify({ value: savedList }) })
      .then(() => { if (sfError) { sfError = ''; renderSavedMenu(); } })
      .catch(() => {
        rollback();
        sfError = 'Could not reach the server - that change was not saved, and has been undone here too.';
        renderSavedMenu();
        renderSavedChip();
        toast(sfError, 'error');
      });
  }

  const snapshotList = () => savedList.map(s => ({ ...s, filters: s.filters.map(p => p.slice()) }));

  /* Puts a saved selection on the bar. A value no row carries any more is dropped like
     any other (DESIGN.md 3.11), but NOT quietly: a saved "Channel: FS1" that loads as
     nothing would show every row under a name that promises a filter. */
  function loadPairs(s, notify) {
    clear();
    setFrom(s.filters);
    prune();
    const kept = new Set(entries().map(p => JSON.stringify(p)));
    const dropped = s.filters.filter(p => !kept.has(JSON.stringify(p)));
    loadedName = s.name;
    if (dropped.length) {
      const what = dropped.map(([k, v, op]) => {
        const d = dimByKey(k);
        return `${d ? d.label : k} ${op === 'not' ? 'is not' : 'is'} ${d ? labelOf(d, v) : v}`;
      }).join(', ');
      toast(`Nothing on this list matches ${what} right now, so "${s.name}" was applied without it.`, 'warning');
    }
    if (notify) apply(); else render();
  }

  function saveCurrent() {
    const name = sfName.trim();
    if (!name) { toast('Give the filter a name first.', 'error'); return; }
    if (!count()) { toast('Add a filter first - there is nothing to save yet.', 'error'); return; }
    const before = snapshotList();
    const prevLoaded = loadedName;
    const existing = savedByName(name);
    // Saving over an existing name is how "(edited)" is answered, so it overwrites - and
    // the toast says which of the two happened.
    if (existing) existing.filters = entries();
    else savedList.push({ name, filters: entries(), is_default: false });
    loadedName = name;
    sfName = name;
    persistSaved(() => { savedList = before; loadedName = prevLoaded; });
    renderSavedMenu();
    renderSavedChip();
    toast(existing ? `Updated "${name}".` : `Saved "${name}".`);
  }

  if (sv) {
    savedList = sanitize(sv.list);
    const def = savedList.find(s => s.is_default);
    // Applied before the first render, from data already in the page: the page script
    // runs before first paint, so the list never shows unfiltered and then jumps. The
    // caller is not notified (it is still being constructed) - it filters once after.
    if (def) loadPairs(def, false);

    if (sv.chipEl) {
      sv.chipEl.addEventListener('click', () => {
        sfName = loadedName || '';
        renderSavedMenu();
      });
    }
    if (sv.menuEl) {
      sv.menuEl.addEventListener('click', (e) => {
        const load = e.target.closest('[data-fsload]');
        if (load) {
          // A menu-item: util.js closes the popover after this, which is right for a load.
          const s = savedList[Number(load.dataset.fsload)];
          if (s) { sfName = s.name; loadPairs(s, true); }
          return;
        }
        const defBtn = e.target.closest('[data-fsdef]');
        if (defBtn) {
          e.stopPropagation();
          const i = Number(defBtn.dataset.fsdef);
          if (!savedList[i]) return;
          const before = snapshotList();
          const turnOn = !savedList[i].is_default;
          savedList.forEach((s, j) => { s.is_default = turnOn && j === i; });
          persistSaved(() => { savedList = before; });
          renderSavedMenu();
          toast(turnOn ? `"${savedList[i].name}" will be applied when the page opens.`
            : 'The page will open unfiltered.');
          return;
        }
        const del = e.target.closest('[data-fsdel]');
        if (del) {
          e.stopPropagation();
          const i = Number(del.dataset.fsdel);
          const gone = savedList[i];
          if (!gone) return;
          const before = snapshotList();
          const prevLoaded = loadedName;
          savedList = savedList.filter((_, j) => j !== i);
          if (loadedName === gone.name) loadedName = null;
          persistSaved(() => { savedList = before; loadedName = prevLoaded; });
          renderSavedMenu();
          renderSavedChip();
          toast(`Deleted "${gone.name}".`);
          return;
        }
        if (e.target.closest('[data-fssave]')) { e.stopPropagation(); saveCurrent(); }
      });
      sv.menuEl.addEventListener('input', (e) => {
        if (e.target.closest('[data-fsname]')) sfName = e.target.value;
      });
      sv.menuEl.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && e.target.closest('[data-fsname]')) {
          e.preventDefault();
          saveCurrent();
        }
      });
    }
  }

  menuEl.addEventListener('click', (e) => {
    // Every branch stops the event here. util.js closes an open menu when a
    // `button.menu-item` inside it is clicked, which is right for an action row and
    // wrong for a filter: picking Fail and then Warn is one visit to the popover, the
    // way the checkbox list this replaced behaved.
    const back = e.target.closest('[data-fback]');
    if (back) { e.stopPropagation(); openKey = null; renderMenu(); return; }
    const md = e.target.closest('[data-fmode]');
    if (md) { e.stopPropagation(); setMode(openKey, md.dataset.fmode); apply(); return; }
    // Checked before [data-fdim] because a value row carries both. The is / is-not
    // buttons carry data-fop; the row itself does not.
    const val = e.target.closest('[data-fval]');
    if (val) {
      e.stopPropagation();
      toggle(val.dataset.fdim, val.dataset.fval, val.dataset.fop || undefined);
      apply();
      return;
    }
    const dim = e.target.closest('[data-fdim]');
    if (dim) { e.stopPropagation(); openKey = dim.dataset.fdim; renderMenu(); return; }
  });

  // Reopening the popover lands on the dimension list rather than wherever it was left.
  const trigger = chipsEl.querySelector('[data-menu]');
  if (trigger) trigger.addEventListener('click', () => { openKey = null; renderMenu(); });

  render();

  return { matches, count, entries, setFrom, clear, toggle, has, opOf, opHtml, selected, render, apply,
    modeOf, setMode, openAt };
}
