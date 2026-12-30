/* One category of the IPTV output (templates/iptv_output_category.html, mockup 88; first built
   from mockup 76, dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1867): its channels as one
   table that is the phone's cards too (.pcard, design/standard.md 4.10, 4.11), its headers and
   Sort (static/js/sort-menu.js) a second way in to each other, a Columns popover
   (static/js/column-picker.js) and the + Filter bar (static/js/filter-bar.js). Players get them
   by, a setting of the order players get, is a second Sort in the category's head.

   Drawn from the boot block output_arrangement_view.category_context() writes. A change posts,
   then the head, the notes, the cards and the boot block are read again from the server's render
   of the page (swapFromServer), so the search, the filters and the sort a person set stay put.

   "Arranging for" is in the address (?login=<id>); every write sends it as `login`.

   A category built on a channel collection (B.category.dynamic, DESIGN-collections.md D5) is drawn by the
   same table: its rows have no arranged item (`id` 0), so they carry no arrows, rename or move,
   and a row's switch turns the channel off for IPTV players or back on (`member`, D20).

   A category of the owner's own (B.blocks, D23 to D25) is the same table again. In the order players
   get it, each channel collection is a block: a head of its own (blockHtml()) over the channels it
   brings, which have no arranged item either. B.things is the order the arrows step through, a
   block being one thing in it. Sorted, searched or filtered, the rows are a plain list. */
