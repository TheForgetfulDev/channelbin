/* One category of the IPTV output (templates/iptv_output_category.html, mockup 76,
   dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1867): its channels as the channel group
   page's Channels card, a .gd-table whose headers sort, a Columns popover
   (static/js/column-picker.js), the + Filter bar (static/js/filter-bar.js), and below 960px one
   .gm-card per channel behind the Sort and Filters sheets.

   Drawn from the boot block output_arrangement_view.category_context() writes. A change posts,
   then the head, the bar and the boot block are read again from the server's render of the page
   (swapFromServer), so the search, the filters and the sort a person set stay put.

   "Arranging for" is in the address (?login=<id>); every write sends it as `login`.

   A category a search fills (B.category.dynamic, DESIGN-output-feed.md 17.14) is drawn by the
   same table: its rows have no arranged item (`id` 0), so they carry no arrows, rename or move,
   and a row's menu leaves the channel out of the category or puts it back (`member`). */
(() => {
  let B = readBootJson('ct-boot', null);
  if (!B) return;
  const $ = (sel, root = document) => root.querySelector(sel);
  const byId = (id) => document.getElementById(id);
  const norm = (s) => String(s || '').trim().replace(/\s+/g, ' ').toLowerCase();
  const post = (url, body) => jsonFetch(url, { method: 'POST', body: JSON.stringify(body) });
  const fail = (err) => showToast(err.message || 'That did not work.', { type: 'error' });
  const players = (n) => `${n} IPTV player${n === 1 ? '' : 's'}`;
  const loginId = () => (B.login ? B.login.id : null);
  const loginName = () => (B.login ? B.login.name : '');
  const onlyFor = () => (loginId() ? ` Kept for ${loginName()} only.` : '');
  const postFor = (url, body) => post(url, loginId() ? { ...body, login: loginId() } : body);
  const listUrl = () => `/iptv-output/arrange${loginId() ? `?login=${loginId()}` : ''}`;
  const cat = () => B.category;
  // Rows a long list shows before "Show more".
  const PAGE = 100;

  const DYNAMIC = !!B.category.dynamic;
  const COLS = DYNAMIC ? { status: 'Status', score: 'Score', format: 'Format', checked: 'Last checked', plays: 'Account', since: 'Since' }
    : { status: 'Status', score: 'Score', plays: 'Plays from', kind: 'What it is', output: 'On the output' };
  const COL_TIPS = {
    num: 'The channel number an IPTV player shows for it.',
    status: 'Whether IPTV players get it, and if not, why. Point at a badge for the reason.',
    plays: 'What a play would come from if an IPTV player tuned in right now. It can be a different channel the next time.',
    output: 'Off keeps it from IPTV players while it stays in your TV Guide.',
    score: 'Its health score, 0-100, from every check and recording of it. A channel group shows its best channel\'s.',
    since: 'When it came to be as its Status says: when it joined, left, or was left out.',
    format: 'The picture its latest health check that passed measured: its height and frames a second.',
    checked: 'When a health check last measured it, whichever check that was, and whether it passed.',
  };
  // A column's first click: highest first for a measurement, A to Z for the rest.
  const DESC_FIRST = new Set(['score', 'format', 'checked']);
  const STATUS_RANK = { in: 0, problem: 1, unlisted: 2, cathid: 3, off: 4, under: 5, waiting: 6, leftout: 7, nomatch: 8 };
  const HEALTH = { in: 'st-ok', problem: 'st-warn', unlisted: 'st-none', cathid: 'st-none', off: 'st-none',
    under: 'st-warn', waiting: 'st-none', leftout: 'st-none', nomatch: 'st-none' };

  const st = { sort: 'num', dir: 1, q: '', more: PAGE };
  const picker = createColumnPicker({
    menuEl: byId('ct-colmenu'), columns: Object.keys(COLS), labels: COLS, off: [],
    stored: B.columns, prefKey: B.columns_pref, onChange: () => fill(),
  });
  const kinds = () => [...new Set(B.items.map((r) => r.kind_label))].sort().map((k) => ({ v: k, label: k }));
  const DIMS = [
    { k: 'status', label: 'Status', values: () => Object.entries(B.status_words).map(([v, w]) => ({ v, label: w[1] })),
      match: (r, v) => r.status === v },
    { k: 'kind', label: 'What it is', values: kinds, match: (r, v) => r.kind_label === v, available: () => kinds().length > 1 },
  ];
  const bar = byId('ct-chips') ? createFilterBar({
    chipsEl: byId('ct-chips'), menuEl: byId('ct-fmenu'), dims: DIMS, rows: () => B.items,
    note: 'Choices inside one filter are an "or"; different filters are an "and".',
    onChange: () => { st.more = PAGE; fill(); },
  }) : null;

  // The arrows move a channel only while the table is in the order a player gets it: sorted by
  // #, with nothing searched or filtered.
  const canMove = () => st.sort === 'num' && st.dir === 1 && !norm(st.q) && !(bar && bar.count());
  const recorded = () => B.items.filter((r) => r.id);

  /* ---- Cells ------------------------------------------------------------------------------- */
  const badge = (cls, label, tip) => `<span class="badge ${cls} tip-plain" data-tip="${escHtml(`${label}.\n${tip}`)}">${escHtml(label)}</span>`;
  const statusBadge = (r) => {
    const [cls, label] = B.status_words[r.status];
    return badge(cls, label, r.why);
  };
  function notes(r) {
    const subs = [];
    if (r.own_name) subs.push(`Everyone else gets: ${r.everyone}`);
    if (r.renamed) subs.push(`In ChannelBin: ${r.real}`);
    if (r.own_cat) subs.push(`Everyone else has it in ${r.everyone_cat}`);
    else if (r.home_id) subs.push(`It arrived in ${r.home_name}`);
    const flags = [];
    if (r.own_name) flags.push(badge('b-paused', `Own name for ${loginName()}`, `Only ${loginName()}'s IPTV player shows this name.`));
    if (r.own_cat) flags.push(badge('b-paused', `Moved here for ${loginName()}`, `Only ${loginName()} has it in this category.`));
    if (r.own_place) flags.push(badge('b-paused', `Own place for ${loginName()}`, 'It sits somewhere else in this category for everyone else.'));
    if (r.refiled) flags.push(badge('b-warn', 'Filed elsewhere now', `Your IPTV provider now files it under "${r.refiled}". It stays here until you move it.`));
    return { subs, flags };
  }
  // A cell holding the part of the bar its channel misses: amber, with the numbers in its tip.
  const missed = (r, part, html) => (r.miss && r.miss[part]
    ? `<span class="badge b-warn tip-plain" data-tip="${escHtml(`Under the bar.\n${r.miss[part]}.`)}">${html}</span>` : html);
  function formatHtml(r) {
    if (!r.format) return '<span class="text-muted tip-plain" data-tip="Not measured.&#10;No health check that passed has measured its picture.">-</span>';
    return missed(r, 'picture', escHtml(r.format));
  }
  function checkedHtml(r) {
    if (!r.checked) {
      return `<span class="text-muted tip-plain" data-tip="${r.checks_off ? 'Health checks are off.&#10;Its health checks are switched off on its own page, so no check measures it.' : 'Never checked.&#10;No health check has measured it yet. This category\'s check takes never-checked channels first.'}">${r.checks_off ? 'Checks off' : 'Never'}</span>`;
    }
    const text = `${escHtml(r.checked)}${r.checked_ok ? '' : ', failed'}`;
    // The check ran on another account's copy of the same stream, which is tested once.
    const on = r.checked_on ? ` <span class="text-faint tip-plain" data-tip="${escHtml(
      `Same stream, tested once.\nThe health check tested this stream on account "${r.checked_on}". What a test learns about the stream is the same on every account that carries it.`)}">on ${escHtml(r.checked_on)}</span>` : '';
    return missed(r, 'alive', r.checked_ok ? `<span class="text-muted">${text}</span>` : text) + on;
  }
  function scoreHtml(r) {
    if (r.score == null) return '<span class="text-muted tip-plain" data-tip="No score.&#10;A score needs at least one completed test or recording, and ChannelBin\'s own channels have none.">&mdash;</span>';
    return missed(r, 'score', `<span class="num hb-text ${healthBandCss(r.score)}">${icon('health-score')}${r.score}</span>`);
  }
  function playsHtml(r) {
    const p = r.plays;
    if (p.warn) return `<span class="text-warning">${escHtml(p.text)}</span>`;
    const bits = [];
    if (p.channel) bits.push(`<a class="ch-pill" href="${escHtml(p.channel.url)}">${escHtml(p.channel.name)}</a>`);
    if (p.account) bits.push(accountPill(p.account));
    const text = p.text ? `<div class="gd-sub">${escHtml(p.text)}</div>` : '';
    // In mixed mode, whether a play goes through ChannelBin or straight to the provider.
    const how = p.how && !p.warn ? `<div class="gd-sub tip-plain" data-tip="${escHtml(p.how_tip)}">${escHtml(p.how)}</div>` : '';
    const sub = (p.sub ? `<div class="gd-sub">${escHtml(p.sub)}</div>` : '') + how;
    if (!bits.length) return p.text ? escHtml(p.text) + sub : '<span class="text-muted">&mdash;</span>';
    return bits.join('') + text + sub;
  }
  function switchHtml(r) {
    const s = r.switch;
    const tip = s.tip || (s.on ? 'On the IPTV output.\nTurn off to keep it from IPTV players. It stays in your TV Guide.'
      : 'Off the IPTV output.\nTurn on to send it to IPTV players again.');
    return `<label class="switch tip-plain" data-tip="${escHtml(tip)}"><input type="checkbox" data-act="item-on" data-id="${r.feed_id}" aria-label="${escHtml(r.name)} on the IPTV output"${s.on ? ' checked' : ''}${s.can ? '' : ' disabled'}><span class="knob"></span></label>`;
  }
  const previewAttrs = (p) => `data-act="preview" ${p.feed != null ? `data-feed="${p.feed}"` : `data-channel="${p.channel}"`} data-name="${escHtml(p.name)}"${p.why ? ` aria-disabled="true" data-why="${escHtml(p.why)}"` : ''}`;
  function previewBtn(r) {
    if (r.previews.length > 1) {
      return `<span class="menu-wrap"><button class="btn btn-sm btn-icon tip-plain" data-menu data-tip="Preview one of its channels." aria-label="Preview one of ${escHtml(r.name)}">${icon('preview')}</button>
        <div class="menu pop-left">${r.previews.map((p) => `<button class="menu-item" ${previewAttrs(p)}>${escHtml(p.name)}</button>`).join('')}</div></span>`;
    }
    const p = r.previews[0];
    const tip = p.why ? `Preview.\n${p.why}` : 'Preview.\nPlays it here, from where an IPTV player would get it now.';
    return `<button class="btn btn-sm btn-icon tip-plain${p.why ? ' disabled' : ''}" ${previewAttrs(p)} data-tip="${escHtml(tip)}" aria-label="Preview ${escHtml(r.name)}">${icon('preview')}</button>`;
  }
  const menuBtn = (act, label, r, o = {}) => `<button class="menu-item${o.danger ? ' danger' : ''}" data-act="${act}" data-id="${r.id}"${o.disabled ? ' disabled' : ''}${o.why ? ` aria-disabled="true" data-why="${escHtml(o.why)}"` : ''}>${escHtml(label)}</button>`;
  function menuHtml(r) {
    const stay = !canMove();
    const m = [];
    // On a phone the card has no switch or Preview button: both are here.
    if (r.switch.can) m.push(`<button class="menu-item" data-act="item-flip" data-id="${r.feed_id}">${r.switch.on ? 'Turn off for players' : 'Turn on for players'}</button>`);
    r.previews.forEach((p) => m.push(`<button class="menu-item" ${previewAttrs(p)}>${escHtml(r.previews.length > 1 ? `Preview ${p.name}` : 'Preview')}</button>`));
    if (r.member) {
      // Leaving a channel out is for every login, as the search is.
      const why = loginId() ? `Leaving a channel out of ${cat().name} is for every login. To leave it out for ${loginName()} alone, use Choose channels on the IPTV Output page.` : '';
      m.push('<div class="sep"></div>');
      if (r.by_hand && !r.left_out) {
        // A group you added is taken out the way it came in; the search may still keep it.
        const whyOut = loginId() ? `A channel group is in ${cat().name} for every login. Pick Everyone in Arranging for to take it out.` : '';
        m.push(`<button class="menu-item${whyOut ? ' disabled' : ''}" data-act="member-remove" data-member="${r.member}"${whyOut ? ` aria-disabled="true" data-why="${escHtml(whyOut)}"` : ''}>${escHtml(`Take out of ${cat().name}`)}</button>`);
      } else {
        m.push(`<button class="menu-item${why ? ' disabled' : ''}" data-act="${r.left_out ? 'member-in' : 'member-out'}" data-member="${r.member}"${why ? ` aria-disabled="true" data-why="${escHtml(why)}"` : ''}>${escHtml(r.left_out ? `Put back in ${cat().name}` : `Leave out of ${cat().name}`)}</button>`);
      }
    }
    if (r.id) {
      m.push('<div class="sep"></div>');
      m.push(r.renamable ? menuBtn('item-rename', 'Rename', r)
        : menuBtn('item-rename', 'Rename (ChannelBin names this one)', r, { why: 'ChannelBin names its own channels, so this one keeps its name. Its category can be renamed.' }));
      m.push(menuBtn('item-move', 'Move to another category...', r));
      m.push('<div class="sep"></div>');
      m.push(menuBtn('item-up', 'Move up', r, { disabled: r.first || stay }));
      m.push(menuBtn('item-down', 'Move down', r, { disabled: r.last || stay }));
      m.push(menuBtn('item-top', `Move to the top of ${cat().name}`, r, { disabled: r.first || stay }));
      m.push(menuBtn('item-bottom', `Move to the bottom of ${cat().name}`, r, { disabled: r.last || stay }));
      const backs = [];
      if (r.own_name) backs.push(menuBtn('item-clear', "Use Everyone's name", r));
      else if (!loginId() && r.renamed_all) backs.push(menuBtn('item-clear', 'Use the real name', r));
      if (r.own_cat) backs.push(menuBtn('item-back-cat', "Put back in Everyone's category", r));
      else if (!loginId() && r.home_id) backs.push(menuBtn('item-home', `Put back in ${r.home_name}`, r));
      if (backs.length) m.push('<div class="sep"></div>', ...backs);
    }
    return `<span class="menu-wrap"><button class="btn btn-sm btn-icon" data-menu aria-label="More actions for ${escHtml(r.name)}">${icon('more')}</button>
      <div class="menu pop-left">${m.join('')}</div></span>`;
  }
  function cell(r, k) {
    switch (k) {
      case 'num': return `<td class="ct-num">${escHtml(r.num || '-')}</td>`;
      case 'name': {
        const { subs, flags } = notes(r);
        // A channel group in a category a search fills says so under its name. Here and not
        // in notes(): a phone's card already carries kind_text on its line, and would say it
        // twice (dev/docs/BUGS.md 2026-12-04).
        if (r.is_group) subs.unshift(r.kind_text);
        const tip = r.tip ? ` tip-plain" data-tip="${escHtml(r.tip)}` : '';
        const name = r.url ? `<a class="gd-name-link${tip}" href="${escHtml(r.url)}">${escHtml(r.name)}</a>` : `<span class="${tip}">${escHtml(r.name)}</span>`;
        return `<td class="gd-c-name"><div class="gd-namecell">${name}${flags.length ? `<span class="gd-flags">${flags.join('')}</span>` : ''}</div>${subs.map((s) => `<div class="gd-sub">${escHtml(s)}</div>`).join('')}</td>`;
      }
      case 'kind': return `<td class="ct-what text-muted">${escHtml(r.kind_text)}</td>`;
      case 'status': return `<td>${statusBadge(r)}</td>`;
      case 'score': return `<td>${scoreHtml(r)}</td>`;
      case 'plays': return `<td class="ct-plays">${playsHtml(r)}</td>`;
      case 'output': return `<td class="ct-sw">${switchHtml(r)}</td>`;
      case 'since': return `<td class="text-muted">${escHtml(r.since || '-')}</td>`;
      case 'format': return `<td>${formatHtml(r)}</td>`;
      case 'checked': return `<td>${checkedHtml(r)}</td>`;
      case 'acts': {
        const stay = !canMove();
        const why = stay ? ' data-tip="Sort by # and clear the search and filters to move channels."' : '';
        const arrows = r.id ? `<button class="btn btn-sm btn-icon${stay ? ' tip-plain' : ''}" data-act="item-up" data-id="${r.id}" aria-label="Move ${escHtml(r.name)} up"${r.first || stay ? ' disabled' : ''}${why}>${icon('move-up')}</button>
          <button class="btn btn-sm btn-icon${stay ? ' tip-plain' : ''}" data-act="item-down" data-id="${r.id}" aria-label="Move ${escHtml(r.name)} down"${r.last || stay ? ' disabled' : ''}${why}>${icon('move-down')}</button>` : '';
        return `<td class="gd-c-acts"><span class="gd-rowacts">${previewBtn(r)}${arrows}${menuHtml(r)}</span></td>`;
      }
      default: throw new Error(`a column the page does not know: ${k}`);
    }
  }
  function card(r) {
    const { subs, flags } = notes(r);
    const line = (r.score != null ? [scoreHtml(r)] : []).concat([r.kind_text].concat(subs).map(escHtml));
    if (DYNAMIC) {
      if (r.format) line.push(formatHtml(r));
      line.push(checkedHtml(r));
    }
    if (r.plays.account && r.status !== 'problem') line.push(escHtml(r.plays.account.name));
    const marks = (r.status === 'in' ? '' : statusBadge(r)) + flags.join('');
    return `<div class="gm-card ct-card" data-health="${HEALTH[r.status]}" data-row="${r.feed_id}">
  <div class="gm-top">
    <span class="ct-cnum">${escHtml(r.num || '-')}</span>
    <div class="gm-headline">${r.url ? `<a class="gm-name gd-name-link" href="${escHtml(r.url)}">${escHtml(r.name)}</a>` : `<span class="gm-name">${escHtml(r.name)}</span>`}</div>
    ${menuHtml(r)}
  </div>
  <div class="gm-stats">${line.join('<span class="gm-sep">&middot;</span>')}</div>
  <div class="gm-flags">${marks}</div>
</div>`;
  }

  /* ---- Drawing ----------------------------------------------------------------------------- */
  // By #, a channel not sent keeps its place in the list with no number, as a player's list
  // would have it there once it is sent: so an arrow's one place is one row of this table.
  function sortValue(r, k) {
    switch (k) {
      case 'num': return B.items.indexOf(r);
      case 'name': return r.name.toLowerCase();
      case 'kind': return r.kind_label.toLowerCase();
      case 'status': return STATUS_RANK[r.status];
      case 'score': return r.score;
      case 'plays': return (r.plays.channel ? r.plays.channel.name : r.plays.text || '').toLowerCase();
      case 'output': return r.switch.on ? 0 : 1;
      case 'since': return r.since_sort;
      case 'format': return r.format_sort;
      case 'checked': return r.checked_sort;
      default: throw new Error(`a sort the page does not know: ${k}`);
    }
  }
  // The rows the search and filters leave, sorted. A row with nothing to sort on (ChannelBin's
  // own channels have no score) stays at the bottom either way; ties keep the order a player
  // gets them in.
  function visible() {
    const q = norm(st.q);
    const pos = new Map(B.items.map((r, i) => [r, i]));
    const rows = B.items.filter((r) => (!q || r.hay.includes(q)) && (!bar || bar.matches(r)));
    return rows.map((r) => ({ r, v: sortValue(r, st.sort) })).sort((a, b) => {
      if (a.v == null || b.v == null) return (a.v == null) - (b.v == null) || pos.get(a.r) - pos.get(b.r);
      const c = typeof a.v === 'string' ? a.v.localeCompare(b.v) : a.v - b.v;
      return c * st.dir || pos.get(a.r) - pos.get(b.r);
    }).map((x) => x.r);
  }
  const columns = () => [{ k: 'num', label: '#' }, { k: 'name', label: 'Channel' }]
    .concat(picker.shown().map((k) => ({ k, label: COLS[k] }))).concat([{ k: 'acts', label: '' }]);

  // duplicated from static/js/group-detail.js - the group page's cards-for-room decision
  // (dev/changelog/1503): a desktop window the table does not fit gets the phone's cards, with a
  // note saying why, rather than a table scrolling sideways inside its box.
  const tableOverflows = () => {
    const wrap = byId('ct-card').querySelector('.table-scroll');
    return !!wrap && wrap.clientWidth > 0 && wrap.scrollWidth > wrap.clientWidth + 1;
  };
  function setCardsForRoom(on) {
    const cardEl = byId('ct-card');
    cardEl.classList.toggle('gd-cards-for-room', on);
    const bar = cardEl.querySelector('.gd-phonebar');
    const old = bar.querySelector('.gd-room-note');
    if (old) old.remove();
    if (on) {
      bar.insertAdjacentHTML('beforeend', '<span class="gd-room-note tip-plain" data-tip="The table of '
        + 'channels does not fit this window - it would need a sideways scroll - so each channel is a card '
        + 'instead. Widen the window, or turn columns off, and the table comes back.">'
        + 'Cards: the table does not fit this window</span>');
    }
  }
  function drawCards(cut) {
    byId('ct-thead').innerHTML = '';
    byId('ct-tbody').innerHTML = '';
    const list = byId('ct-list');
    const digits = Math.max(2, ...cut.map((r) => String(r.num || '-').length));
    list.style.setProperty('--cnum-w', `calc(var(--fs-sm) * ${(digits * 0.62).toFixed(2)})`);
    list.innerHTML = cut.length ? cut.map(card).join('') : '<div class="empty-state">No channels match.</div>';
  }

  function fill() {
    if (!byId('ct-card')) return;
    const rows = visible();
    const cut = rows.slice(0, st.more);
    if (isPhone()) {
      setCardsForRoom(false);
      drawCards(cut);
    } else {
      // Drawn with the cards class off, so its box measures the real room; all of it lands in
      // one task, so a window that needs cards never paints the table.
      byId('ct-card').classList.remove('gd-cards-for-room');
      byId('ct-list').innerHTML = '';
      const cols = columns();
      byId('ct-thead').innerHTML = `<tr>${cols.map((c) => {
        if (c.k === 'acts') return '<th class="gd-c-acts"></th>';
        const on = st.sort === c.k;
        const tip = `${COL_TIPS[c.k] ? `${COL_TIPS[c.k]} ` : ''}Click to sort by it; click again to reverse.`;
        return `<th class="sortable${on ? ' sorted' : ''}" data-act="sort" data-k="${c.k}" data-tip="${escHtml(`${c.label}.\n${tip}`)}">${escHtml(c.label)}<span class="arr">${on ? ` ${icon(st.dir < 0 ? 'sort-desc' : 'sort-asc')}` : ''}</span></th>`;
      }).join('')}</tr>`;
      byId('ct-tbody').innerHTML = cut.length
        ? cut.map((r) => `<tr class="gd-row no-profile" data-row="${r.feed_id}">${cols.map((c) => cell(r, c.k)).join('')}</tr>`).join('')
        : `<tr><td colspan="${cols.length}" class="gd-empty">No channels match.</td></tr>`;
      const over = tableOverflows();
      if (over) drawCards(cut);
      setCardsForRoom(over);
    }
    const filtered = rows.length !== B.items.length;
    byId('ct-count').textContent = filtered ? `${rows.length} of ${B.items.length}` : String(B.items.length);
    byId('ct-shown').textContent = `Showing ${cut.length} of ${rows.length}${filtered ? ` (${B.items.length} in all)` : ''}`;
    byId('ct-more').innerHTML = rows.length > cut.length
      ? `<div class="rl-more"><button class="btn btn-sm" data-act="more">Show ${Math.min(PAGE, rows.length - cut.length)} more of ${rows.length - cut.length}</button></div>` : '';
    const label = st.sort === 'num' ? '#' : st.sort === 'name' ? 'Channel' : COLS[st.sort];
    byId('ct-chip-sort').innerHTML = `Sort: ${escHtml(label)} <span class="gm-dir">${icon(st.dir < 0 ? 'sort-desc' : 'sort-asc')}</span>`;
    const n = bar ? bar.count() : 0;
    const chip = byId('ct-chip-filter');
    chip.innerHTML = n ? `Filters <span class="gm-count">${n}</span>` : 'Filters';
    chip.className = `chip${n ? ' active' : ''}`;
    if (sheetRedraw) sheetRedraw();
  }
  function sortBy(k) {
    if (st.sort === k) st.dir = -st.dir;
    else { st.sort = k; st.dir = DESC_FIRST.has(k) ? -1 : 1; }
    st.more = PAGE;
  }

  // The phone's two sheets: a sheet is a modal, which style.css makes a bottom sheet at this width.
  // duplicated from static/js/group-detail.js - its openSort()/openFilters() are wired to that
  // page's own state and selection, so they cannot be called from here
  let sheetRedraw = null;
  const sheetRow = (attrs, label, mark) => `<button class="sheet-act" type="button" ${attrs}><span>${escHtml(label)}</span>${mark ? `<span class="gm-tick">${mark}</span>` : ''}</button>`;
  function openSheet(title, draw, onClick, footer) {
    const body = document.createElement('div');
    const redraw = () => { body.innerHTML = draw(); };
    redraw();
    body.addEventListener('click', (e) => { if (onClick(e) !== false) { fill(); redraw(); } });
    buildModal({ title, body, footer, onClose: () => { sheetRedraw = null; } });
    sheetRedraw = redraw;
  }
  function openSortSheet() {
    const keys = ['num', 'name'].concat(picker.shown());
    openSheet('Sort by', () => keys.map((k) => sheetRow(`data-sortpick="${k}"`, k === 'num' ? 'Channel number' : k === 'name' ? 'Channel' : COLS[k],
      st.sort === k ? (st.dir < 0 ? 'High to low' : 'Low to high') : '')).join(''),
    (e) => { const b = e.target.closest('[data-sortpick]'); if (!b) return false; sortBy(b.dataset.sortpick); return true; },
    [{ label: 'Close', class: 'btn', onClick: (c) => c() }]);
  }
  function openFilterSheet() {
    if (!bar) return;
    openSheet('Filters', () => {
      let h = '';
      DIMS.forEach((d) => {
        if (d.available && !d.available()) return;
        h += `<div class="gm-sheet-sec">${escHtml(d.label)}</div>${d.values().map((o) => {
          const op = bar.opOf(d.k, o.v);
          return `<div class="gm-fval">${sheetRow(`data-fpick="${escHtml(d.k)}" data-fpickval="${escHtml(o.v)}"`, o.label, op === 'is' ? icon('ok') : '')}${bar.opHtml(d.k, o.v, o.label)}</div>`;
        }).join('')}`;
      });
      return `${h}<div class="gm-sheet-sec">Fields on each card</div><p class="text-muted small">Each card shows its score, what it is and the account a play comes from; its switch and Preview are in its menu. The Columns list a desktop has is not on a phone.</p>`;
    }, (e) => {
      const op = e.target.closest('[data-fop]');
      const pick = e.target.closest('[data-fpick]');
      if (op) bar.toggle(op.dataset.fdim, op.dataset.fval, op.dataset.fop);
      else if (pick) bar.toggle(pick.dataset.fpick, pick.dataset.fpickval);
      else return false;
      bar.render();
      return true;
    }, [
      { label: 'Clear all', class: 'btn', onClick: () => { bar.clear(); bar.render(); fill(); } },
      { label: 'Done', class: 'btn btn-primary', onClick: (c) => c() },
    ]);
  }

  /* ---- Saving ------------------------------------------------------------------------------ */
  // The page again from the server: the head and the bar swapped, the boot block read anew and
  // the table redrawn over the search, filters and sort the person set. A category that is gone
  // goes back to the list.
  //
  // One swap of the page at a time, the check's poll included: a poll that left before a change
  // was saved would otherwise come back after that change's own refresh and draw the older rows
  // over it. Each waits for the one before it, so the last to finish is the last that asked.
  let swaps = Promise.resolve();
  const inTurn = (swap) => {
    const run = swaps.then(swap);
    swaps = run.catch(() => {});
    return run;
  };
  const refresh = () => inTurn(swapPage);
  async function swapPage() {
    let doc;
    try {
      doc = await swapFromServer(['.gd-head', '#ct-bar', '#ct-note', '#ct-fills', '#ct-barcard', '#ct-check', '#ct-history']);
    } catch (err) {
      followHref(null, listUrl());
      return;
    }
    const next = readBootJson('ct-boot', null, doc);
    // The card itself exists only while the category holds something: a change that empties it
    // or fills an empty one is a fresh page.
    if (!next || !next.items.length !== !B.items.length) { window.location.reload(); return; }
    B = { ...next, columns: B.columns, columns_pref: B.columns_pref };
    fill();
  }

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

  const itemOf = (t) => B.items.find((r) => String(r.id) === t.dataset.id);
  const catUrl = (tail) => `/api/iptv-output/arrange/categories/${cat().id}/${tail}`;

  function namedToast(done, isCat) {
    if (loginId()) {
      return done.renamed ? `Sent to ${loginName()}'s player as ${done.name}.${onlyFor()}`
        : `${loginName()} gets Everyone's name for it again, ${done.name}.`;
    }
    return done.renamed || (isCat && (cat().made || cat().dynamic)) ? `Players are sent it as ${done.name}.`
      : `Players are sent its ${isCat ? 'name as it arrives' : 'real name'} again, ${done.name}.`;
  }

  // `r` is a channel's row, or null for the category itself.
  function askName(r) {
    const isCat = !r;
    const c = cat();
    const current = isCat ? c.name : r.name;
    const real = isCat ? c.source : r.real;
    const url = isCat ? catUrl('name') : `/api/iptv-output/arrange/items/${r.id}/name`;
    const lead = loginId()
      ? `The name ${escHtml(loginName())}'s IPTV player shows for ${isCat ? 'this category' : 'it'}. Everyone else keeps "${escHtml(isCat ? c.everyone_name : r.everyone)}".`
      : (isCat ? 'The name every IPTV player shows for this category.'
        : "The name every IPTV player shows for it. ChannelBin's own pages keep the real name.");
    const body = `<p class="card-note">${lead}</p>
${real ? `<p class="card-note">${isCat ? 'It arrives as' : 'In ChannelBin'}: <strong>${escHtml(real)}</strong></p>` : ''}
<input class="form-control" id="ct-name-in" maxlength="${B.name_max}" value="${escHtml(current)}" aria-label="${isCat ? 'Category name' : 'Name'} on the IPTV output">`;
    const save = (close, name) => saved(url, { name }, (done) => namedToast(done, isCat)).then((ok) => { if (ok) close(); });
    const own = isCat ? c.own_name : r.own_name;
    const back = loginId() ? own : (isCat ? c.renamed && !c.made && !c.dynamic : r.renamed_all);
    const footer = [];
    if (back) {
      footer.push({ label: loginId() ? "Use Everyone's name" : (isCat ? 'Use the name it arrives with' : 'Use the real name'), class: 'btn',
        onClick: (close) => { save(close, null); return false; } });
    }
    footer.push({ label: 'Cancel', class: 'btn' });
    footer.push({ label: 'Save', class: 'btn btn-primary', onClick: (close) => {
      const value = modal.querySelector('#ct-name-in').value.trim();
      if (!value) { fail({ message: 'Type a name.' }); return false; }
      save(close, value);
      return false;
    } });
    const modal = buildModal({ title: `Rename ${current}`, body, footer, panelClass: 'modal-xwide' });
    const input = modal.querySelector('#ct-name-in');
    input.select();
    input.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      modal.querySelector('.modal-foot .btn-primary').click();
    });
  }

  // On a sorted category the server saves the sorted order first and switches it to Manual,
  // and says so.
  const moveItem = (r, where, categoryId = cat().id, said = null) => saved(`/api/iptv-output/arrange/items/${r.id}/move`,
    { category: categoryId, ...where }, (done) => {
      if (said) return said(done);
      return done.manual ? `Players get them by is Manual now, starting from the order it showed. ${r.name} moved.` : '';
    });

  // One press of an arrow moves a channel exactly one place, sent or not.
  function stepItem(r, dir) {
    const list = recorded();
    const i = list.indexOf(r);
    const j = i + dir;
    if (i < 0 || j < 0 || j >= list.length) return null;
    if (dir > 0) return moveItem(r, { place: 'after', after: list[j].id });
    return moveItem(r, j === 0 ? { place: 'top' } : { place: 'after', after: list[j - 1].id });
  }

  function askMove(r) {
    const here = cat().id;
    const cats = B.categories.map((c) => `<option value="${c.id}"${c.id === here ? ' selected' : ''}>${escHtml(c.name)}</option>`).join('');
    const places = (cid) => ['<option value="bottom">At the bottom</option>', '<option value="top">At the top</option>']
      .concat(cid === here ? recorded().filter((x) => x !== r).map((x) => `<option value="after:${x.id}">After ${escHtml(x.name)}</option>`) : []).join('');
    const body = `<p class="card-note">${loginId() ? `Where ${escHtml(loginName())}'s IPTV player lists it. Everyone else is unchanged.`
      : 'Where every IPTV player lists it. In a category whose channels are sorted, it goes where the sort puts it.'}</p>
