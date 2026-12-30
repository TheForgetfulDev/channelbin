/* The Channel collections list (templates/channels/collections.html, mockup 111,
   dev/docs/DESIGN-collections.md D10, D18, dev/changelog/2260). The rows are the server's: this
   finds, filters and sorts them, and carries the New channel collection dialog and a row's
   Rename, Test and Delete. A change saves, then the page loads again.

   Depends on util.js and sort-menu.js. */
(() => {
  const B = readBootJson('coll-boot', null);
  if (!B) return;
  const byId = (id) => document.getElementById(id);
  const post = (url, body, method = 'POST') => jsonFetch(url, { method, body: JSON.stringify(body || {}) });
  const fail = (err) => showToast(err.message || 'That did not work.', { type: 'error' });

  /* New channel collection (D18): a name, then Search opens knowing which collection it is
     filling. The dialog says what comes next. */
  function askNew() {
    const body = `<div class="form-group"><label for="coll-new-name">Name</label>
      <input class="form-control" id="coll-new-name" maxlength="${B.name_max}" placeholder="e.g. Every racing channel"></div>
      <div class="notice notice-info"><div><p>Search opens once your channel collection is created. Run a search there, then do one of these:</p>
      <ol><li>Click <strong>Make a channel collection</strong> to fill it with the whole search. It then updates by itself: channels join and leave as the search finds different results.</li>
      <li>Tick channels in the results and click <strong>Add to a channel collection</strong> to fill it with only the ones you chose. It holds those channels until you change it.</li></ol></div></div>`;
    let creating = false;
    const modal = buildModal({
      title: 'New channel collection', body, tile: ['collection', 'violet'],
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Create', class: 'btn btn-primary', onClick: () => {
          if (creating) return false;   // a second click, while the first is being answered
          const name = modal.querySelector('#coll-new-name').value.trim();
          if (!name) { showToast('Give the channel collection a name first.', { type: 'error' }); return false; }
          creating = true;
          post(B.api, { name }).then((made) => {
            location.href = made.fill_url;  // nav-ok: the errand goes on in Search, which fills it
          }).catch((err) => { creating = false; fail(err); });
          return false;
        } },
      ],
    });
    modal.querySelector('#coll-new-name').focus();
  }
  const newBtn = byId('coll-new');
  if (newBtn) newBtn.addEventListener('click', askNew);

  const list = byId('coll-list');
  if (!list) return;
  const rows = () => Array.from(list.querySelectorAll(':scope > .band-row'));
  const st = { q: '', quick: 'all' };

  function apply() {
    const q = st.q.trim().toLowerCase();
    let shown = 0;
    rows().forEach((row) => {
      const hit = (!q || row.dataset.name.includes(q))
        && (st.quick === 'all' || (st.quick === 'search' && row.dataset.search === '1')
          || (st.quick === 'out' && row.dataset.out === '1')
          || (st.quick === 'attn' && Number(row.dataset.failed) > 0));
      row.hidden = !hit;
      if (hit) shown += 1;
    });
    byId('coll-count').textContent = String(shown);
    byId('coll-none').hidden = shown > 0;
    document.querySelectorAll('#coll-quick [data-quick]').forEach((chip) => {
      const on = chip.dataset.quick === st.quick;
      chip.classList.toggle('active', on);
      chip.setAttribute('aria-pressed', String(on));
    });
  }
  const setQuick = (k) => { st.quick = k; apply(); };
  byId('coll-q').addEventListener('input', (e) => { st.q = e.target.value; apply(); });
  byId('coll-quick').addEventListener('click', (e) => {
    const chip = e.target.closest('[data-quick]');
    if (chip) setQuick(chip.dataset.quick);
  });
  byId('coll-stats').addEventListener('click', (e) => {
    const tile = e.target.closest('[data-quick]');
    if (tile) setQuick(tile.dataset.quick);
  });

  const KEYS = {
    name: (row) => row.dataset.name,
    n: (row) => Number(row.dataset.n),
    failed: (row) => Number(row.dataset.failed),
  };
  createSortMenu({
    btnEl: byId('coll-sort-btn'), menuEl: byId('coll-sort-menu'), state: { k: 'name', dir: 1 },
    keys: [
      { k: 'name', label: 'Name', start: 1, up: 'A to Z', down: 'Z to A' },
      { k: 'n', label: 'Channels', start: -1, up: 'fewest first', down: 'most first' },
      { k: 'failed', label: 'Failed', start: -1, up: 'fewest first', down: 'most first' },
    ],
    onChange: (s) => sortChildren(list, '.band-row', KEYS[s.k], s.dir < 0 ? 'desc' : 'asc'),
  });

  const apiOf = (row) => `${B.api}/${row.dataset.coll}`;
  const test = (row) => startCheckNow({ jobId: row.dataset.job, name: row.dataset.label, onceAt: row.dataset.once });

  function rename(row) {
    const modal = buildModal({
      title: `Rename ${row.dataset.label}`, panelClass: 'modal-narrow',
      body: `<div class="form-group"><label for="coll-rename">Name</label><input class="form-control" id="coll-rename" maxlength="${B.name_max}" value="${escHtml(row.dataset.label)}"></div>
        <p class="card-note">Its health check is renamed with it${row.dataset.out === '1' ? ', and so is its category on the IPTV output when that category takes the collection\'s name' : ''}.</p>`,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: () => {
          post(apiOf(row), { name: modal.querySelector('#coll-rename').value }).then((done) => {
            showToastAfterLoad(`Renamed to ${done.name}.`);
            location.reload();
          }).catch(fail);
          return false;
        } },
      ],
    });
    modal.querySelector('#coll-rename').select();
  }

  // Deleting one that is on the IPTV output takes its category off too, so the question
  // names the category first (DESIGN-collections.md 6), and so do the owner's own ones it is in.
  async function del(row) {
    const out = row.dataset.out === '1';
    const own = row.dataset.own;
    const yes = await confirmModal({
      title: `Delete ${row.dataset.label}`,
      message: `${row.dataset.label}, its search, its health check and its history are deleted.${out ? ` It is on the IPTV output as the category ${row.dataset.category}, which is taken off the output with it.` : ''}${own ? ` You put it in ${own} on the IPTV output, and what it brings there goes with it.` : ''}`,
      consequence: `${out || own ? 'IPTV players lose its channels there the next time they refresh their channel list. ' : ''}The channels themselves stay in ChannelBin.`,
      confirmLabel: 'Delete', danger: true,
    });
    if (!yes) return;
    post(apiOf(row), { off_output: !!(out || own) }, 'DELETE').then((done) => {
      showToastAfterLoad(`${done.name} was deleted.`);
      location.reload();
    }).catch(fail);
  }

  // Put a collection on the IPTV output as a category that takes its name, or take it off:
  // the category goes and the collection stays as it is.
  async function onOutput(row) {
    const yes = await confirmModal({
      title: `Put ${row.dataset.label} on the IPTV output`,
      message: `IPTV players get its channels as a category called ${row.dataset.label}, at the end of the list. The category takes the collection's name, and you can give it one of its own on its page.`,
      confirmLabel: 'Put it on',
    });
    if (!yes) return;
    post(`${apiOf(row)}/output`, { on: true }).then((done) => {
      showToastAfterLoad(`${row.dataset.label} is on the IPTV output as the category ${done.name}.`);
      location.href = done.url;  // nav-ok: the new category's own page
    }).catch(fail);
  }
  async function offOutput(row) {
    const own = row.dataset.own;
    const yes = await confirmModal({
      title: `Take ${row.dataset.label} off the IPTV output`,
      message: `The category ${row.dataset.category} is removed. ${row.dataset.label}, its channels and its health check stay as they are.${own ? ` It stays in ${own}.` : ''}`,
      consequence: own ? 'IPTV players lose that category the next time they refresh their channel list.'
        : 'IPTV players lose its channels the next time they refresh their channel list.',
      confirmLabel: 'Take it off', danger: true,
    });
    if (!yes) return;
    post(`${apiOf(row)}/output`, { on: false }).then((done) => {
      showToastAfterLoad(`${row.dataset.label} is no longer a category by itself. The category ${done.category} is gone, and the collection is as it was.`);
      location.reload();
    }).catch(fail);
  }

  const ACTS = { test, rename, delete: del, 'on-output': onOutput, 'off-output': offOutput };
  list.addEventListener('click', (e) => {
    const act = e.target.closest('[data-act]');
    if (!act) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    ACTS[act.dataset.act](act.closest('.band-row'));
  });
  // A row opens its collection, like a link: its buttons and menu do not.
  bindNavClicks(list, (e) => {
    if (e.target.closest('button, a, .menu, [data-menu]')) return null;
    const row = e.target.closest('.band-row');
    return row ? row.dataset.href : null;
  });
})();
