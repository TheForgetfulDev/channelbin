/* Choosing your own phone tabs (design/standard.md §5.3, §4.37, §4.38). One choice for every
   phone, kept on the server (app/nav.py::tab_choice is its reader) and drawn by base.html in
   the first paint; this file is the editor, and redraws the bar after a change. Loaded by
   base.html on every page: More's "Edit tabs" and Settings' "Phone tabs" row open it through
   [data-edit-tabs]. */
(() => {
  'use strict';

  const boot = readBootJson('tabs-boot', null);
  if (!boot) return;
  const MORE = boot.more;
  const PAGES = new Map(boot.pages.map((p) => [p.key, p]));
  let slots = boot.slots;       // the bar as drawn: page keys with More among them
  let saved = boot.slots;       // the last bar the server is known to hold
  let editor = null;
  let queue = Promise.resolve();
  let asked = 0;

  const tabsOf = (list) => list.filter((k) => k !== MORE);
  const nameOf = (key) => (key === MORE ? 'More' : PAGES.get(key).short);

  // ---------- The bar ----------
  // duplicated from templates/base.html - the server draws the bar for the first paint; this
  // draws it again after a change, and the editor's preview of it (`live` false).
  function barHtml(live) {
    const lit = slots.includes(boot.lit) ? boot.lit : MORE;
    return slots.map((key) => {
      const on = key === lit ? ' active' : '';
      const name = nameOf(key);
      const inner = `<span class="tb-i">${icon(key === MORE ? 'menu' : PAGES.get(key).icon)}</span>`
        + `<span class="tb-t" style="--n:${longestWord(name)}">${escHtml(name)}</span>`;
      if (!live) return `<span class="tab-btn${on}">${inner}</span>`;
      if (key === MORE) return `<button type="button" class="tab-btn tab-more${on}" aria-haspopup="dialog">${inner}</button>`;
      return `<a class="tab-btn${on}" href="${escHtml(PAGES.get(key).href)}" data-bar-tab="${escHtml(key)}">${inner}</a>`;
    }).join('');
  }

  function draw() {
    document.querySelectorAll('nav.tabbar').forEach((bar) => { bar.innerHTML = barHtml(true); });
    document.querySelectorAll('[data-tabs-now]').forEach((el) => { el.textContent = slots.map(nameOf).join(', '); });
    if (editor) drawEditor();
  }

  // ---------- Saving ----------
  // One save at a time, in the order asked, so an earlier choice can never land on top of a
  // later one. A failed save with nothing newer waiting puts the bar back to what is kept.
  function keep(next, value) {
    slots = next;
    draw();
    const mine = ++asked;
    queue = queue
      .then(() => jsonFetch(`/api/user-prefs/${boot.pref}`, { method: 'POST', body: JSON.stringify({ value }) }))
      .then(() => { saved = next; })
      .catch((err) => {
        showToast(`Could not keep your tabs: ${err.message}`, { type: 'error' });
        if (mine === asked) { slots = saved; draw(); }
      });
  }
  const choose = (next) => keep(next, { tabs: tabsOf(next), more: next.indexOf(MORE) });
  // Nothing saved is the default, so a later change to the default reaches this person.
  const reset = () => keep(boot.default.slice(), null);

  function move(key, by) {
    const next = slots.slice();
    const i = next.indexOf(key);
    const j = i + by;
    if (i < 0 || j < 0 || j >= next.length) return;
    [next[i], next[j]] = [next[j], next[i]];
    choose(next);
  }
  function takeOff(key) {
    if (tabsOf(slots).length < 2) return;
    choose(slots.filter((k) => k !== key));
  }
  // A new tab goes on the end, before More while More is the last one.
  function add(key) {
    if (tabsOf(slots).length >= boot.limit || slots.includes(key)) return;
    const next = slots.slice();
    next.splice(next[next.length - 1] === MORE ? next.length - 1 : next.length, 0, key);
    choose(next);
  }

  // ---------- Choose your tabs ----------
  function editorHtml() {
    const chosen = tabsOf(slots);
    const full = chosen.length >= boot.limit;
    const rows = slots.map((key, i) => {
      const page = key === MORE ? { label: 'More', icon: 'menu' } : PAGES.get(key);
      let sub = '';
      if (key === MORE) sub = 'Everything else. Always on the bar.';
      else if (page.short !== page.label) sub = `On the bar: ${page.short}`;
      const arrow = (by, glyph, word) => `<button type="button" class="btn btn-sm btn-icon" data-tab-move="${escHtml(key)}" data-by="${by}"`
        + ` aria-label="Move ${escHtml(page.label)} ${word}"${(by < 0 ? i === 0 : i === slots.length - 1) ? ' disabled' : ''}>${icon(glyph)}</button>`;
      const off = key === MORE ? '<span class="tab-row-gap"></span>'
        : `<button type="button" class="btn btn-sm btn-icon" data-tab-off="${escHtml(key)}" aria-label="Take ${escHtml(page.label)} off the bar"`
          + `${chosen.length < 2 ? ' disabled' : ''}>${icon('close')}</button>`;
      return `<div class="band-row tab-row" data-slot="${escHtml(key)}"><div class="row-lead">${icon(page.icon)}</div>`
        + `<div class="row-main"><div class="row-name">${escHtml(page.label)}</div>${sub ? `<div class="row-sub">${escHtml(sub)}</div>` : ''}</div>`
        + `<div class="row-acts">${arrow(-1, 'move-up', 'up')}${arrow(1, 'move-down', 'down')}${off}</div></div>`;
    }).join('');
    const groups = [...new Set(boot.pages.map((p) => p.group))];
    const others = groups.map((group) => {
      const pages = boot.pages.filter((p) => p.group === group && !chosen.includes(p.key));
      if (!pages.length) return '';
      return `<h3 class="tabs-head">${escHtml(group)}</h3><div class="tab-adds">${pages.map((p) => `<button type="button" class="btn tab-add"`
        + ` data-tab-add="${escHtml(p.key)}"${full ? ' disabled' : ''}>${icon(p.icon)}<span>${escHtml(p.label)}</span>${icon('add')}</button>`).join('')}</div>`;
    }).join('');
    let note = full ? 'The bar is full. Take one off to add another.' : `Room for ${boot.limit - chosen.length} more.`;
    if (chosen.length < 2) note = `At least one tab stays beside More. ${note}`;
    return `<div class="tabs-preview">${barHtml(false)}</div>`
      + `<h3 class="tabs-head">On your bar</h3><div class="card band-list tabs-on">${rows}</div>`
      + `<p class="tabs-room">${note}</p>${others}`;
  }

  // The body is rebuilt on every change, so the focus is handed on to what the pressed button
  // became: an arrow to itself, or to the other one once its row has reached an end; take off
  // to the page's add button, and add to its take off.
  function successor(body, d) {
    if (d.tabMove) {
      const arrows = [...body.querySelectorAll(`[data-tab-move="${d.tabMove}"]`)];
      return arrows.find((b) => b.dataset.by === d.by && !b.disabled) || arrows.find((b) => !b.disabled);
    }
    if (d.tabOff) return body.querySelector(`[data-tab-add="${d.tabOff}"]`);
    if (d.tabAdd) return body.querySelector(`[data-tab-off="${d.tabAdd}"]`);
    return null;
  }
  function drawEditor() {
    const body = editor.querySelector('.modal-body');
    const held = body.contains(document.activeElement) ? { ...document.activeElement.dataset } : null;
    body.innerHTML = editorHtml();
    const next = held && successor(body, held);
    // Never scrolled to: on a phone the list would jump under the finger.
    if (next) next.focus({ preventScroll: true });
  }

  function openEditor() {
    if (editor) return;
    editor = buildModal({
      title: 'Choose your tabs',
      footer: [{ label: 'Reset to default', onClick: () => { reset(); return false; } },
        { label: 'Done', class: 'btn btn-primary' }],
      onClose: () => { editor = null; },
    });
    editor.querySelector('.modal-body').addEventListener('click', (e) => {
      const btn = e.target.closest('button');
      if (!btn || btn.disabled) return;
      const d = btn.dataset;
      if (d.tabMove) move(d.tabMove, Number(d.by));
      else if (d.tabOff) takeOff(d.tabOff);
      else if (d.tabAdd) add(d.tabAdd);
    });
    drawEditor();
  }

  document.addEventListener('click', (e) => {
    const opener = e.target.closest('[data-edit-tabs]');
    if (!opener) return;
    e.preventDefault();
    const sheet = opener.closest('.modal');
    if (sheet && sheet.closeModal) sheet.closeModal();
    openEditor();
  });
})();
