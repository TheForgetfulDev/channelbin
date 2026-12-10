/* Sort (design/standard.md 4.15): a button naming the order in use ("Date, newest first"),
   and a menu listing each key. Picking the key in use again reverses it; picking another
   starts it its own way round. Every sortable list uses it, a desktop as well as a phone,
   and a table's headers are a second way in through set(). First built by Recordings
   (dev/changelog/1966).

   createSortMenu({
     btnEl,      // the [data-menu] button; its words are rewritten on every change
     menuEl,     // its .menu, filled here
     keys,       // [{k, label, start, up, down}]: start is 1 or -1, the way it starts;
                 //   up and down are the words for each way ("A to Z", "Z to A")
     state,      // {k, dir}, the order to start in
     onChange,   // called with {k, dir} after every change
   }) -> { get(), set(k), words() }

   A list a person can put in their own order also needs Manual (4.15); it is added here
   by the first such list, not imitated by it. */
function createSortMenu(opts) {
  const { btnEl, menuEl, keys } = opts;
  const onChange = opts.onChange || (() => {});
  const keyOf = (k) => keys.find((x) => x.k === k);
  const state = { ...(opts.state || { k: keys[0].k, dir: keys[0].start }) };

  const words = () => {
    const key = keyOf(state.k);
    return `${key.label}, ${state.dir > 0 ? key.up : key.down}`;
  };

  function render() {
    if (btnEl) {
      btnEl.innerHTML = `${icon(state.dir > 0 ? 'sort-asc' : 'sort-desc')} ${escHtml(words())} ${icon('dropdown')}`;
      btnEl.setAttribute('aria-label', `Sort: ${words()}`);
    }
    if (!menuEl) return;
    menuEl.innerHTML = '<div class="pop-title">Sort by</div>' + keys.map((key) => {
      const on = key.k === state.k;
      const dir = on ? state.dir : key.start;
      return `<button type="button" class="menu-item sort-key${on ? ' on' : ''}" data-sort-key="${escHtml(key.k)}"`
        + ` role="menuitemradio" aria-checked="${on}">${icon(dir > 0 ? 'sort-asc' : 'sort-desc')}`
        + `<span>${escHtml(key.label)}</span>${on ? `<span class="sort-dir">${escHtml(dir > 0 ? key.up : key.down)}</span>` : ''}</button>`;
    }).join('') + '<div class="pop-note">Pick the one in use again to reverse it.</div>';
  }

  function set(k) {
    const key = keyOf(k);
    if (!key) return;
    if (state.k === k) state.dir = -state.dir;
    else { state.k = k; state.dir = key.start; }
    render();
    onChange({ ...state });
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