(() => {
  let B = readBootJson('ct-boot', null);
  if (!B) return;
  const $ = (sel, root = document) => root.querySelector(sel);
  const byId = (id) => document.getElementById(id);
  const { norm, badge } = channelTable;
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
  const OWN = !!B.blocks;
  const COLS = OWN ? { status: 'Status', score: 'Score', plays: 'Plays from', kind: 'What it is', from: 'Added as', also: 'Also in', output: 'On the output' }
    : DYNAMIC ? { status: 'Status', output: 'On the output', score: 'Score', format: 'Format', checked: 'Last checked', plays: 'Account', since: 'Since' }
    : { status: 'Status', score: 'Score', plays: 'Plays from', kind: 'What it is', output: 'On the output' };
  const COL_TIPS = {
    num: 'The channel number an IPTV player shows for it.',
    status: 'Whether IPTV players get it, and if not, why. Point at a badge for the reason.',
    plays: 'What a play would come from if an IPTV player tuned in right now. It can be a different channel the next time.',
    output: DYNAMIC ? 'Whether IPTV players get the channel from this category. Turned off, it stays in the channel collection and the collection\'s health check still tests it.'
      : OWN ? 'Off keeps this category from sending it. Another category that has it has its own switch.'
        : 'Off keeps it from IPTV players while it stays in your TV Guide.',
    from: 'By hand, or through a channel collection that keeps itself up to date.',
    also: 'The other categories that send it now. Players find it in each of them.',
    score: 'Its health score, 0-100, from every check and recording of it. A merged channel shows its best channel\'s.',
    since: 'When it came to be as its Status says: when it joined, went under the bar or came back.',
    format: 'The picture its latest health check that passed measured: its height and frames a second.',
    checked: 'When a health check last measured it, whichever check that was, and whether it passed.',
  };
  const STATUS_RANK = { in: 0, problem: 1, unlisted: 2, cathid: 3, off: 4, under: 5, waiting: 6, leftout: 7, nomatch: 8 };
  // The table's order, a view of it: Sort's keys, each its first way round and the words for
  // each way. A measurement starts highest first, the rest A to Z or oldest first.
  const AZ = { start: 1, up: 'A to Z', down: 'Z to A' };
  const SORT_KEYS = [
    { k: 'num', label: 'As players get them', start: 1, up: 'first to last', down: 'last to first' },
    { k: 'name', label: 'Channel', ...AZ },
    { k: 'status', label: 'Status', start: 1, up: 'included first', down: 'included last' },
    { k: 'score', label: 'Score', start: -1, up: 'lowest first', down: 'highest first' },
  ].concat(DYNAMIC ? [
    { k: 'format', label: 'Format', start: -1, up: 'lowest first', down: 'highest first' },
    { k: 'checked', label: 'Last checked', start: -1, up: 'oldest first', down: 'newest first' },
    { k: 'plays', label: 'Account', ...AZ },
    { k: 'since', label: 'Since', start: 1, up: 'oldest first', down: 'newest first' },
    { k: 'output', label: 'On the output', start: 1, up: 'on first', down: 'off first' },
  ] : [
    { k: 'plays', label: 'Plays from', ...AZ },
    { k: 'kind', label: 'What it is', ...AZ },
    ...(OWN ? [{ k: 'from', label: 'Added as', ...AZ }, { k: 'also', label: 'Also in', ...AZ }] : []),
    { k: 'output', label: 'On the output', start: 1, up: 'on first', down: 'off first' },
  ]);

  // The category's two tabs (DESIGN-collections.md D13), each with its own address.
  initTabs(byId('ct-tabs'), {
    param: 'tab',
    onSelect: (id) => {
      document.querySelectorAll('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; });
    },
  });

  // `folds` are the blocks closed on this page, by entry.
  const st = { sort: 'num', dir: 1, q: '', more: PAGE, folds: new Set() };
  const sortMenu = createSortMenu({
    btnEl: byId('ct-sort-btn'), menuEl: byId('ct-sort-menu'), keys: SORT_KEYS, state: { k: 'num', dir: 1 },
    onChange: (s) => { st.sort = s.k; st.dir = s.dir; st.more = PAGE; fill(); },
  });
  const picker = createColumnPicker({
    menuEl: byId('ct-colmenu'), columns: Object.keys(COLS), labels: COLS, off: OWN ? ['kind', 'from'] : [],
    stored: B.columns, prefKey: B.columns_pref, onChange: () => fill(),
  });
  const kinds = () => channelTable.kinds(B.items);
  const DIMS = [
    { k: 'status', label: 'Status', values: () => Object.entries(B.status_words).map(([v, w]) => ({ v, label: w[1] })),
      match: (r, v) => r.status === v },
    { k: 'kind', label: 'What it is', values: kinds, match: (r, v) => r.kind_label === v, available: () => kinds().length > 1 },
    ...(OWN ? [{ k: 'from', label: 'Added as', values: () => [...new Set(B.items.map((r) => r.from))].sort().map((v) => ({ v, label: v })), match: (r, v) => r.from === v }] : []),
  ];
  const bar = byId('ct-chips') ? createFilterBar({
    chipsEl: byId('ct-chips'), menuEl: byId('ct-fmenu'), dims: DIMS, rows: () => B.items,
    note: 'Choices inside one filter are an "or"; different filters are an "and".',
    onChange: () => { st.more = PAGE; fill(); },
  }) : null;

  // The arrows move a channel only while the table is in the order a player gets it: sorted by
  // #, with nothing searched or filtered.
  const canMove = () => st.sort === 'num' && st.dir === 1 && !norm(st.q) && !(bar && bar.count());
  // What the arrows move, in the order players get it: the rows, and in a category of the owner's
  // own each collection's block among them.
  const blockOf = (id) => (B.blocks || []).find((b) => String(b.id) === String(id));
  const thingOf = (id) => blockOf(id) || B.items.find((r) => String(r.id) === String(id));
  const recorded = () => (OWN ? B.things.map(thingOf) : B.items.filter((r) => r.id));

  /* ---- Cells ------------------------------------------------------------------------------- */
  const statusBadge = (r) => channelTable.statusBadge(B.status_words, r);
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
  // The Score, Format and Last checked cells, drawn as a channel collection's page draws them
  // (static/js/channel-table.js), each with the part of the bar its channel misses.
  const miss = (r, part) => (r.miss && r.miss[part]) || '';
  const formatHtml = (r) => channelTable.formatHtml(r, { miss: miss(r, 'picture') });
  const checkedHtml = (r) => channelTable.checkedHtml(r, { whose: "This category's", miss: miss(r, 'alive') });
  const scoreHtml = (r) => channelTable.scoreHtml(r, { miss: miss(r, 'score'), noneTip: ", and ChannelBin's own channels have none" });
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
    return `<label class="switch tip-plain" data-tip="${escHtml(tip)}"><input type="checkbox" data-act="item-on" data-id="${r.feed_id}"${r.member ? ` data-member="${r.member}"` : ''} aria-label="${escHtml(r.name)} on the IPTV output"${s.on ? ' checked' : ''}${s.can ? '' : ' disabled'}><span class="knob"></span></label>`;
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
  // A row with no item of its own is found by its feed id.
  const rowRef = (r) => `data-id="${r.id}"${r.id ? '' : ` data-feed="${r.feed_id}"`}`;
  const menuBtn = (act, label, r, o = {}) => `<button class="menu-item${o.danger ? ' danger' : ''}" data-act="${act}" ${rowRef(r)}${o.disabled ? ' disabled' : ''}${o.why ? ` aria-disabled="true" data-why="${escHtml(o.why)}"` : ''}>${escHtml(label)}</button>`;
  const EVERYONE_WHY = 'What is in a category is the same for every login. Pick Everyone in Arranging for to change it.';
  const moveItems = (r, stay) => [menuBtn('item-up', 'Move up', r, { disabled: r.first || stay }),
    menuBtn('item-down', 'Move down', r, { disabled: r.last || stay }),
    menuBtn('item-top', `Move to the top of ${cat().name}`, r, { disabled: r.first || stay }),
    menuBtn('item-bottom', `Move to the bottom of ${cat().name}`, r, { disabled: r.last || stay })];
  const outItem = (r) => menuBtn('item-out', `Take out of ${cat().name}`, r, { danger: true, why: loginId() ? EVERYONE_WHY : '' });
  // What was put in a category is somewhere else for everyone or for nobody; a TV Guide row may
  // have a category of its own for one login.
  const elsewhereItem = (r) => menuBtn('item-move', 'Move to another category...', r, { why: r.entry && loginId() ? EVERYONE_WHY : '' });
  const kebab = (r, items) => `<span class="menu-wrap"><button class="btn btn-sm btn-icon" data-menu aria-label="More actions for ${escHtml(r.name)}">${icon('more')}</button>
      <div class="menu pop-left">${items.join('')}</div></span>`;
  function menuHtml(r) {
    const stay = !canMove();
    const m = [];
    // On a phone the card has no switch or Preview button: both are here.
    if (r.switch.can) m.push(`<button class="menu-item" data-act="item-flip" data-id="${r.feed_id}">${r.switch.on ? 'Turn off for players' : 'Turn on for players'}</button>`);
    r.previews.forEach((p) => m.push(`<button class="menu-item" ${previewAttrs(p)}>${escHtml(r.previews.length > 1 ? `Preview ${p.name}` : 'Preview')}</button>`));
    if (r.id) {
      m.push('<div class="sep"></div>');
      m.push(r.renamable ? menuBtn('item-rename', 'Rename', r)
        : menuBtn('item-rename', 'Rename (ChannelBin names this one)', r, { why: 'ChannelBin names its own channels, so this one keeps its name. Its category can be renamed.' }));
      m.push(elsewhereItem(r));
      m.push('<div class="sep"></div>', ...moveItems(r, stay));
      const backs = [];
      if (r.own_name) backs.push(menuBtn('item-clear', "Use Everyone's name", r));
      else if (!loginId() && r.renamed_all) backs.push(menuBtn('item-clear', 'Use the real name', r));
      if (r.own_cat) backs.push(menuBtn('item-back-cat', "Put back in Everyone's category", r));
      else if (!loginId() && r.home_id) backs.push(menuBtn('item-home', `Put back in ${r.home_name}`, r));
      if (backs.length) m.push('<div class="sep"></div>', ...backs);
      if (r.entry) m.push('<div class="sep"></div>', outItem(r));
    } else if (r.block) {
      const block = B.blocks.find((b) => b.entry === r.block);
      m.push('<div class="sep"></div>', menuBtn('item-rename', 'Rename', r, { why: r.renamable ? '' : `A channel that ${r.from} brings has one name here for every login. Pick Everyone in Arranging for to change it.` }));
      if (!loginId() && r.renamed_all) m.push(menuBtn('item-clear', 'Use the real name', r));
      if (block) m.push(`<a class="menu-item" href="${escHtml(block.url)}">Leave it out of ${escHtml(block.name)} ${icon('forward')}</a>`);
    }
    return kebab(r, m);
  }
  // The phone card's one line under the name (.pc-only): its number, score and what it is, and
  // for a category a search fills its picture and last check, then the account a play comes from.
  // Under its collection's block the card does not say again where it comes from.
  function phoneLine(r, subs) {
    const line = [escHtml(r.num ? `#${r.num}` : 'Not sent')];
    if (r.score != null) line.push(scoreHtml(r));
    line.push(...[r.kind_text].concat(subs).map(escHtml));
    if (r.block && !canMove()) line.push(`from ${escHtml(r.from)}`);
    if (OWN && r.also.length) line.push(`also in ${escHtml(joinLabels(r.also))}`);
    if (DYNAMIC) {
      if (r.format) line.push(formatHtml(r));
      line.push(checkedHtml(r));
    }
    if (r.plays.account && r.status !== 'problem') line.push(escHtml(r.plays.account.name));
    return `<div class="row-sub pc-only">${line.join(' &middot; ')}</div>`;
  }
  function arrowsHtml(r) {
    const stay = !canMove();
    const why = stay ? ' data-tip="Sort by # and clear the search and filters to move channels."' : '';
    const one = (act, way, dead) => `<button class="btn btn-sm btn-icon${stay ? ' tip-plain' : ''}" data-act="${act}" data-id="${r.id}" aria-label="Move ${escHtml(r.name)} ${way}"${dead || stay ? ' disabled' : ''}${why}>${icon(`move-${way}`)}</button>`;
    return one('item-up', 'up', r.first) + one('item-down', 'down', r.last);
  }
  // A channel collection's own row over the channels it brings (D24): what it is, how many of
  // them players get and as which numbers, and the arrows that move them all.
  function blockHtml(b, cols) {
    const open = !st.folds.has(b.entry);
    const count = !b.n ? 'holds nothing right now' : b.sent === b.n ? counted(b.n, 'channel') : `${b.sent} of ${counted(b.n, 'channel')} sent`;
    const span = b.range.length ? ` · #${b.range[0]}${b.range[1] === b.range[0] ? '' : ` to #${b.range[1]}`}` : '';
    const own = b.own_id ? ` · also a category of its own, <a href="/iptv-output/arrange/${b.own_id}">${escHtml(b.own_name)}</a>` : '';
    const menu = [`<a class="menu-item" href="${escHtml(b.url)}">Open the channel collection</a>`, '<div class="sep"></div>',
      elsewhereItem(b), ...moveItems(b, !canMove()), '<div class="sep"></div>', outItem(b)];
    return `<tr class="oc-block" data-block="${b.id}"><td class="row-lead pc-lead" colspan="2">${iconTile('collection', 'violet')}</td>`
      + `<td class="gd-c-name row-main pc-main" colspan="${cols.length - 3}"><div class="oc-block-name"><a class="gd-name-link" href="${escHtml(b.url)}">${escHtml(b.name)}</a>${b.n ? `<button type="button" class="btn btn-sm btn-icon oc-fold" data-act="fold" data-id="${b.entry}" aria-expanded="${open}" aria-label="${open ? 'Close' : 'Open'} ${escHtml(b.name)}">${icon('dropdown')}</button>` : ''}</div>`
      + `<div class="row-sub">Channel collection, ${b.by_search ? 'filled by a search' : 'added by hand'} · ${count}${span}${own}</div></td>`
      + `<td class="row-menu pc-menu"><span class="ct-rowacts"><span class="pc-desk">${arrowsHtml(b)}</span>${kebab(b, menu)}</span></td></tr>`;
  }
  function cell(r, k) {
    switch (k) {
      case 'num': return `<td class="ct-num">${escHtml(r.num || '-')}</td>`;
      case 'lead': {
        const l = r.lead || {};
        return `<td class="row-lead pc-lead">${logoTile(l.logo_url, l.initials, 'sm')}</td>`;
      }
      case 'name': {
        const { subs, flags } = notes(r);
        // A channel group in a category a search fills says so under its name on a desktop; the
        // phone's line says it once from kind_text, never twice (dev/docs/BUGS.md 2026-12-04).
        const deskSubs = r.is_group ? [r.kind_text].concat(subs) : subs;
        const tip = r.tip ? ` tip-plain" data-tip="${escHtml(r.tip)}` : '';
        const name = r.url ? `<a class="gd-name-link${tip}" href="${escHtml(r.url)}">${escHtml(r.name)}</a>` : `<span class="${tip}">${escHtml(r.name)}</span>`;
        return `<td class="gd-c-name row-main pc-main"><div class="gd-namecell row-name">${name}${flags.length ? `<span class="gd-flags pc-desk">${flags.join('')}</span>` : ''}</div>`
          + `${deskSubs.map((s) => `<div class="gd-sub pc-desk">${escHtml(s)}</div>`).join('')}${phoneLine(r, subs)}</td>`;
      }
      case 'chips': {
        // The phone card's chips: its status when it is not simply included, and its marks.
        const { flags } = notes(r);
        return `<td class="pc-chips pc-only">${r.status === 'in' ? '' : statusBadge(r)}${flags.join('')}</td>`;
      }
      case 'kind': return `<td class="ct-what text-muted">${escHtml(r.kind_text)}</td>`;
      case 'status': return `<td>${statusBadge(r)}</td>`;
      case 'score': return `<td>${scoreHtml(r)}</td>`;
      case 'plays': return `<td class="ct-plays">${playsHtml(r)}</td>`;
      case 'output': return `<td class="ct-sw">${switchHtml(r)}</td>`;
      case 'from': return `<td class="ct-wrap text-muted">${escHtml(r.from)}</td>`;
      case 'also': return `<td class="ct-wrap text-muted">${escHtml(joinLabels(r.also) || '-')}</td>`;
      case 'since': return `<td class="text-muted">${escHtml(r.since || '-')}</td>`;
      case 'format': return `<td>${formatHtml(r)}</td>`;
      case 'checked': return `<td class="ct-wrap">${checkedHtml(r)}</td>`;
      case 'acts': {
        const arrows = r.id ? arrowsHtml(r) : '';
        // On a phone the card keeps its menu alone: the switch, Preview and the moves are in it.
        return `<td class="row-menu pc-menu"><span class="ct-rowacts"><span class="pc-desk">${previewBtn(r)}${arrows}</span>${menuHtml(r)}</span></td>`;
      }
      default: throw new Error(`a column the page does not know: ${k}`);
    }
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
      case 'from': return r.from.toLowerCase();
      case 'also': return joinLabels(r.also).toLowerCase() || null;
      case 'plays': return (r.plays.channel ? r.plays.channel.name : r.plays.text || '').toLowerCase();
      case 'output': return r.switch.on ? 0 : 1;
      case 'since': return r.since_sort;
      case 'format': return r.format_sort;
      case 'checked': return r.checked_sort;
      default: throw new Error(`a sort the page does not know: ${k}`);
    }
  }
  // A row with nothing to sort on (ChannelBin's own channels have no score) stays at the bottom
  // either way; ties keep the order a player gets them in.
  const visible = () => channelTable.sorted(B.items, { q: st.q, bar, value: (r) => sortValue(r, st.sort), dir: st.dir });
  const columns = () => [{ k: 'num', label: '#' }, { k: 'lead', label: '' }, { k: 'name', label: 'Channel' }]
    .concat(picker.shown().map((k) => ({ k, label: COLS[k] }))).concat([{ k: 'acts', label: '' }]);

  // One drawing for a desktop and a phone alike: the table's own rows are the phone's cards.
  function fill() {
    if (!byId('ct-card')) return;
    const rows = visible();
    const cols = columns();
    // A channel players are not sent is dimmed, never hidden (design/standard.md 4.9).
    const rowHtml = (r, inBlock) => `<tr class="${r.sent ? '' : 'row-off '}${inBlock ? 'oc-under' : ''}" data-row="${r.feed_id}">${cols.map((c) => cell(r, c.k)).join('')}${cell(r, 'chips')}</tr>`;
    let html = '';
    let drawn = Math.min(rows.length, st.more);
    if (OWN && canMove()) ({ html, drawn } = grouped(rows, cols, rowHtml));
    else html = rows.slice(0, st.more).map((r) => rowHtml(r, false)).join('');
    byId('ct-thead').innerHTML = channelTable.headHtml(cols, st, COL_TIPS,
      { plain: { acts: 'row-menu', lead: 'row-lead' }, cls: { num: 'ct-num' } });
    byId('ct-tbody').innerHTML = html || channelTable.emptyRow(cols);
    channelTable.drawFoot('ct', { total: B.items.length, found: rows.length, drawn, page: PAGE });
  }
  // The rows of a category of the owner's own in the order players get them, each collection's
  // under its block. A closed block's channels count as drawn: its head says how many there are.
  function grouped(rows, cols, rowHtml) {
    let html = '';
    let left = st.more;
    let drawn = 0;
    const take = (list, inBlock) => {
      const cut = list.slice(0, left);
      html += cut.map((r) => rowHtml(r, inBlock)).join('');
      left -= cut.length;
      drawn += cut.length;
    };
    for (const id of B.things) {
      // Every channel is drawn: what is left are collections that hold nothing, each still a row.
      if (left <= 0 && drawn < rows.length) break;
      const b = blockOf(id);
      if (!b) { take(rows.filter((r) => r.id === id), false); continue; }
      const mine = rows.filter((r) => r.block === b.entry);
      html += blockHtml(b, cols);
      if (st.folds.has(b.entry)) drawn += mine.length; else take(mine, true);
    }
    // One with no place recorded yet goes last, as it is sent.
    const placed = new Set(B.blocks.map((b) => b.entry));
    take(rows.filter((r) => !r.id && !placed.has(r.block)), false);
    return { html, drawn };
  }

  // "Players get them by" (design/standard.md 4.15): a setting of the order players get, drawn
  // again on a fresh node after every swap of the head, since a second createSortMenu() on the
  // same menu would answer every pick twice.
  function initItemSort() {
    const wrap = byId('ct-order');
    if (!wrap) return;
    createSortMenu({
      btnEl: byId('ct-order-btn'), menuEl: byId('ct-order-menu'),
      keys: JSON.parse(wrap.dataset.keys),
      state: { k: wrap.dataset.key, dir: Number(wrap.dataset.dir) || 1 },
      // Leaving Manual asks first: the next return to Manual starts from the sorted order, not
      // the one made by hand.
      beforeChange: (next, was) => (was.k !== 'manual' || next.k === 'manual' ? true : confirmModal({
        title: 'Sort these channels?',
        message: 'Players get them in the new order. Picking Manual again later starts from the sorted order, not the order you made by hand.',
        confirmLabel: 'Sort them',
      })),
      onChange: (s) => setItemSort(s.k, s.dir),
    });
  }

  /* ---- Saving ------------------------------------------------------------------------------ */
  // The page again from the server: the head and the bar swapped, the boot block read anew and
  // the table redrawn over the search, filters and sort the person set. A category that is gone
  // goes back to the list.
  // One swap of the page at a time (channelTable.swapQueue()).
  const inTurn = channelTable.swapQueue();
  const refresh = () => inTurn(swapPage);
  async function swapPage() {
    let doc;
    // The swap replaces the control just used: a keyboard stays where it was.
    const at = document.activeElement?.closest('#ct-settings') ? document.activeElement.id : '';
    try {
      doc = await swapFromServer(['#ct-head', '#ct-bar', '#ct-note', '#ct-settings']);
    } catch (err) {
      followHref(null, listUrl());
      return;
    }
    // The tab strip keeps its node (initTabs() wired it once); its count is copied in.
    const fresh = doc ? doc.querySelectorAll('#ct-tabs .tab') : [];
    document.querySelectorAll('#ct-tabs .tab').forEach((tab, i) => { if (fresh[i]) tab.innerHTML = fresh[i].innerHTML; });
    initItemSort();
    const next = readBootJson('ct-boot', null, doc);
    // The card itself exists only while the category holds something: a change that empties it
    // or fills an empty one is a fresh page.
    const holds = (b) => b.items.length + (b.blocks || []).length > 0;
    if (!next || holds(next) !== holds(B)) { window.location.reload(); return; }
    B = { ...next, columns: B.columns, columns_pref: B.columns_pref };
    fill();
    if (at && document.activeElement === document.body) document.getElementById(at)?.focus({ preventScroll: true });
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

  // What ChannelBin TV alone does with the category. A refused save draws the stored answer again.
  async function setTv(body, said) {
    if (!await saved(catUrl('channelbin-tv'), body, said)) await refresh();
  }
  function setTvHours(input) {
    const hours = input.value.trim() === '' ? NaN : Number(input.value);
    if (!Number.isInteger(hours) || hours < 0 || hours > Number(input.max)) {
      showToast(`The hours before an event are a whole number from 0 to ${input.max}, which is as far ahead as ChannelBin looks for events.`, { type: 'error' });
      return refresh();
    }
    return setTv({ hours }, (d) => {
      const rows = d.name_games || d.one_row;
      const what = d.hide && rows ? 'A hidden channel appears, and a row shows its game,' : d.hide ? 'A hidden channel appears' : 'A row shows its game';
      return `${what} ${d.hours ? `${counted(d.hours, 'hour')} before its event` : 'when its event starts'} on ChannelBin TV.`;
    });
  }

  const itemOf = (t) => (t.dataset.feed ? B.items.find((r) => String(r.feed_id) === t.dataset.feed) : thingOf(t.dataset.id));
  // Where a channel's name is kept: its item, or for one a collection brings its place here.
  const nameUrl = (r) => (r.block ? `/api/iptv-output/arrange/listings/${r.listing}/name` : `/api/iptv-output/arrange/items/${r.id}/name`);
  const catUrl = (tail) => `/api/iptv-output/arrange/categories/${cat().id}/${tail}`;

  function namedToast(done, isCat) {
    if (loginId()) {
      return done.renamed ? `Sent to ${loginName()}'s player as ${done.name}.${onlyFor()}`
        : `${loginName()} gets Everyone's name for it again, ${done.name}.`;
    }
    return done.renamed || (isCat && (cat().made || cat().dynamic)) ? `Players are sent it as ${done.name}.`
      : `Players are sent its ${isCat ? 'name as it arrives' : 'real name'} again, ${done.name}.`;
  }

  // Rename a category built on a channel collection, for everyone (D12): how it is named and
  // the name on one line (static/js/iptv-output-name.js).
  function askNameHow() {
    const c = cat();
    outputCategoryName.ask({ id: 'ct-name-how', current: c.name, follows: c.follows, collection: c.collection,
      max: B.name_max, save: (body, said) => saved(catUrl('name'), body, said) });
  }

  // `r` is a channel's row, or null for the category itself.
  function askName(r) {
    const isCat = !r;
    const c = cat();
    if (isCat && c.dynamic && !loginId()) { askNameHow(); return; }
    const current = isCat ? c.name : r.name;
    const real = isCat ? c.source : r.real;
    const url = isCat ? catUrl('name') : nameUrl(r);
    const lead = loginId()
      ? `The name ${escHtml(loginName())}'s IPTV player shows for ${isCat ? 'this category' : 'it'}. Everyone else keeps "${escHtml(isCat ? c.everyone_name : r.everyone)}".`
      : (isCat ? 'The name every IPTV player shows for this category.'
        : r.entry ? `The name every IPTV player shows for it in ${escHtml(c.name)}. Anywhere else it is keeps its own name.`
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
    const modal = buildModal({ title: `Rename ${current}`, body, footer });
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
    const i = list.findIndex((x) => x.id === r.id);
    const j = i + dir;
    if (i < 0 || j < 0 || j >= list.length) return null;
    if (dir > 0) return moveItem(r, { place: 'after', after: list[j].id });
    return moveItem(r, j === 0 ? { place: 'top' } : { place: 'after', after: list[j - 1].id });
  }

  function askMove(r) {
    const here = cat().id;
    // A category built on a channel collection takes a channel by adding it to the collection
    // by hand: it then stays where it arrived as well (dev/changelog/2262).
    // What was put in a category of the owner's own goes only to another of theirs, for everyone; a
    // single channel can also be added to a collection.
    const open = (c) => !r.entry || c.id === here || (!loginId() && (c.made || (c.dynamic && !blockOf(r.id))));
    const cats = B.categories.filter(open).map((c) => `<option value="${c.id}"${c.id === here ? ' selected' : ''}>${escHtml(c.name)}${c.dynamic ? ' (adds it to its channel collection)' : ''}</option>`).join('');
    const places = (cid) => ['<option value="bottom">At the bottom</option>', '<option value="top">At the top</option>']
      .concat(cid === here ? recorded().filter((x) => x.id !== r.id).map((x) => `<option value="after:${x.id}">After ${escHtml(x.name)}</option>`) : []).join('');
    const body = `<p class="card-note">${loginId() ? `Where ${escHtml(loginName())}'s IPTV player lists it. Everyone else is unchanged.`
      : 'Where every IPTV player lists it. In a category whose channels are sorted, it goes where the sort puts it.'}</p>
<p class="card-note"><label for="ct-move-cat">Category</label></p>
<select class="form-control" id="ct-move-cat">${cats}</select>
<p class="card-note"><label for="ct-move-at">Where in it</label></p>
<select class="form-control" id="ct-move-at">${places(here)}</select>`;
    const modal = buildModal({ title: `Move ${r.name}`, body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Move', class: 'btn btn-primary', onClick: (close) => {
        const cid = Number(modal.querySelector('#ct-move-cat').value);
        const at = modal.querySelector('#ct-move-at').value;
        const where = at.startsWith('after:') ? { place: 'after', after: Number(at.slice(6)) } : { place: at };
        moveItem(r, where, cid, (done) => {
          if (done.added) {
            return done.already ? `${r.name} was already in the channel collection ${done.collection}, which ${done.category} is built on.`
              : `${r.name} was added by hand to the channel collection ${done.collection}, so it is in ${done.category} too. It also stays in ${done.stays}.`;
          }
          return `${r.name} is in ${done.category}.${onlyFor()}`;
        }).then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
    modal.querySelector('#ct-move-cat').addEventListener('change', (e) => {
      modal.querySelector('#ct-move-at').innerHTML = places(Number(e.target.value));
    });
  }

  // A channel's own switch: set_on_output() for every login. Turning one off ends its plays, so
  // it asks first while anyone watches it.
  // A channel of a category built on a channel collection (D20): the category's own answer
  // about players. Off, it stays in the collection and the collection's check still tests it.
  // One in a category of the owner's own (D24) is that place's own answer: anywhere else it is
  // keeps its switch.
  async function setHereOn(r, on, input) {
    const where = r.also && r.also.length ? ` It is still sent from ${joinLabels(r.also)}, ${r.also.length === 1 ? 'which has its own switch' : 'which have their own switches'}.` : '';
    const stays = r.member ? ' It stays in the channel collection.' : where;
    const kept = r.member ? ' It stays in the channel collection, and its health check still tests it.' : where;
    const url = r.member ? `/api/iptv-output/arrange/members/${r.member}/on-output` : `/api/iptv-output/arrange/listings/${r.listing}/on-output`;
    const from = r.member ? '' : ` from ${cat().name}`;
    const watchers = r.watching || 0;
    if (!on && watchers) {
      const ok = await confirmModal({
        title: `Turn off ${r.name}?`,
        message: `IPTV players stop getting ${r.name} from ${cat().name}.${stays}`,
        consequence: `${players(watchers)} watching it right now ${watchers === 1 ? 'is' : 'are'} cut.`,
        confirmLabel: 'Turn off',
      });
      if (!ok) { if (input) input.checked = true; return; }
    }
    const ok = await saved(url, { on }, (d) => {
      const cut = d.cut ? ` ${players(d.cut)} watching it ${d.cut === 1 ? 'was' : 'were'} cut.` : '';
      return on ? `${r.name} is sent to IPTV players${from} again, the next time they refresh their channel list.`
        : `${r.name} is no longer sent to IPTV players${from}, who drop it the next time they refresh their channel list.${kept}${cut}`;
    });
    if (!ok && input) input.checked = !on;
  }

  async function setOn(feed, on, input) {
    const r = B.items.find((x) => x.feed_id === feed);
    if (r.member || r.listing) { await setHereOn(r, on, input); return; }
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
    const ok = await saved(catUrl('sort'), { sort: key, dir },
      key === 'manual' ? 'They keep the order they had, and the arrows move them by hand.' : 'Players get them in the new order.');
    // A refused save leaves the stored order: the head is drawn again from the server's.
    if (!ok) await refresh();
  }

  // A category built on a channel collection: taking it off the output removes the category
  // and keeps the collection, its channels and its health check.
  async function askDeleteDynamic() {
    const c = cat();
    const sent = B.items.filter((r) => r.sent).length;
    const yes = await confirmModal({
      title: `Take ${c.name} off the IPTV output`,
      message: `The category ${c.name} is removed. The channel collection ${c.collection}, its channels and its health check stay as they are.`,
      consequence: sent ? `IPTV players lose the ${sent} channel${sent === 1 ? '' : 's'} they get from it the next time they refresh their channel list.` : '',
      confirmLabel: 'Take it off',
      danger: true,
    });
    if (!yes) return;
    try {
      await post(catUrl('delete'), { to: 'home' });
      showToastAfterLoad(`${c.name} was taken off the IPTV output. The channel collection ${c.collection} is as it was.`);
      followHref(null, listUrl());
    } catch (err) {
      fail(err);
    }
  }

  /* ---- A category of the owner's own: adding and taking out (D23, D24) ---------------------- */
  const holdsNothing = () => !B.items.length && !B.blocks.length;
  function askAdd() {
    outputAdd.open({ categoryId: cat().id, name: cat().name, searchUrl: B.search_url, save: async (body, picked) => {
      try {
        const done = await post(catUrl('add'), body);
        // Named only when the answer is about every one of them.
        const all = done.added === picked.length;
        const what = all && picked.length <= 3 ? joinLabels(picked.map((r) => r.name)) : counted(done.added, 'thing');
        const text = done.added ? `${what} ${done.added === 1 ? 'is' : 'are'} in ${done.category}. ${done.off ? `${counted(done.off, 'channel')} ${done.off === 1 ? 'was' : 'were'} turned off here before, and still ${done.off === 1 ? 'is' : 'are'}. ` : ''}IPTV players get ${done.off ? 'what is on' : done.added === 1 ? 'it' : 'them'} the next time they refresh their channel list.`
          : done.skipped ? 'Nothing was added.' : `Nothing was added: ${done.category} has ${picked.length === 1 ? 'it' : 'them'} already.`;
        const skipped = done.skipped ? ` ${counted(done.skipped, 'channel')} could not be added yet. Try again after the account's next sync.` : '';
        // The table exists only once something is in it: the first add is a fresh page.
        if (holdsNothing() && done.added) { showToastAfterLoad(text + skipped, { durationMs: 8000 }); window.location.reload(); return true; }
        showToast(text + skipped, { durationMs: 8000 });
        await refresh();
        return true;
      } catch (err) {
        fail(err);
        return false;
      }
    } });
  }

  async function takeOut(r) {
    const c = cat();
    const block = blockOf(r.id);
    let after;
    if (block) after = `The channel collection itself stays as it is${block.own_id ? `, and so does its own category, ${block.own_name}` : ''}.`;
    else if (r.through) after = `The channel collection ${r.through} is in ${c.name} and has it too, so it stays, with the others from there.`;
    else if (r.also.length) after = `It stays in ${joinLabels(r.also)}.`;
    else after = 'No other category sends it now, so IPTV players stop getting it.';
    const yes = await confirmModal({
      title: `Take ${r.name} out of ${c.name}?`,
      message: r.through ? `${r.name} loses its own place in ${c.name}.` : `IPTV players stop finding ${block ? 'its channels' : r.name} in ${c.name}.`,
      consequence: after,
      confirmLabel: 'Take it out',
      danger: true,
    });
    if (!yes) return;
    await saved(`/api/iptv-output/arrange/entries/${r.entry}/take-out`, {}, (done) => (done.kept
      ? `${r.name} is still in ${c.name}, through a channel collection that has it.` : `${r.name} is out of ${c.name}. ${after}`));
  }

  /* ---- The bar (DESIGN-output-feed.md 17.7) ------------------------------------------------- */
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
<p class="card-note">A channel under the bar stays in its channel collection and is still checked; players are not sent it until it clears the bar. One that has never been checked waits until a check measures it. A channel someone is watching when it goes under keeps playing.${OWN ? ' It judges the channels a collection brings. One you added by hand is always sent.' : ''}</p>`;
    const modal = buildModal({ title: `The bar for ${cat().name}`, body, footer: [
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
          if (OWN) return `The bar is saved. ${done.held ? `It holds back ${counted(done.held, 'channel')} right now.` : 'It holds nothing back right now.'}`;
          const r = done.refresh || {};
          if (r.queued) return `The bar is saved. Waiting to judge the channels against it: ${r.waiting_for} is running.`;
          return `The bar is saved: ${(r.joined || 0) + (r.unheld || 0)} now sent, ${(r.left || 0) + (r.held || 0)} no longer sent.`;
        }).then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
  }

  function askDelete() {
    if (cat().dynamic) { askDeleteDynamic(); return; }
    const c = cat();
    const held = c.held;
    const others = B.categories.filter((x) => x.id !== c.id && !x.dynamic).map((x) => `<option value="${x.id}">${escHtml(x.name)}</option>`).join('');
    const one = held === 1;
    const body = `${c.put_in ? '<p>What you added to it goes with it. Its channel collections stay as they are, and so does every other category. A channel no other category sends leaves the IPTV output.</p>' : ''}
