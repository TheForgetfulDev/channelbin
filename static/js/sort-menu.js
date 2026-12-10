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
