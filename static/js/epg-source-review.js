/* Name-match review page (templates/epg_source_review.html, dev/changelog/1105), each tab a
   plain table (plain-table.js, design/standard.md 4.11 to 4.13, dev/changelog/2077).

   Every decision goes to the server, which checks it against the proposals it computes
   itself; the tabs, the note and the rows are then swapped in from a fresh render, and the
   table keeps its search, chips, filters and order. A row is a channel on every account
   that carries it, and accepting it gives each of them the guide: the key is the provider
   channel's, so one pick a row is what is sent.

   Depends on util.js, sort-menu.js, filter-bar.js and plain-table.js. */
(() => {
  const main = document.getElementById('nm-main');
  const holder = document.getElementById('nm-table');
  if (!main || !holder) return;
  const sourceId = main.dataset.sourceId;
  const api = (what) => `/api/epg-sources/${sourceId}/name-matches/${what}`;
  const boot = () => readBootJson('nm-data', { rows: [], accounts: [], start: {} });
  const B = boot();
  const view = B.view;
  const accounts = new Map(B.accounts.map((a) => [a.id, a]));

  // ── Cells ────────────────────────────────────────────────────────────────
  const faint = (html) => `<div class="text-faint small">${html}</div>`;
  const fileCell = (f) => `<code>${escHtml(f.xml_id)}</code>${faint(`${escHtml(f.summary)}${f.horizon ? `, until ${escHtml(f.horizon)}` : ''}`)}`;
  const comingUp = (f) => {
    if (f.upcoming && f.upcoming.length) {
      return `<ul class="up-list">${f.upcoming.map((u) => `<li><span class="text-faint">${escHtml(u.at)}</span> ${escHtml(u.title)}</li>`).join('')}</ul>`;
    }
    if (f.sole_title) return `<span class="small">${escHtml(f.sole_title)}</span>`;
    return '<span class="text-faint small">Shown after the next refresh</span>';
  };
  const pill = (id, fallback) => accountPill(accounts.get(id) || { name: fallback || `Account ${id}` });
  // Every account that reads the source carrying it says so in two words; the names are in
  // the tooltip (mockup 100).
  const onAccounts = (r) => {
    const ids = r.accounts || [];
    if (ids.length > 1 && ids.length === accounts.size) {
      const names = ids.map((id) => (accounts.get(id) || {}).name).join(', ');
      return `<span class="tip-plain" data-tip="${escHtml(`All ${ids.length} accounts that read ${main.dataset.sourceName}.\n${names}`)}">All ${ids.length}</span>`;
    }
    return ids.map((id) => pill(id, r.account_name)).join(' ');
  };
  const channelCell = (r) => `<a href="${escHtml(r.url)}">${escHtml(r.channel)}</a>` +
    faint(r.provider_id ? `Provider id <code>${escHtml(r.provider_id)}</code>` : 'No EPG id from the provider') +
    faint(r.guide_from ? `Guide today from ${escHtml(r.guide_from)}` : 'No guide today');
  const matchedOn = (r) => `<div class="small">Matched on &ldquo;${escHtml(r.matched_on)}&rdquo;</div>`;
  // A column's facts said again on the phone's card, which shows only the main cell, the
  // accounts and the buttons (design/standard.md 4.10): the programs coming up are what make
  // a row checkable, so a phone shows them too.
  const fact = (k, html) => `<div class="pc-only pc-fact"><span class="pc-fact-k">${escHtml(k)}</span> ${html}</div>`;
  const wrongCell = (r) => `${nf(r.wrong.length)} of ${nf(r.total)} have other names` +
    `<details class="sid-list"><summary class="small">Show them</summary><ul>${r.wrong.map((c) =>
      `<li><a href="${escHtml(c.url)}">${escHtml(c.name)}</a>${c.guide_from ? '' : ' <span class="text-faint small">no guide today</span>'}</li>`).join('')}</ul></details>` +
    (r.kept.length ? faint(`Left alone, named for this id: ${escHtml(r.kept.join(', '))}`) : '');
  const decide = () => '<button type="button" class="btn btn-sm btn-primary" data-act="accept">Accept</button>' +
    '<button type="button" class="btn btn-sm" data-act="reject">Reject</button>';

  // ── Columns and filters, a set a tab ─────────────────────────────────────
  const acctCol = { k: 'accounts', label: 'On accounts', cls: 'pc-chips', tip: 'On accounts.\nThe accounts that read this source and carry the channel. Accepting a match gives every one of them the guide.',
    sort: (r) => (r.accounts || []).length, start: -1, up: 'fewest first', down: 'most first', cell: onAccounts };
  const acctDim = { k: 'account', label: 'Account', values: B.accounts.map((a) => ({ v: String(a.id), label: a.name })),
    match: (r, v) => (r.accounts || []).includes(Number(v)) };
  const untilDim = { k: 'until', label: 'Its listings run', values: [{ v: 'today', label: 'Until today' }, { v: 'later', label: 'Past today' }],
    match: (r, v) => (r.past_today ? v === 'later' : v === 'today') };
  // The server leaves the one-program channels out until asked (a lineup's source holds
  // thousands); the chip's first click loads them and keeps ?single=1 in the address.
  let oneHeld = B.one_held || 0;
  const oneToggle = { k: 'one', label: 'Include channels listing one program', on: !!B.start.single,
    test: (r, on) => on || !r.one_program, count: (r) => r.one_program, held: () => oneHeld,
    tip: 'Include channels listing one program.\nAlso propose channels whose match in the file lists one title all day, the way an event channel repeating its one game looks. Off: they are left out.' };
  const noGuideToggle = { k: 'noguide', label: 'Only channels with no guide today', on: !!B.start.unguided,
    test: (r, on) => !on || !r.guide_from, count: (r) => !r.guide_from,
    tip: 'Only channels with no guide today.\nLeave out channels that already have listings today from another source.' };
  const start = B.start.account ? [['account', String(B.start.account)]] : [];
  const decideSelect = { noun: 'channel', acts: [{ act: 'accept', label: 'Accept selected', cls: 'btn-primary' }, { act: 'reject', label: 'Reject selected' }] };

  const DEFS = {
    proposals: {
      noun: 'channel', tableClass: 'acts-under', select: decideSelect,
      search: { hint: 'Find a channel or an id', text: (r) => `${r.channel} ${r.xml_id} ${r.matched_on}` },
      toggles: [oneToggle, noGuideToggle], dims: [acctDim, untilDim], filters: start,
      sort: { k: 'channel', dir: 1 },
      cols: [
        { k: 'channel', label: 'Channel', cls: 'pc-main', sort: (r) => r.channel,
          cell: (r) => channelCell(r) + fact('Matches', `<code>${escHtml(r.xml_id)}</code>`) + fact('Coming up', comingUp(r.file)) },
        acctCol,
        { k: 'id', label: 'Match in the file', sort: (r) => r.xml_id, cell: (r) => fileCell(r.file) + matchedOn(r) },
        { k: 'listings', label: 'Coming up', sort: (r) => r.listings, start: -1, up: 'fewest listings first', down: 'most listings first',
          cell: (r) => comingUp(r.file) },
        { k: 'acts', label: '', cls: 'pc-menu row-menu', cell: decide },
      ],
    },
    disagreements: {
      noun: 'channel', tableClass: 'acts-under', select: decideSelect,
      search: { hint: 'Find a channel or an id', text: (r) => `${r.channel} ${r.xml_id} ${r.matched_on} ${r.current ? r.current.xml_id : ''}` },
      toggles: [oneToggle], dims: [acctDim, untilDim], filters: start,
      sort: { k: 'channel', dir: 1 },
      cols: [
        { k: 'channel', label: 'Channel', cls: 'pc-main', sort: (r) => r.channel,
          cell: (r) => channelCell(r)
            + (r.current ? fact('Provider id matches', `<code>${escHtml(r.current.xml_id)}</code>`) + fact('Coming up', comingUp(r.current)) : '')
            + fact('Name matches', `<code>${escHtml(r.xml_id)}</code>`) + fact('Coming up', comingUp(r.file)) },
        acctCol,
        { k: 'current', label: 'Provider id matches', sort: (r) => (r.current ? r.current.xml_id : null),
          cell: (r) => (r.current ? fileCell(r.current) + comingUp(r.current) : '') },
        { k: 'id', label: 'Name matches', sort: (r) => r.xml_id,
          cell: (r) => fileCell(r.file) + matchedOn(r) + comingUp(r.file) +
            (r.same_listings ? faint('Both list the same programs next.') : '') },
        { k: 'acts', label: '', cls: 'pc-menu row-menu', cell: decide },
      ],
    },
    rejected: {
      noun: 'channel', tableClass: 'acts-under',
      select: { noun: 'channel', acts: [{ act: 'again', label: 'Propose again' }] },
      search: { hint: 'Find a channel', text: (r) => `${r.channel_name} ${r.matched_on || ''}` },
      dims: [acctDim], filters: start, sort: { k: 'at', dir: -1 },
      cols: [
        { k: 'channel', label: 'Channel', cls: 'pc-main', sort: (r) => r.channel_name,
          cell: (r) => `<a href="${escHtml(r.url)}">${escHtml(r.channel_name)}</a>`
            + fact('Rejected match', escHtml(r.matched_on || '-')) + fact('Rejected', escHtml(r.rejected_at)) },
        acctCol,
        { k: 'match', label: 'Rejected match', sort: (r) => r.matched_on, cell: (r) => escHtml(r.matched_on || '-') },
        { k: 'at', label: 'Rejected', sort: (r) => r.rejected_iso, start: -1, up: 'oldest first', down: 'newest first',
          cell: (r) => escHtml(r.rejected_at) },
        { k: 'acts', label: '', cls: 'pc-menu row-menu', cell: () => '<button type="button" class="btn btn-sm" data-act="again">Propose again</button>' },
      ],
    },
    shared: {
      noun: 'id', tableClass: 'acts-under',
      search: { hint: 'Find an id or a channel', text: (r) => `${r.xml_id} ${r.guide_name} ${r.wrong.map((c) => c.name).join(' ')}` },
      dims: [{ ...acctDim, match: (r, v) => r.account_id === Number(v) }], filters: start,
      sort: { k: 'wrong', dir: -1 },
      cols: [
        { k: 'id', label: 'Id in the file', cls: 'pc-main', sort: (r) => r.xml_id,
          cell: (r) => `${fileCell(r.file)}<div class="small">The file calls it &ldquo;${escHtml(r.guide_name)}&rdquo;</div>`
            + fact('Coming up', comingUp(r.file)) + fact('Channels on it', wrongCell(r)) },
        { k: 'account', label: 'Account', cls: 'pc-chips', sort: (r) => r.account_name, cell: (r) => pill(r.account_id, r.account_name) },
        { k: 'listings', label: 'Coming up', cell: (r) => comingUp(r.file) },
        { k: 'wrong', label: 'Channels on it', sort: (r) => r.wrong.length, start: -1, up: 'fewest first', down: 'most first',
          cell: wrongCell },
        { k: 'acts', label: '', cls: 'pc-menu row-menu', cell: () => '<button type="button" class="btn btn-sm btn-danger" data-act="ignore-shared">Stop using it</button>' },
      ],
    },
  };
  const EMPTY = {
    proposals: ['No name matches to review', 'Every channel here has a guide, or no name in this file matches it.'],
    disagreements: ['No disagreements', "No channel's name disagrees with its provider id."],
    rejected: ['No rejected matches', 'A match you reject waits here, with Propose again.'],
    shared: ['No shared ids', 'No id in this file is shared by channels with different names.'],
  }[view];

  // ── Decisions ────────────────────────────────────────────────────────────
  let table = null;
  const refresh = async () => {
    try {
      await swapFromServer(['#nm-tabs', '#nm-count', '#nm-note', '#nm-data']);
      table.setRows(boot().rows);
    } catch (e) {
      showToast(`Could not reload the list: ${e.message}`, { type: 'error' });
    }
  };
  const send = async (btn, url, body) => {
    if (btn) btn.disabled = true;
    try {
      const data = await jsonFetch(url, { method: 'POST', body: JSON.stringify(body) });
      showToast(data.message, { durationMs: 8000 });
      await refresh();
    } catch (e) {
      showToast(e.message, { type: 'error' });
    } finally {
      if (btn) btn.disabled = false;
    }
  };
  const pick = (r) => ({ channel_id: r.channel_id, xml_id: r.xml_id });
  const rowOf = (el) => {
    const tr = el.closest('tr[data-key]');
    return tr ? boot().rows.find((r) => String(r.key) === tr.dataset.key) : null;
  };

  // Stop using a shared id (dev/changelog/1716): the ids sent are exactly the channels the
  // row showed, and the server checks each against the finding as it stands.
  const ignoreShared = async (btn, r) => {
    const n = r.wrong.length;
    const ok = await confirmModal({
      title: `Stop using ${r.xml_id}`,
      message: `${counted(n, 'channel')} on ${r.account_name} stop matching the id ${r.xml_id} in every guide that account reads.`,
      consequence: `The ${r.guide_name} schedule is removed from them now. A channel keeps a guide only from a source where it has a key of its own; name matches can suggest one. A channel's own page can switch the provider's id back on.`,
      confirmLabel: 'Stop using it',
      danger: true,
    });
    if (!ok) return;
    send(btn, `/api/epg-sources/${sourceId}/shared-ids/ignore`, {
      account_id: r.account_id, xml_id: r.xml_id, channel_ids: r.wrong.map((c) => c.id),
    });
  };

  // Accepting many (dev/changelog/1718): a confirm that counts them once they are more than a
  // page of rows, then chunks of ACCEPT_CHUNK, the button saying how far it has got. The
  // server checks each pick again, and a chunk already saved stays saved, so a failure says
  // how many went before it stopped.
  const ACCEPT_CHUNK = 500;
  const CONFIRM_OVER = 100;
  const acceptMany = async (btn, rows) => {
    const n = rows.length;
    if (n > CONFIRM_OVER) {
      const ok = await confirmModal({
        title: `Accept ${counted(n, 'name match', 'name matches')}`,
        message: `${counted(n, 'channel')} take the matched id as ${n === 1 ? 'its' : 'their'} key for ${main.dataset.sourceName}.`,
        confirmLabel: `Accept ${nf(n)}`,
      });
      if (!ok) return;
    }
    const label = btn ? btn.textContent : '';
    if (btn) btn.disabled = true;
    const sum = { accepted: 0, waiting: 0, stale: 0 };
    let failed = null;
    for (let i = 0; i < n; i += ACCEPT_CHUNK) {
      if (btn && n > ACCEPT_CHUNK) btn.textContent = `Accepting ${nf(Math.min(i + ACCEPT_CHUNK, n))} of ${nf(n)}...`;
      try {
        const data = await jsonFetch(api('accept'), {
          method: 'POST', body: JSON.stringify({ picks: rows.slice(i, i + ACCEPT_CHUNK).map(pick) }),
        });
        sum.accepted += data.accepted;
        sum.waiting += data.waiting;
        sum.stale += data.stale;
      } catch (e) {
        failed = e.message;
        break;
      }
    }
    const parts = [`Accepted ${counted(sum.accepted, 'name match', 'name matches')}.`];
    if (sum.waiting) parts.push(`${nf(sum.waiting)} get their listings at the source's next refresh.`);
    if (sum.stale) parts.push(`${nf(sum.stale)} were no longer proposed and were left alone.`);
    if (failed) parts.push(`Stopped before the rest: ${failed}`);
    showToast(parts.join(' '), { type: failed ? 'error' : undefined, durationMs: 10000 });
    if (btn) { btn.textContent = label; btn.disabled = false; }
    await refresh();
  };

  const onAct = (act, rows, btn) => {
    if (!rows.length) return;
    if (act === 'accept') acceptMany(btn, rows);
    else if (act === 'reject') send(btn, api('reject'), { picks: rows.map(pick) });
    else if (act === 'again') send(btn, api('propose-again'), { channel_ids: rows.map((r) => r.channel_id) });
  };

  const onToggle = (k, on) => {
    if (k !== 'one' || !on || !oneHeld) return;
    const url = new URL(location.href);
    url.searchParams.set('single', '1');
    history.replaceState(null, '', url);
    oneHeld = 0;
    refresh();
  };
  table = createPlainTable({ onToggle,
    el: holder, rows: B.rows, key: (r) => r.key, per: 100, onAct,
    empty: `<div class="empty-state">${iconTile('nav-epg-manager', 'green')}<b>${escHtml(EMPTY[0])}</b><span>${escHtml(EMPTY[1])}</span></div>`,
    ...DEFS[view],
  });

  holder.addEventListener('click', (e) => {
    const btn = e.target.closest('tbody button[data-act]');
    if (!btn) return;
    const r = rowOf(btn);
    if (!r) return;
    if (btn.dataset.act === 'ignore-shared') ignoreShared(btn, r);
    else onAct(btn.dataset.act, [r], btn);
  });
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.page-head [data-act="refresh"]');
    if (!btn) return;
    send(btn, `/api/accounts/${main.dataset.ownerId}/epg-sources/${sourceId}/refresh`, {});
  });
})();