${held ? `<p>${escHtml(c.name)} has ${held} channel${one ? '' : 's'} moved in from another category. Where should ${one ? 'it' : 'they'} go?</p>` : c.put_in ? '' : `<p>${escHtml(c.name)} has nothing in it.</p>`}
${held ? `<select class="form-control" id="ct-del-to" aria-label="Where what is in it goes">${c.kept ? `${others}<option value="home">Back to the category each one arrived in, or Uncategorized</option>` : `<option value="home">Back to the category each one arrived in</option>${others}`}</select>` : ''}
${c.login_held ? `<p class="card-note">${c.login_held} channel${c.login_held === 1 ? '' : 's'} moved here for a login go${c.login_held === 1 ? 'es' : ''} back to where everyone else has ${c.login_held === 1 ? 'it' : 'them'}.</p>` : ''}
<p class="card-note">An IPTV player that had this category stops showing it the next time it refreshes its channel list.</p>`;
    const modal = buildModal({ title: `Delete ${c.name}`, body, footer: [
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

  const catMoved = (done, end) => `${done.manual ? "The categories' Sort is Manual now, starting from the order it showed. " : ''}`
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
    sort: (t) => sortMenu.set(t.dataset.k),
    more: () => { st.more += PAGE; },
    preview: (t) => previewFrom(t),
    'item-flip': (t) => {
      const r = B.items.find((x) => String(x.feed_id) === t.dataset.id);
      return setOn(r.feed_id, !r.switch.on, null);
    },
    'item-rename': (t) => { if (!blocked(t)) askName(itemOf(t)); },
    'item-clear': (t) => saved(nameUrl(itemOf(t)), { name: null }, (done) => namedToast(done, false)),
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
    'bar-edit': (t) => editBar(t),
    'cat-add': (t) => { if (!blocked(t)) askAdd(); },
    'item-out': (t) => { if (!blocked(t)) takeOut(itemOf(t)); },
    fold: (t) => {
      const entry = Number(t.dataset.id);
      if (!st.folds.delete(entry)) st.folds.add(entry);
      fill();
      $(`[data-act="fold"][data-id="${entry}"]`)?.focus({ preventScroll: true });
    },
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
    } else if (t.dataset.act === 'item-on') {
      setOn(Number(t.dataset.id), t.checked, t);
    } else if (t.id === 'ct-tv-hide') {
      setTv({ hide: t.checked }, (d) => (d.hide ? `ChannelBin TV hides the channels in ${d.name} that have nothing on.`
        : `ChannelBin TV shows every channel in ${d.name}.`));
    } else if (t.id === 'ct-tv-hours') {
      setTvHours(t);
    } else if (t.id === 'ct-tv-sort') {
      setTv({ sort: t.checked }, (d) => (d.sort ? `ChannelBin TV sorts the sports channels in ${d.name} by event start.`
        : `ChannelBin TV lists ${d.name} in the order players get it.`));
    } else if (t.id === 'ct-tv-names') {
      setTv({ name_games: t.checked }, (d) => (d.name_games ? `ChannelBin TV names the sports channels in ${d.name} after their games.`
        : `ChannelBin TV shows the sports channels in ${d.name} under their own names.`));
    } else if (t.id === 'ct-tv-one-row') {
      setTv({ one_row: t.checked }, (d) => (d.one_row ? `ChannelBin TV shows one row for each game in ${d.name}.`
        : `ChannelBin TV shows every sports channel in ${d.name} on a row of its own.`));
    }
  });
  // A row's menu and the category's own are the bottom sheet on a phone (design/standard.md
  // 4.26), copied from the .menu beside the button so the two never offer different actions; a
  // pick runs on the original item. Capture phase, so util.js does not open the dropdown as well.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#ct-tbody td.pc-menu [data-menu], #ct-head .ph-acts > .menu-wrap > [data-menu][aria-label^="More actions"]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    const tr = btn.closest('tr[data-row]');
    const head = btn.closest('tr[data-block]');
    const r = tr ? B.items.find((x) => String(x.feed_id) === tr.dataset.row) : head ? blockOf(head.dataset.block) : null;
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: r ? r.name : cat().name,
      onAct: (act, copy, original) => {
        if (!ACTS[act]) return;
        const out = ACTS[act](original || copy);
        if (!(out instanceof Promise)) fill();
      },
    });
  }, true);
  const q = byId('ct-q');
  if (q) q.addEventListener('input', () => { st.q = q.value; st.more = PAGE; fill(); });
  if (bar) bar.render();
  initItemSort();
  fill();
  // New category opens the page it made with Add channels up; a reload does not ask again.
  const at = new URL(location.href);
  if (at.searchParams.has('add')) {
    at.searchParams.delete('add');
    history.replaceState(null, '', at);
    if (OWN && !loginId()) askAdd();
  }
})();
