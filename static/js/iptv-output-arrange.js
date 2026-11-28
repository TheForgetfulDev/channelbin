/* The Arrange page for the IPTV output (templates/iptv_output_arrange.html, mockup 67,
   dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1800).

   A name or a move is saved by a POST and the page's regions are swapped for the server's
   fresh render (swapFromServer), so the template stays the one renderer. What a swap would
   lose is held here and put back after it: which categories are open, the search and the chip.
   Clicks are delegated, since a swap rebuilds the nodes.

   "Arranging for" picks Everyone or one login (16.6, dev/changelog/1804). The login is in the
   address (?login=<id>), so a reload and every swap keep it, and #oa-list carries its id, which
   every write sends as `login`. */
(() => {
  const REGIONS = ['#oa-bar', '#oa-chips', '#oa-list'];
  const view = { q: '', show: 'all', open: new Set() };
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const norm = (s) => String(s || '').trim().replace(/\s+/g, ' ').toLowerCase();
  const post = (url, body) => jsonFetch(url, { method: 'POST', body: JSON.stringify(body) });
  const fail = (err) => showToast(err.message || 'That did not work.', { type: 'error' });
  const nameMax = () => Number(($('#oa-list') || {}).dataset?.nameMax) || 100;
  // The login being arranged: its id (null for Everyone) and its name.
  const loginId = () => Number(($('#oa-list') || {}).dataset?.login) || null;
  const loginName = () => ($('#oa-list') || {}).dataset?.loginName || '';
  const onlyFor = () => (loginId() ? ` Kept for ${loginName()} only.` : '');
  const postFor = (url, body) => post(url, loginId() ? { ...body, login: loginId() } : body);

  /* ---- Held state, re-applied after every swap ------------------------------------------- */
  function apply() {
    const chips = $$('#oa-chips .chip');
    // A chip the swapped-in bar no longer has ("Differs for" after picking Everyone) is All.
    if (chips.length && !chips.some((c) => c.dataset.show === view.show)) view.show = 'all';
    const q = norm(view.q);
    const filtering = !!q || view.show !== 'all';
    let shownCats = 0;
    $$('#oa-list .oa-cat').forEach((card) => {
      const catHit = !!q && view.show === 'all' && card.dataset.hay.includes(q);
      const catChip = ((view.show === 'renamed' && card.dataset.renamed === '1')
        || (view.show === 'auto' && card.dataset.auto === '1')
        || (view.show === 'differs' && card.dataset.differs === '1')) && (!q || card.dataset.hay.includes(q));
      let rows = 0;
      $$('tr[data-item]', card).forEach((tr) => {
        const chipOk = view.show === 'all' || (view.show === 'renamed' && tr.dataset.renamed === '1')
          || (view.show === 'auto' && tr.dataset.auto === '1')
          || (view.show === 'differs' && tr.dataset.differs === '1')
          || (view.show === 'off' && tr.dataset.state === 'off');
        const ok = (catHit || catChip) || (chipOk && (!q || tr.dataset.hay.includes(q)));
        tr.hidden = filtering && !ok;
        if (!tr.hidden) rows++;
      });
      const shown = !filtering || rows > 0 || catHit || catChip;
      card.hidden = !shown;
      if (shown) shownCats++;
      const open = filtering ? shown : view.open.has(card.dataset.cat);
      card.classList.toggle('open', open);
      const tog = $('.oa-tog', card);
      if (tog) tog.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    const none = $('#oa-none');
    if (none) none.hidden = shownCats > 0;
    chips.forEach((c) => c.classList.toggle('active', c.dataset.show === view.show));
    const fold = $('[data-act="fold"]');
    if (fold) fold.textContent = view.open.size ? 'Close all' : 'Open all';
  }

  async function refresh() {
    try {
      await swapFromServer(REGIONS);
    } catch (err) {
      showToast('Saved. Reload the page to see it.', { type: 'info' });
      return;
    }
    apply();
  }

  /* ---- Renaming ---------------------------------------------------------------------------- */
  // The toast after a name was saved or cleared, for Everyone or for the login being arranged.
  function namedToast(done, isCat, made) {
    if (loginId()) {
      return done.renamed ? `Sent to ${loginName()}'s player as ${done.name}.${onlyFor()}`
        : `${loginName()} gets Everyone's name for it again, ${done.name}.`;
    }
    return done.renamed || made ? `Players are sent it as ${done.name}.`
      : `Players are sent its ${isCat ? 'name as it arrives' : 'real name'} again, ${done.name}.`;
  }

  // `what` is 'item' or 'cat'. The dialog's "back" button clears the owner's name: for Everyone
  // back to the real one, for a login back to Everyone's.
  function askName(what, el) {
    const isCat = what === 'cat';
    const lg = loginId();
    const id = isCat ? el.dataset.cat : el.dataset.item;
    const current = el.dataset.name;
    const real = isCat ? el.dataset.source : el.dataset.real;
    const made = isCat && el.dataset.made === '1';
    const renamed = el.dataset.renamed === '1';
    const url = `/api/iptv-output/arrange/${isCat ? 'categories' : 'items'}/${id}/name`;
    const lead = lg
      ? `The name ${escHtml(loginName())}'s IPTV player shows for ${isCat ? 'this category' : 'it'}. Everyone else keeps "${escHtml(el.dataset.everyone)}".`
      : (isCat ? 'The name every IPTV player shows for this category.'
        : "The name every IPTV player shows for it. ChannelBin's own pages keep the real name.");
    const body = `<p class="card-note">${lead}</p>
${real ? `<p class="card-note">${isCat ? 'It arrives as' : 'In ChannelBin'}: <strong>${escHtml(real)}</strong></p>` : ''}
<input class="form-control" id="oa-name-in" maxlength="${nameMax()}" value="${escHtml(current)}" aria-label="${isCat ? 'Category name' : 'Name'} on the IPTV output">`;
    const save = async (close, name) => {
      try {
        const done = await postFor(url, { name });
        close();
        showToast(namedToast(done, isCat, made));
        await refresh();
      } catch (err) {
        fail(err);
      }
    };
    const footer = [];
    if (lg ? el.dataset.ownName === '1' : renamed && !made) {
      footer.push({ label: lg ? "Use Everyone's name" : (isCat ? 'Use the name it arrives with' : 'Use the real name'), class: 'btn',
        onClick: (close) => { save(close, null); return false; } });
    }
    footer.push({ label: 'Cancel', class: 'btn' });
    footer.push({ label: 'Save', class: 'btn btn-primary', onClick: (close) => {
      const value = modal.querySelector('#oa-name-in').value.trim();
      if (!value) { fail({ message: 'Type a name.' }); return false; }
      save(close, value);
      return false;
    } });
    const modal = buildModal({ title: `Rename ${current}`, body, footer });
    const input = modal.querySelector('#oa-name-in');
    input.select();
    input.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      modal.querySelector('.modal-foot .btn-primary').click();
    });
  }

  async function clearName(what, el) {
    const isCat = what === 'cat';
    const id = isCat ? el.dataset.cat : el.dataset.item;
    try {
      const done = await postFor(`/api/iptv-output/arrange/${isCat ? 'categories' : 'items'}/${id}/name`, { name: null });
      showToast(namedToast(done, isCat, false));
      await refresh();
    } catch (err) {
      fail(err);
    }
  }

  /* ---- Moving ------------------------------------------------------------------------------ */
  const filtering = () => !!norm(view.q) || view.show !== 'all';
  const recordedCats = () => $$('#oa-list .oa-cat').filter((c) => c.dataset.recorded === '1');
  const catLabel = (card) => card.dataset.name;
  const itemRows = (card) => $$('tr[data-item]', card).filter((tr) => tr.dataset.item !== '0');

  // POST, then the toast (`said`, or a function of the answer) and the swap. False on a refusal,
  // whose words are the toast, so a dialog can stay open to fix it.
  async function saved(url, body, said) {
    try {
      const done = await postFor(url, body);
      if (said) showToast(typeof said === 'function' ? said(done) : said);
      await refresh();
      return true;
    } catch (err) {
      fail(err);
      return false;
    }
  }

  // `where` is { place: 'top' | 'bottom' } or { place: 'after', after: id }.
  const moveCatTo = (card, where) => saved(`/api/iptv-output/arrange/categories/${card.dataset.cat}/move`, where);

  // One press of an arrow moves past the next category a player is actually sent, stepping over
  // any in between that are not (empty, or with nothing on the output), so a press always
  // changes what the player shows. With none sent that way it moves one place.
  function stepCat(card, dir) {
    if (filtering()) {
      showToast('Clear the search and the filter to move things: an arrow steps past what they hide.', { type: 'info' });
      return null;
    }
    const list = recordedCats();
    const i = list.indexOf(card);
    let j = i + dir;
    for (let k = i + dir; k >= 0 && k < list.length; k += dir) {
      if (Number(list[k].dataset.sent) > 0) { j = k; break; }
    }
    if (j < 0 || j >= list.length || j === i) return null;
    if (dir > 0) return moveCatTo(card, { place: 'after', after: Number(list[j].dataset.cat) });
    return moveCatTo(card, j === 0 ? { place: 'top' } : { place: 'after', after: Number(list[j - 1].dataset.cat) });
  }

  // A channel's arrows inside its category, the same way: past the next channel a player is
  // sent, stepping over any that are off the output or not listed now (dev/changelog/1803).
  const moveItemTo = (tr, where) => saved(`/api/iptv-output/arrange/items/${tr.dataset.item}/move`,
    { category: Number(tr.closest('.oa-cat').dataset.cat), ...where });

  function stepItem(tr, dir) {
    if (filtering()) {
      showToast('Clear the search and the filter to move things: an arrow steps past what they hide.', { type: 'info' });
      return null;
    }
    const list = itemRows(tr.closest('.oa-cat'));
    const i = list.indexOf(tr);
    let j = i + dir;
    for (let k = i + dir; k >= 0 && k < list.length; k += dir) {
      if (list[k].dataset.state === 'sent') { j = k; break; }
    }
    if (j < 0 || j >= list.length || j === i) return null;
    if (dir > 0) return moveItemTo(tr, { place: 'after', after: Number(list[j].dataset.item) });
    return moveItemTo(tr, j === 0 ? { place: 'top' } : { place: 'after', after: Number(list[j - 1].dataset.item) });
  }

  // The "Where in it" choices for a category's card: first, last, or after each item in it.
  function placeOptions(card, exceptId) {
    const rows = card ? itemRows(card).filter((tr) => tr.dataset.item !== exceptId) : [];
    return ['<option value="bottom">At the bottom</option>', '<option value="top">At the top</option>']
      .concat(rows.map((tr) => `<option value="after:${tr.dataset.item}">After ${escHtml(tr.dataset.name)}</option>`)).join('');
  }
  const whereOf = (value) => (value.startsWith('after:')
    ? { place: 'after', after: Number(value.slice(6)) } : { place: value });

  function askMove(tr) {
    const id = tr.dataset.item;
    const here = tr.closest('.oa-cat');
    const cats = recordedCats().map((c) => `<option value="${c.dataset.cat}"${c === here ? ' selected' : ''}>${escHtml(catLabel(c))}</option>`).join('');
    const body = `<p class="card-note">${loginId() ? `Where ${escHtml(loginName())}'s IPTV player lists it. Everyone else is unchanged.`
    : 'Where every IPTV player lists it.'}</p>
<p class="card-note"><label for="oa-move-cat">Category</label></p>
<select class="form-control" id="oa-move-cat">${cats}</select>
<p class="card-note"><label for="oa-move-at">Where in it</label></p>
<select class="form-control" id="oa-move-at">${placeOptions(here, id)}</select>`;
    const modal = buildModal({ title: `Move ${tr.dataset.name}`, body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Move', class: 'btn btn-primary', onClick: (close) => {
        const cid = Number(modal.querySelector('#oa-move-cat').value);
        const where = whereOf(modal.querySelector('#oa-move-at').value);
        saved(`/api/iptv-output/arrange/items/${id}/move`, { category: cid, ...where },
          (done) => `${tr.dataset.name} is in ${done.category}.${onlyFor()}`).then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
    modal.querySelector('#oa-move-cat').addEventListener('change', (e) => {
      const card = $(`#oa-list .oa-cat[data-cat="${e.target.value}"]`);
      modal.querySelector('#oa-move-at').innerHTML = placeOptions(card, id);
    });
  }

  function askNewCat() {
    const cats = recordedCats().map((c) => `<option value="after:${c.dataset.cat}">After ${escHtml(catLabel(c))}</option>`).join('');
    const forLogin = loginId() ? ` It is made for everyone; put channels in it while arranging for ${escHtml(loginName())} and only ${escHtml(loginName())} is sent it.` : '';
    const body = `<p class="card-note">A category of your own. It holds what you move into it, and an IPTV player is sent it once something in it is on the output.${forLogin}</p>
<input class="form-control" id="oa-new-name" maxlength="${nameMax()}" placeholder="Name" aria-label="Category name">
<p class="card-note"><label for="oa-new-at">Where in the list</label></p>
<select class="form-control" id="oa-new-at"><option value="top">At the top</option><option value="bottom">At the bottom</option>${cats}</select>`;
    const modal = buildModal({ title: 'New category', body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Make it', class: 'btn btn-primary', onClick: (close) => {
        const name = modal.querySelector('#oa-new-name').value.trim();
        if (!name) { fail({ message: 'Type a name.' }); return false; }
        saved('/api/iptv-output/arrange/categories', { name, ...whereOf(modal.querySelector('#oa-new-at').value) },
          (done) => `${done.name} was made. Move channels into it with Move to... in a channel's menu.`)
          .then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
    modal.querySelector('#oa-new-name').focus();
  }

  function askDeleteCat(card) {
    const held = Number(card.dataset.held) || 0;
    const loginHeld = Number(card.dataset.loginHeld) || 0;
    const others = recordedCats().filter((c) => c !== card)
      .map((c) => `<option value="${c.dataset.cat}">${escHtml(catLabel(c))}</option>`).join('');
    const one = held === 1;
    const body = `<p>${held
      ? `${escHtml(catLabel(card))} has ${held} channel${one ? '' : 's'} in it. Where should ${one ? 'it' : 'they'} go?`
      : `${escHtml(catLabel(card))} has nothing in it.`}</p>
${held ? `<select class="form-control" id="oa-del-to" aria-label="Where what is in it goes"><option value="home">Back to the category each one arrived in</option>${others}</select>` : ''}
${loginHeld ? `<p class="card-note">${loginHeld} channel${loginHeld === 1 ? '' : 's'} moved here for a login go${loginHeld === 1 ? 'es' : ''} back to where everyone else has ${loginHeld === 1 ? 'it' : 'them'}.</p>` : ''}
<p class="card-note">An IPTV player that had this category stops showing it the next time it refreshes its channel list.</p>`;
    const modal = buildModal({ title: `Delete ${catLabel(card)}`, body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Delete', class: 'btn btn-danger', onClick: (close) => {
        const sel = modal.querySelector('#oa-del-to');
        const to = !sel || sel.value === 'home' ? 'home' : Number(sel.value);
        saved(`/api/iptv-output/arrange/categories/${card.dataset.cat}/delete`, { to },
          `${catLabel(card)} was deleted.`).then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
  }

  async function forgetCat(card) {
    const yes = await confirmModal({
      title: `Forget ${card.dataset.source}`,
      message: `ChannelBin stops keeping a place for "${card.dataset.source}". If it arrives again later it comes back as a new category at the end of the list.`,
      confirmLabel: 'Forget',
      danger: true,
    });
    if (!yes) return;
    await saved(`/api/iptv-output/arrange/categories/${card.dataset.cat}/forget`, {}, `"${card.dataset.source}" was forgotten.`);
  }

  // Put one of the login's differences back to Everyone's (output_arrangement.BACKS).
  const putBack = (what, id, said) => saved(`/api/iptv-output/arrange/logins/${loginId()}/back`, { what, id }, said);

  async function backAll() {
    const yes = await confirmModal({
      title: `Put everything back for ${loginName()}`,
      message: `${loginName()} follows Everyone again: every name, category and order kept for ${loginName()} only goes.`,
      confirmLabel: 'Put everything back',
      danger: true,
    });
    if (!yes) return;
    await putBack('all', null, `${loginName()} follows Everyone again.`);
  }

  // A menu item kept for Everyone, shown disabled while arranging for a login: says why.
  const blocked = (t) => {
    if (t.getAttribute('aria-disabled') !== 'true') return false;
    showToast(t.dataset.why, { type: 'info' });
    return true;
  };

  async function pickLogin(value) {
    const url = new URL(location.href);
    if (value) url.searchParams.set('login', value); else url.searchParams.delete('login');
    history.replaceState(null, '', url);
    await refresh();
  }

  /* ---- Events ------------------------------------------------------------------------------ */
  const ACTS = {
    toggle: (t) => {
      const id = t.closest('.oa-cat').dataset.cat;
      if (view.open.has(id)) view.open.delete(id); else view.open.add(id);
    },
    fold: () => {
      if (view.open.size) view.open.clear();
      else $$('#oa-list .oa-cat').forEach((c) => view.open.add(c.dataset.cat));
    },
    show: (t) => { view.show = t.dataset.show; },
    'cat-rename': (t) => askName('cat', t.closest('.oa-cat')),
    'cat-clear': (t) => clearName('cat', t.closest('.oa-cat')),
    'item-rename': (t) => {
      if (t.getAttribute('aria-disabled') === 'true') { showToast(t.dataset.why, { type: 'info' }); return; }
      askName('item', t.closest('tr'));
    },
    'item-clear': (t) => clearName('item', t.closest('tr')),
    'cat-up': (t) => stepCat(t.closest('.oa-cat'), -1),
    'cat-down': (t) => stepCat(t.closest('.oa-cat'), 1),
    'cat-top': (t) => moveCatTo(t.closest('.oa-cat'), { place: 'top' }),
    'cat-bottom': (t) => moveCatTo(t.closest('.oa-cat'), { place: 'bottom' }),
    'cat-new': () => askNewCat(),
    'cat-delete': (t) => { if (!blocked(t)) askDeleteCat(t.closest('.oa-cat')); },
    'cat-forget': (t) => { if (!blocked(t)) forgetCat(t.closest('.oa-cat')); },
    'cat-back-order': (t) => putBack('category-order', Number(t.closest('.oa-cat').dataset.cat),
      `${loginName()} follows Everyone's order in ${t.closest('.oa-cat').dataset.name} again.`),
    'item-back-cat': (t) => {
      const tr = t.closest('tr');
      return putBack('item-category', Number(tr.dataset.item), `${tr.dataset.name} is back where Everyone has it.`);
    },
    'back-cats': () => putBack('categories', null, `${loginName()} follows Everyone's category order again.`),
    'back-all': () => backAll(),
    'cat-fine': (t) => saved(`/api/iptv-output/arrange/categories/${t.closest('.oa-cat').dataset.cat}/fine`, {}),
    'item-move': (t) => askMove(t.closest('tr')),
    'item-up': (t) => stepItem(t.closest('tr'), -1),
    'item-down': (t) => stepItem(t.closest('tr'), 1),
    'item-top': (t) => moveItemTo(t.closest('tr'), { place: 'top' }),
    'item-bottom': (t) => moveItemTo(t.closest('tr'), { place: 'bottom' }),
    'item-home': (t) => {
      const tr = t.closest('tr');
      return saved(`/api/iptv-output/arrange/items/${tr.dataset.item}/move`,
        { category: Number(t.dataset.home), place: 'bottom' }, (done) => `${tr.dataset.name} is back in ${done.category}.`);
    },
    'item-fine': (t) => saved(`/api/iptv-output/arrange/items/${t.closest('tr').dataset.item}/fine`, {}),
    'all-fine': () => {
      if (view.show === 'auto') view.show = 'all';
      return saved('/api/iptv-output/arrange/fine', {});
    },
    record: async () => {
      try {
        const done = await post('/api/iptv-output/arrange/record', {});
        showToast(done.written ? 'Recorded.' : 'Nothing was left to record.');
        await refresh();
      } catch (err) {
        fail(err);
      }
    },
  };

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-act]');
    if (!t || !ACTS[t.dataset.act]) return;
    e.preventDefault();
    const out = ACTS[t.dataset.act](t);
    if (!(out instanceof Promise)) apply();
  });
  const q = $('#oa-q');
  if (q) q.addEventListener('input', () => { view.q = q.value; apply(); });
  // Delegated: the picker is inside #oa-bar, which a swap rebuilds.
  document.addEventListener('change', (e) => {
    if (e.target.id === 'oa-who') pickLogin(e.target.value);
  });
  apply();
})();
