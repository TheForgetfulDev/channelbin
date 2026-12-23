/* The IPTV Output page's Channels tab (templates/iptv_output_arrange.html,
   dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1867, 1980): every category as a row of a
   band list, in the order a player gets them. A category's channels are changed on its own page
   (iptv-output-category.js); this one moves, names, hides, sorts and makes categories.

   A change is saved by a POST and the page's regions are swapped for the server's fresh render
   (swapFromServer), so the template stays the one renderer. What a swap would lose is held here
   and put back after it: the search, the chip and each found list's sort. A search or a chip
   lists what it finds under each category's row; with neither, every row is closed. Clicks are
   delegated, since a swap rebuilds the nodes. `?show=<chip>` opens the page on that chip (the
   IPTV Output page's Needs attention number links here so).

   "Arranging for" picks Everyone or one login (16.6, dev/changelog/1804). The login is in the
   address (?login=<id>), so a reload and every swap keep it, and #oa-list carries its id, which
   every write sends as `login`. */
(() => {
  const REGIONS = ['#oa-count', '#oa-bar', '#oa-order', '#oa-pick', '#oa-chips', '#oa-list'];
  // Rows a found list shows before "Open it for all of them".
  const PREVIEW = 25;
  const view = { q: '', show: new URLSearchParams(location.search).get('show') || 'all', psort: {} };
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const norm = (s) => String(s || '').trim().replace(/\s+/g, ' ').toLowerCase();
  const post = (url, body) => jsonFetch(url, { method: 'POST', body: JSON.stringify(body) });
  const fail = (err) => showToast(err.message || 'That did not work.', { type: 'error' });
  const players = (n) => `${n} IPTV player${n === 1 ? '' : 's'}`;
  const nameMax = () => Number(($('#oa-list') || {}).dataset?.nameMax) || 100;
  // The login being arranged: its id (null for Everyone) and its name.
  const loginId = () => Number(($('#oa-list') || {}).dataset?.login) || null;
  const loginName = () => ($('#oa-list') || {}).dataset?.loginName || '';
  const onlyFor = () => (loginId() ? ` Kept for ${loginName()} only.` : '');
  const postFor = (url, body) => post(url, loginId() ? { ...body, login: loginId() } : body);
  const rowOf = (t) => t.closest('.oa-catrow');
  const catRows = () => $$('#oa-list .oa-catrow');
  const recordedCats = () => catRows().filter((c) => c.dataset.recorded === '1');
  const filtering = () => !!norm(view.q) || view.show !== 'all';

  // Which channels a chip finds, by their status (output_arrangement_view.STATUS_*).
  const SHOW = {
    hidden: (tr) => ['off', 'cathid'].includes(tr.dataset.status),
    problem: (tr) => tr.dataset.status === 'problem',
    low: (tr) => tr.dataset.low === '1',
  };

  /* ---- Held state, re-applied after every swap ------------------------------------------- */
  function sortRows(rows, ps) {
    const val = (tr) => {
      if (ps.k === 'num') return tr.dataset.num === '' ? null : Number(tr.dataset.num);
      return (ps.k === 'name' ? tr.dataset.name : tr.dataset.kind).toLowerCase();
    };
    return rows.slice().sort((a, b) => {
      const va = val(a);
      const vb = val(b);
      if (va == null || vb == null) return (va == null) - (vb == null);
      return (typeof va === 'string' ? va.localeCompare(vb) : va - vb) * ps.dir;
    });
  }

  // What a search or a chip found in a category, sent or not, sorted by its headers, the first
  // PREVIEW of them.
  function fillPreview(row, hits) {
    const detail = $('.oa-hits', row);
    if (!detail) return;
    const all = $$('tbody tr', detail);
    const list = hits;
    const ps = view.psort[row.dataset.cat] || { k: 'num', dir: 1 };
    const sorted = sortRows(list, ps);
    const shown = new Set(sorted.slice(0, PREVIEW));
    const body = $('tbody', detail);
    sorted.forEach((tr) => body.appendChild(tr));
    all.forEach((tr) => { tr.hidden = !shown.has(tr); });
    $$('th[data-k]', detail).forEach((th) => {
      const on = th.dataset.k === ps.k;
      th.classList.toggle('sorted', on);
      $('.arr', th).innerHTML = on ? ` ${icon(ps.dir < 0 ? 'sort-desc' : 'sort-asc')}` : '';
    });
    const found = $('.oa-found', detail);
    // What a chip found is said as what those channels are, never as a word searched for.
    const one = hits && hits.length === 1;
    const chipWords = { hidden: one ? 'is hidden' : 'are hidden', problem: 'cannot play',
                        low: one ? 'has a low score' : 'have a low score' };
    const searched = norm(view.q) ? `${one ? ' matches' : ' match'} the search` : '';
    let said = `${one ? ' matches' : 's match'} the search`;
    if (view.show !== 'all') said = `${one ? '' : 's'} ${chipWords[view.show]}${searched ? ` and${searched}` : ''}`;
    found.textContent = `${hits.length} channel${said}. `;
    const more = $('.oa-more', detail);
    const open = $('.card-note a', detail);
    if (sorted.length > PREVIEW) {
      more.hidden = false;
      more.innerHTML = `Showing ${PREVIEW} of ${sorted.length}.${open ? ` <a href="${escHtml(open.getAttribute('href'))}">Open ${escHtml(row.dataset.name)}</a> for all of them.` : ''}`;
    } else {
      more.hidden = true;
    }
  }

  function apply() {
    const chips = $$('#oa-chips .chip');
    // A chip with nothing left to find (its last channel turned back on) is All again.
    const chip = chips.find((c) => c.dataset.show === view.show);
    if (!chip || chip.disabled) view.show = 'all';
    const q = norm(view.q);
    const pred = SHOW[view.show] || null;
    const busy = filtering();
    let shownCats = 0;
    catRows().forEach((row) => {
      // A category's own name finds it whole; any other search or a chip finds its channels.
      const catHit = !!q && !pred && row.dataset.hay.includes(q);
      let hits = null;
      if (busy && !catHit) {
        hits = $$('tbody tr', row).filter((tr) => (!q || tr.dataset.hay.includes(q)) && (!pred || pred(tr)));
      }
      const shown = !hits || hits.length > 0;
      row.hidden = !shown;
      if (shown) shownCats++;
      const open = shown && !!hits;
      const detail = $('.oa-hits', row);
      if (detail) detail.hidden = !open;
      if (open) fillPreview(row, hits);
      // The arrows wait while a search or a chip hides rows: an arrow moves one place in the
      // whole list, which the person cannot see then.
      $$('[data-act="cat-up"], [data-act="cat-down"], [data-act="cat-top"], [data-act="cat-bottom"]', row).forEach((b) => {
        if (busy && !b.disabled) {
          b.disabled = true;
          b.dataset.wait = '1';
          b.classList.add('tip-plain');
          b.dataset.tip = 'Clear the search and pick All to move categories.';
        } else if (!busy && b.dataset.wait) {
          b.disabled = false;
          delete b.dataset.wait;
          delete b.dataset.tip;
          b.classList.remove('tip-plain');
        }
      });
    });
    const none = $('#oa-none');
    if (none) none.hidden = shownCats > 0;
    chips.forEach((c) => {
      const on = c.dataset.show === view.show;
      c.classList.toggle('active', on);
      c.classList.toggle('tone-warn', on && ['problem', 'low'].includes(c.dataset.show));
      c.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  /* ---- Sort -------------------------------------------------------------------------------- */
  // Drawn again after every swap, from what the server says the order is now: a move can switch
  // it to Manual, and a refused change leaves it as it was.
  function initSort() {
    const wrap = $('#oa-order');
    if (!wrap) return;
    createSortMenu({
      btnEl: $('#oa-sort-btn', wrap),
      menuEl: $('#oa-sort-menu', wrap),
      keys: JSON.parse(wrap.dataset.keys),
      state: { k: wrap.dataset.key, dir: Number(wrap.dataset.dir) || 1 },
      // Leaving Manual asks first: the next return to Manual starts from the sorted order, not
      // the one made by hand.
      beforeChange: (next, was) => (was.k !== 'manual' || next.k === 'manual' ? true : confirmModal({
        title: 'Sort the categories?',
        message: 'Players get the categories in the new order. Picking Manual again later starts from the sorted order, not the order you made by hand.',
        confirmLabel: 'Sort them',
      })),
      onChange: (s) => setCatSort(s.k, s.dir),
    });
  }

  async function refresh() {
    let doc;
    try {
      doc = await swapFromServer(REGIONS);
    } catch (err) {
      showToast('Saved. Reload the page to see it.', { type: 'info' });
      return;
    }
    // The tab strip keeps its node (initTabs() wired it and the window once); its counts are
    // copied in from the fresh render.
    $$('#of-tabs .tab').forEach((tab, i) => {
      const fresh = doc ? $$('#of-tabs .tab', doc)[i] : null;
      if (fresh) tab.innerHTML = fresh.innerHTML;
    });
    initSort();
    apply();
  }

  // POST, then the toast (`said`, or a function of the answer) and the swap. False on a refusal,
  // whose words are the toast, so a dialog can stay open to fix it.
  async function saved(url, body, said) {
    try {
      const done = await postFor(url, body);
      const text = typeof said === 'function' ? said(done) : said;
      if (text) showToast(text);
      await refresh();
      return true;
    } catch (err) {
      fail(err);
      return false;
    }
  }

  /* ---- Renaming ---------------------------------------------------------------------------- */
  function namedToast(done, made) {
    if (loginId()) {
      return done.renamed ? `Sent to ${loginName()}'s player as ${done.name}.${onlyFor()}`
        : `${loginName()} gets Everyone's name for it again, ${done.name}.`;
    }
    return done.renamed || made ? `Players are sent it as ${done.name}.`
      : `Players are sent its name as it arrives again, ${done.name}.`;
  }

  // The dialog's "back" button clears the owner's name: for Everyone back to the name it arrives
  // with, for a login back to Everyone's.
  // Rename a category built on a channel collection, for everyone (D12): how it is named and
  // the name on one line. For a login it is the plain dialog below, a name of that login's own.
  function askNameHow(row) {
    const current = row.dataset.name;
    const follows = row.dataset.follows === '1';
    const base = `/api/iptv-output/arrange/categories/${row.dataset.cat}/name`;
    const body = `<p class="card-note">The name every IPTV player shows for this category. The same as its channel collection, it follows a rename of the collection; a name of its own stays as you typed it.</p>
${outputCategoryName.field({ id: 'oa-name-how', name: follows ? '' : current, follows, collection: row.dataset.collection, max: nameMax() })}`;
    const modal = buildModal({ title: `Rename ${current}`, body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
        const named = naming.read();
        if (!named.follows && !named.name) { fail({ message: 'Type a name.' }); return false; }
        saved(base, named.follows ? { follows: true } : { name: named.name },
          (done) => (named.follows ? `Players are sent it as ${done.name}, the name of its channel collection.` : `Players are sent it as ${done.name}.`))
          .then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
    const naming = outputCategoryName.wire(modal, 'oa-name-how');
  }

  function askName(row) {
    const lg = loginId();
    if (!lg && row.dataset.dynamic === '1') { askNameHow(row); return; }
    const current = row.dataset.name;
    const real = row.dataset.source;
    // A category built on a channel collection is the owner's too: it has no name to go back to.
    const made = row.dataset.made === '1' || row.dataset.dynamic === '1';
    const url = `/api/iptv-output/arrange/categories/${row.dataset.cat}/name`;
    const lead = lg
      ? `The name ${escHtml(loginName())}'s IPTV player shows for this category. Everyone else keeps "${escHtml(row.dataset.everyone)}".`
      : 'The name every IPTV player shows for this category.';
    const body = `<p class="card-note">${lead}</p>
${real ? `<p class="card-note">It arrives as: <strong>${escHtml(real)}</strong></p>` : ''}
<input class="form-control" id="oa-name-in" maxlength="${nameMax()}" value="${escHtml(current)}" aria-label="Category name on the IPTV output">`;
    const save = (close, name) => saved(url, { name }, (done) => namedToast(done, made)).then((ok) => { if (ok) close(); });
    const footer = [];
    if (lg ? row.dataset.ownName === '1' : row.dataset.renamed === '1' && !made) {
      footer.push({ label: lg ? "Use Everyone's name" : 'Use the name it arrives with', class: 'btn',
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

  const clearName = (row) => saved(`/api/iptv-output/arrange/categories/${row.dataset.cat}/name`, { name: null },
    (done) => namedToast(done, false));

  /* ---- Moving ------------------------------------------------------------------------------ */
  // `where` is { place: 'top' | 'bottom' } or { place: 'after', after: id }. On a sorted list the
  // server saves the sorted order first and switches it to Manual, and says so.
  const moveCatTo = (row, where) => saved(`/api/iptv-output/arrange/categories/${row.dataset.cat}/move`, where,
    (done) => (done.manual ? `Sort is Manual now, starting from the order it showed. ${row.dataset.name} moved.` : ''));

  // One press of an arrow moves a category exactly one place, sent or not.
  function stepCat(row, dir) {
    const list = recordedCats();
    const i = list.indexOf(row);
    const j = i + dir;
    if (j < 0 || j >= list.length) return null;
    if (dir > 0) return moveCatTo(row, { place: 'after', after: Number(list[j].dataset.cat) });
    return moveCatTo(row, j === 0 ? { place: 'top' } : { place: 'after', after: Number(list[j - 1].dataset.cat) });
  }

  // New category (DESIGN-collections.md D5, D12, dev/changelog/2262): a channel collection put
  // on the output, named after it or with a name of its own. The smaller second choice is an
  // empty category to arrange by hand, which is where a row a collection cannot hold goes (a
  // league's channels, a picture-in-picture channel).
  async function askNewCat() {
    const list = document.getElementById('oa-list');
    let colls = [];
    try {
      colls = (await jsonFetch(list.dataset.collectionsUrl)).collections || [];
    } catch (err) {
      fail(err);
      return;
    }
    const free = colls.filter((c) => !c.category);
    const used = colls.filter((c) => c.category);
    const cats = recordedCats().map((c) => `<option value="after:${c.dataset.cat}">After ${escHtml(c.dataset.name)}</option>`).join('');
    const label = (c) => `${c.name} (${c.channels} channel${c.channels === 1 ? '' : 's'}, ${c.by_search ? 'filled by a search' : 'added by hand'})`;
    const forLogin = loginId() ? ' It is made for everyone.' : '';
    const body = `<p class="card-note">A category gets its channels from a channel collection. The collection keeps the search, what you added and left out, and the health check; the category keeps its name, its place, its sort and its bar.${forLogin}</p>
<p class="card-note"><label for="oa-new-coll">Channel collection</label></p>
<select class="form-control" id="oa-new-coll">${free.map((c) => `<option value="${c.id}">${escHtml(label(c))}</option>`).join('')}<option value="">None: an empty category to arrange by hand</option></select>
${used.length ? `<p class="card-note">Already on the output: ${used.map((c) => `${escHtml(c.name)} as ${escHtml(c.category)}`).join(', ')}.</p>` : ''}
<p class="card-note" id="oa-new-empty" hidden>An empty category holds what you move into it with Move to another category. It is where a league's channels or a picture-in-picture channel can go, which a channel collection cannot hold.</p>
<p class="card-note"><label for="oa-new-n-mode">Category name</label></p>
${outputCategoryName.field({ id: 'oa-new-n', name: '', follows: free.length > 0, collection: free.length ? free[0].name : '', max: nameMax() })}
<p class="card-note"><label for="oa-new-at">Where in the list</label></p>
<select class="form-control" id="oa-new-at"><option value="top">At the top</option><option value="bottom" selected>At the bottom</option>${cats}</select>
<p class="card-note">No channel collection for it yet? Search for the channels you want, then use Make a channel collection there and tick Also put it on the IPTV output. <a href="${escHtml(list.dataset.searchUrl)}">Search Channels ${icon('forward')}</a></p>`;
    const modal = buildModal({ title: 'New category', body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Make it', class: 'btn btn-primary', onClick: (close) => {
        const at = modal.querySelector('#oa-new-at').value;
        const where = at.startsWith('after:') ? { place: 'after', after: Number(at.slice(6)) } : { place: at };
        const collId = modal.querySelector('#oa-new-coll').value;
        const named = naming.read();
        if (!named.follows && !named.name) { fail({ message: 'Type a name.' }); return false; }
        if (!collId) {
          saved('/api/iptv-output/arrange/categories', { name: named.name, ...where },
            (done) => `${done.name} was made. Open a category and use Move to another category in a channel's menu to fill it.`)
            .then((ok) => { if (ok) close(); });
          return false;
        }
        postFor('/api/iptv-output/arrange/categories', { collection_id: Number(collId), name: named.follows ? null : named.name, ...where })
          .then((done) => {
            showToastAfterLoad(`${done.name} is on the IPTV output. Its channels come from its channel collection.`, { durationMs: 8000 });
            location.href = done.url;  // nav-ok: the new category's own page
          }).catch(fail);
        return false;
      } },
    ] });
    const naming = outputCategoryName.wire(modal, 'oa-new-n');
    const pick = modal.querySelector('#oa-new-coll');
    const sync = () => {
      const c = free.find((x) => String(x.id) === pick.value);
      modal.querySelector('#oa-new-empty').hidden = !!c;
      if (c) { naming.free(); naming.setCollection(c.name); } else naming.only('own');
    };
    pick.addEventListener('change', sync);
    sync();
  }

  // A category built on a channel collection holds nothing that was put there by hand, so
  // nothing is asked about where its channels go: they stop being sent from it, and the
  // collection keeps them.
  async function askDeleteDynamic(row) {
    const name = row.dataset.name;
    const sent = Number(row.dataset.sent) || 0;
    const coll = row.dataset.collection;
    const yes = await confirmModal({
      title: `Take ${name} off the IPTV output`,
      message: `The category ${name} is removed. ${coll ? `The channel collection ${coll}` : 'Its channel collection'}, its channels and its health check stay as they are.`,
      consequence: sent ? `IPTV players lose the ${sent} channel${sent === 1 ? '' : 's'} they get from it the next time they refresh their channel list.` : '',
      confirmLabel: 'Take it off',
      danger: true,
    });
    if (!yes) return;
    await saved(`/api/iptv-output/arrange/categories/${row.dataset.cat}/delete`, { to: 'home' }, `${name} was taken off the IPTV output.`);
  }

  function askDeleteCat(row) {
    if (row.dataset.dynamic === '1') { askDeleteDynamic(row); return; }
    const held = Number(row.dataset.held) || 0;
    const loginHeld = Number(row.dataset.loginHeld) || 0;
    const others = recordedCats().filter((c) => c !== row)
      .map((c) => `<option value="${c.dataset.cat}">${escHtml(c.dataset.name)}</option>`).join('');
    const one = held === 1;
    const name = row.dataset.name;
    const body = `<p>${held
      ? `${escHtml(name)} has ${held} channel${one ? '' : 's'} in it. Where should ${one ? 'it' : 'they'} go?`
      : `${escHtml(name)} has nothing in it.`}</p>
${held ? `<select class="form-control" id="oa-del-to" aria-label="Where what is in it goes"><option value="home">Back to the category each one arrived in</option>${others}</select>` : ''}
${loginHeld ? `<p class="card-note">${loginHeld} channel${loginHeld === 1 ? '' : 's'} moved here for a login go${loginHeld === 1 ? 'es' : ''} back to where everyone else has ${loginHeld === 1 ? 'it' : 'them'}.</p>` : ''}
<p class="card-note">An IPTV player that had this category stops showing it the next time it refreshes its channel list.</p>`;
    const modal = buildModal({ title: `Delete ${name}`, body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Delete', class: 'btn btn-danger', onClick: (close) => {
        const sel = modal.querySelector('#oa-del-to');
        const to = !sel || sel.value === 'home' ? 'home' : Number(sel.value);
        saved(`/api/iptv-output/arrange/categories/${row.dataset.cat}/delete`, { to }, `${name} was deleted.`)
          .then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
  }

  async function forgetCat(row) {
    const yes = await confirmModal({
      title: `Forget ${row.dataset.source}`,
      message: `ChannelBin stops keeping a place for "${row.dataset.source}". If it arrives again later it comes back as a new category at the end of the list.`,
      confirmLabel: 'Forget',
      danger: true,
    });
    if (!yes) return;
    await saved(`/api/iptv-output/arrange/categories/${row.dataset.cat}/forget`, {}, `"${row.dataset.source}" was forgotten.`);
  }

  /* ---- Hiding ------------------------------------------------------------------------------ */
  // Hiding a category ends the plays of its channels, as turning one off does (16.10), so it
  // asks first when any is being watched and names how many it cuts.
  async function setShown(row, shown, input) {
    const name = row.dataset.name;
    const watching = Number(row.dataset.watching) || 0;
    if (!shown && watching) {
      const ok = await confirmModal({
        title: `Hide ${name}?`,
        message: `${name} is no longer sent to IPTV players, and the channels after it move up a number.`,
        consequence: `${players(watching)} watching a channel in it right now ${watching === 1 ? 'is' : 'are'} cut.`,
        confirmLabel: 'Hide',
      });
      if (!ok) { if (input) input.checked = true; return; }
    }
    const ok = await saved(`/api/iptv-output/arrange/categories/${row.dataset.cat}/hidden`, { hidden: !shown }, (done) => {
      const cut = done.cut ? ` ${players(done.cut)} watching ${done.cut === 1 ? 'was' : 'were'} cut.` : '';
      return shown ? `${name} is sent to IPTV players again, in its place in the list.`
        : `${name} is hidden from IPTV players. Its channels keep their own switches.${cut}`;
    });
    if (!ok && input) input.checked = !shown;
  }

  /* ---- Sorting ----------------------------------------------------------------------------- */
  async function setCatSort(key, dir) {
    const ok = await saved('/api/iptv-output/arrange/sort', { sort: key, dir },
      key === 'manual' ? 'The categories keep the order they had, and the arrows move them by hand.' : 'Players get the categories in the new order.');
    // A refused save leaves the stored order: Sort is drawn again from the server's, on a fresh
    // node (createSortMenu() a second time on the same menu would answer every pick twice).
    if (!ok) await refresh();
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
    show: (t) => { view.show = t.dataset.show; },
    'prev-sort': (t) => {
      const id = rowOf(t).dataset.cat;
      const ps = view.psort[id] || { k: 'num', dir: 1 };
      view.psort[id] = ps.k === t.dataset.k ? { k: ps.k, dir: -ps.dir } : { k: t.dataset.k, dir: 1 };
    },
    'cat-rename': (t) => askName(rowOf(t)),
    'cat-clear': (t) => clearName(rowOf(t)),
    'cat-hide': (t) => { if (!blocked(t)) setShown(rowOf(t), rowOf(t).dataset.hidden === '1', null); },
    'cat-up': (t) => stepCat(rowOf(t), -1),
    'cat-down': (t) => stepCat(rowOf(t), 1),
    'cat-top': (t) => moveCatTo(rowOf(t), { place: 'top' }),
    'cat-bottom': (t) => moveCatTo(rowOf(t), { place: 'bottom' }),
    'cat-new': () => askNewCat(),
    'cat-delete': (t) => { if (!blocked(t)) askDeleteCat(rowOf(t)); },
    'cat-forget': (t) => { if (!blocked(t)) forgetCat(rowOf(t)); },
    'cat-back-order': (t) => putBack('category-order', Number(rowOf(t).dataset.cat),
      `${loginName()} follows Everyone's order in ${rowOf(t).dataset.name} again.`),
    'back-cats': () => putBack('categories', null, `${loginName()} follows Everyone's category order again.`),
    'back-all': () => backAll(),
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
    if (!t || !ACTS[t.dataset.act] || t.matches('input')) return;
    e.preventDefault();
    const out = ACTS[t.dataset.act](t);
    if (!(out instanceof Promise)) apply();
  });
  // A row's menu on a phone is the bottom sheet (design/standard.md 4.26), copied from the row's
  // own .menu so the two never offer different actions; a pick runs on the row's own item.
  // Capture phase, so util.js's handler does not open the dropdown as well.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.oa-catrow .row-menu [data-menu]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: rowOf(btn).dataset.name,
      onAct: (act, copy, original) => {
        const t = original || copy;
        if (!ACTS[act] || !rowOf(t)) return;
        const out = ACTS[act](t);
        if (!(out instanceof Promise)) apply();
      },
    });
  }, true);
  // A click on a category's row outside its own controls opens its page, as a link would.
  bindNavClicks(document, (e) => {
    const row = e.target.closest('.oa-catrow .band-row[data-href]');
    if (!row || e.target.closest('.row-acts, a, button, input, label, .menu')) return null;
    return row.dataset.href;
  });
  const q = $('#oa-q');
  if (q) q.addEventListener('input', () => { view.q = q.value; apply(); });
  // Delegated: the controls are inside regions a swap rebuilds.
  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t.id === 'oa-who') pickLogin(t.value);
    else if (t.dataset.act === 'cat-shown') setShown(rowOf(t), t.checked, t);
  });
  initSort();
  initTabs($('#of-tabs'));
  apply();
})();
