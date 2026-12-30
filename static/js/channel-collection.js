/* One channel collection (templates/channels/collection.html, mockup 111,
   dev/docs/DESIGN-collections.md D11, D17, dev/changelog/2260): its channels as one table that
   is the phone's cards too (.pcard, design/standard.md 4.10, 4.11), with Sort
   (static/js/sort-menu.js), a Columns popover (static/js/column-picker.js) and the + Filter bar
   (static/js/filter-bar.js); its tick boxes and Test selected; a channel's Health check switch and its Leave out; the head's
   Rename, delete date and Delete; and the Health check card's buttons.

   Drawn from the boot block channel_collections_view.detail_context() writes. A change posts,
   then the head, the notes, the cards and the boot block are read again from the server's render
   of the page (swapFromServer), so the search, the filters and the sort a person set stay put. */
(() => {
  let B = readBootJson('cl-boot', null);
  if (!B) return;
  const byId = (id) => document.getElementById(id);
  const { badge, scoreHtml, formatHtml } = channelTable;
  const post = (url, body, method = 'POST') => jsonFetch(url, { method, body: JSON.stringify(body || {}) });
  const fail = (err) => showToast(err.message || 'That did not work.', { type: 'error' });
  const coll = () => B.collection;
  const memberUrl = (id, tail) => `${B.api_root}/members/${id}/${tail}`;
  // Rows a long list shows before "Show more".
  const PAGE = 100;

  initTabs(byId('cl-tabs'), {
    param: 'tab',
    onSelect: (id) => {
      document.querySelectorAll('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; });
    },
  });

  const COLS = { status: 'Status', hc: 'Health check', score: 'Score', format: 'Format', checked: 'Last checked', reason: 'Failure reason', shot: 'Screenshot', account: 'Account', since: 'Since' };
  const COL_TIPS = {
    status: 'Whether the channel is in the collection, and if not, why. Point at a badge for the reason.',
    hc: 'Whether this channel collection\'s health check tests the channel. Turned off, the channel stays in the collection and the check skips it.',
    score: 'Its health score, 0-100, from every check and recording of it. A merged channel shows the score of the channel it would play from.',
    format: 'The picture its latest health check that passed measured: its height and frames a second.',
    checked: 'When a health check last measured it, whichever check that was, and whether it passed.',
    reason: 'What was wrong in its latest check, in a few words. Point at one for the whole message. Empty when that check found nothing wrong.',
    account: 'The account whose copy of the channel is shown. A channel several accounts carry is one channel here.',
    since: 'When it came to be as its Status says: when it joined, left, or was left out.',
  };
  const STATUS_RANK = { in: 0, leftout: 1, nomatch: 2 };
  const AZ = { start: 1, up: 'A to Z', down: 'Z to A' };
  const SORT_KEYS = [
    { k: 'status', label: 'Status', start: 1, up: 'in it first', down: 'in it last' },
    { k: 'name', label: 'Channel', ...AZ },
    { k: 'hc', label: 'Health check', start: 1, up: 'on first', down: 'off first' },
    { k: 'score', label: 'Score', start: -1, up: 'lowest first', down: 'highest first' },
    { k: 'format', label: 'Format', start: -1, up: 'lowest first', down: 'highest first' },
    { k: 'checked', label: 'Last checked', start: -1, up: 'oldest first', down: 'newest first' },
    { k: 'reason', label: 'Failure reason', ...AZ },
    { k: 'account', label: 'Account', ...AZ },
    { k: 'since', label: 'Since', start: 1, up: 'oldest first', down: 'newest first' },
  ];

  const st = { sort: 'status', dir: 1, q: '', more: PAGE };
  const hasTable = !!byId('cl-card');
  const sortMenu = hasTable ? createSortMenu({
    btnEl: byId('cl-sort-btn'), menuEl: byId('cl-sort-menu'), keys: SORT_KEYS, state: { k: 'status', dir: 1 },
    onChange: (s) => { st.sort = s.k; st.dir = s.dir; st.more = PAGE; fill(); },
  }) : null;
  const picker = hasTable ? createColumnPicker({
    menuEl: byId('cl-colmenu'), columns: Object.keys(COLS), labels: COLS, off: [],
    stored: B.columns, prefKey: B.columns_pref, onChange: () => fill(),
  }) : null;
  const kinds = () => channelTable.kinds(B.items);
  const reasons = () => [...new Set(B.items.map((r) => r.reason).filter(Boolean))].sort().map((v) => ({ v, label: v }));
  const CHECKED = [{ v: 'pass', label: 'Passed' }, { v: 'fail', label: 'Failed' }, { v: 'never', label: 'Never checked' }];
  const checkedOf = (r) => (!r.checked ? 'never' : r.checked_ok ? 'pass' : 'fail');
  const DIMS = [
    { k: 'status', label: 'Status', values: () => Object.entries(B.status_words).map(([v, w]) => ({ v, label: w[1] })),
      match: (r, v) => r.status === v },
    { k: 'checked', label: 'Last check', values: () => CHECKED, match: (r, v) => checkedOf(r) === v },
    { k: 'reason', label: 'Failure reason', values: reasons, match: (r, v) => r.reason === v, available: () => reasons().length > 0 },
    { k: 'hc', label: 'Health check', values: () => [{ v: 'on', label: 'On' }, { v: 'off', label: 'Off' }],
      match: (r, v) => (r.check_on ? 'on' : 'off') === v },
    { k: 'how', label: 'How it got here', values: () => [{ v: 'hand', label: 'Added by hand' }, { v: 'search', label: 'Found by the search' }],
      match: (r, v) => (r.by_hand ? 'hand' : 'search') === v, available: () => B.items.some((r) => r.by_hand) && B.items.some((r) => !r.by_hand) },
    { k: 'kind', label: 'What it is', values: kinds, match: (r, v) => r.kind_label === v, available: () => kinds().length > 1 },
  ];
  const bar = hasTable ? createFilterBar({
    chipsEl: byId('cl-chips'), menuEl: byId('cl-fmenu'), dims: DIMS, rows: () => B.items,
    note: 'Choices inside one filter are an "or"; different filters are an "and".',
    onChange: () => { st.more = PAGE; fill(); },
  }) : null;

  /* ---- Ticking channels (design/standard.md 4.13, dev/changelog/2444) ------------------------ */
  // Only a channel the health check would test has a box: Test selected could do nothing with
  // the rest. A ticked one stays ticked while the search or a filter hides it, and is not
  // tested until it shows again.
  const pickable = (r) => !!B.check && r.status === 'in' && r.check_on && !r.checks_off && r.channel != null;
  const picks = pickMemory('collection');
  const picked = new Set(picks.restore() || []);
  const matching = () => visible().filter(pickable);
  function drawBulk() {
    if (!hasTable) return;
    const can = new Set(B.items.filter(pickable).map((r) => r.member));
    [...picked].forEach((id) => { if (!can.has(id)) picked.delete(id); });
    picks.save([...picked]);
    const here = matching();
    const n = here.filter((r) => picked.has(r.member)).length;
    const hidden = picked.size - n;
    byId('cl-bulk').hidden = !picked.size;
    byId('cl-picked').textContent = `${counted(n, 'channel')} selected${hidden ? ` (${hidden} more not shown)` : ''}`;
    byId('cl-pick-all').textContent = `Select all ${here.length}`;
    byId('cl-test-picked').disabled = !n;
    const all = byId('cl-pick-head');
    if (all) {
      all.disabled = !here.length;
      all.checked = n > 0 && n === here.length;
      all.indeterminate = n > 0 && n < here.length;
    }
  }
  const pickAll = (on) => matching().forEach((r) => { if (on) picked.add(r.member); else picked.delete(r.member); });
  function testPicked() {
    const ids = [...new Set(matching().filter((r) => picked.has(r.member)).map((r) => r.channel))];
    if (!ids.length) return null;
    return checkDo('test-selected', { channel_ids: ids },
      (done) => `Testing ${counted(done.channels_to_test || ids.length, 'channel')}.`, () => picked.clear());
  }

  /* ---- Cells ------------------------------------------------------------------------------- */
  // The Score, Format and Last checked cells say what a category's page says for the same
  // channel: both pages draw them with static/js/channel-table.js.
  const statusBadge = (r) => channelTable.statusBadge(B.status_words, r);
  // A channel being tested right now says so in place of its last result, whichever check is
  // testing it and on whichever account, as a merged channel's table does (dev/changelog/2443).
  let testing = { ids: new Set(), streams: new Set() };
  const isTesting = (r) => testing.ids.has(r.channel) || testing.streams.has(r.stream);
  const TESTING = '<span class="badge b-running"><span class="pulse"></span>Testing</span>';
  const checkedHtml = (r) => (isTesting(r) ? TESTING
    : channelTable.checkedHtml(r, { whose: "This channel collection's", ranBy: true }));
  // Red when the check failed; amber when it passed with a fault worth seeing, a black screen.
  function reasonHtml(r) {
    if (!r.reason) return '<span class="text-muted">-</span>';
    const tip = `${r.reason}.\n${r.checked_ok ? 'The check passed, but noted this. ' : ''}${r.reason_detail}`;
    return `<span class="tip-plain ${r.checked_ok ? 'val-warn' : 'text-danger'}" data-tip="${escHtml(tip)}">${escHtml(r.reason)}</span>`;
  }
  function shotHtml(r) {
    if (!r.shot) return '<span class="gd-shot-none tip-plain" data-tip="No screenshot.&#10;No health check has taken one that is still kept.">No shot</span>';
    const how = r.shot.by_hand ? 'Captured by hand' : 'Taken by a health check';
    return shotThumb(r.shot.url, `${how} ${r.shot.when}.\n${r.shot.earlier ? 'Its latest check took no screenshot, so this one is older. ' : ''}Click to enlarge.`);
  }
  // A picture from before the latest check says when it is from.
  const shotAge = (r) => (r.shot && r.shot.earlier ? `<div class="gd-sub">${escHtml(r.shot.when)}</div>` : '');
  function accountHtml(r) {
    const bits = [];
    if (r.via) bits.push(`<a class="ch-pill" href="${escHtml(r.via.url)}">${escHtml(r.via.name)}</a>`);
    if (r.account) bits.push(accountPill(r.account));
    return bits.length ? bits.join('') : '<span class="text-muted">-</span>';
  }
  // The Health check switch (D11): the collection's own answer for this channel. A channel that
  // is not in the collection right now is not checked whatever the switch says, so it is shown
  // as it stands and cannot be moved until the channel is back.
  function hcHtml(r) {
    const inIt = r.status === 'in';
    const tip = !inIt ? 'Health check.\nIt is not in the channel collection right now, so the check does not test it. The switch is kept for when it is back.'
      : r.check_on ? 'Health check on.\nThis channel collection\'s health check tests it. Turn off to keep it in the collection and have the check skip it.'
        : 'Health check off.\nIt stays in the channel collection and the check skips it. Another health check that holds it still tests it.';
    return `<label class="switch tip-plain" data-tip="${escHtml(tip)}"><input type="checkbox" data-act="member-hc" data-id="${r.member}" aria-label="${escHtml(r.name)} in this health check"${r.check_on ? ' checked' : ''}${inIt ? '' : ' disabled'}><span class="knob"></span></label>`;
  }
  function menuHtml(r) {
    const m = [];
    if (r.channel) m.push(`<button class="menu-item" data-act="preview" data-channel="${r.channel}" data-name="${escHtml(r.via ? r.via.name : r.name)}">Preview</button>`);
    if (r.status === 'in') m.push(`<button class="menu-item" data-act="member-hc-flip" data-id="${r.member}">${r.check_on ? 'Turn its health check off here' : 'Turn its health check on here'}</button>`);
    if (m.length) m.push('<div class="sep"></div>');
    if (r.is_group && r.by_hand && r.status !== 'leftout') m.push(`<button class="menu-item" data-act="member-remove" data-id="${r.member}">Take this merged channel out</button>`);
    m.push(r.status === 'leftout'
      ? `<button class="menu-item" data-act="member-in" data-id="${r.member}">Put back</button>`
      : `<button class="menu-item" data-act="member-out" data-id="${r.member}">Leave out</button>`);
    return `<span class="menu-wrap"><button class="btn btn-sm btn-icon" data-menu aria-label="More for ${escHtml(r.name)}">${icon('more')}</button><div class="menu pop-left">${m.join('')}</div></span>`;
  }
  function phoneLine(r) {
    const line = [];
    if (r.is_group) line.push('Merged channel');
    if (r.score != null) line.push(scoreHtml(r));
    if (r.format) line.push(formatHtml(r));
    if (r.reason && !isTesting(r)) line.push(reasonHtml(r));
    if (!isTesting(r)) line.push(checkedHtml(r));    // the card's chips say Testing
    if (r.account) line.push(escHtml(r.account.name));
    return `<div class="row-sub pc-only">${line.join(' &middot; ')}</div>`;
  }
  function cell(r, k) {
    switch (k) {
      case 'pick': return pickable(r)
        ? `<td class="pt-sel pc-lead pick-cell"><input type="checkbox" autocomplete="off" data-act="pick" data-id="${r.member}"${picked.has(r.member) ? ' checked' : ''} aria-label="Select ${escHtml(r.name)}"></td>`
        : '<td class="pt-sel pc-lead"></td>';
      case 'name': {
        const flags = [];
        if (r.by_hand) flags.push(badge('b-neutral', 'Added by hand', 'You added it, so it stays whatever the search finds.'));
        const subs = r.is_group ? ['Merged channel, checked through the channel it would play from'] : [];
        return `<td class="gd-c-name row-main pc-main"><div class="gd-namecell row-name"><a class="gd-name-link" href="${escHtml(r.url)}">${escHtml(r.name)}</a>${flags.length ? `<span class="gd-flags pc-desk">${flags.join('')}</span>` : ''}</div>`
          + `${subs.map((s) => `<div class="gd-sub pc-desk">${escHtml(s)}</div>`).join('')}${phoneLine(r)}</td>`;
      }
      case 'chips': {
        // The phone card's chips: its status when it is not simply in, and what the columns say
        // that the card's one line does not.
        const chips = isTesting(r) ? [TESTING] : [];
        if (r.status !== 'in') chips.push(statusBadge(r));
        if (r.status === 'in' && !r.check_on) chips.push(badge('b-neutral', 'Health check off', 'This channel collection\'s check skips it. Its menu turns it back on.'));
        if (r.by_hand) chips.push(badge('b-neutral', 'Added by hand', 'You added it, so it stays whatever the search finds.'));
        if (r.shot) chips.push(shotHtml(r) + shotAge(r));
        return `<td class="pc-chips pc-only">${chips.join('')}</td>`;
      }
      case 'status': return `<td>${statusBadge(r)}</td>`;
      case 'hc': return `<td class="ct-sw">${hcHtml(r)}</td>`;
      case 'score': return `<td>${scoreHtml(r)}</td>`;
      case 'format': return `<td>${formatHtml(r)}</td>`;
      case 'checked': return `<td class="ct-wrap" data-cell="checked">${checkedHtml(r)}</td>`;
      case 'reason': return `<td class="ct-wrap">${reasonHtml(r)}</td>`;
      case 'shot': return `<td class="ct-wrap">${shotHtml(r)}${shotAge(r)}</td>`;
      case 'account': return `<td class="ct-plays">${accountHtml(r)}</td>`;
      case 'since': return `<td class="text-muted ct-wrap">${escHtml((r.since || '-').replace(' ', '\u00a0'))}</td>`;
      case 'acts': return `<td class="row-menu pc-menu">${menuHtml(r)}</td>`;
      default: throw new Error(`a column the page does not know: ${k}`);
    }
  }

  /* ---- Drawing ----------------------------------------------------------------------------- */
  function sortValue(r, k) {
    switch (k) {
      case 'status': return STATUS_RANK[r.status];
      case 'name': return r.name.toLowerCase();
      case 'hc': return r.check_on ? 0 : 1;
      case 'score': return r.score;
      case 'format': return r.format_sort;
      case 'checked': return r.checked_sort;
      case 'reason': return r.reason ? r.reason.toLowerCase() : null;
      case 'account': return r.account ? r.account.name.toLowerCase() : null;
      case 'since': return r.since_sort;
      default: throw new Error(`a sort the page does not know: ${k}`);
    }
  }
  // Ties keep the order the page arrived in (in it first, then by name).
  const visible = () => channelTable.sorted(B.items, { q: st.q, bar, value: (r) => sortValue(r, st.sort), dir: st.dir });
  const PICK_HEAD = '<input type="checkbox" autocomplete="off" id="cl-pick-head" data-act="pick-head" aria-label="Select every channel the search and filters leave">';
  // `html` is read for the Screenshot column alone, the one that does not sort: its short heading
  // is what lets every column fit at 1280.
  const columns = () => [{ k: 'pick', label: '', html: PICK_HEAD }, { k: 'name', label: 'Channel' }]
    .concat(picker.shown().map((k) => ({ k, label: COLS[k], html: 'Shot' }))).concat([{ k: 'acts', label: '' }]);

  // One drawing for a desktop and a phone alike: the table's own rows are the phone's cards.
  function fill() {
    if (!byId('cl-card')) return;
    const rows = visible();
    const cut = rows.slice(0, st.more);
    const cols = columns();
    byId('cl-thead').innerHTML = channelTable.headHtml(cols, st, COL_TIPS, { plain: { pick: 'pt-sel', shot: '', acts: 'row-menu' } });
    // A channel that is not in it is dimmed, never hidden (design/standard.md 4.9).
    byId('cl-tbody').innerHTML = cut.length
      ? cut.map((r) => `<tr${r.status === 'in' ? '' : ' class="row-off"'} data-row="${r.member}">${cols.map((c) => cell(r, c.k)).join('')}${cell(r, 'chips')}</tr>`).join('')
      : channelTable.emptyRow(cols);
    channelTable.drawFoot('cl', { total: B.items.length, found: rows.length, drawn: cut.length, page: PAGE });
    drawBulk();
  }

  // The tests under way moved on: only the rows that started or stopped being tested are drawn
  // again, so an open menu stays open. Returns whether a test of a channel here ended.
  function markTesting(tests) {
    const was = B.items.filter(isTesting);
    testing = {
      ids: new Set(tests.map((t) => t.channel_id).filter((id) => id != null)),
      streams: new Set(tests.map((t) => t.stream).filter((id) => id != null)),
    };
    const now = B.items.filter(isTesting);
    const ended = was.filter((r) => !now.includes(r));
    [...ended, ...now.filter((r) => !was.includes(r))].forEach((r) => {
      const row = document.querySelector(`#cl-tbody tr[data-row="${r.member}"]`);
      if (!row) return;
      const draw = (sel, k) => { const td = row.querySelector(sel); if (td) td.outerHTML = cell(r, k); };
      draw('[data-cell="checked"]', 'checked');
      draw('.gd-c-name', 'name');
      draw('.pc-chips', 'chips');
    });
    return ended.length > 0;
  }

  /* ---- Saving ------------------------------------------------------------------------------ */
  // One swap of the page at a time, the check's poll included (channelTable.swapQueue()).
  const inTurn = channelTable.swapQueue();
  const SWAPPED = ['#cl-head', '#cl-bar', '#cl-note', '#cl-history', '#cl-fills', '#cl-check', '#cl-used'];
  const refresh = () => inTurn(() => swapPage());
  async function swapPage(only) {
    let doc;
    try {
      doc = await swapFromServer(only || SWAPPED);
    } catch (err) {
      if (only) return;
      followHref(null, B.list_url);
      return;
    }
    // The tab strip keeps its node (initTabs() wired it once); its counts are copied in.
    const fresh = doc ? doc.querySelectorAll('#cl-tabs .tab') : [];
    document.querySelectorAll('#cl-tabs .tab').forEach((tab, i) => { if (fresh[i]) tab.innerHTML = fresh[i].innerHTML; });
    const next = readBootJson('cl-boot', null, doc);
    // The table's card exists only while the collection holds something: a change that empties
    // it or fills an empty one is a fresh page.
    if (!next) { if (!only) window.location.reload(); return; }
    if (!next.items.length !== !B.items.length) { window.location.reload(); return; }
    B = { ...next, columns: B.columns, columns_pref: B.columns_pref };
    fill();
  }
  async function saved(url, body, said, method = 'POST') {
    try {
      const done = await post(url, body, method);
      const text = typeof said === 'function' ? said(done) : said;
      if (text) showToast(text);
      await refresh();
      return true;
    } catch (err) {
      fail(err);
      return false;
    }
  }
  const itemOf = (t) => B.items.find((r) => String(r.member) === String(t.dataset.id));

  function setLeftOut(t, leftOut) {
    const r = itemOf(t);
    return saved(memberUrl(r.member, 'left-out'), { left_out: leftOut }, (done) => {
      const waits = done.refresh && done.refresh.queued ? ` It is counted once ${done.refresh.waiting_for} finishes.` : '';
      return (leftOut ? `${r.name} is left out of ${coll().name}. It stays out until you put it back.`
        : `${r.name} is back in ${coll().name}.`) + waits;
    });
  }
  async function setHealthCheck(r, on, box) {
    const ok = await saved(memberUrl(r.member, 'health-check'), { on }, on
      ? `${r.name} is tested by this channel collection's health check again.`
      : `${r.name} stays in ${coll().name}, and its health check skips it.`);
    if (!ok && box) box.checked = !on;
  }
  function removeGroup(t) {
    const r = itemOf(t);
    return saved(memberUrl(r.member, 'taken-out'), {}, (done) => {
      if (done.stays === true) return `${done.group} is no longer added by hand. The search still finds it, so it stays.`;
      if (done.stays === false) return `${done.group} was taken out of ${coll().name}.`;
      return `${done.group} is no longer added by hand. Whether the search keeps it is known once ${done.refresh.waiting_for} finishes.`;
    });
  }
  function addGroup() {
    const groups = B.groups || [];
    if (!groups.length) {
      showToast('There is no merged channel to add. Make one under Merged channels first, or every one you have is already here.', { type: 'info' });
      return;
    }
    const body = `<div class="gd-fset">${fieldRow({
      label: 'Merged channel',
      meta: 'It is one row here, and the health check tests it through the channel the merged channel would play from.',
      control: `<select class="form-control" id="cl-add-group" aria-label="Merged channel">${groups.map((g) => `<option value="${g.id}">${escHtml(g.name)}</option>`).join('')}</select>`,
      wide: true,
    })}</div>
      <p class="card-note">It stays in ${escHtml(coll().name)} whatever the search finds, until you take it out.</p>`;
    const modal = buildModal({ title: `Add a merged channel to ${coll().name}`, body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Add', class: 'btn btn-primary', onClick: (close) => {
        const id = Number(modal.querySelector('#cl-add-group').value);
        saved(`${B.api}/groups`, { group_id: id }, (done) => {
          const r = done.refresh || {};
          return r.queued ? `${done.group} was added. It joins once ${r.waiting_for} finishes.` : `${done.group} is in ${coll().name}.`;
        }).then((ok) => { if (ok) { close(); if (!hasTable) window.location.reload(); } });
        return false;
      } },
    ] });
  }
  const runSearchNow = () => saved(`${B.api}/refresh`, {}, (done) => {
    if (done.queued) return `Waiting to refresh: ${done.waiting_for} is running. The search runs by itself when that finishes.`;
    if (done.error) return '';
    const n = (done.joined || 0) + (done.left || 0) + (done.no_longer_match || 0);
    // Channels that stayed in it, by the bar of the category it is on the output as.
    const bar = [done.held && `${done.held} held back by the bar`,
      done.unheld && `${done.unheld} no longer held back`].filter(Boolean);
    const said = n ? `The search ran: ${done.joined} joined, ${done.left} left` : 'The search ran. Nothing joined or left';
    return `${[said, ...bar].join(', ')}.`;
  });
  async function clearSearch() {
    const yes = await confirmModal({
      title: 'Stop filling it by a search',
      message: `${coll().name} keeps the channels you added by hand, and nothing joins it by itself any more.`,
      consequence: 'Every channel only its search brought in leaves it. Each keeps its row under "No longer matches", so a search you save later brings it back.',
      confirmLabel: 'Stop filling it', danger: true,
    });
    if (!yes) return;
    await saved(`${B.api}/search`, { search: null }, (done) => {
      const r = done.refresh || {};
      return r.queued ? `Its search was taken away. Its channels are counted once ${r.waiting_for} finishes.` : `Its search was taken away: ${r.left || 0} left.`;
    });
  }

  /* ---- The collection itself --------------------------------------------------------------- */
  function rename() {
    const modal = buildModal({
      title: `Rename ${coll().name}`, panelClass: 'modal-narrow',
      body: `<div class="form-group"><label for="cl-rename">Name</label><input class="form-control" id="cl-rename" maxlength="${B.name_max}" value="${escHtml(coll().name)}"></div>
        <p class="card-note">Its health check is renamed with it.</p>`,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: () => {
          post(B.api, { name: modal.querySelector('#cl-rename').value }).then((done) => {
            showToastAfterLoad(`Renamed to ${done.name}.`);
            window.location.reload();
          }).catch(fail);
          return false;
        } },
      ],
    });
    modal.querySelector('#cl-rename').select();
  }
  function askDeleteDate() {
    const body = `<div class="form-group"><label for="cl-delete-at">Delete it at</label><input class="form-control" type="datetime-local" id="cl-delete-at" value="${escHtml(coll().delete_at_value || '')}"><span class="form-hint" id="cl-delete-note"></span></div>
      <p class="card-note">The channel collection and its health check are deleted then, by themselves. Its channels stay in ChannelBin. A health check that is running then is left to finish first.</p>`;
    const modal = buildModal({
      title: coll().delete_at ? `Change when ${coll().name} is deleted` : `Set a delete date for ${coll().name}`,
      body, panelClass: 'modal-narrow',
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          const when = field.instant();
          if (!when) { showToast('Pick a date and time.', { type: 'error' }); return false; }
          saved(B.api, { delete_at: when.toISOString() }, 'Its delete date is set.').then((ok) => { if (ok) close(); });
          return false;
        } },
      ],
    });
    const field = wallTimeField(modal.querySelector('#cl-delete-at'), { note: modal.querySelector('#cl-delete-note') });
    if (coll().delete_at_utc) field.set(new Date(coll().delete_at_utc));
  }
  const clearDeleteDate = () => saved(B.api, { delete_at: null }, `${coll().name} stays until you delete it.`);
  // Deleting one that is on the IPTV output takes its category off too, so the question
  // names the category first (DESIGN-collections.md 6), and so do the owner's own ones it is in.
  async function askDelete() {
    const on = coll().category;
    const own = coll().own_names;
    const yes = await confirmModal({
      title: `Delete ${coll().name}`,
      message: `${coll().name}, its search, its health check and its history are deleted.${on ? ` It is on the IPTV output as the category ${on.name}, which is taken off the output with it.` : ''}${own ? ` You put it in ${own} on the IPTV output, and what it brings there goes with it.` : ''}`,
      consequence: `${on || own ? 'IPTV players lose its channels there the next time they refresh their channel list. ' : ''}The channels themselves stay in ChannelBin.`,
      confirmLabel: 'Delete', danger: true,
    });
    if (!yes) return;
    try {
      const done = await post(B.api, { off_output: !!(on || own) }, 'DELETE');
      showToastAfterLoad(`${done.name} was deleted.`);
      followHref(null, B.list_url);
    } catch (err) {
      fail(err);
    }
  }

  // On the IPTV output and off again (DESIGN-collections.md 6): the category is made or
  // removed, and the collection, its channels and its health check stay as they are.
  async function onOutput() {
    const yes = await confirmModal({
      title: `Put ${coll().name} on the IPTV output`,
      message: `IPTV players get its channels as a category called ${coll().name}, at the end of the list. The category takes the collection's name, and you can give it one of its own on its page.`,
      confirmLabel: 'Put it on',
    });
    if (!yes) return;
    try {
      const done = await post(B.output_api, { on: true });
      showToastAfterLoad(`${coll().name} is on the IPTV output as the category ${done.name}.`);
      followHref(null, done.url);
    } catch (err) {
      fail(err);
    }
  }
  async function offOutput() {
    const on = coll().category;
    const own = coll().own_names;
    if (!on) return;
    const yes = await confirmModal({
      title: `Take ${coll().name} off the IPTV output`,
      message: `The category ${on.name} is removed. ${coll().name}, its channels and its health check stay as they are.${own ? ` It stays in ${own}.` : ''}`,
      consequence: own ? 'IPTV players lose that category the next time they refresh their channel list.'
        : 'IPTV players lose its channels the next time they refresh their channel list.',
      confirmLabel: 'Take it off', danger: true,
    });
    if (!yes) return;
    await saved(B.output_api, { on: false }, `${coll().name} is no longer a category by itself. The category ${on.name} is gone, and the collection is as it was.`);
  }

  /* ---- The health check -------------------------------------------------------------------- */
  const jobApi = (tail) => `/api/channel-tests/on-demand/${B.check.job_id}/${tail}`;
  // A request to the check's own routes, then the page again from the server. `said` is the
  // toast, or makes it from the answer; `taken` runs once the run started or got in line.
  async function checkDo(tail, body, said, taken = null) {
    const words = (res) => (typeof said === 'function' ? said(res) : said);
    const after = async (msg) => {
      if (taken) taken();
      if (msg) showToast(msg);
      await refresh();
      watchCheck();
      pollStatus();
    };
    try {
      const res = await post(jobApi(tail), body || {});
      await after(words(res));
    } catch (err) {
      // Another check holds the tester: offer to wait in line (dev/changelog/1900).
      if (offerCheckWait(err, () => post(jobApi(tail), { ...(body || {}), wait: true }),
        (res) => after(res.waiting ? res.message : words(res)))) return;
      fail(err);
    }
  }
  function startCheck(t) {
    if (t.dataset.why) { showToast(t.dataset.why, { type: 'warning' }); return; }
    const s = B.check.schedule || {};
    if (B.check.state !== 'scheduled_once') { checkDo('start', {}, 'The health check has started.'); return; }
    // Running a one-time check early would use up its schedule: the owner says which.
    runCheckNowPrompt({
      name: B.check.name, nextRun: s.next_run_et,
      onRun: (keep) => checkDo('start', { keep_schedule: keep }, 'The health check has started.'),
    });
  }
  const stopCheck = () => checkDo('stop', {}, 'Stopping the health check after the channel it is on.');
  const editSchedule = () => openCheckSchedule({
    check: B.check, templateId: 'cl-schedule-fields', prefix: 'clsched',
    note: '<p><strong>None</strong> means no automatic schedule: it runs only from Test now. <strong>Recurring</strong> in the maintenance window runs after every merged channel\'s check and carries on the next night from where it stopped.</p>',
    onSaved: refresh, onError: fail,
  });
  // While the check runs, its card and the table follow it every 15 seconds. A poll that fails
  // (a restart, a dropped connection) is tried again at the next tick and never leaves the page.
  let checkTimer = null;
  let resultsOwed = false;    // a channel here was tested since the rows were read
  const pollCheck = () => inTurn(() => {
    if (document.querySelector('.modal-panel, .menu.open')) return null;
    resultsOwed = false;
    return swapPage(['#cl-head', '#cl-check']).then(watchCheck);
  });
  function watchCheck() {
    const card = byId('cl-check');
    // A run waiting in line starts by itself, so the card is watched for that too.
    const running = !!(card && (card.dataset.running || card.querySelector('#check-waiting')));
    if (running && !checkTimer) {
      checkTimer = setInterval(pollCheck, 15000);
    } else if (!running && checkTimer) {
      clearInterval(checkTimer);
      checkTimer = null;
    }
  }

  // The running check's cards at the top (static/js/check-live.js, dev/changelog/2442). The head
  // and the Health check card are the server's render, so they are read again when a run starts
  // or ends under the page, and at the next answer if a dialog or menu was open then. So are the
  // rows, when a test of a channel here ends: another check's run counts too.
  let statusTimer = null;
  async function pollStatus() {
    let s;
    try {
      s = await jsonFetch('/api/channel-tests/status');
    } catch (err) {
      askStatusIn(5000);    // a restart or a dropped connection
      return;
    }
    const mine = !!(s.is_running && s.current_job_id === B.check.job_id);
    const card = byId('cl-check');
    const stale = !!card && mine !== !!card.dataset.running;
    if (markTesting((s.is_running && s.tests) || [])) resultsOwed = true;
    askStatusIn(mine || stale ? 2000 : s.is_running || resultsOwed ? 3000 : 15000);
    checkLive.draw(s, mine);
    if (stale || resultsOwed) await pollCheck();
  }
  function askStatusIn(ms) {
    clearTimeout(statusTimer);
    statusTimer = setTimeout(pollStatus, ms);
  }

  // A line of the history, opened: the channels it names with the reason for each, fetched the
  // first time it is opened.
  async function toggleHistory(t) {
    const row = t.closest('[data-change]');
    const box = row.querySelector('[data-hist-rows]');
    const open = box.hidden;
    t.setAttribute('aria-expanded', String(open));
    box.hidden = !open;
    if (!open || box.dataset.loaded) return;
    try {
      const res = await jsonFetch(`${B.api_root}/changes/${row.dataset.change}`);
      const lines = res.rows.map((r) => `<div class="gd-sub"><strong>${escHtml(r.label)}:</strong> ${escHtml(r.name)}${r.group ? ' <span class="text-muted">merged channel</span>' : ''}${r.reason ? ` <span class="text-muted">(${escHtml(r.reason)})</span>` : ''}</div>`);
      if (res.total > res.rows.length) lines.push(`<div class="gd-sub text-muted">And ${res.total - res.rows.length} more. The counts above open a search of them all.</div>`);
      box.innerHTML = lines.join('');
      box.dataset.loaded = '1';
    } catch (err) {
      fail(err);
    }
  }

  /* ---- Wiring ------------------------------------------------------------------------------ */
  const ACTS = {
    sort: (t) => sortMenu.set(t.dataset.k),
    more: () => { st.more += PAGE; },
    'pick-all': () => pickAll(true),
    'pick-none': () => picked.clear(),
    'test-picked': () => testPicked(),
    preview: (t) => previewFrom(t),
    'member-out': (t) => setLeftOut(t, true),
    'member-in': (t) => setLeftOut(t, false),
    'member-remove': (t) => removeGroup(t),
    'member-hc-flip': (t) => { const r = itemOf(t); return setHealthCheck(r, !r.check_on, null); },
    rename: () => rename(),
    'add-group': () => addGroup(),
    'delete-date': () => askDeleteDate(),
    'delete-date-clear': () => clearDeleteDate(),
    delete: () => askDelete(),
    'on-output': () => onOutput(),
    'off-output': () => offOutput(),
    refresh: () => runSearchNow(),
    'search-clear': () => clearSearch(),
    'check-start': (t) => startCheck(t),
    'check-stop': () => stopCheck(),
    stop: () => stopCheck(),    // the running check's card
    'check-force-cancel': () => confirmModal({
      title: 'Force cancel check',
      message: 'This check is marked as running, but nothing is running it. Marking it stopped lets it run again; a recurring schedule keeps going.',
      confirmLabel: 'Force cancel',
    }).then((ok) => (ok ? checkDo('force-cancel') : null)),
    'check-schedule': () => editSchedule(),
    'cancel-wait': (t) => cancelCheckWait(t.dataset.url, async () => {
      showToast('The waiting run was cancelled.');
      await refresh();
      watchCheck();
    }),
    'hist-open': (t) => toggleHistory(t),
  };
  document.addEventListener('click', (e) => {
    const shot = e.target.closest('[data-shot]');
    if (shot) { openLightbox(shot.dataset.shot); return; }
    const t = e.target.closest('[data-act]');
    if (!t || !ACTS[t.dataset.act] || t.matches('input')) return;
    e.preventDefault();
    closeMenus();
    const out = ACTS[t.dataset.act](t);
    if (!(out instanceof Promise)) fill();
  });
  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t.dataset && t.dataset.act === 'member-hc') setHealthCheck(itemOf(t), t.checked, t);
    else if (t.dataset && t.dataset.act === 'pick') {
      if (t.checked) picked.add(itemOf(t).member); else picked.delete(itemOf(t).member);
      drawBulk();
    } else if (t.dataset && t.dataset.act === 'pick-head') {
      pickAll(t.checked);
      fill();
    }
  });
  // A row's menu and the collection's own are the bottom sheet on a phone (design/standard.md
  // 4.26), copied from the .menu beside the button so the two never offer different actions; a
  // pick runs on the original item. Capture phase, so util.js does not open the dropdown as well.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#cl-tbody td.pc-menu [data-menu], #cl-head .ph-acts > .menu-wrap > [data-menu]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    const tr = btn.closest('tr[data-row]');
    const r = tr ? B.items.find((x) => String(x.member) === tr.dataset.row) : null;
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: r ? r.name : coll().name,
      onAct: (act, copy, original) => {
        if (!ACTS[act]) return;
        const out = ACTS[act](original || copy);
        if (!(out instanceof Promise)) fill();
      },
    });
  }, true);
  const q = byId('cl-q');
  if (q) q.addEventListener('input', () => { st.q = q.value; st.more = PAGE; fill(); });
  if (bar) bar.render();
  fill();
  watchCheck();
  if (B.check) pollStatus();
})();
