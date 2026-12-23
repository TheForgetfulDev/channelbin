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
    const modal = buildModal({
      title: 'New channel collection', body, tile: ['collection', 'violet'],
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Create', class: 'btn btn-primary', onClick: () => {
          const name = modal.querySelector('#coll-new-name').value.trim();
          if (!name) { showToast('Give the channel collection a name first.', { type: 'error' }); return false; }
          post(B.api, { name }).then((made) => {
            location.href = made.fill_url;  // nav-ok: the errand goes on in Search, which fills it
          }).catch(fail);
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
  const jobApi = (row, tail) => `/api/channel-tests/on-demand/${row.dataset.job}/${tail}`;

  function test(row) {
    const said = () => showToast(`The health check of ${row.dataset.label} has started.`);
    post(jobApi(row, 'start'), {}).then(said).catch((err) => {
      // Another check holds the tester: offer to wait in line (dev/changelog/1900).
      if (offerCheckWait(err, () => post(jobApi(row, 'start'), { wait: true }),
        (res) => showToast(res.waiting ? res.message : `The health check of ${row.dataset.label} has started.`))) return;
      fail(err);
    });
  }

  function rename(row) {
    const modal = buildModal({
      title: `Rename ${row.dataset.label}`, panelClass: 'modal-narrow',
      body: `<div class="form-group"><label for="coll-rename">Name</label><input class="form-control" id="coll-rename" maxlength="${B.name_max}" value="${escHtml(row.dataset.label)}"></div>
        <p class="card-note">Its health check is renamed with it.</p>`,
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

  async function del(row) {
    const yes = await confirmModal({
      title: `Delete ${row.dataset.label}`,
      message: `${row.dataset.label}, its search, its health check and its history are deleted.`,
      consequence: 'The channels themselves stay in ChannelBin.', confirmLabel: 'Delete', danger: true,
    });
    if (!yes) return;
    post(apiOf(row), {}, 'DELETE').then((done) => {
      showToastAfterLoad(`${done.name} was deleted.`);
      location.reload();
    }).catch(fail);
  }

  const ACTS = { test, rename, delete: del };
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
