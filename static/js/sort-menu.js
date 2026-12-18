/* Sort (design/standard.md 4.15): a button naming the order in use ("Date, newest first"),
   and a menu listing each key. Picking the key in use again reverses it; picking another
   starts it its own way round. Every sortable list uses it, a desktop as well as a phone,
   and a table's headers are a second way in through set(). First built by Recordings
   (dev/changelog/1966).

   createSortMenu({
     btnEl,         // the [data-menu] button; its words are rewritten on every change
     menuEl,        // its .menu, filled here
     keys,          // [{k, label, start, up, down}]: start is 1 or -1, the way it starts;
                    //   up and down are the words for each way ("A to Z", "Z to A").
                    //   {k, label, fixed: true} is a key with no direction: Manual
     state,         // {k, dir}, the order to start in
     onChange,      // called with {k, dir} after every change
     beforeChange,  // optional (next, was) -> boolean or a Promise of one; false keeps the order
   }) -> { get(), set(k), words() }

   Manual (a list a person puts in their own order, first built by the IPTV output's categories,
   dev/changelog/1980) is a `fixed` key: picking it again changes nothing, and moving a row by hand
   is the list's to switch it to, since that is a change of the list itself. Leaving it for a
   key asks first through beforeChange, since the hand-made order is lost. */
function createSortMenu(opts) {
  const { btnEl, menuEl, keys } = opts;
  const onChange = opts.onChange || (() => {});
  const keyOf = (k) => keys.find((x) => x.k === k);
  const first = keys[0];
  const state = { ...(opts.state || { k: first.k, dir: first.fixed ? 1 : first.start }) };

  const words = () => {
    const key = keyOf(state.k);
    if (key.fixed) return key.label;
    return `${key.label}, ${state.dir > 0 ? key.up : key.down}`;
  };
  const mark = (key, dir) => icon(key.fixed ? 'drag' : (dir > 0 ? 'sort-asc' : 'sort-desc'));

  function render() {
    if (btnEl) {
      btnEl.innerHTML = `${mark(keyOf(state.k), state.dir)} ${escHtml(words())} ${icon('dropdown')}`;
      btnEl.setAttribute('aria-label', `Sort: ${words()}`);
    }
    if (!menuEl) return;
    const reverses = keys.some((key) => !key.fixed);
    menuEl.innerHTML = '<div class="pop-title">Sort by</div>' + keys.map((key) => {
      const on = key.k === state.k;
      const dir = on ? state.dir : key.start;
      const way = on && !key.fixed ? `<span class="sort-dir">${escHtml(dir > 0 ? key.up : key.down)}</span>` : '';
      return `<button type="button" class="menu-item sort-key${on ? ' on' : ''}" data-sort-key="${escHtml(key.k)}"`
        + ` role="menuitemradio" aria-checked="${on}">${mark(key, dir)}<span>${escHtml(key.label)}</span>${way}</button>`;
    }).join('') + (reverses ? '<div class="pop-note">Pick the one in use again to reverse it.</div>' : '');
  }

  function apply(next) {
    Object.assign(state, next);
    render();
    onChange({ ...state });
  }

  // Synchronous unless the list asks first, so a table heading's set() has changed the order
  // by the time it returns.
  function set(k) {
    const key = keyOf(k);
    if (!key || (key.fixed && state.k === k)) return undefined;
    const next = state.k === k ? { k, dir: -state.dir } : { k, dir: key.fixed ? 1 : key.start };
    if (!opts.beforeChange) { apply(next); return undefined; }
    return Promise.resolve(opts.beforeChange({ ...next }, { ...state })).then((ok) => { if (ok) apply(next); });
  }

  if (menuEl) {
    menuEl.addEventListener('click', (e) => {
      const b = e.target.closest('[data-sort-key]');
      if (b) set(b.dataset.sortKey);
    });
  }
  render();
  return { get: () => ({ ...state }), set, words };
}

/* A table the template drew whose headings sort it (design/standard.md 4.11): the rows are put
   in order where they are, an arrow beside the heading in use says which way, and the Sort
   button drives the same order where a phone's cards have no headings. First written for the
   account stats (dev/changelog/1029), shared once the recording's Segments needed it
   (dev/changelog/2095).

   createTableSort({
     table,          // the <table>; a sortable heading is th[data-sort="<key>"] holding a .arr
     btnEl, menuEl,  // the Sort button and its .menu, as createSortMenu takes them
     keys, state,    // as createSortMenu takes them
     value,          // (tr, k) -> a number, a string or null; null sorts last either way.
                     //   Default: the row's data-<k>, a number when it reads as one.
     onChange,       // told of each new order
   }) -> createSortMenu's { get(), set(k), words() }

   The rows that move are tbody's tr[data-order], which is the order the server drew them in
   and breaks a tie; any other row (a total) stays after them. A table swapped in from the server
   is a new table: call this again on it with the order get() last gave. */
function createTableSort(o) {
  const value = o.value || ((tr, k) => {
    const raw = tr.dataset[k];
    if (raw === undefined || raw === '') return null;
    const n = Number(raw);
    return Number.isNaN(n) ? raw : n;
  });
  function apply({ k, dir }) {
    const body = o.table.tBodies[0];
    if (!body) return;
    const rows = Array.from(body.querySelectorAll(':scope > tr[data-order]'));
    const rest = Array.from(body.children).find((tr) => !tr.matches('tr[data-order]')) || null;
    const order = (tr) => Number(tr.dataset.order);
    rows.sort((x, y) => {
      const a = value(x, k);
      const b = value(y, k);
      if (a === null && b === null) return order(x) - order(y);
      if (a === null) return 1;
      if (b === null) return -1;
      if (a !== b) return (a < b ? -1 : 1) * dir;
      return order(x) - order(y);
    });
    rows.forEach((tr) => body.insertBefore(tr, rest));
    o.table.querySelectorAll('th[data-sort]').forEach((th) => {
      const on = th.dataset.sort === k;
      th.classList.toggle('sorted', on);
      th.setAttribute('aria-sort', on ? (dir < 0 ? 'descending' : 'ascending') : 'none');
      const arr = th.querySelector('.arr');
      if (arr) arr.innerHTML = on ? ` ${icon(dir < 0 ? 'sort-desc' : 'sort-asc')}` : '';
    });
  }
  const sorter = createSortMenu({
    btnEl: o.btnEl,
    menuEl: o.menuEl,
    keys: o.keys,
    state: o.state,
    onChange: (st) => {
      closeMenus();
      apply(st);
      if (o.onChange) o.onChange(st);
    },
  });
  apply(sorter.get());
  o.table.addEventListener('click', (e) => {
    const th = e.target.closest('th[data-sort]');
    if (th) sorter.set(th.dataset.sort);
  });
  return sorter;
}