<p class="card-note"><label for="ct-move-cat">Category</label></p>
<select class="form-control" id="ct-move-cat">${cats}</select>
<p class="card-note"><label for="ct-move-at">Where in it</label></p>
<select class="form-control" id="ct-move-at">${places(here)}</select>`;
    const modal = buildModal({ title: `Move ${r.name}`, body, panelClass: 'modal-xwide', footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Move', class: 'btn btn-primary', onClick: (close) => {
        const cid = Number(modal.querySelector('#ct-move-cat').value);
        const at = modal.querySelector('#ct-move-at').value;
        const where = at.startsWith('after:') ? { place: 'after', after: Number(at.slice(6)) } : { place: at };
        moveItem(r, where, cid, (done) => `${r.name} is in ${done.category}.${onlyFor()}`).then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
    modal.querySelector('#ct-move-cat').addEventListener('change', (e) => {
      modal.querySelector('#ct-move-at').innerHTML = places(Number(e.target.value));
    });
  }

  // A channel's own switch: set_on_output() for every login. Turning one off ends its plays, so
  // it asks first while anyone watches it.
  async function setOn(feed, on, input) {
    const r = B.items.find((x) => x.feed_id === feed);
    const watchers = r.watching || 0;
    // A channel or a group is in the TV Guide too; ChannelBin's own channels are not.
    const inGuide = r.kind === 'channel' || r.kind === 'group';
    const stays = inGuide ? ' It stays in your TV Guide.' : '';
    if (!on && watchers) {
      const ok = await confirmModal({
        title: `Turn off ${r.name}?`,
        message: `${r.name} is taken off the IPTV output.${stays}`,
        consequence: `${players(watchers)} watching it right now ${watchers === 1 ? 'is' : 'are'} cut.`,
        confirmLabel: 'Turn off',
      });
      if (!ok) { if (input) input.checked = true; return; }
    }
    const ok = await saved(`/api/iptv-output/rows/${feed}`, { on }, (d) => {
      const cut = d.cut ? ` ${players(d.cut)} watching it ${d.cut === 1 ? 'was' : 'were'} cut.` : '';
      if (on) {
        return inGuide ? `${r.name} is back on the IPTV output, as the same channel it was before.`
          : `${r.name} is on the IPTV output. An IPTV player shows it the next time it refreshes its channel list.`;
      }
      return `${r.name} is off the IPTV output.${stays} An IPTV player drops it the next time it refreshes its channel list.${cut}`;
    });
    if (!ok && input) input.checked = !on;
  }

  // Hiding the category ends the plays of its channels (16.10), so it asks first when any is
  // being watched and names how many it cuts.
  async function setHidden(hidden) {
    const c = cat();
    const watching = B.items.reduce((a, r) => a + (r.watching || 0), 0);
    if (hidden && watching) {
      const ok = await confirmModal({
        title: `Hide ${c.name}?`,
        message: `${c.name} is no longer sent to IPTV players, and the channels after it move up a number.`,
        consequence: `${players(watching)} watching a channel in it right now ${watching === 1 ? 'is' : 'are'} cut.`,
        confirmLabel: 'Hide',
      });
      if (!ok) return;
    }
    await saved(catUrl('hidden'), { hidden }, (done) => {
      const cut = done.cut ? ` ${players(done.cut)} watching ${done.cut === 1 ? 'was' : 'were'} cut.` : '';
      return hidden ? `${c.name} is hidden from IPTV players. Its channels keep their own switches.${cut}`
        : `${c.name} is sent to IPTV players again, in its place in the list.`;
    });
  }

  async function setItemSort(key, dir) {
    const sel = byId('ct-order');
    if (sel && sel.dataset.was === 'manual' && key !== 'manual') {
      const ok = await confirmModal({
        title: 'Sort these channels?',
        message: 'Players get them in the new order. Picking Manual again later starts from the sorted order, not the order you made by hand.',
        confirmLabel: 'Sort them',
      });
      if (!ok) { sel.value = 'manual'; return; }
    }
    const was = sel ? sel.dataset.was : '';
    const ok = await saved(catUrl('sort'), { sort: key, dir },
      key === 'manual' ? 'They keep the order they had, and the arrows move them by hand.' : 'Players get them in the new order.');
    // A refused save leaves the stored order: the select says that one again.
    if (!ok && sel && sel.isConnected && was) sel.value = was;
  }

  // A category a search fills: nothing in it was put there by hand, so nothing is asked about
  // where its channels go. They stop being sent from it.
  async function askDeleteDynamic() {
    const c = cat();
    const sent = B.items.filter((r) => r.sent).length;
    const yes = await confirmModal({
      title: `Delete ${c.name}`,
      message: `${c.name} and its search are deleted, with its history.`,
      consequence: sent ? `IPTV players lose the ${sent} channel${sent === 1 ? '' : 's'} they get from it the next time they refresh their channel list. The channels themselves stay in ChannelBin.` : '',
      confirmLabel: 'Delete',
      danger: true,
    });
    if (!yes) return;
    try {
      await post(catUrl('delete'), { to: 'home' });
      showToastAfterLoad(`${c.name} was deleted.`);
      followHref(null, listUrl());
    } catch (err) {
      fail(err);
    }
  }

  // Leaving a channel out, or putting it back, runs the search again, which is what writes the
  // line in the category's history. A play of it is never cut.
  function setLeftOut(t, leftOut) {
    if (blocked(t)) return null;
    const r = B.items.find((x) => String(x.member) === t.dataset.member);
    return saved(`/api/iptv-output/arrange/members/${r.member}/left-out`, { left_out: leftOut }, () => (leftOut
      ? `${r.name} is left out of ${cat().name}. An IPTV player drops it the next time it refreshes its channel list; one watching it now keeps watching.`
      : `${r.name} is back in ${cat().name}${r.matches ? '' : ', and is sent again once the search finds it'}.`));
  }

  // A channel group added by hand (DESIGN-output-feed.md 17.13): it plays as one channel with
  // failover, and stays whatever the search finds until it is taken out.
  function addGroup(t) {
    if (blocked(t)) return;
    const groups = B.groups || [];
    if (!groups.length) {
      showToast('There is no channel group to add. Make one under Channel Groups first, or every one you have is already here.', { type: 'info' });
      return;
    }
    const body = `<div class="gd-fset">${fieldRow({
      label: 'Channel group',
      meta: 'IPTV players get it as one channel. It plays the best channel in the group and moves to another when the stream drops.',
      control: `<select class="form-control" id="ct-add-group" aria-label="Channel group">${groups.map((g) => `<option value="${g.id}">${escHtml(g.name)}</option>`).join('')}</select>`,
      wide: true,
    })}</div>
