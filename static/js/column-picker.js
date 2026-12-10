/* The Columns popover of a table a script draws (DESIGN.md 3.11): one checkbox per column that
   turns it on or off, and a grip that drags it into another place, kept per user on the server
   through /api/user-prefs so it follows the person across browsers - never localStorage.

   Written for the IPTV output's category page (dev/changelog/1867), from the group page's own
   (static/js/group-detail.js), which this is meant to replace there and on the channel search
   and recordings pages too.

   createColumnPicker({
     menuEl,          // the popover's .menu; its .pop-note stays last, the rows go before it
     columns,         // every pickable column key, in the page's own order
     labels,          // {key: label}
     off,             // the keys off until the person turns them on
     stored,          // the saved {order, hidden}, or null
     prefKey,         // the /api/user-prefs key it saves under
     onChange,        // called after every change, to redraw the table
   }) -> { isOn(key), shown(), order(), set(key, on) }

   A column added after a person saved a layout takes the page's own default, never "on": a
   saved `hidden` list says nothing about a key that did not exist when it was written
   (dev/docs/BUGS.md 2026-09-09, dev/changelog/898). */
function createColumnPicker(opts) {
  const { menuEl, columns, labels } = opts;
  const off = opts.off || [];
  const onChange = opts.onChange || (() => {});
  const stored = opts.stored;
  const state = (stored && Array.isArray(stored.order))
    ? { order: stored.order.slice(), hidden: (stored.hidden || []).slice() }
    : { order: columns.slice(), hidden: columns.filter((k) => off.includes(k)) };
  columns.forEach((k) => {
    if (state.order.includes(k)) return;
    state.order.push(k);
    if (off.includes(k) && !state.hidden.includes(k)) state.hidden.push(k);
  });
  state.order = state.order.filter((k) => columns.includes(k));

  const isOn = (k) => !state.hidden.includes(k);

  function save() {
    jsonFetch(`/api/user-prefs/${opts.prefKey}`, {
      method: 'POST', body: JSON.stringify({ value: state }),
    }).catch(() => showToast('Could not save the column setup.', { type: 'error' }));
  }

  function render() {
    if (!menuEl) return;
    menuEl.querySelectorAll('.col-item').forEach((el) => el.remove());
    const note = menuEl.querySelector('.pop-note');
    state.order.forEach((key) => {
      const item = document.createElement('label');
      item.className = 'col-item';
      item.draggable = true;
      item.dataset.key = key;
      item.innerHTML = `<span class="grip">${icon('drag')}</span>`
        + `<input type="checkbox" ${isOn(key) ? 'checked' : ''}> ${escHtml(labels[key])}`;
      item.querySelector('input').addEventListener('change', (e) => {
        if (e.target.checked) state.hidden = state.hidden.filter((x) => x !== key);
        else if (!state.hidden.includes(key)) state.hidden.push(key);
        save();
        onChange();
      });
      item.addEventListener('dragstart', (e) => e.dataTransfer.setData('text/plain', key));
      item.addEventListener('dragover', (e) => e.preventDefault());
      item.addEventListener('drop', (e) => {
        e.preventDefault();
        const from = e.dataTransfer.getData('text/plain');
        if (!from || from === key) return;
        const order = state.order.filter((k) => k !== from);
        order.splice(order.indexOf(key), 0, from);
        state.order = order;
        save();
        render();
        onChange();
      });
      menuEl.insertBefore(item, note);
    });
  }

  // A column turned on or off from somewhere else on the page (a phone's Fields menu, a banner
  // that shows the column it is about): the same state, saved and redrawn here.
  function set(key, on) {
    if (on) state.hidden = state.hidden.filter((x) => x !== key);
    else if (!state.hidden.includes(key)) state.hidden.push(key);
    save();
    render();
  }

  render();
  return { isOn, shown: () => state.order.filter(isOn), order: () => state.order.slice(), set };
}
