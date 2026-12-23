/* EPG Manager (templates/epg_manager.html, dev/changelog/1822; mockup 64, dev/changelog/1727;
   the list of accounts and the picker bar from mockup 100, dev/changelog/2125).

   With two or more accounts reading an EPG source the page opens on a list of them, banded by
   provider (each band's button opens that provider's accounts together); with one it opens that
   account. An open scope - an account, or every account on a provider - is picked with the
   app's dropdown (dropdown.js), has Every account beside it to go back to the list, and is
   drawn as four tabs: Sources (a column per source on a wide screen, a card per source on a
   phone, and how far ahead each guide runs), To do (what the EPG check found, grouped by what is
   wrong), Channels (every channel two or more sources cover) and Similar schedules (the scan).
   A scope's data comes from /api/epg-manager/accounts/<id> or /providers/<id> and is kept until
   something changes it.

   Every action is one the user confirms, and each goes through the route that already owns
   the change: a move, a stop and Follow again are the account page's own routes, shown first
   with the server's preview; a pin is the channel page's writer, in bulk; a shared id is the
   review page's Stop using it; name matches are its Accept all. Nothing here decides a guide. */
(() => {
  const BOOT = readBootJson('em-boot', { accounts: [], providers: [], sources: {}, scope: {} });
  const ACCOUNTS = BOOT.accounts;
  const SOURCES = BOOT.sources;
  const acct = (id) => ACCOUNTS.find((a) => a.id === id);
  const provider = (id) => BOOT.providers.find((p) => p.id === id);
  const srcName = (sid) => (SOURCES[sid] ? SOURCES[sid].name : `source ${sid}`);
  const PER_PAGE = 50;
  const SIM_STEP = 6;

  const STATE = {
    scope: null,             // {kind: 'account'|'provider', id}
    tab: 'sources',
    chFilter: 'look',
    chQ: '',
    chShown: PER_PAGE,
    sel: new Set(),
    open: new Set(),         // channels whose listings are unfolded
    simScope: 'mine',        // mine | all
    simShown: SIM_STEP,
    simOpen: new Set(),
    data: new Map(),         // scope key -> the scope's API answer, or {error}
    peek: new Map(),         // channel id -> its listings answer
    similar: new Map(),      // similar query -> the API answer
    loading: false,
  };

  // ── Formatting ─────────────────────────────────────────────────────────────

  const n = (v) => (v == null ? '--' : Number(v).toLocaleString());
  const pct = (part, whole) => (whole ? Math.round((part * 100) / whole) : null);
  const pctText = (p) => (p == null ? '--' : (p > 0 && p < 1 ? '<1%' : `${p}%`));
  const TODAY = BOOT.today;
  function addDays(day, k) {
    const d = new Date(`${day}T12:00:00Z`);
    d.setUTCDate(d.getUTCDate() + k);
    return d.toISOString().slice(0, 10);
  }
  // duplicated from static/js/util.js::tzDayKeyLabel - this page names a day against the server's
  // today (BOOT.today) and spells it 'Sat Dec 26', which the shared label ('Sat, Dec 26') would change.
  function dayLabel(day) {
    if (!day) return '--';
    if (day === TODAY) return 'Today';
    if (day === addDays(TODAY, 1)) return 'Tomorrow';
    // A calendar date already in the display zone (the server's local day), so it is named
    // from its own fields rather than converted through any zone again.
    const [y, m, dd] = day.split('-').map(Number);
    const wd = new Date(Date.UTC(y, m - 1, dd)).getUTCDay();
    return `${WEEKDAYS[wd]} ${MONTHS[m - 1]} ${dd}`;
  }
  const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const daysOut = (day) => Math.round((Date.parse(`${day}T12:00:00Z`) - Date.parse(`${TODAY}T12:00:00Z`)) / 86400000);
  const instant = (iso) => new Date(Date.parse(`${iso}Z`));
  function localDate(iso) {
    const parts = tzFormatter({ year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(instant(iso));
    const get = (t) => parts.find((p) => p.type === t).value;
    return `${get('year')}-${get('month')}-${get('day')}`;
  }
  const clock = (iso) => fmtTimeTz(instant(iso));
  const shortDay = (iso) => dayLabel(localDate(iso));

  // The compare-sources page's verdict words and badges, from the server (VERDICTS in
  // app/routes/epg_manager.py), so they are written once.
  const VERDICTS = BOOT.verdicts || {};
  const AGREEING = new Set(['identical', 'descriptions', 'mostly']);
  const verdictOf = (v) => VERDICTS[v] || ['b-abort', v];
  const badge = (cls, text, tip) => `<span class="badge ${cls}${tip ? ' tip-plain' : ''}"${tip ? ` data-tip="${escHtml(tip)}"` : ''}>${escHtml(text)}</span>`;
  const tipSpan = (text, tip) => `<span class="tip-plain" data-tip="${escHtml(tip)}">${text}</span>`;
  const faint = (t) => `<span class="text-faint">${t}</span>`;

  // ── Scope ──────────────────────────────────────────────────────────────────

  const scopeKey = (s = STATE.scope) => `${s.kind}:${s.id}`;
  const scopeAccount = () => (STATE.scope && STATE.scope.kind === 'account' ? acct(STATE.scope.id) : null);
  const scopeProvider = () => (STATE.scope && STATE.scope.kind === 'provider' ? provider(STATE.scope.id) : null);
  const providerAccounts = (pid) => ACCOUNTS.filter((a) => a.provider_id === pid && a.sources.length);
  const scopeData = () => STATE.data.get(scopeKey());

  function scopeLabel() {
    const a = scopeAccount();
    if (a) return a.name;
    const p = scopeProvider();
    return p ? `All of ${p.name}'s accounts` : 'Pick an account';
  }

  // In provider order: each provider's "All of" entry first, then its accounts, then the
  // accounts on no provider, and last any account reading no source - listed, so it is not a
  // mystery that it is missing, and picking it says why there is nothing to show.
  function scopeRows() {
    const acctRow = (a) => ({
      v: `account:${a.id}`,
      label: a.name,
      sub: a.sources.length
        ? `${a.provider_id ? `On ${provider(a.provider_id).name}: ` : ''}${counted(a.sources.length, 'EPG source')}, ${n(a.channels)} channels`
        : 'Reads no EPG source',
    });
    const rows = [];
    BOOT.providers.forEach((p) => {
      const accts = providerAccounts(p.id);
      if (!accts.length) return;
      rows.push({ v: `provider:${p.id}`, label: `All of ${p.name}'s accounts`, sub: `IPTV provider ${p.name}: ${counted(accts.length, 'account')} together` });
      accts.forEach((a) => rows.push(acctRow(a)));
    });
    ACCOUNTS.filter((a) => !a.provider_id && a.sources.length).forEach((a) => rows.push(acctRow(a)));
    ACCOUNTS.filter((a) => !a.sources.length).forEach((a) => rows.push(acctRow(a)));
    return rows;
  }
  registerDropdown('emscope', {
    single: true,
    title: () => 'Show the EPG sources of',
    label: () => scopeLabel(),
    rows: scopeRows,
    pick: (_arg, v) => {
      const [kind, id] = v.split(':');
      if (kind === 'account') openAccount(Number(id)); else setScope({ kind, id: Number(id) });
    },
  });

  // An account is opened unless it reads no source: then there is nothing to compare, and the
  // toast says where to add one.
  function openAccount(id) {
    const a = acct(id);
    if (a && !a.sources.length) {
      showToast(`${a.name} reads no EPG source, so there is nothing to compare. Add one on its account page.`, { durationMs: 6000 });
      return;
    }
    setScope({ kind: 'account', id });
  }

  function setScope(scope) {
    STATE.scope = scope;
    STATE.sel.clear();
    STATE.open.clear();
    STATE.chShown = PER_PAGE;
    STATE.simShown = SIM_STEP;
    STATE.simOpen.clear();
    writeUrl();
    load();
  }

  // The scope and the tab ride in the address, so a reload or a shared link opens the same view.
  function writeUrl() {
    const p = new URLSearchParams(location.search);
    p.delete('account');
    p.delete('provider');
    if (STATE.scope) p.set(STATE.scope.kind, STATE.scope.id);
    if (!STATE.scope || STATE.tab === 'sources') p.delete('tab'); else p.set('tab', STATE.tab);
    const qs = p.toString();
    history.replaceState(null, '', qs ? `${location.pathname}?${qs}` : location.pathname);
  }

  // The accounts that read at least one source: the ones there is something to compare for.
  const readers = () => ACCOUNTS.filter((a) => a.sources.length);

  // The address names a scope, or the page opens on the list of accounts (two or more read a
  // source: "a list of accounts first feels less overwhelming"), or on the one account there is.
  function initialScope() {
    const s = BOOT.scope || {};
    if (s.account && acct(s.account) && acct(s.account).sources.length) return { kind: 'account', id: s.account };
    if (s.provider && provider(s.provider) && providerAccounts(s.provider).length) return { kind: 'provider', id: s.provider };
    const only = readers();
    // Similar schedules, and the group chip that links here, work with or without an account
    // (a group's own listings), so a link to either lands on the first account as it always did.
    if (only.length && (BOOT.tab === 'similar' || BOOT.group)) return { kind: 'account', id: only[0].id };
    return only.length === 1 ? { kind: 'account', id: only[0].id } : null;
  }

  function load(force = false) {
    if (!STATE.scope) { render(); return Promise.resolve(); }
    const key = scopeKey();
    if (STATE.data.has(key) && !force) { render(); return Promise.resolve(); }
    STATE.loading = true;
    render();
    const url = STATE.scope.kind === 'account'
      ? `/api/epg-manager/accounts/${STATE.scope.id}` : `/api/epg-manager/providers/${STATE.scope.id}`;
    return jsonFetch(url).then((d) => { STATE.data.set(key, d); }).catch((e) => {
      STATE.data.set(key, { error: e.message || 'Request failed.' });
    }).then(() => {
      STATE.loading = false;
      // The list of accounts counts what each To do tab lists, so an account just read, or
      // changed and read again, says its number as the tab does, not as the page loaded.
      scopeParts().forEach(({ a, P }) => { a.todo = mergeShared(findingsOf(a, P)).length; });
      render();
    });
  }

  // After a change: this scope's numbers are stale, and so is any provider view over it.
  function reloadScope() {
    STATE.data.clear();
    STATE.peek.clear();
    return load(true);
  }

  // The picker bar: the scope's dropdown, and the way back to the list of accounts while there
  // is more than one to list.
  function renderScope() {
    const every = readers().length > 1
      ? `<button type="button" class="btn btn-sm em-every" data-act="every">${icon('back')}Every account</button>` : '';
    return `<div class="em-scope"><span class="em-scope-lbl">EPG sources of</span>${dropdownTriggerHtml('emscope', 'em-scope-btn')}${every}</div>`;
  }

  // ── The list of accounts ───────────────────────────────────────────────────

  function accountRow(a) {
    const names = a.sources.map(srcName).join(', ');
    const todo = a.todo
      ? `<span class="text-warning">${counted(a.todo, 'thing')} to do</span>` : '<span class="text-faint">Nothing to do</span>';
    const sub = a.sources.length
      ? `<span>${escHtml(counted(a.sources.length, 'EPG source'))}</span> &middot; <span>${escHtml(names)}</span>`
      : '<span>Reads no EPG source</span>';
    return `<div class="band-row em-acct${a.sources.length ? '' : ' row-dim'}" data-act="scope" data-aid="${a.id}" role="link" tabindex="0">
      <div class="row-lead"><span class="color-dot" style="background: ${escHtml(a.color || 'var(--text-faint)')}"></span></div>
      <div class="row-main"><div class="row-name">${escHtml(a.name)}</div><div class="row-sub">${sub}</div></div>
      <div class="row-check pc-desk"><div class="row-check-line">${a.sources.length ? todo : ''}</div></div>
      <div class="row-chips pc-only">${a.todo ? `<span class="row-chip-n">${escHtml(counted(a.todo, 'thing'))} to do</span>` : ''}</div>
      <div class="row-acts"></div>
    </div>`;
  }

  // A list of rows, banded by provider; an account on none is under "On no provider". A band's
  // button opens that provider's accounts together, as the picker's "All of" does.
  function renderAccounts() {
    const groups = BOOT.providers.map((p) => [p, ACCOUNTS.filter((a) => a.provider_id === p.id)])
      .concat([[null, ACCOUNTS.filter((a) => !a.provider_id)]]).filter(([, list]) => list.length);
    const sections = groups.map(([p, list]) => `<div><div class="band"><b class="band-name">${p ? escHtml(p.name) : 'On no provider'}</b>
      <span class="band-note">${escHtml(counted(list.length, 'account'))}</span>
      ${p && providerAccounts(p.id).length > 1 ? `<button type="button" class="btn btn-sm em-band-act" data-act="scope-provider" data-pid="${p.id}">All of ${escHtml(p.name)}'s accounts ${icon('forward')}</button>` : ''}</div>
      ${list.map(accountRow).join('')}</div>`).join('');
    return `<section class="card band-list em-card" id="em-accounts">
      <div class="card-head"><h2>${iconTile('nav-accounts', 'amber')}Accounts <span class="cnt">${ACCOUNTS.length}</span></h2>
      <p class="card-note">Pick an account to compare the guides it reads. With one account, this page opens it straight away.</p></div>
      ${sections}</section>`;
  }

  // ── The sources side by side ───────────────────────────────────────────────

  function sourceColumns(a, P) {
    const games = P.sports ? P.sports.sources : [];
    return a.sources.map((sid, i) => ({
      sid,
      i,
      s: P.scorecard.sources.find((x) => x.source_id === sid) || {},
      pg: P.sources.find((x) => x.id === sid) || {},
      g: games.find((x) => x.source_id === sid),
      meta: SOURCES[sid] || { name: `source ${sid}` },
    }));
  }

  // One row of the comparison: a label with its tooltip, and per source a short value, the
  // detail behind it in that value's tooltip, a number to rank on and which way is better.
  function metricRows(cols, P) {
    const pinsBy = {};
    P.scorecard.channels.forEach((c) => { if (c.pinned && c.current != null) pinsBy[c.current] = (pinsBy[c.current] || 0) + 1; });
    const rows = [
      {
        key: 'guide', label: 'Guide from here',
        tip: 'Guide from here.\nChannels on this account whose guide starts with this source now.',
        vals: cols.map((c) => {
          const more = [
            c.pg.extends_here ? `It carries ${n(c.pg.extends_here)} more on past the end of an earlier source.` : '',
            pinsBy[c.sid] ? `${n(pinsBy[c.sid])} of them are pinned to it.` : '',
          ].filter(Boolean);
          return { text: n(c.pg.active_here), tip: `${n(c.pg.active_here)} channels start their guide with it.${more.length ? `\n${more.join('\n')}` : ''}` };
        }),
      },
      {
        key: 'covered', label: 'Covers', better: 'high',
        tip: 'Covers.\nChannels on this account this source has at least one listing for.',
        vals: cols.map((c) => ({ text: n(c.s.covered), num: c.s.covered })),
      },
      {
        key: 'only', label: 'Only here', better: 'high',
        tip: 'Only here.\nChannels no other source on this account covers. Stop using this source and these lose their guide.',
        vals: cols.map((c) => ({ text: c.s.only_here ? n(c.s.only_here) : faint('none'), num: c.s.only_here })),
      },
      {
        key: 'reach', label: 'Reaches', better: 'high',
        tip: 'Reaches.\nThe last day at least half of the channels it covers have listings for.',
        vals: cols.map((c) => {
          const r = c.s.reach;
          if (!r || !r.day) return { text: faint('nothing ahead'), num: -1 };
          const lines = r.days.map(([d, k]) => `${dayLabel(d)}: ${n(k)} (${pctText(pct(k, r.channels))})`).join('\n');
          const some = r.latest && r.latest !== r.day ? `\nSome run to ${dayLabel(r.latest)}.` : '';
          return { text: escHtml(dayLabel(r.day)), tip: `${n(r.channels)} channels it covers, by the last day their listings run through.\n${lines}${some}`, num: daysOut(r.day) };
        }),
      },
      {
        key: 'real', label: 'Real schedule', better: 'high',
        tip: 'Real schedule.\nShare of the channels it covers that list more than one program a day. The rest list one title all day, usually the channel\'s own name.',
        vals: cols.map((c) => {
          const p = pct(c.s.real_schedule, c.s.covered);
          return { text: pctText(p), tip: `${n(c.s.real_schedule)} of ${n(c.s.covered)} list a real schedule.\n${n(c.s.one_title)} list one title all day.`, num: p };
        }),
      },
      detailRow('described', 'Described', 'Described.\nShare of its listings for this account\'s channels that carry a description.', cols),
      detailRow('subtitled', 'Episode titles', 'Episode titles.\nShare of its listings that carry an episode title (a subtitle).', cols),
      detailRow('categorized', 'Categories', 'Categories.\nShare of its listings that carry a category. Categories are counted, never compared: each file writes them in its own language.', cols),
      detailRow('flagged', 'New or live marks', 'New or live marks.\nShare of its listings the file marks as new or live. Searches and rules can use the marks.', cols),
      {
        key: 'doubled', label: 'Two at once', better: 'low',
        tip: 'Two at once.\nChannels where this source lists two programs starting at the same time. The guide shows only one of them.',
        vals: cols.map((c) => (c.s.doubled_unknown ? { text: faint('not counted'), num: null } : { text: n(c.s.doubled_channels), num: c.s.doubled_channels })),
      },
      {
        key: 'agree', label: 'Matches the others', better: 'high',
        tip: 'Matches the others.\nOf the channels this source and another both list, how many show the same programs, judged the way the compare-sources page judges them.',
        vals: cols.map((c) => {
          if (!c.s.compared) return { text: faint('nothing to compare'), num: null };
          const p = pct(c.s.agree, c.s.compared);
          return { text: pctText(p), tip: `Compared on ${n(c.s.compared)} channels: ${n(c.s.agree)} match, ${n(c.s.disagree)} do not.`, num: p };
        }),
      },
      {
        key: 'outvoted', label: 'Outvoted', better: 'low',
        tip: 'Outvoted.\nChannels where this source disagrees with the others and the others agree with each other. Usually a wrong id in this source.',
        vals: cols.map((c) => ({ text: c.s.compared ? n(c.s.outvoted) : '--', num: c.s.compared ? c.s.outvoted : null })),
      },
      {
        key: 'games', label: 'Followed games', better: 'high',
        tip: 'Followed games.\nThe followed sports games this source would match on its own, through the last day it reaches, judged by the sports matcher.',
        vals: cols.map((c) => (c.g ? {
          text: `${n(c.g.listed)} of ${n(c.g.followed)}`,
          tip: `${n(c.g.listed)} of the ${n(c.g.followed)} followed games through ${dayLabel(c.g.through_day)}, on ${counted(c.g.channels, 'channel')}.\n${n(c.g.only_here)} no other source here lists.`,
          num: c.g.listed,
        } : { text: '--', num: null })),
      },
      {
        key: 'refresh', label: 'Last refresh',
        tip: 'Last refresh.\nHow its last refresh ended, and its record since the refresh history started.',
        vals: cols.map((c) => {
          const rel = c.s.reliability || {};
          const hist = rel.refreshes ? `${n(rel.ok)} of ${n(rel.refreshes)} refreshes worked.` : 'Its refresh record starts with its next refresh.';
          const ran = c.pg.ran_out_note ? `\n${c.pg.ran_out_note}` : '';
          const ref = c.pg.refused;
          const why = ref && ref.had != null
            ? `\nIt sent ${ref.got == null ? 'a broken file' : `${n(ref.got)} listings`} where the last good refresh had ${n(ref.had)}, so the old ones were kept. Force EPG resync, in its menu, takes the smaller file anyway.`
            : (c.pg.last_error ? `\n${c.pg.last_error}` : '');
          const tip = `${c.pg.status_label || 'OK'}.${why}${ran}\n${hist}`;
          return { text: badge(c.pg.status_badge || 'b-done', c.pg.status_label || 'OK', tip) };
        }),
      },
      {
        key: 'expires', label: 'Expires',
        tip: 'Expires.\nThe date you set for a source you pay for. An alert comes a week before it and on the day.',
        vals: cols.map((c) => ({ text: c.meta.expires_on ? escHtml(dayLabel(c.meta.expires_on)) : faint('--') })),
      },
    ];
    rows.forEach(markBest);
    return rows;
  }

  function detailRow(field, label, tip, cols) {
    return {
      key: field, label, better: 'high', tip,
      vals: cols.map((c) => {
        if (!c.s.counted) return { text: faint('not counted'), num: null };
        const p = pct(c.s[field], c.s.counted);
        return { text: pctText(p), tip: `${n(c.s[field])} of the ${n(c.s.counted)} listings counted.`, num: p };
      }),
    };
  }

  // The best value in a row: only where two or more sources have a number and they differ.
  function markBest(row) {
    if (!row.better) return;
    const nums = row.vals.map((v) => v.num).filter((v) => v != null);
    if (nums.length < 2 || Math.max(...nums) === Math.min(...nums)) return;
    const want = row.better === 'high' ? Math.max(...nums) : Math.min(...nums);
    row.vals.forEach((v) => { v.best = v.num === want; });
  }

  // A value, its detail as a tooltip, and the star in front when it is the best of the row. The
  // star leads so the digits of a column still line up on the right.
  function cellHtml(v) {
    const body = v.tip ? tipSpan(v.text, v.tip) : v.text;
    if (!v.best) return body;
    return `<span class="em-star tip-plain" data-tip="The best of these sources on this.">${icon('best')}</span>${body}`;
  }

  function sourceHead(c, cols, a, stars, P) {
    const many = cols.length > 1;
    const kind = c.meta.kind === 'provider' ? 'Provider guide' : 'XMLTV URL';
    const across = !isPhone();
    const arrows = across ? ['back', 'forward'] : ['move-up', 'move-down'];
    const name = escHtml(c.meta.name);
    const moves = many ? `<button type="button" class="btn btn-sm btn-icon" data-act="move" data-dir="up" data-sid="${c.sid}" aria-label="Move ${name} earlier"${c.i === 0 ? ' disabled' : ''}
          data-tip="Earlier. A channel's guide starts with the first source in this order that has a full schedule for it.">${icon(arrows[0])}</button>
        <button type="button" class="btn btn-sm btn-icon" data-act="move" data-dir="down" data-sid="${c.sid}" aria-label="Move ${name} later"${c.i === cols.length - 1 ? ' disabled' : ''}
          data-tip="Later.">${icon(arrows[1])}</button>` : '';
    const review = `/epg-sources/${c.sid}/review?unguided=1&account=${a.id}`;
    const isProvider = c.meta.kind === 'provider';
    const menu = `<span class="menu-wrap">
        <button class="btn btn-sm btn-icon" data-menu aria-label="Actions for ${name}">${icon('more')}</button>
        <div class="menu">
          <a class="menu-item" href="${review}">Name matches ${icon('forward')}</a>
          <button class="menu-item" data-act="refresh" data-sid="${c.sid}">${isProvider ? 'Sync now' : 'Refresh now'}</button>
          ${c.pg.refused ? `<button class="menu-item" data-act="force" data-sid="${c.sid}">Force EPG resync</button>` : ''}
          <a class="menu-item" href="/accounts/${a.id}">Edit on the account page ${icon('forward')}</a>
          <div class="sep"></div>
          <button class="menu-item danger" data-act="stop" data-sid="${c.sid}">Stop using</button>
        </div></span>`;
    const k = openTodosFor(a, P, c.sid);
    const todo = k ? `<button type="button" class="em-todo-link" data-act="goto-todo" data-sid="${c.sid}">${k} to do</button>` : '';
    const star = stars && stars.of && many
      ? `<span class="em-stars tip-plain" data-tip="${escHtml(`The best of these sources on ${stars.n} of the ${stars.of} things compared that have a better and a worse.`)}">${icon('best')} ${stars.n} of ${stars.of}</span>` : '';
    return `<div class="em-src-head">
        <div>
          <div class="em-src-name">${many ? `<span class="text-faint">${c.i + 1}.</span> ` : ''}${name}</div>
          <div class="em-src-sub"><span class="text-faint">${kind}</span>${star}${todo}</div>
        </div>
        <div class="em-src-acts">${moves}${menu}</div>
      </div>`;
  }

  // Every row's meaning in words, folded under the table: a tooltip is not there to read on a
  // phone, and a label like "Outvoted" needs its sentence once before it explains itself.
  function legendHtml(rows) {
    return `<details class="em-legend"><summary>What each row means</summary><dl>${rows.map((r) => {
      const [head, ...rest] = r.tip.split('\n');
      return `<dt>${escHtml(head.replace(/\.$/, ''))}</dt><dd>${escHtml(rest.join(' '))}${r.better ? ` <span class="text-faint">${r.better === 'high' ? 'Higher is better.' : 'Lower is better.'}</span>` : ''}</dd>`;
    }).join('')}</dl><p class="text-faint small">${icon('best')} marks the best source on a row, where there is a better and a worse.</p></details>`;
  }

  // A wide screen draws a column per source; a phone a card per source, every metric a
  // labeled line, since six columns cannot fit.
  function comparisonHtml(heads, rows) {
    if (!isPhone()) {
      return `<div class="em-cmp-scroll"><table class="tbl em-cmp">
        <thead><tr><th class="em-cmp-k"></th>${heads.map((h) => `<th class="em-cmp-src" data-source="${h.sid}">${h.html}</th>`).join('')}</tr></thead>
        <tbody>${rows.map((r) => `<tr data-metric="${r.key}"><th class="em-cmp-k">${tipSpan(escHtml(r.label), r.tip)}</th>${r.vals.map((v, i) => `<td class="num" data-label="${escHtml(heads[i].name)}">${cellHtml(v)}</td>`).join('')}</tr>`).join('')}</tbody>
      </table></div>`;
    }
    return `<div class="table-scroll"><table class="tbl tbl-cards em-rows">
        <thead><tr><th>Source</th>${rows.map((r) => `<th class="num">${tipSpan(escHtml(r.label), r.tip)}</th>`).join('')}</tr></thead>
        <tbody>${heads.map((h, i) => `<tr data-source="${h.sid}"><td class="em-rowhead" data-label="Source">${h.html}</td>${rows.map((r) => `<td class="num" data-label="${escHtml(r.label)}" data-metric="${r.key}">${cellHtml(r.vals[i])}</td>`).join('')}</tr>`).join('')}</tbody>
      </table></div>`;
  }

  function renderSources(a, P) {
    const cols = sourceColumns(a, P);
    const rows = metricRows(cols, P);
    const ranked = rows.filter((r) => r.vals.some((v) => v.best));
    const heads = cols.map((c, i) => ({
      sid: c.sid, name: c.meta.name,
      html: sourceHead(c, cols, a, { n: ranked.filter((r) => r.vals[i].best).length, of: ranked.length }, P),
    }));
    const order = a.sources.length > 1
      ? '<p class="card-note">A channel\'s guide starts with the first source in this order that has a full schedule for it, and a later source carries it on where the first one ends and their listings agree. The arrows show what a move would change before it happens.</p>' : '';
    const ord = P.order;
    const follow = ord ? `<p class="card-note">${ord.follows
      ? `Follows ${escHtml(ord.provider_name)}'s EPG order.`
      : `Has its own EPG order, not ${escHtml(ord.provider_name)}'s. <button type="button" class="btn btn-sm" data-act="follow">Follow ${escHtml(ord.provider_name)}'s order again</button>`}</p>` : '';
    const sn = P.sports_names;
    const names = sn ? `<p class="card-note">${tipSpan(escHtml(sn.line), sn.tip)}</p>` : '';
    return card('sources', `EPG sources <span class="cnt">${cols.length}</span>`,
      `<a class="btn btn-sm tip-plain" href="/accounts/${a.id}" data-tip="Sources are added on the account page: an XMLTV URL, or another account's guide.">Add source ${icon('forward')}</a>`,
      `${follow}${order}${comparisonHtml(heads, rows)}${legendHtml(rows)}${names}`);
  }

  // ── The provider view ──────────────────────────────────────────────────────

  function renderProviderSources(p, PV) {
    const pv = PV.scorecard;
    const accts = pv.accounts.map(acct).filter(Boolean);
    const rowName = (key) => (key === 'own' ? 'Provider\'s EPG' : srcName(Number(key)));
    const rowNote = (key) => (key === 'own'
      ? 'Each account\'s own guide. They fill one place in the provider\'s list, so they are one row here.'
      : `An XMLTV URL read by ${accts.filter((a) => a.sources.includes(Number(key))).map((a) => a.name).join(', ')}.`);
    const metrics = [
      { key: 'covered', label: 'Covers', tip: 'Covers.\nStreams it has listings for. A stream that two or more channels or accounts carry is counted once.', better: 'high', v: (r) => ({ text: n(r.covered), num: r.covered }) },
      { key: 'only', label: 'Only here', tip: 'Only here.\nStreams no other source covers on any of these accounts.', better: 'high', v: (r) => ({ text: n(r.only_here), num: r.only_here }) },
      { key: 'guide', label: 'Guide from here', tip: 'Guide from here.\nStreams whose guide starts with it on at least one account.', v: (r) => ({ text: n(r.guides) }) },
      {
        key: 'reach', label: 'Reaches', better: 'high',
        tip: 'Reaches.\nThe last day at least half of the channels it covers have listings for, counted on each account the way that account\'s own view counts it.',
        v: (r) => (r.reach && r.reach.day
          ? { text: escHtml(dayLabel(r.reach.day)), tip: r.reach.days.map(([d, k]) => `${dayLabel(d)}: ${n(k)}`).join('\n'), num: daysOut(r.reach.day) }
          : { text: '--', num: null }),
      },
    ];
    const rows = metrics.map((m) => {
      const r = { key: m.key, label: m.label, tip: m.tip, better: m.better, vals: pv.rows.map(m.v) };
      markBest(r);
      return r;
    });
    const heads = pv.rows.map((r, i) => ({
      sid: r.key, name: rowName(r.key),
      html: `<div class="em-src-name"><span class="text-faint">${i + 1}.</span> ${tipSpan(escHtml(rowName(r.key)), rowNote(r.key))}</div>`,
    }));
    const list = (p.list || []).map(escHtml).join(', ');
    const acctLines = accts.map((a) => {
      const ord = (PV.accounts[a.id] || {}).order;
      const how = ord && ord.follows ? `follows ${escHtml(p.name)}'s order` : 'has its own order';
      return `<li><a href="#" data-act="scope" data-aid="${a.id}">${escHtml(a.name)}</a>: ${n(a.channels)} channels on ${n(pv.by_account[a.id])} different streams, ${how}: ${a.sources.map((s) => escHtml(srcName(s))).join(', ')}</li>`;
    }).join('');
    return card('sources', `${escHtml(p.name)}'s EPG sources <span class="cnt">${pv.rows.length}</span>`,
      `<a class="btn btn-sm tip-plain" href="/accounts" data-tip="A source is added to a provider on the Accounts page, in its provider card.">Add source ${icon('forward')}</a>`,
      `<p class="card-note">${n(accts.reduce((t, a) => t + a.channels, 0))} channels over ${counted(accts.length, 'account')}, carrying ${n(pv.streams)} different streams. The numbers here count streams: a stream that two or more channels or accounts carry is counted once. ${n(pv.no_guide)} streams have no listings from any source.</p>
       ${comparisonHtml(heads, rows)}${legendHtml(rows)}
       <p class="card-note">${escHtml(p.name)}'s own list: ${list || 'nothing yet'}. Each account:</p>
       <ul class="em-plain">${acctLines}</ul>`);
  }

  // ── To do: what the EPG check found ────────────────────────────────────────

  // An account's findings, as the To do tab lists them, plus a source whose last refresh was
  // refused: not a stored finding, but the source's own status.
  function findingsOf(a, P) {
    return P.findings.map((f) => ({ ...f, aid: a.id, key: `${a.id}:${f.source_id}:${f.kind}:${f.subject || ''}` }))
      .concat(P.sources.filter((pg) => pg.refused).map((pg) => ({
        source_id: pg.id, kind: 'refused', subject: null, count: 0, aid: a.id, key: `${a.id}:${pg.id}:refused:`,
        detail: { ...pg.refused, ran_out: !!pg.ran_out_note }, line: pg.last_error, tip: '',
      })));
  }

  // One id many channels share is one problem, however many sources carry it: the fix stops
  // the id on every source the account reads. So the To do item is the id, listing its sources.
  function mergeShared(list) {
    const out = [];
    const byId = new Map();
    list.forEach((f) => {
      if (f.kind !== 'shared_id') { out.push(f); return; }
      const k = `${f.aid}:${f.subject}`;
      if (!byId.has(k)) {
        const m = { ...f, key: `${f.aid}:shared:${f.subject}`, parts: [] };
        byId.set(k, m);
        out.push(m);
      }
      const m = byId.get(k);
      m.parts.push(f);
      m.count = Math.max(m.count, f.count);
    });
    return out;
  }

  // [{a, P}] for the scope: one account, or each account on the provider that has its data.
  function scopeParts() {
    const D = scopeData();
    if (!D || D.error) return [];
    const a = scopeAccount();
    if (a) return [{ a, P: D }];
    return D.scorecard.accounts.map((aid) => ({ a: acct(aid), P: D.accounts[aid] })).filter((x) => x.a && x.P);
  }
  const todoList = (parts) => mergeShared(parts.flatMap(({ a, P }) => findingsOf(a, P)));
  function openTodosFor(a, P, sid) {
    return todoList([{ a, P }]).filter((f) => (f.parts || [f]).some((x) => x.source_id === sid)).length;
  }

  // The groups To do is drawn in, worst first: what is wrong, in a sentence, and what the fix
  // does. Every kind the check stores has a group; a kind with none is not drawn and is logged.
  const TODO_GROUPS = [
    {
      kind: 'refused', title: 'Sources whose last refresh was refused',
      blurb: 'A refresh that brings far fewer listings than the last good one is refused, so a cut-off file cannot wipe a good guide, and the old listings are kept. Refresh again later, or force it if the smaller file is right.',
    },
    {
      kind: 'shared_id', title: 'Channels showing the wrong guide',
      blurb: 'Many channels with different names read one EPG id, so they all show that one channel\'s schedule. Stopping the id for them lets each take its guide from a source with an id of its own.',
    },
    {
      kind: 'name_matches', title: 'Channels with no guide that could get one',
      blurb: 'A source lists a channel under the same name. Accepting gives each channel those listings; Review shows every match first.',
    },
    {
      kind: 'better_source', title: 'Channels another source would serve better',
      blurb: 'Their guide starts with one source, but another runs further ahead, describes more or agrees with the rest. Using it pins those channels to it.',
    },
    {
      kind: 'adds_nothing', title: 'Sources that add nothing',
      blurb: 'Every channel it covers is covered as well or better by another source.',
    },
  ];
  const KIND_ORDER = Object.fromEntries(TODO_GROUPS.map((g, i) => [g.kind, i]));
  const REASON = {
    reach: 'it runs further ahead', detail: 'it describes more of its listings',
    doubled: 'theirs lists two programs at once', one_title: 'theirs lists one title all day',
    outvoted: 'the others agree with each other and not with theirs',
  };

  function betterChannels(P, f) {
    return P.scorecard.channels.filter((c) => c.better && c.best === f.source_id && !c.pinned);
  }

  // What the better source's overall agreement says about it: a source the others disagree
  // with most can still run furthest ahead, and the reader is told so rather than left to find it.
  function betterCaution(P, f) {
    const srcs = P.scorecard.sources.filter((s) => s.compared);
    const mine = srcs.find((s) => s.source_id === f.source_id);
    if (!mine || srcs.length < 2) return '';
    const share = (s) => s.agree / s.compared;
    if (srcs.some((s) => share(s) < share(mine))) return '';
    return ` Check a few first: overall it matches the other sources least (${pctText(pct(mine.agree, mine.compared))}).`;
  }

  function partFor(aid) {
    return (scopeParts().find((x) => x.a.id === aid) || {}).P;
  }

  function todoWords(f) {
    const a = acct(f.aid);
    const P = partFor(f.aid);
    const src = escHtml(srcName(f.source_id));
    const on = STATE.scope.kind === 'provider' ? `On ${escHtml(a.name)}: ` : '';
    const det = f.detail || {};
    if (f.kind === 'refused') {
      const sent = det.got == null ? 'a file that could not be read whole' : `${n(det.got)} listings`;
      return {
        head: `<strong>${src}</strong> kept its old listings`,
        sub: `${on}its last refresh sent ${sent} where the last good one had ${n(det.had)}.${det.ran_out ? ' The kept ones have run out for some channels.' : ''}`,
      };
    }
    if (f.kind === 'shared_id') {
      const what = f.parts.map((x) => `${escHtml(srcName(x.source_id))} gives them "${escHtml((x.detail || {}).name || x.subject)}"`);
      return {
        head: `<strong>${n(f.count)} channels</strong> all read one EPG id`,
        sub: `${on}they read the EPG id <code>${escHtml(f.subject)}</code>: ${joinLabels(what)}.`,
      };
    }
    if (f.kind === 'name_matches') {
      return { head: `<strong>${n(f.count)} channels</strong> match a name in ${src}`, sub: `${on}none of them has a guide now.` };
    }
    if (f.kind === 'better_source') {
      const why = Object.entries(det.why || {}).sort((x, y) => y[1] - x[1]);
      const from = Object.entries(det.from || {}).sort((x, y) => y[1] - x[1])
        .map(([sid, k], _i, all) => `${escHtml(srcName(Number(sid)))}${all.length > 1 ? ` (${n(k)})` : ''}`);
      return {
        head: `<strong>${n(f.count)} channels</strong> would do better with ${src}`,
        sub: `${on}${why.length ? `mostly because ${REASON[why[0][0]] || why[0][0]} (${n(why[0][1])}). ` : ''}${from.length ? `Now from ${joinLabels(from)}.` : ''}${P ? betterCaution(P, f) : ''}`,
      };
    }
    if (f.kind === 'adds_nothing') {
      return { head: `<strong>${src}</strong> adds nothing`, sub: `${on}${escHtml(f.line || '')}` };
    }
    console.warn('EPG Manager: no words for finding kind', f.kind);
    return { head: escHtml(f.line || f.kind), sub: '' };
  }

  function todoActs(f) {
    const key = escHtml(f.key);
    if (f.kind === 'refused') {
      return `<button type="button" class="btn btn-sm" data-act="refresh" data-sid="${f.source_id}" data-aid="${f.aid}">Refresh now</button>
        <button type="button" class="btn btn-sm btn-primary" data-act="force" data-sid="${f.source_id}" data-aid="${f.aid}">Force EPG resync</button>`;
    }
    if (f.kind === 'name_matches') {
      return `<a class="btn btn-sm" href="/epg-sources/${f.source_id}/review?unguided=1&account=${f.aid}">Review ${icon('forward')}</a>
        <button type="button" class="btn btn-sm btn-primary" data-act="accept-all" data-key="${key}">Accept ${n(f.count)}</button>`;
    }
    if (f.kind === 'shared_id') {
      return `<a class="btn btn-sm" href="/epg-sources/${f.source_id}/review?view=shared">See channels ${icon('forward')}</a>
        <button type="button" class="btn btn-sm btn-primary" data-act="stop-shared" data-key="${key}">Stop using id ${escHtml(f.subject)}</button>`;
    }
    if (f.kind === 'better_source') {
      const P = partFor(f.aid);
      const k = P ? betterChannels(P, f).length : 0;
      return `<button type="button" class="btn btn-sm" data-act="show-better" data-key="${key}">Show them</button>
        <button type="button" class="btn btn-sm btn-primary" data-act="use-better" data-key="${key}"${k ? '' : ' disabled'}>Use ${escHtml(srcName(f.source_id))}</button>`;
    }
    if (f.kind === 'adds_nothing') {
      return `<button type="button" class="btn btn-sm" data-act="stop" data-sid="${f.source_id}" data-aid="${f.aid}">Stop using</button>`;
    }
    return '';
  }

  function findingItem(f) {
    const w = todoWords(f);
    const tip = f.kind === 'refused' ? f.line : (f.parts || [f]).map((x) => `${x.line || ''}\n${x.tip || ''}`).join('\n\n');
    const sources = (f.parts || [f]).map((x) => x.source_id).join(' ');
    return `<li class="em-todo" data-finding="${escHtml(f.key)}" data-kind="${f.kind}" data-source="${sources}">
      <div class="em-todo-main">
        <div class="em-todo-head">${tip ? tipSpan(w.head, tip) : w.head}</div>
        <div class="em-todo-sub">${w.sub}</div>
      </div>
      <div class="em-todo-acts">${todoActs(f)}</div>
    </li>`;
  }

  function renderTodo(parts) {
    const all = todoList(parts).sort((x, y) => (KIND_ORDER[x.kind] ?? 99) - (KIND_ORDER[y.kind] ?? 99) || y.count - x.count);
    if (!all.length) {
      return card('todo', 'To do <span class="cnt">0</span>', '',
        '<div class="empty-state"><p>Nothing to act on.</p><p class="text-muted">The EPG check found no channel without a guide that a name would give one, no shared id and no better source.</p></div>');
    }
    const groups = TODO_GROUPS.map((g) => {
      const fs = all.filter((f) => f.kind === g.kind);
      if (!fs.length) return '';
      return `<section class="em-todo-group" data-group="${g.kind}">
        <h3 class="em-todo-title">${escHtml(g.title)} <span class="cnt">${fs.length}</span></h3>
        <p class="em-todo-blurb">${escHtml(g.blurb)}</p>
        <ul class="em-todos">${fs.map(findingItem).join('')}</ul>
      </section>`;
    }).join('');
    const at = (all.find((f) => f.found_at) || {}).found_at;
    const found = at ? ` Last checked ${escHtml(shortDay(at))} at ${escHtml(clock(at))}.` : '';
    return card('todo', `To do <span class="cnt">${all.length}</span>`, '',
      `<p class="card-note">What the EPG check found after the last guide refresh.${found} Nothing changes a guide until you confirm it.</p>${groups}`);
  }

  // ── Channels the sources disagree about ────────────────────────────────────

  const CH_FILTERS = [
    ['look', 'Worth a look', 'Channels where the sources disagree, one is outvoted, or another source would serve it better.'],
    ['disagree', 'Sources disagree', 'At least two of its sources list different programs.'],
    ['better', 'Better elsewhere', 'Another source would serve it better than the one its guide starts with: the channels the To do list counts.'],
    ['filled', 'Carried on', 'A later source carries its guide on past the end of the first one.'],
    ['pinned', 'Pinned', 'Set to take its guide from one source, on the channel page or here.'],
    ['all', 'All', 'Every channel two or more sources cover.'],
  ];
  function chMatches(c, f) {
    const dis = c.verdicts.some((v) => !AGREEING.has(v.verdict) && v.verdict !== 'no-overlap');
    const better = !!c.better && !c.pinned;
    if (f === 'look') return dis || better;
    if (f === 'disagree') return dis;
    if (f === 'better') return better;
    if (f === 'filled') return c.filled.length > 0;
    if (f === 'pinned') return c.pinned;
    if (f === 'all') return true;
    console.warn('EPG Manager: unknown channel filter', f);
    return true;
  }

  // A source's place in the account's order, the number the Sources tab shows beside its name.
  function srcNum(sid) {
    const a = scopeAccount();
    return a ? a.sources.indexOf(sid) + 1 : sid;
  }

  // A phone draws each row as a card (design/standard.md 4.10): the checkbox, the channel with
  // its guide and the best source under it, and the match badges. The desktop's two cells for
  // those are not drawn there, so both are built once and said in both places.
  function chRow(c) {
    const sel = STATE.sel.has(c.channel_id);
    const cur = c.current;
    const filled = c.filled.length
      ? `<div class="text-faint small">then ${c.filled.map((s) => escHtml(srcName(s))).join(', then ')}</div>` : '';
    const better = c.best != null && c.best !== cur;
    const verdicts = c.verdicts.length
      ? c.verdicts.map((v) => {
        const [cls, word] = verdictOf(v.verdict);
        return `<div class="em-pair"><span class="text-faint small">${srcNum(v.source_id)} and ${srcNum(v.other_source_id)}</span> ${badge(cls, word, `${srcName(v.source_id)} and ${srcName(v.other_source_id)}: ${word.toLowerCase()}.`)}</div>`;
      }).join('')
      : faint('not compared');
    const from = `${cur != null ? escHtml(srcName(cur)) : faint('no guide')}${c.pinned ? ` ${badge('b-paused', 'Pinned', 'Its guide always starts with this source, whatever the order says.')}` : ''}${filled}`;
    const best = `${c.best != null ? (better ? `<strong>${escHtml(srcName(c.best))}</strong>` : escHtml(srcName(c.best))) : '--'}
        <div class="text-faint small">${escHtml((c.reasons || [])[0] || '')}</div>`;
    const fact = (k, v) => `<div class="pc-only pc-fact"><span class="pc-fact-k">${k}</span>${v}</div>`;
    const open = STATE.open.has(c.channel_id);
    return `<tr data-channel="${c.channel_id}" class="${sel ? 'is-sel' : ''}">
      <td class="em-ck pc-lead pick-cell"><input type="checkbox" autocomplete="off" data-act="sel" data-cid="${c.channel_id}"${sel ? ' checked' : ''} aria-label="Select ${escHtml(c.name || '')}"></td>
      <td class="pc-main"><button type="button" class="em-link" data-act="peek" data-cid="${c.channel_id}" aria-expanded="${open}">${icon(open ? 'expand' : 'forward')} ${escHtml(c.name || '')}</button>
        ${fact('Guide from', from)}${fact('Best here', best)}</td>
      <td>${from}</td>
      <td>${best}</td>
      <td class="pc-chips">${verdicts}</td>
    </tr>${open ? `<tr class="em-peek-row"><td colspan="5" class="pc-open">${peekHtml(c)}</td></tr>` : ''}`;
  }

  function peekHtml(c) {
    const pk = STATE.peek.get(c.channel_id);
    if (!pk) return '<p class="text-faint small">Loading the listings...</p>';
    if (pk.error) return `<p class="text-faint small">Could not load the listings: ${escHtml(pk.error)}</p>`;
    const cols = c.sources.map((s) => {
      const rows = pk.listings[s.source_id] || [];
      const list = rows.length ? rows.slice(0, 14).map(([st, , title, sub, desc, inGuide]) => `<li class="${inGuide ? '' : 'em-alt'}">
          <span class="em-t">${escHtml(shortDay(st))} ${escHtml(clock(st))}</span>
          <span>${escHtml(title)}${sub ? ` <span class="text-faint">- ${escHtml(sub)}</span>` : ''}${desc ? '' : ' <span class="text-faint small">(no description)</span>'}</span></li>`).join('')
        : `<li class="text-faint">Nothing listed in the next ${pk.hours} hours.</li>`;
      return `<div><div class="em-peek-h">${escHtml(srcName(s.source_id))}${s.source_id === pk.current ? ` ${badge('b-done', 'Guide')}` : ''}</div><ol>${list}</ol></div>`;
    }).join('');
    return `<div class="em-peek">${cols}</div><p class="text-faint small">Listings in grey are kept but not in the guide. <a href="/channels/${c.channel_id}/guide-compare">Compare sources for this channel ${icon('forward')}</a></p>`;
  }

  function renderChannels(a, P) {
    if (a.sources.length < 2) {
      return card('channels', 'Channels', '', `<div class="empty-state"><p>Nothing to compare channel by channel.</p>
        <p class="text-muted">${escHtml(a.name)} reads one EPG source, so each channel's guide can only come from it. Add a second source on the account page to compare them here.</p></div>`);
    }
    const all = P.scorecard.channels;
    const f = STATE.chFilter;
    const counts = Object.fromEntries(CH_FILTERS.map(([k]) => [k, all.filter((c) => chMatches(c, k)).length]));
    const q = STATE.chQ.toLowerCase();
    const list = all.filter((c) => chMatches(c, f) && (!q || (c.name || '').toLowerCase().includes(q)));
    const shown = list.slice(0, STATE.chShown);
    const chips = CH_FILTERS.map(([k, label, tip]) => `<button type="button" class="chip${k === f ? ' active' : ''} tip-plain" data-chfilter="${k}" data-tip="${escHtml(tip)}">${label} <span class="cnt">${n(counts[k])}</span></button>`).join('');
    const selN = STATE.sel.size;
    const useOpts = a.sources.map((s) => `<option value="${s}">${escHtml(srcName(s))}</option>`).join('');
    const bulk = `<div class="bulk-bar"${selN ? '' : ' hidden'}>
        <span><strong>${n(selN)}</strong> selected</span>
        <select id="em-use-src" aria-label="Source to use">${useOpts}</select>
        <button type="button" class="btn btn-sm btn-primary" data-act="use-selected">Use it for these</button>
        <button type="button" class="btn btn-sm" data-act="unpin-selected">Clear their pins</button>
        <button type="button" class="btn btn-sm" data-act="sel-none">Clear selection</button>
      </div>`;
    const table = shown.length ? `<div class="table-scroll"><table class="tbl pcard em-ch">
        <thead><tr><th class="em-ck"><input type="checkbox" data-act="sel-page" aria-label="Select every channel shown"></th><th>Channel</th><th>Guide from</th><th>Best here</th><th>${tipSpan('Match', 'How each pair of its sources compare, judged the way the compare-sources page judges them. The numbers are the sources\' places in the order.')}</th></tr></thead>
        <tbody>${shown.map(chRow).join('')}</tbody></table></div>
        ${list.length > shown.length ? `<div class="em-more"><button type="button" class="btn btn-sm" data-act="ch-more">Show ${n(Math.min(PER_PAGE, list.length - shown.length))} more</button> <span class="text-faint small">${n(shown.length)} of ${n(list.length)}</span></div>` : ''}`
      : '<div class="empty-state"><p>No channel matches.</p></div>';
    return card('channels', `Channels <span class="cnt">${n(all.length)}</span>`, '',
      `<p class="card-note">Every channel on ${escHtml(a.name)} that two or more of its sources cover. Pick channels and choose the source their guide starts with; a pin stays until you clear it.</p>
      <div class="em-ch-tools"><div class="chips">${chips}</div>
        <div class="search-wrap"><input type="search" class="search" id="em-ch-q" value="${escHtml(STATE.chQ)}" placeholder="Channel name" aria-label="Search channels"></div></div>
      <p class="card-note">Sources by number: ${a.sources.map((sid, i) => `<strong>${i + 1}</strong> ${escHtml(srcName(sid))}`).join(', ')}.</p>
      ${bulk}${table}`);
  }

  // ── How far ahead ──────────────────────────────────────────────────────────

  function renderReach(a, P) {
    const series = [{ name: `${a.name}'s guide`, r: P.scorecard.guided, own: true }]
      .concat(a.sources.map((s) => ({ name: srcName(s), r: (P.scorecard.sources.find((x) => x.source_id === s) || {}).reach })));
    const days = [];
    for (let k = 0; k <= 7; k += 1) days.push(addDays(TODAY, k));
    // Channels whose listings run at least through each day: a running total from the far end.
    const through = (r, day) => (r && r.days ? r.days.filter(([d]) => d >= day).reduce((t, [, k]) => t + k, 0) : 0);
    const head = days.map((d) => `<th class="num">${escHtml(dayLabel(d))}</th>`).join('');
    const rows = series.map((s) => {
      const total = s.r ? s.r.channels : 0;
      const cells = days.map((d) => {
        const k = through(s.r, d);
        const p = pct(k, total);
        return `<td class="num em-heat" data-label="${escHtml(dayLabel(d))}" style="--p:${p || 0}">${tipSpan(pctText(p), `${n(k)} of ${n(total)} channels have listings through ${dayLabel(d)}.`)}</td>`;
      }).join('');
      return `<tr${s.own ? ' class="em-own"' : ''}><td data-label="Guide">${escHtml(s.name)}<div class="text-faint small">${n(total)} channels</div></td>${cells}</tr>`;
    }).join('');
    return card('reach', 'How far ahead', '',
      `<p class="card-note">The share of each guide's channels that still have listings on each day. The account's own row is what its guide shows after the sources are combined.</p>
      <div class="table-scroll"><table class="tbl tbl-cards em-reach"><thead><tr><th>Guide</th>${head}</tr></thead><tbody>${rows}</tbody></table></div>`);
  }

  // ── Similar schedules ──────────────────────────────────────────────────────

  function simQuery() {
    const a = scopeAccount();
    const p = new URLSearchParams();
    if (BOOT.group) p.set('group_id', BOOT.group.id);
    else if (STATE.simScope === 'mine' && a && a.sources.length > 1) p.set('source', a.sources[0]);
    return p.toString();
  }

  function loadSimilar(force = false) {
    const q = simQuery();
    if (STATE.similar.has(q) && !force) return;
    STATE.similar.set(q, { loading: true });
    jsonFetch(`/api/epg-manager/similar${q ? `?${q}` : ''}`).then((d) => {
      STATE.similar.set(q, { ...d, pagesLoaded: 1 });
    }).catch((e) => STATE.similar.set(q, { error: e.message || 'Request failed.' })).then(render);
  }

  function moreSimilar() {
    const q = simQuery();
    const cur = STATE.similar.get(q);
    if (!cur || cur.loading || cur.pagesLoaded >= cur.pages) { STATE.simShown += SIM_STEP; render(); return; }
    if (cur.fetching) return;   // a second click would append the same page twice
    cur.fetching = true;
    const p = new URLSearchParams(q);
    p.set('page', cur.pagesLoaded + 1);
    jsonFetch(`/api/epg-manager/similar?${p}`).then((d) => {
      cur.clusters = cur.clusters.concat(d.clusters);
      cur.pagesLoaded += 1;
      STATE.simShown += SIM_STEP;
    }).catch((e) => showToast(e.message, { type: 'error' })).then(() => { cur.fetching = false; render(); });
  }

  function clusterHtml(c) {
    const open = STATE.simOpen.has(c.id);
    const lead = c.copies.find((x) => x.is_lead) || c.copies[0];
    const best = (field) => Math.max(...c.copies.map((x) => x[field] || 0));
    const star = (x, field) => (x[field] && x[field] === best(field) && c.copies.some((y) => (y[field] || 0) !== x[field]) ? cellHtml({ text: n(x[field]), best: true }) : n(x[field]));
    const rows = c.copies.map((x) => `<tr class="${x.active ? '' : 'em-dim'}">
        <td data-label="EPG id"><code class="em-id">${escHtml(x.epg_id)}</code>${x.is_lead ? ` ${badge('b-done', 'Reference', 'The copy the others are compared with: a channel\'s guide first, then the one with the most description text.')}` : ''}${x.active ? '' : ` ${badge('b-abort', 'Not in use', 'No channel takes its guide from this copy.')}`}
          <div class="text-faint small">${escHtml(x.source_name)}</div></td>
        <td data-label="Channels">${x.channels.map(escHtml).slice(0, 2).join(', ')}${x.channel_count > 2 ? ` <span class="text-faint">and ${n(x.channel_count - 2)} more</span>` : ''}</td>
        <td data-label="Programs" class="num">${star(x, 'listings')}</td>
        <td data-label="Until">${escHtml(x.until || '--')}</td>
        <td data-label="Described" class="num">${star(x, 'described')}</td>
        <td data-label="Episode titles" class="num">${star(x, 'subtitled')}</td>
        <td data-label="Differs">${x.is_lead ? '' : (x.differs_in && x.differs_in.length ? escHtml(x.differs_in.join(', ')) : faint('nothing'))}</td>
      </tr>`).join('');
    const links = c.links.length ? `<div class="em-links"><div class="text-faint small">Related schedules in other clusters:</div>${c.links.map((l) => {
      const [cls, word] = verdictOf(l.verdict);
      return `<div>${badge(cls, word, l.summary)} <code class="em-id">${escHtml(l.from.epg_id)}</code> and <code class="em-id">${escHtml(l.to.epg_id)}</code> <span class="text-faint small">in ${escHtml(l.to.source_name)}, ${n(l.to.listings)} programs until ${escHtml(l.to.until || '--')}</span></div>`;
    }).join('')}</div>` : '';
    return `<div class="em-cluster" data-cluster="${c.id}">
      <button type="button" class="em-cluster-head" data-act="cluster" data-id="${c.id}" aria-expanded="${open}">
        ${icon(open ? 'expand' : 'forward')}
        ${badge(c.identical ? 'b-done' : 'b-sched', c.kind_label)}
        <span class="em-cluster-title"><code class="em-id">${escHtml(lead.epg_id)}</code> <span class="text-faint">and ${counted(c.n - 1, 'other id')}</span></span>
        <span class="text-faint small">${n(lead.listings)} programs until ${escHtml(lead.until || '--')}</span>
      </button>
      ${open ? `<div class="table-scroll"><table class="tbl tbl-cards"><thead><tr><th>EPG id</th><th>Channels</th><th class="num">Programs</th><th>Until</th><th class="num">Described</th><th class="num">Episode titles</th><th>Differs from the reference</th></tr></thead><tbody>${rows}</tbody></table></div>${links}` : ''}
    </div>`;
  }

  function renderSimilar(a) {
    const q = simQuery();
    loadSimilar();
    const S = STATE.similar.get(q) || { loading: true };
    const scanBtn = '<button type="button" class="btn btn-sm" data-act="epg-scan">Scan now</button>';
    const title = 'Similar schedules';
    if (S.loading) return card('similar', title, scanBtn, '<p class="text-faint">Loading the scan...</p>');
    if (S.error) return card('similar', title, scanBtn, `<div class="empty-state"><p>Could not load the scan.</p><p class="text-muted">${escHtml(S.error)}</p></div>`);
    const intro = '<p class="card-note">Nothing here needs doing. The scan finds EPG ids that carry the same schedule, which is where to look when a channel\'s guide is wrong or missing: open a group to see its copies side by side, compared with one reference copy, with a star on the copy that holds the most. A channel\'s key is then set on its channel page.</p>';
    const scan = S.scan || {};
    const running = scan.status === statusVocab('EPG_SCAN').RUNNING;
    const runningLine = running ? `<div class="em-state"><span>${badge('b-sched', 'Scanning')}</span><span>Started ${escHtml(scan.started_at || '')}. This card reloads when it finishes, about a minute on a full guide.</span></div>` : '';
    const failedLine = scan.status === statusVocab('EPG_SCAN').FAILED ? `<div class="em-state"><span>${badge('b-fail', 'Last scan failed')}</span><span>${escHtml(scan.finished_at || '')}: ${escHtml(scan.error || '')}</span></div>` : '';
    const btn = running ? '<button type="button" class="btn btn-sm" data-act="epg-scan" disabled>Scanning...</button>' : scanBtn;
    const r = S.result;
    if (!r) {
      return card('similar', title, btn, `${intro}${runningLine}${failedLine}<div class="empty-state"><p>No scan result yet.</p><p class="text-muted">Scan now reads every schedule in the guide, about a minute on a full one, and lists the ids that carry the same programs.</p></div>`);
    }
    const label = q.startsWith('source=') ? srcName(a.sources[0]) : null;
    const scope = a && a.sources.length > 1 && !BOOT.group ? `<select id="em-sim-scope" aria-label="Which schedules">
        <option value="mine"${STATE.simScope === 'mine' ? ' selected' : ''}>With a copy in ${escHtml(srcName(a.sources[0]))}</option>
        <option value="all"${STATE.simScope === 'all' ? ' selected' : ''}>Every source</option></select>` : '';
    const group = BOOT.group ? `<span class="chip active">Merged channel: ${escHtml(BOOT.group.name)} <a href="/epg-manager?tab=similar" aria-label="Show every group">${icon('close')}</a></span>` : '';
    const c = S.counts || {};
    const multi = (c.identical || 0) + (c.details || 0);
    const clusters = S.clusters.slice(0, STATE.simShown);
    const where = label ? ` with a copy in ${escHtml(label)}` : BOOT.group ? ` carried by ${escHtml(BOOT.group.name)}'s channels` : '';
    const more = S.total > clusters.length ? `<div class="em-more"><button type="button" class="btn btn-sm" data-act="sim-more">Show more</button> <span class="text-faint small">${n(clusters.length)} of ${n(S.total)}</span></div>` : '';
    return card('similar', `${title} <span class="cnt">${n(S.total)}</span>`, btn,
      `${intro}${runningLine}${failedLine}
      <div class="em-state"><span>Last scan, of every source: <strong>${escHtml(r.finished_at || '')}</strong>, took ${((r.elapsed_ms || 0) / 1000).toFixed(0)} s</span>
        <span><strong>${n(r.schedules)}</strong> schedules over ${n(r.listings)} listings</span></div>
      <div class="em-sim-tools">${scope}${group}<span class="text-faint small">${n(S.total)} groups${where}: ${n(multi)} carried by two or more ids (${n(c.identical)} identical in every way, ${n(c.details)} with details differing) and ${n(c.related)} with a related schedule under another id; some are both. Largest first.</span></div>
      ${clusters.length ? clusters.map(clusterHtml).join('') : emptySimilar(label)}
      ${more}`);
  }

  // No group with a copy in the account's first source usually means the source is newer than
  // the scan, which reads only what the guide held when it ran: say so, and where to look.
  function emptySimilar(label) {
    if (!label) return '<div class="empty-state"><p>Nothing matches.</p></div>';
    return `<div class="empty-state"><p>No group from the last scan has a copy in ${escHtml(label)}.</p>
      <p class="text-muted">The scan reads what the guide held when it ran, so a source added since then is in none of its groups. Pick Every source to see them all, or Scan now to include it.</p></div>`;
  }

  // ── Page ───────────────────────────────────────────────────────────────────

  // Each card's icon tile, by what it holds (design/standard.md 4.7).
  const CARD_ICONS = { sources: ['nav-epg-manager', 'green'], reach: ['time', 'amber'], todo: ['ok', 'green'],
    channels: ['channel', 'blue'], similar: ['duplicate', 'violet'] };
  function card(id, title, actions, body) {
    const ic = CARD_ICONS[id];
    return `<div class="card em-card" id="em-${id}">
      <div class="card-head"><h2>${ic ? iconTile(ic[0], ic[1]) : ''}${title}</h2><div class="card-head-actions">${actions}</div></div>
      <div class="card-body">${body}</div></div>`;
  }

  // Four tabs. How far ahead is a second card on Sources, since it compares the same sources;
  // four labels fit a 375px phone in one strip. Similar schedules shortens to Similar there.
  const TABS = [['sources', 'Sources'], ['todo', 'To do'], ['channels', 'Channels'], ['similar', 'Similar schedules', 'Similar']];

  function render() {
    const root = document.getElementById('em-root');
    if (!root) return;
    if (!STATE.scope) {
      root.innerHTML = readers().length
        ? renderAccounts()
        : `<div class="empty-state">${iconTile('nav-epg-manager', 'green')}<b>No account reads an EPG source yet</b><span>Add an account, or a source on an account's page, and its guides are compared here.</span></div>`;
      return;
    }
    const D = scopeData();
    const a = scopeAccount();
    const p = scopeProvider();
    const parts = scopeParts();
    let cards;
    if (STATE.tab === 'similar') {
      cards = renderSimilar(a);
    } else if (!D || STATE.loading) {
      cards = '<div class="card em-card"><div class="card-body"><p class="text-faint">Loading what the sources hold. A large account takes a few seconds.</p></div></div>';
    } else if (D.error) {
      cards = `<div class="card em-card"><div class="card-body"><div class="empty-state"><p>Could not load this scope.</p><p class="text-muted">${escHtml(D.error)}</p></div></div></div>`;
    } else if (STATE.tab === 'sources') {
      cards = a ? renderSources(a, D) + renderReach(a, D) : renderProviderSources(p, D);
    } else if (STATE.tab === 'todo') {
      cards = renderTodo(parts);
    } else if (STATE.tab === 'channels') {
      cards = a ? renderChannels(a, D) : card('channels', 'Channels', '', `<div class="empty-state"><p>Channels are compared one account at a time.</p><p class="text-muted">Pick an account above. ${escHtml(p.name)}'s accounts each choose their own channels' guides.</p></div>`);
    } else {
      console.warn('EPG Manager: unknown tab', STATE.tab);
      cards = '';
    }
    const todoN = D && !D.error ? todoList(parts).length : null;
    const label = (long, short) => (short ? `<span class="em-tab-long">${long}</span><span class="em-tab-short">${short}</span>` : long);
    const tabs = `<div class="tabs em-tabs">${TABS.map(([k, long, short]) => `<a href="?tab=${k}" class="tab${k === STATE.tab ? ' active' : ''}" data-tab="${k}">${label(long, short)}${k === 'todo' && todoN != null ? ` <span class="count">${todoN}</span>` : ''}</a>`).join('')}</div>`;
    root.innerHTML = renderScope() + tabs + cards;
    const selPage = root.querySelector('[data-act="sel-page"]');
    if (selPage) {
      const boxes = [...root.querySelectorAll('[data-act="sel"]')];
      selPage.checked = boxes.length > 0 && boxes.every((b) => b.checked);
    }
  }

  // ── Actions ────────────────────────────────────────────────────────────────

  function findingByKey(key) {
    return todoList(scopeParts()).find((f) => f.key === key);
  }
  const sampleList = (names, total) => names.slice(0, 8).concat(total > 8 ? [`and ${n(total - 8)} more`] : []);
  const failed = (e) => { if (e && !e.cancelled) showToast(e.message || 'Request failed.', { type: 'error' }); };

  // A following account that moves or stops a source its provider's list placed gets its own
  // order (DESIGN-epg-sources.md §15.3). The server refuses with `confirm_required`; the
  // preview's dialog carries that sentence, and `confirm` is sent only when it did. A preview
  // that failed, or an order that changed since, gets the refusal and asks then.
  function post(url, body) {
    return jsonFetch(url, { method: 'POST', body: JSON.stringify(body || {}) });
  }

  function postOwnOrder(url, body) {
    return post(url, body).catch((e) => {
      const need = e && e.data && e.data.confirm_required;
      if (!need) throw e;
      hideToast();
      return confirmModal({
        title: 'Give this account its own order?',
        message: need.message,
        consequence: 'The account page can follow the provider\'s order again.',
        confirmLabel: 'Continue',
      }).then((ok) => {
        if (!ok) { const stop = new Error(''); stop.cancelled = true; throw stop; }
        return post(url, { ...body, confirm: true });
      });
    });
  }

  // The server's preview of an order change, then the confirm that leads with its verdict.
  function previewThenConfirm(previewUrl, { title, message, confirmLabel, danger = false }) {
    return previewChange(previewUrl).then((pv) => {
      if (pv.noop) return {};
      return confirmModal({
        title,
        message,
        list: pv.lines,
        consequence: pv.own_order ? `${pv.own_order} The account page can follow the provider's order again.` : '',
        confirmLabel,
        danger,
      }).then((ok) => (ok ? (pv.own_order ? { confirm: true } : {}) : null));
    });
  }

  function done(res) {
    showToast((res && res.message) || 'Done.', { durationMs: 8000 });
    return reloadScope();
  }

  // A source's refresh: Refresh now for an XMLTV URL (its owner's route, or for a provider's
  // own source any account on it), and the account's Sync now for a provider guide, which
  // comes with the account.
  function refreshSource(sid, aid, force) {
    const meta = SOURCES[sid] || {};
    if (meta.kind === 'provider') {
      const owner = meta.owner_account_id || aid;
      return post(`/api/accounts/${owner}/sync`, force ? { force_epg_resync: true } : {});
    }
    const owner = meta.owner_account_id || aid;
    return post(`/api/accounts/${owner}/epg-sources/${sid}/refresh`, force ? { force: true } : {});
  }

  function act(el) {
    const what = el.dataset.act;
    const a = scopeAccount();
    const sid = Number(el.dataset.sid);
    const aid = Number(el.dataset.aid) || (a && a.id);
    if (what === 'move') {
      const dir = el.dataset.dir;
      const word = dir === 'up' ? 'earlier' : 'later';
      return previewThenConfirm(`/api/accounts/${a.id}/epg-sources/${sid}/move-preview?direction=${dir}`, {
        title: `Move ${srcName(sid)} ${word}`,
        message: `Move ${srcName(sid)} one place ${word} in ${a.name}'s EPG order.`,
        confirmLabel: `Move ${word}`,
      }).then((extra) => {
        if (!extra) return null;
        showToast('Moving the source and re-deciding each channel\'s guide...', { durationMs: 60000 });
        return postOwnOrder(`/api/accounts/${a.id}/epg-sources/${sid}/move`, { direction: dir, ...extra })
          .then((res) => { hideToast(); showToastAfterLoad(res.message); location.reload(); });
      }).catch((e) => { hideToast(); failed(e); });
    }
    if (what === 'stop') {
      return previewThenConfirm(`/api/accounts/${aid}/epg-sources/${sid}/stop-using-preview`, {
        title: `Stop using ${srcName(sid)}`,
        message: `Stop using ${srcName(sid)} on ${acct(aid).name}. Its listings go, and each channel switches to its next source.`,
        confirmLabel: 'Stop using',
        danger: true,
      }).then((extra) => {
        if (!extra) return null;
        showToast('Stopping the source and re-deciding each channel\'s guide...', { durationMs: 60000 });
        return postOwnOrder(`/api/accounts/${aid}/epg-sources/${sid}/stop-using`, extra)
          .then((res) => { hideToast(); showToastAfterLoad(res.message); location.reload(); });
      }).catch((e) => { hideToast(); failed(e); });
    }
    if (what === 'follow') {
      return previewThenConfirm(`/api/accounts/${a.id}/epg-order/follow-preview`, {
        title: 'Follow the provider\'s order again',
        message: `${a.name} takes its provider's EPG order again, its own sources after.`,
        confirmLabel: 'Follow again',
      }).then((extra) => {
        if (!extra) return null;
        showToast('Following the provider\'s order and re-deciding each channel\'s guide...', { durationMs: 60000 });
        return post(`/api/accounts/${a.id}/epg-order/follow`)
          .then((res) => { hideToast(); showToastAfterLoad(res.message); location.reload(); });
      }).catch((e) => { hideToast(); failed(e); });
    }
    if (what === 'refresh') {
      return refreshSource(sid, aid, false).then((res) => showToast(res.message || 'Refresh started.', { durationMs: 7000 })).catch(failed);
    }
    if (what === 'force') {
      const pg = (partFor(aid) || { sources: [] }).sources.find((x) => x.id === sid) || {};
      const r = pg.refused || {};
      return confirmModal({
        title: `Force EPG resync of ${srcName(sid)}`,
        message: `Refresh ${srcName(sid)} and keep what it sends even though it is much smaller than last time${r.had != null ? `: ${r.got == null ? 'a file that could not be read whole' : `${n(r.got)} listings`} where the last good refresh had ${n(r.had)}` : ''}.`,
        consequence: 'The listings it kept are replaced, so channels the smaller file leaves out lose their guide from it. Do this only if you know the file really got smaller.',
        confirmLabel: 'Force EPG resync',
        danger: true,
      }).then((ok) => ok && refreshSource(sid, aid, true).then((res) => showToast(res.message || 'Refresh started.', { durationMs: 8000 }))).catch(failed);
    }
    if (what === 'accept-all') {
      const f = findingByKey(el.dataset.key);
      return jsonFetch(`/api/epg-sources/${f.source_id}/name-matches?unguided=1&account=${f.aid}`).then((r) => {
        const picks = r.picks || [];
        if (!picks.length) { showToast('No name match is waiting any more. The EPG check runs again after the next refresh.'); return null; }
        return confirmModal({
          title: `Accept ${counted(picks.length, 'name match', 'name matches')}`,
          message: `Give ${counted(picks.length, 'channel')} on ${acct(f.aid).name} that ${picks.length === 1 ? 'has' : 'have'} no guide the listings ${srcName(f.source_id)} has under the same name. Each match is checked again as it is saved.`,
          list: sampleList(picks.map((x) => x.xml_id), picks.length),
          confirmLabel: `Accept ${n(picks.length)}`,
        }).then((ok) => {
          if (!ok) return null;
          showToast(`Accepting ${n(picks.length)} name matches...`, { durationMs: 120000 });
          const chunks = [];
          for (let i = 0; i < picks.length; i += 500) chunks.push(picks.slice(i, i + 500));
          // A chunk already saved stays saved, so a later failure still reports the count
          // and reloads (as the review page's own loop does).
          let accepted = 0;
          let stale = 0;
          let stopped = null;
          return chunks.reduce((pr, chunk) => pr.then(() => (stopped ? null : post(`/api/epg-sources/${f.source_id}/name-matches/accept`, { picks: chunk })
            .then((res) => { accepted += res.accepted || 0; stale += res.stale || 0; })
            .catch((e) => { stopped = (e && e.message) || 'Request failed.'; }))), Promise.resolve())
            .then(() => {
              hideToast();
              const parts = [`Accepted ${counted(accepted, 'name match', 'name matches')}.`];
              if (stale) parts.push(`${n(stale)} ${stale === 1 ? 'was' : 'were'} no longer proposed and ${stale === 1 ? 'was' : 'were'} left alone.`);
              if (stopped) parts.push(`Stopped before the rest: ${stopped}`);
              showToast(parts.join(' '), { type: stopped ? 'error' : undefined, durationMs: 10000 });
              return reloadScope();
            });
        });
      }).catch((e) => { hideToast(); failed(e); });
    }
    if (what === 'stop-shared') {
      const f = findingByKey(el.dataset.key);
      return jsonFetch(`/api/epg-manager/accounts/${f.aid}/shared?xml_id=${encodeURIComponent(f.subject)}`).then((r) => {
        if (!r.channels.length) { showToast(`No channel reads ${f.subject} wrongly any more.`); return null; }
        const shows = r.parts.map((x) => `${srcName(x.source_id)} gives them "${x.guide_name}"`);
        const srcs = r.parts.map((x) => srcName(x.source_id));
        return confirmModal({
          title: `Stop using id ${f.subject} for ${counted(r.channels.length, 'channel')}`,
          message: `${counted(r.channels.length, 'channel')} with different names read the EPG id ${f.subject}, so they all show one schedule: ${joinLabels(shows)}. Stop using that id for these channels in ${joinLabels(srcs)}.`,
          list: sampleList(r.channels.map((c) => `${c.name}${c.guide_from ? ` - now from ${c.guide_from}` : ''}`), r.channels.length),
          consequence: 'Each channel then takes its guide from a source that has an id of its own for it, or has none until you set a key on the channel page.',
          confirmLabel: `Stop using id ${f.subject}`,
        }).then((ok) => {
          if (!ok) return null;
          const ids = r.channels.map((c) => c.id);
          let applied = 0;
          return r.parts.reduce((pr, part) => pr.then(() => post(`/api/epg-sources/${part.source_id}/shared-ids/ignore`, { account_id: f.aid, xml_id: part.xml_id, channel_ids: ids })
            .then((res) => { applied += res.applied || 0; })), Promise.resolve())
            .then(() => done({ message: `Stopped using ${f.subject} for ${counted(applied, 'channel')}. Name matches may now suggest the right id for them.` }));
        });
      }).catch(failed);
    }
    if (what === 'use-better') {
      const f = findingByKey(el.dataset.key);
      const list = betterChannels(partFor(f.aid), f);
      return confirmModal({
        title: `Use ${srcName(f.source_id)} for ${counted(list.length, 'channel')}`,
        message: `Pin ${counted(list.length, 'channel')} on ${acct(f.aid).name} to ${srcName(f.source_id)}: their guide starts with it whatever the order says. The others still carry it on past its end where they agree.`,
        list: sampleList(list.map((c) => `${c.name} - now ${srcName(c.current)}`), list.length),
        consequence: 'A pin stays until you clear it. Pinned is a filter in the Channels list, where they can be cleared together.',
        confirmLabel: `Use ${srcName(f.source_id)}`,
      }).then((ok) => {
        if (!ok) return null;
        showToast(`Pinning ${counted(list.length, 'channel')}...`, { durationMs: 120000 });
        return post(`/api/epg-manager/accounts/${f.aid}/use-better`, { source_id: f.source_id, channel_ids: list.map((c) => c.channel_id) })
          .then((res) => { hideToast(); return done(res); });
      }).catch((e) => { hideToast(); failed(e); });
    }
    if (what === 'goto-todo') {
      STATE.tab = 'todo';
      writeUrl();
      render();
      return jump(`[data-finding][data-source~="${el.dataset.sid}"]`);
    }
    if (what === 'show-better') {
      const f = findingByKey(el.dataset.key);
      STATE.chFilter = 'better';
      STATE.chShown = PER_PAGE;
      STATE.tab = 'channels';
      if (STATE.scope.kind !== 'account') { setScope({ kind: 'account', id: f.aid }); return null; }
      writeUrl();
      render();
      return jump('#em-channels');
    }
    if (what === 'use-selected' || what === 'unpin-selected') {
      const chans = scopeData().scorecard.channels.filter((c) => STATE.sel.has(c.channel_id));
      if (what === 'unpin-selected') {
        const pinned = chans.filter((c) => c.pinned);
        if (!pinned.length) return showToast('None of the selected channels is pinned.');
        return confirmModal({
          title: `Clear ${counted(pinned.length, 'pin')}`,
          message: `Let ${counted(pinned.length, 'channel')} take their guide from the first source in the order again.`,
          list: sampleList(pinned.map((c) => `${c.name} - pinned to ${srcName(c.current)}`), pinned.length),
          confirmLabel: 'Clear pins',
        }).then((ok) => ok && post(`/api/epg-manager/accounts/${a.id}/pins`, { channel_ids: pinned.map((c) => c.channel_id), source_id: null })
          .then((res) => { STATE.sel.clear(); return done(res); })).catch(failed);
      }
      const use = Number(document.getElementById('em-use-src').value);
      const covered = chans.filter((c) => c.sources.some((s) => s.source_id === use));
      const skip = chans.length - covered.length;
      if (!covered.length) return showToast(`${srcName(use)} has no listings for any of the selected channels.`);
      return confirmModal({
        title: `Use ${srcName(use)} for ${counted(covered.length, 'channel')}`,
        message: `Pin ${counted(covered.length, 'channel')} to ${srcName(use)}: their guide starts with it whatever the order says.${skip ? ` ${counted(skip, 'channel')} it has no listings for ${skip === 1 ? 'is' : 'are'} left as they are.` : ''}`,
        list: sampleList(covered.map((c) => `${c.name} - now ${c.current != null ? srcName(c.current) : 'no guide'}`), covered.length),
        consequence: 'A pin stays until you clear it.',
        confirmLabel: `Use ${srcName(use)}`,
      }).then((ok) => ok && post(`/api/epg-manager/accounts/${a.id}/pins`, { channel_ids: covered.map((c) => c.channel_id), source_id: use })
        .then((res) => { STATE.sel.clear(); return done(res); })).catch(failed);
    }
    console.warn('EPG Manager: no action for', what);
    return null;
  }

  function jump(sel) {
    const el = document.querySelector(sel);
    if (!el) return;
    el.scrollIntoView({ block: 'start', behavior: 'smooth' });
    el.classList.remove('em-flash');
    void el.offsetWidth;
    el.classList.add('em-flash');
  }

  function togglePeek(cid) {
    if (STATE.open.has(cid)) { STATE.open.delete(cid); render(); return; }
    STATE.open.add(cid);
    render();
    if (STATE.peek.has(cid)) return;
    jsonFetch(`/api/epg-manager/channels/${cid}/listings`).then((d) => STATE.peek.set(cid, d))
      .catch((e) => STATE.peek.set(cid, { error: e.message || 'Request failed.' })).then(render);
  }

  function bind() {
    const root = document.getElementById('em-root');
    root.addEventListener('click', (e) => {
      const tab = e.target.closest('[data-tab]');
      if (tab) { e.preventDefault(); STATE.tab = tab.dataset.tab; writeUrl(); render(); return; }
      const chf = e.target.closest('[data-chfilter]');
      if (chf) { STATE.chFilter = chf.dataset.chfilter; STATE.chShown = PER_PAGE; render(); return; }
      const el = e.target.closest('[data-act]');
      if (!el || el.disabled) return;
      const what = el.dataset.act;
      if (what === 'sel' || what === 'sel-page' || what === 'epg-scan') return;
      if (el.tagName === 'A') e.preventDefault();
      if (what === 'scope') { openAccount(Number(el.dataset.aid)); return; }
      if (what === 'scope-provider') { setScope({ kind: 'provider', id: Number(el.dataset.pid) }); return; }
      if (what === 'every') { setScope(null); return; }
      if (what === 'peek') { togglePeek(Number(el.dataset.cid)); return; }
      if (what === 'ch-more') { STATE.chShown += PER_PAGE; render(); return; }
      if (what === 'sel-none') { STATE.sel.clear(); render(); return; }
      if (what === 'cluster') {
        const id = Number(el.dataset.id);
        if (STATE.simOpen.has(id)) STATE.simOpen.delete(id); else STATE.simOpen.add(id);
        render();
        return;
      }
      if (what === 'sim-more') { moreSimilar(); return; }
      act(el);
    });
    root.addEventListener('keydown', (e) => {
      const row = e.target.closest('.em-acct');
      if (row && e.target === row && (e.key === 'Enter' || e.key === ' ')) {
        e.preventDefault();
        openAccount(Number(row.dataset.aid));
      }
    });
    root.addEventListener('change', (e) => {
      const t = e.target;
      if (t.dataset.act === 'sel') {
        const id = Number(t.dataset.cid);
        if (t.checked) STATE.sel.add(id); else STATE.sel.delete(id);
        render();
      } else if (t.dataset.act === 'sel-page') {
        root.querySelectorAll('[data-act="sel"]').forEach((b) => {
          const id = Number(b.dataset.cid);
          if (t.checked) STATE.sel.add(id); else STATE.sel.delete(id);
        });
        render();
      } else if (t.id === 'em-sim-scope') {
        STATE.simScope = t.value;
        STATE.simShown = SIM_STEP;
        render();
      }
    });
    root.addEventListener('input', (e) => {
      if (e.target.id !== 'em-ch-q') return;
      STATE.chQ = e.target.value;
      STATE.chShown = PER_PAGE;
      render();
      const q = document.getElementById('em-ch-q');
      q.focus();
      q.setSelectionRange(q.value.length, q.value.length);
    });
    // The scan helper (epg-manager.js) says when a scan starts and ends; the card reloads.
    document.addEventListener('epg-scan-started', () => { STATE.similar.clear(); render(); });
    document.addEventListener('epg-scan-finished', () => { STATE.similar.clear(); render(); });
    // A card per source on a phone, columns on a wide screen: redraw when the width crosses 960px.
    MOBILE_MQ.addEventListener('change', render);
  }

  function start() {
    if (!document.getElementById('em-root')) return;
    const tabs = TABS.map(([k]) => k);
    if (BOOT.tab && tabs.includes(BOOT.tab)) STATE.tab = BOOT.tab;
    STATE.scope = initialScope();
    bind();
    writeUrl();
    load();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