<p class="card-note">It stays in ${escHtml(cat().name)} whatever the search finds, until you take it out. Its channels are not taken out of the category: one the search finds by itself is still listed beside the group, and Leave out drops it.${B.bar && B.bar.set ? ' The bar still applies: it is judged by the channel it would play from.' : ''} The group does not need to be in your TV Guide.</p>`;
    const modal = buildModal({ title: `Add a channel group to ${cat().name}`, body, panelClass: 'modal-xwide', footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Add', class: 'btn btn-primary', onClick: (close) => {
        const id = Number(modal.querySelector('#ct-add-group').value);
        saved(catUrl('groups'), { group_id: id }, (done) => {
          const r = done.refresh || {};
          if (r.queued) return `${done.group} was added. It joins once ${r.waiting_for} finishes and the search runs again.`;
          if (r.joined) return `${done.group} is in ${cat().name}. An IPTV player lists it the next time it refreshes its channel list.`;
          return `${done.group} was added, and is held back for now. Its Status says why.`;
        }).then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
  }
  function removeGroup(t) {
    if (blocked(t)) return null;
    const r = B.items.find((x) => String(x.member) === t.dataset.member);
    return saved(`/api/iptv-output/arrange/members/${r.member}/taken-out`, {}, (done) => {
      // The search decides whether it stays, and that is not known while the refresh waits.
      if ((done.refresh || {}).queued) return `${r.name} is no longer added by you. Whether it stays is decided once ${done.refresh.waiting_for} finishes and the search runs again.`;
      return done.stays
        ? `${r.name} stays in ${cat().name}: the category's search finds it too. Leave it out to keep it from IPTV players.`
        : `${r.name} was taken out of ${cat().name}. An IPTV player drops it the next time it refreshes its channel list; one watching it now keeps watching.`;
    });
  }

  async function runSearchNow(t) {
    if (blocked(t)) return;
    await saved(catUrl('refresh'), {}, (done) => {
      if (done.queued) return `Waiting to refresh: ${done.waiting_for} is running. The search runs by itself when that finishes.`;
      if (done.error) return '';
      const n = (done.joined || 0) + (done.left || 0) + (done.no_longer_match || 0);
      const gone = done.no_longer_match ? `, ${done.no_longer_match} left out by you no longer match` : '';
      return n ? `The search ran: ${done.joined} joined, ${done.left} left${gone}.` : 'The search ran. Nothing joined or left.';
    });
  }

  /* ---- The bar and the health check (DESIGN-output-feed.md 17.7, 17.8) --------------------- */
  function editBar(t) {
    if (blocked(t)) return;
    const b = B.bar;
    const heights = b.heights.map((h) => `<option value="${h}"${b.min_height === h ? ' selected' : ''}>${h}p or higher</option>`).join('');
    const body = `<div class="gd-fset">${fieldRow({
      label: 'Alive',
      meta: 'Only channels that passed their latest health check. One that fails a check leaves, and comes back on the next check it passes.',
      control: `<label class="switch"><input type="checkbox" id="ct-bar-alive" aria-label="Passed its last health check"${b.alive ? ' checked' : ''}><span class="knob"></span></label>`,
    })}${fieldRow({
      label: 'Score at least',
      meta: 'A health score from 0 to 100, the number every page shows for a channel. Leave it empty for no score part.',
      control: `<input type="number" class="form-control" id="ct-bar-score" min="0" max="100" step="1" inputmode="numeric" aria-label="Score at least" value="${b.min_score == null ? '' : b.min_score}">`,
    })}${fieldRow({
      label: 'Picture',
      meta: 'The height its latest passing check measured.',
      control: `<select class="form-control" id="ct-bar-height" aria-label="Picture"><option value="">Any picture</option>${heights}</select>`,
    })}</div>
<p class="card-note">A channel that has never been checked waits outside the category until a check measures it, and the page says so. A channel someone is watching when it leaves keeps playing.</p>`;
    const modal = buildModal({ title: `The bar for ${cat().name}`, body, panelClass: 'modal-xwide', footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
        const raw = modal.querySelector('#ct-bar-score').value.trim();
        const score = raw === '' ? null : Number(raw);
        if (score !== null && (!Number.isInteger(score) || score < 0 || score > 100)) {
          showToast('A score for the bar is a whole number from 0 to 100, or empty.', { type: 'error' });
          return false;
        }
        const height = modal.querySelector('#ct-bar-height').value;
        saved(catUrl('bar'), { alive: modal.querySelector('#ct-bar-alive').checked, min_score: score,
          min_height: height ? Number(height) : null }, (done) => {
          const r = done.refresh || {};
          if (r.queued) return `The bar is saved. Waiting to judge the channels against it: ${r.waiting_for} is running.`;
          return `The bar is saved: ${r.joined || 0} joined, ${r.left || 0} left.`;
        }).then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
  }

  const jobApi = (tail) => `/api/channel-tests/on-demand/${B.check.job_id}/${tail}`;
  // A request to the check's own routes, then the page again from the server.
  async function checkDo(tail, body, said) {
    const after = async (msg) => {
      if (msg) showToast(msg);
      await refresh();
      watchCheck();
    };
    try {
      await post(jobApi(tail), body || {});
      await after(said);
    } catch (err) {
      // Another check holds the tester: offer to wait in line (dev/changelog/1900).
      if (offerCheckWait(err, () => post(jobApi(tail), { ...(body || {}), wait: true }),
        (res) => after(res.waiting ? res.message : said))) return;
      fail(err);
    }
  }

  function startCheck(t) {
    if (blocked(t)) return;
    const s = B.check.schedule || {};
    if (B.check.state !== 'scheduled_once') { checkDo('start', {}, 'The health check has started.'); return; }
    // Running a one-time check early would use up its schedule: the owner says which.
    buildModal({
      title: `Run ${B.check.name} now`,
      body: `<p>This check is scheduled to run at <strong>${escHtml(s.next_run_et || 'a time that is not known')}</strong>. Running it now does not change that unless you say so.</p>`,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Run and drop the schedule', class: 'btn', onClick: (c) => { c(); checkDo('start', { keep_schedule: false }, 'The health check has started.'); } },
        { label: 'Run and keep it', class: 'btn btn-primary', onClick: (c) => { c(); checkDo('start', { keep_schedule: true }, 'The health check has started.'); } },
      ],
    });
  }

  function editSchedule(t) {
    if (blocked(t)) return;
    const s = B.check.schedule || { mode: 'manual' };
    const body = document.createElement('div');
    const profiles = B.check.profiles.map((p) => `<option value="${p.id}"${p.id === B.check.profile_id ? ' selected' : ''}>${escHtml(p.name)}</option>`).join('');
    const mode = (v, label) => `<option value="${v}"${s.mode === v ? ' selected' : ''}>${label}</option>`;
    body.innerHTML = `<div class="gd-fset">${fieldRow({
      label: 'Schedule',
      meta: '<p><strong>None</strong> means no automatic schedule: it runs only from Check now. <strong>Recurring</strong> in the maintenance window runs after every channel group\'s check and carries on the next night from where it stopped.</p>',
      control: `<select class="form-control" id="ct-sched-mode" aria-label="Schedule">${mode('manual', 'None')}${mode('once', 'One time')}${mode('recur', 'Recurring')}</select>`,
    })}<div id="ct-sched-fields"></div>${fieldRow({
      label: 'Test profile',
      meta: 'How long each channel is tested and what counts as a pass. The default is Settings, Channel Testing.',
      control: `<select class="form-control" id="ct-sched-profile" aria-label="Test profile"><option value="">Default</option>${profiles}</select>`,
      wide: true,
    })}</div>`;
    const fields = mountScheduleFields({ host: body.querySelector('#ct-sched-fields'), templateId: 'ct-schedule-fields', prefix: 'ctsched' });
    fields.prefill({ oneoff_value: s.oneoff_value, oneoff_utc: s.oneoff_utc, recur_day: s.recur_day,
      recur_time: s.recur_time, use_window: s.use_window });
    fields.setMode(s.mode);
    body.querySelector('#ct-sched-mode').addEventListener('change', (e) => fields.setMode(e.target.value));
    buildModal({ title: `Schedule ${B.check.name}`, body, panelClass: 'modal-xwide', footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
        // The profile and the schedule are two requests, as on a channel group's page: one
        // failing must not swallow the other.
        const reqs = [];
        const profile = body.querySelector('#ct-sched-profile').value || null;
        if (String(profile || '') !== String(B.check.profile_id == null ? '' : B.check.profile_id)) {
          reqs.push(post(jobApi('profile'), { profile_id: profile }));
        }
        const picked = body.querySelector('#ct-sched-mode').value;
        if (picked === 'manual') {
          if (s.mode !== 'manual') reqs.push(post(jobApi('unschedule'), {}));
        } else {
          const p = fields.payload();
          if (p && p.error) { showToast(p.error, { type: 'error' }); return false; }
          reqs.push(post(jobApi('reschedule'), p));
        }
        Promise.all(reqs).then(() => { close(); showToast('The schedule is saved.'); return refresh(); }).catch(fail);
        return false;
      } },
    ] });
  }

  // While the check runs, its card, the bar's counts and the table follow it every 15 seconds.
  // Not refresh(): a poll that fails (a restart, a dropped connection) is tried again at the
  // next tick and never leaves the page, and it swaps nothing a person may have open (the
  // history's lines), only what the check itself moves.
  let checkTimer = null;
  const pollCheck = () => inTurn(swapCheck);
  async function swapCheck() {
    if (document.querySelector('.modal-panel')) return;
    let doc;
    try {
      doc = await swapFromServer(['#ct-barcard', '#ct-check']);
    } catch (err) {
      return;
    }
    const next = readBootJson('ct-boot', null, doc);
    if (next && next.items.length) {
      B = { ...next, columns: B.columns, columns_pref: B.columns_pref };
      fill();
    }
    watchCheck();
  }
  function watchCheck() {
    const card = byId('ct-check');
    // A run waiting in line starts by itself, so the card is watched for that too.
    const running = !!(card && (card.dataset.running || card.querySelector('#check-waiting')));
    if (running && !checkTimer) {
      checkTimer = setInterval(pollCheck, 15000);
    } else if (!running && checkTimer) {
      clearInterval(checkTimer);
      checkTimer = null;
    }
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
      const res = await jsonFetch(`/api/iptv-output/arrange/changes/${row.dataset.change}`);
      const lines = res.rows.map((r) => `<div class="gd-sub"><strong>${escHtml(r.label)}:</strong> ${escHtml(r.name)}${r.group ? ' <span class="text-muted">channel group</span>' : ''}${r.reason ? ` <span class="text-muted">(${escHtml(r.reason)})</span>` : ''}</div>`);
      if (res.total > res.rows.length) lines.push(`<div class="gd-sub text-muted">And ${res.total - res.rows.length} more. The counts above open a search of them all.</div>`);
      box.innerHTML = lines.join('');
      box.dataset.loaded = '1';
    } catch (err) {
      fail(err);
    }
  }

  function askDelete() {
    if (cat().dynamic) { askDeleteDynamic(); return; }
    const c = cat();
    const held = c.held;
    const others = B.categories.filter((x) => x.id !== c.id).map((x) => `<option value="${x.id}">${escHtml(x.name)}</option>`).join('');
    const one = held === 1;
    const body = `<p>${held ? `${escHtml(c.name)} has ${held} channel${one ? '' : 's'} in it. Where should ${one ? 'it' : 'they'} go?` : `${escHtml(c.name)} has nothing in it.`}</p>
${held ? `<select class="form-control" id="ct-del-to" aria-label="Where what is in it goes"><option value="home">Back to the category each one arrived in</option>${others}</select>` : ''}
${c.login_held ? `<p class="card-note">${c.login_held} channel${c.login_held === 1 ? '' : 's'} moved here for a login go${c.login_held === 1 ? 'es' : ''} back to where everyone else has ${c.login_held === 1 ? 'it' : 'them'}.</p>` : ''}
<p class="card-note">An IPTV player that had this category stops showing it the next time it refreshes its channel list.</p>`;
    const modal = buildModal({ title: `Delete ${c.name}`, body, panelClass: 'modal-xwide', footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Delete', class: 'btn btn-danger', onClick: () => {
        const sel = modal.querySelector('#ct-del-to');
        const to = !sel || sel.value === 'home' ? 'home' : Number(sel.value);
        post(catUrl('delete'), { to }).then(() => {
          showToastAfterLoad(`${c.name} was deleted.`);
          followHref(null, listUrl());
        }).catch(fail);
        return false;
      } },
    ] });
  }

  async function forget() {
    const c = cat();
    const yes = await confirmModal({
      title: `Forget ${c.source}`,
      message: `ChannelBin stops keeping a place for "${c.source}". If it arrives again later it comes back as a new category at the end of the list.`,
      confirmLabel: 'Forget',
      danger: true,
    });
    if (!yes) return;
    try {
      await post(catUrl('forget'), {});
      showToastAfterLoad(`"${c.source}" was forgotten.`);
      followHref(null, listUrl());
    } catch (err) {
      fail(err);
    }
  }

  const catMoved = (done, end) => `${done.manual ? 'Sort categories by is Manual now, starting from the order it showed. ' : ''}`
    + `${cat().name} is at the ${end} of the list.${onlyFor()}`;

  const putBack = (what, id, said) => saved(`/api/iptv-output/arrange/logins/${loginId()}/back`, { what, id }, said);

  // A menu item kept for Everyone, shown disabled while arranging for a login: says why.
  const blocked = (t) => {
    if (t.getAttribute('aria-disabled') !== 'true') return false;
    showToast(t.dataset.why, { type: 'info' });
    return true;
  };

  /* ---- Events ------------------------------------------------------------------------------ */
  const ACTS = {
    sort: (t) => sortBy(t.dataset.k),
    more: () => { st.more += PAGE; },
    'ct-sortsheet': () => openSortSheet(),
    'ct-filtersheet': () => openFilterSheet(),
    preview: (t) => previewFrom(t),
    'item-flip': (t) => {
      const r = B.items.find((x) => String(x.feed_id) === t.dataset.id);
      return setOn(r.feed_id, !r.switch.on, null);
    },
    'item-rename': (t) => { if (!blocked(t)) askName(itemOf(t)); },
    'item-clear': (t) => saved(`/api/iptv-output/arrange/items/${t.dataset.id}/name`, { name: null }, (done) => namedToast(done, false)),
    'item-move': (t) => askMove(itemOf(t)),
    'item-up': (t) => stepItem(itemOf(t), -1),
    'item-down': (t) => stepItem(itemOf(t), 1),
    'item-top': (t) => moveItem(itemOf(t), { place: 'top' }),
    'item-bottom': (t) => moveItem(itemOf(t), { place: 'bottom' }),
    'item-back-cat': (t) => putBack('item-category', Number(t.dataset.id), `${itemOf(t).name} is back where Everyone has it.`),
    'item-home': (t) => {
      const r = itemOf(t);
      return moveItem(r, { place: 'bottom' }, r.home_id, (done) => `${r.name} is back in ${done.category}.`);
    },
    'cat-rename': () => askName(null),
    'cat-clear': () => saved(catUrl('name'), { name: null }, (done) => namedToast(done, true)),
    'cat-hide': (t) => { if (!blocked(t)) setHidden(!cat().hidden); },
    'cat-top': () => saved(catUrl('move'), { place: 'top' }, (done) => catMoved(done, 'top')),
    'cat-bottom': () => saved(catUrl('move'), { place: 'bottom' }, (done) => catMoved(done, 'bottom')),
    'cat-back-order': () => putBack('category-order', cat().id, `${loginName()} follows Everyone's order in ${cat().name} again.`),
    'cat-delete': (t) => { if (!blocked(t)) askDelete(); },
    'cat-forget': (t) => { if (!blocked(t)) forget(); },
    'member-out': (t) => setLeftOut(t, true),
    'member-in': (t) => setLeftOut(t, false),
    'member-remove': (t) => removeGroup(t),
    'dyn-add-group': (t) => addGroup(t),
    'dyn-refresh': (t) => runSearchNow(t),
    'bar-edit': (t) => editBar(t),
    'check-start': (t) => startCheck(t),
    'check-stop': () => checkDo('stop', {}, 'Stopping the health check after the channel it is on.'),
    'check-force-cancel': () => confirmModal({
      title: 'Force cancel check',
      message: 'This check is marked as running, but nothing is running it. Marking it stopped lets it run again; a recurring schedule keeps going.',
      confirmLabel: 'Force cancel',
    }).then((ok) => (ok ? checkDo('force-cancel') : null)),
    'check-schedule': (t) => editSchedule(t),
    'cancel-wait': (t) => cancelCheckWait(t.dataset.url, async () => {
      showToast('The waiting run was cancelled.');
      await refresh();
      watchCheck();
    }),
    'hist-open': (t) => toggleHistory(t),
    'ct-order-dir': (t) => setItemSort(byId('ct-order').value, -Number(t.dataset.dir)),
  };

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-act]');
    if (!t || !ACTS[t.dataset.act] || t.matches('input')) return;
    e.preventDefault();
    const out = ACTS[t.dataset.act](t);
    if (!(out instanceof Promise)) fill();
  });
  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t.id === 'ct-who') {
      const url = new URL(location.href);
      if (t.value) url.searchParams.set('login', t.value); else url.searchParams.delete('login');
      followHref(null, url.toString());
    } else if (t.id === 'ct-order') {
      setItemSort(t.value, t.value === 'score' || t.value === 'added' ? -1 : 1);
    } else if (t.dataset.act === 'item-on') {
      setOn(Number(t.dataset.id), t.checked, t);
    }
  });
  const q = byId('ct-q');
  if (q) q.addEventListener('input', () => { st.q = q.value; st.more = PAGE; fill(); });
  if (bar) bar.render();
  watchCheck();
  MOBILE_MQ.addEventListener('change', () => fill());
  // Within the desktop arrangement the room changes without the breakpoint moving, and a font
  // arriving late changes the table's width (dev/changelog/1503): either re-decides the fit.
  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (!isPhone()) fill(); }, 120);
  });
  if (document.fonts && document.fonts.addEventListener) {
    document.fonts.addEventListener('loadingdone', () => { if (!isPhone()) fill(); });
  }
  fill();
})();
