/* The Replacements page (templates/channels/replacements.html, DESIGN-channel-successors.md
   section 9, mockup 66 approved in dev/changelog/1789; a plain table since mockup 100,
   dev/changelog/2124). Draws one row per channel the last sync did not list from the server's
   boot block, with its proposals and what an accept would bring over, and sends accepts to
   /api/replacements/accept. The server re-checks every pair from database ids; this page only
   chooses which pairs to ask for.

   The list is createPlainTable() (plain-table.js, design/standard.md 4.11 to 4.13): headings
   that sort it, a search and + Filter (Status, Account, Group), and the bulk bar once a row
   is ticked. A row's state (ready, needs a choice, no match) is worked out here from the
   chosen target account and the person's picks, so a pick or a target change redraws the rows
   through setRows(), which keeps the search, the filters, the order and what is ticked.

   util.js supplies escHtml, nf, counted, joinLabels, icon, accountPill, healthBandCss,
   fmtDateTz, tzDayLabel, jsonFetch, buildModal, confirmModal, showToast, hideToast, readBootJson;
   filter-bar.js, sort-menu.js and plain-table.js the table. */
(() => {
  'use strict';

  const boot = readBootJson('rs-boot', {}) || {};
  const P = boot.payload || {};
  if (!P.rows || !P.rows.length) return;

  const byId = (id) => document.getElementById(id);
  const ch = (id) => P.channels[String(id)];
  const acct = (id) => P.accounts[String(id)] || { name: 'a deleted account', color: '' };
  const groupName = (gid) => P.groups[String(gid)] || 'Merged channel';
  const at = (iso) => (iso ? new Date(iso.endsWith('Z') ? iso : `${iso}Z`) : null);
  const day = (iso) => (iso ? fmtDateTz(at(iso), { month: 'short', day: 'numeric' }) : '-');
  const when = (iso) => (iso ? `${tzDayLabel(at(iso))} ${fmtDateTz(at(iso), { hour: 'numeric', minute: '2-digit' })}` : 'never');
  const chLink = (c) => `<a href="/channels/${c.id}">${escHtml(c.name)}</a>`;
  const pill = (id) => accountPill({ name: acct(id).name, color: acct(id).color });

  let rows = P.rows.slice();     // the channels still waiting; an accepted one leaves
  const chosen = new Map();      // old id -> the proposal picked among several
  const handPicked = new Map();  // old id -> {id, name, account_id, account} from "Pick a channel"
  const skipped = new Map();     // old id -> why the server refused its last accept
  let target = 'own';
  let table = null;

  const carryOn = () => [...document.querySelectorAll('[data-carry]')]
    .filter((cb) => cb.checked).map((cb) => cb.dataset.carry);

  // Section 4: "Replace with channels from" filters the proposals and is never stored.
  function matchesFor(row) {
    const old = ch(row.old_id);
    const want = target === 'own' ? old.account_id : Number(target);
    return row.matches.filter((m) => ch(m.id).account_id === want);
  }
  function rowState(row) {
    if (handPicked.has(row.old_id)) return 'one';
    const m = matchesFor(row);
    if (!m.length) return 'none';
    if (m.length === 1) return 'one';
    return m.some((x) => x.id === chosen.get(row.old_id)) ? 'one' : 'several';
  }
  function pickOf(row) {
    const hp = handPicked.get(row.old_id);
    if (hp) return { id: hp.id, picked: true, carry: null };
    const m = matchesFor(row);
    if (m.length === 1) return m[0];
    return m.find((x) => x.id === chosen.get(row.old_id)) || null;
  }

  function scorePill(c) {
    if (c.score === null || c.score === undefined) {
      return '<span class="text-muted tip-plain" data-tip="No score.&#10;No test or recording has observed this channel.">-</span>';
    }
    const s = Math.round(c.score);
    return `<span class="num hb-text ${healthBandCss(s)} tip-plain" data-tip="Health score ${s}.&#10;Built from ${escHtml(counted(c.samples, 'observation'))}.">${icon('health-score')}${s}</span>`;
  }

  function matchCell(row) {
    const old = ch(row.old_id);
    const hp = handPicked.get(row.old_id);
    if (hp) {
      return `<a href="/channels/${hp.id}">${escHtml(hp.name)}</a>
        <div class="text-faint small">${escHtml(hp.account)} &middot; picked by hand</div>
        <button class="btn btn-sm rs-rechoose" type="button" data-act="pick" data-cid="${old.id}">Pick another</button>`;
    }
    const m = matchesFor(row);
    if (!m.length) {
      const where = target === 'own' ? acct(old.account_id).name : acct(Number(target)).name;
      return `<span class="text-muted">No replacement found on ${escHtml(where)}</span>
        <div class="text-faint small">No listed channel there carries stream id <code>${escHtml(old.psid || '-')}</code>.</div>
        <button class="btn btn-sm rs-pick" type="button" data-act="pick" data-cid="${old.id}">Pick a channel</button>`;
    }
    const pick = pickOf(row);
    if (pick) {
      const n = ch(pick.id);
      // One sentence per match kind (channel_successors.match_kind); a kind this page has
      // no words for says so rather than borrowing another's.
      const KIND_WORDS = {
        stream_id: `same stream id <code>${escHtml(n.psid || '-')}</code>`,
        url: 'same stream URL',
      };
      const how = KIND_WORDS[pick.kind] || `matched as ${escHtml(pick.kind)}`;
      return `${chLink(n)} ${scorePill(n)}
        <div class="text-faint small">${escHtml(acct(n.account_id).name)} &middot; ${how}${n.name === old.name ? '' : ' &middot; <span class="val-warn">another name</span>'}</div>
        ${m.length > 1 ? `<button class="btn btn-sm rs-rechoose" type="button" data-act="rechoose" data-cid="${old.id}">Choose another (${m.length})</button>` : ''}`;
    }
    return `<div class="rs-choose" role="radiogroup" aria-label="Replacements for ${escHtml(old.name)}">
      <div class="small rs-choose-h">${m.length} channels carry this stream. Pick one:</div>
      ${m.map((x) => { const n = ch(x.id); return `<label class="rs-opt"><input type="radio" name="rs-${old.id}" data-act="choose" data-cid="${old.id}" value="${n.id}"> ${escHtml(n.name)} ${scorePill(n)}
        <span class="text-faint small">${escHtml(acct(n.account_id).name)}</span></label>`; }).join('')}
    </div>`;
  }

  function carriesCell(row) {
    const why = skipped.get(row.old_id);
    const said = why ? `<div class="small val-warn">Not replaced: ${escHtml(why)}</div>` : '';
    return said + carriesWords(row);
  }

  function carriesWords(row) {
    const pick = pickOf(row);
    if (!pick) return '<span class="text-faint small">After you choose</span>';
    const n = row.groups.length;
    let h = `<div class="small">${n ? `${escHtml(counted(n, 'merged channel'))}, same place and switches` : 'Its own guide row'}</div>`;
    if (!pick.carry) {
      return `${h}<div class="text-faint small">What the accept finds to bring over</div>`;
    }
    const on = new Set(carryOn());
    const carry = pick.carry.filter((p) => on.has(p.k) && p.state === 'carry').map((p) => p.label);
    const kept = pick.carry.filter((p) => on.has(p.k) && p.state === 'kept').map((p) => p.label);
    if (carry.length) h += `<div class="text-faint small">${escHtml(joinLabels(carry))}</div>`;
    if (kept.length) {
      h += `<div class="small val-warn tip-plain" data-tip="Kept its own.&#10;The new channel already has its own value for this, so the old one is not copied over it.">Kept its own: ${escHtml(joinLabels(kept))}</div>`;
    }
    return h;
  }

  // The order a person met this list in: by account, then name. The table's stable sort keeps
  // it among rows its sort key ties.
  function sortRows() {
    rows.sort((a, b) => {
      const x = ch(a.old_id);
      const y = ch(b.old_id);
      return acct(x.account_id).name.localeCompare(acct(y.account_id).name)
        || x.account_id - y.account_id || x.name.localeCompare(y.name) || x.id - y.id;
    });
  }

  // A column's facts said again inside the name's cell on a phone's card, which shows only the
  // main cell, the chips cell and the buttons (design/standard.md 4.10).
  const fact = (k, html) => `<div class="pc-only pc-fact"><span class="pc-fact-k">${escHtml(k)}</span> ${html}</div>`;

  const accountCell = (row) => {
    const old = ch(row.old_id);
    const a = acct(old.account_id);
    return `${pill(old.account_id)}
      <div class="text-faint small">last synced ${escHtml(when(a.last_sync_at))}</div>
      ${a.shrunk ? '<span class="badge b-warn tip-plain" data-tip="Its last sync was much shorter than usual.&#10;A playlist that came back short drops channels it still has. Check the account before replacing anything on it.">Short playlist</span>' : ''}`;
  };
  const groupChips = (row) => row.groups.map((g) => `<a class="mem-chip grp" href="/channel-groups/${g}"><span class="mc-glyph">${icon('group')}</span> ${escHtml(groupName(g))}</a>`).join(' ')
    || (ch(row.old_id).in_guide ? '<span class="small">Own guide row</span>' : '');
  const proposed = (row) => {
    const hp = handPicked.get(row.old_id);
    if (hp) return hp.name;
    const p = pickOf(row);
    return p ? ch(p.id).name : null;
  };

  const COLS = [
    { k: 'old', label: 'Not in the last sync', cls: 'pc-main', sort: (r) => ch(r.old_id).name,
      cell: (r) => { const old = ch(r.old_id);
        return `${chLink(old)} ${scorePill(old)}
          <div class="text-faint small">Last listed ${escHtml(day(old.last_seen))} &middot; stream id <code>${escHtml(old.psid || '-')}</code></div>
          ${fact('Account', accountCell(r))}${fact('In merged channels', groupChips(r) || '-')}${fact('Brings over', carriesCell(r))}`; } },
    { k: 'acct', label: 'Account', sort: (r) => acct(ch(r.old_id).account_id).name, cell: accountCell },
    { k: 'groups', label: 'In merged channels', sort: (r) => r.groups.length, start: -1, up: 'fewest first', down: 'most first',
      cell: groupChips },
    { k: 'new', label: 'Replace with', cls: 'pc-chips', sort: (r) => proposed(r),
      cell: (r) => `<div class="rs-newcell">${matchCell(r)}</div>` },
    { k: 'brings', label: 'Brings over', cell: carriesCell },
    { k: 'acts', label: '', cls: 'pc-menu row-menu',
      cell: (r) => (rowState(r) === 'one'
        ? `<button class="btn btn-sm btn-primary" type="button" data-act="accept" data-cid="${r.old_id}">Accept</button>` : '') },
  ];

  const DIMS = [
    { k: 'state', label: 'Status', values: [
      { v: 'one', label: 'Ready' }, { v: 'several', label: 'Needs a choice' }, { v: 'none', label: 'No match' }],
      match: (r, v) => rowState(r) === v },
    { k: 'account', label: 'Account',
      values: () => [...new Set(rows.map((r) => ch(r.old_id).account_id))]
        .map((id) => ({ v: String(id), label: acct(id).name })),
      match: (r, v) => String(ch(r.old_id).account_id) === v },
    { k: 'group', label: 'Merged channel',
      values: () => [...new Set(rows.flatMap((r) => r.groups))]
        .sort((a, b) => groupName(a).localeCompare(groupName(b)))
        .map((g) => ({ v: String(g), label: groupName(g) })),
      match: (r, v) => r.groups.some((g) => String(g) === v) },
  ];

  // What the rows the list shows say, under the card's title.
  function paintStats(list) {
    const n = (st) => list.filter((r) => rowState(r) === st).length;
    const groups = new Set(list.flatMap((r) => r.groups));
    byId('rs-stats').textContent = `${nf(n('one'))} ready · ${nf(n('several'))} need a choice · ${nf(n('none'))} no match · in ${counted(groups.size, 'merged channel')}`;
    byId('rs-count').textContent = nf(rows.length);
  }

  // Redraw after something a row's cells read changed (a pick, the target, a carry box).
  const refresh = () => table.setRows(rows);

  // Accept selected acts on the ticked rows that are ready; the others have no one replacement
  // to ask for yet, and the person is told how many were passed over.
  function acceptSelected(picked) {
    const ready = picked.filter((r) => rowState(r) === 'one');
    const left = picked.length - ready.length;
    if (!ready.length) {
      showToast('None of the ticked channels has one replacement yet. Choose one for each, or pick a channel by hand.', { type: 'warning' });
      return;
    }
    send(ready, left);
  }

  // ── Accepting ─────────────────────────────────────────────────────────
  function send(list, passedOver = 0) {
    const pairs = list.map((row) => {
      const p = pickOf(row);
      return { old_id: row.old_id, new_id: p.id, picked: !!p.picked };
    });
    if (!pairs.length) return Promise.resolve();
    if (pairs.length > 1) showToast(`Replacing ${counted(pairs.length, 'channel')}...`, { durationMs: 600000 });
    return jsonFetch('/api/replacements/accept', {
      method: 'POST',
      body: JSON.stringify({ pairs, carry: carryOn() }),
    }).then((d) => {
      hideToast();
      const gone = new Set(d.replaced.map((r) => r.old_id));
      rows = rows.filter((r) => !gone.has(r.old_id));
      // Every refusal stays on its own row with the server's reason, not only the first.
      d.skipped.forEach((s) => skipped.set(s.old_id, s.reason));
      gone.forEach((id) => { handPicked.delete(id); chosen.delete(id); });
      // The menu's count (base.html) is the number of rows this page still lists.
      document.querySelectorAll('.nav-count-replacements').forEach((el) => {
        el.textContent = rows.length;
        el.style.display = rows.length ? '' : 'none';
      });
      redraw();
      // Ticked rows with no one replacement yet were left out of the request; the same toast
      // says so, since a second one would replace this one before it could be read.
      const left = passedOver
        ? `; ${counted(passedOver, 'ticked channel')} still ${passedOver === 1 ? 'needs' : 'need'} a choice or ${passedOver === 1 ? 'has' : 'have'} no match, so ${passedOver === 1 ? 'it is' : 'they are'} left for now` : '';
      if (d.replaced.length === 1 && !d.skipped.length && !left) {
        const r = d.replaced[0];
        showToast(`Replaced: ${r.summary}.`);
      } else {
        const skip = d.skipped.length ? `; ${nf(d.skipped.length)} not replaced, each row says why` : '';
        const bad = d.skipped.length || left;
        showToast(`Replaced ${counted(d.replaced.length, 'channel')}${skip}${left}.`,
          { type: bad ? 'warning' : 'success', durationMs: bad ? 12000 : 5000 });
      }
    }).catch((e) => {
      hideToast();
      if (pairs.length === 1 && e.status === 409) {
        skipped.set(pairs[0].old_id, e.message);
        redraw();
      }
      showToast(e.message || 'The replacement did not go through.', { type: 'error', durationMs: 10000 });
    });
  }
  const rowOf = (cid) => rows.find((r) => r.old_id === cid);

  // ── Remove from group (dev/changelog/2201) ─────────────────────────────
  /* For a channel nothing replaces (No match): it leaves every group it is in, through each
     group's own remove route, so the group's guard asks here as it does on the group's page (the last
     channel a guide group records from is confirmed, a running recording refuses). Out of
     every group, the channel no longer waits here, and Search's Delete missing channels,
     which passes over a channel in a group, can take it. Like Accept selected it acts on the
     ticked rows it fits, here the No match ones, and says how many it passed over: a channel
     with a match is accepted rather than taken out. */
  async function removeSelected(picked) {
    const noMatch = picked.filter((r) => rowState(r) === 'none');
    const inGroups = noMatch.filter((r) => r.groups.length);
    const passedOver = picked.length - inGroups.length;
    if (!inGroups.length) {
      showToast(noMatch.length
        ? 'None of the ticked No match channels is in a merged channel; each is its own TV Guide row.'
        : 'Remove from merged channel is for the No match channels; the ticked ones have a replacement to accept or choose.',
      { type: 'warning' });
      return;
    }
    const byGroup = new Map();
    inGroups.forEach((r) => r.groups.forEach((g) => {
      if (!byGroup.has(g)) byGroup.set(g, []);
      byGroup.get(g).push(r.old_id);
    }));
    const ok = await confirmModal({
      title: 'Remove from merged channel',
      message: `${counted(inGroups.length, 'channel')} will leave ${byGroup.size === 1 ? `"${groupName([...byGroup.keys()][0])}"` : counted(byGroup.size, 'merged channel')}.`,
      consequence: 'Each stays in your channel list; once it is in no merged channel, Delete missing channels on Search can delete it.'
        + (passedOver ? ` ${counted(passedOver, 'other ticked channel')} ${passedOver === 1 ? 'is' : 'are'} left as ${passedOver === 1 ? 'it is' : 'they are'}.` : ''),
      confirmLabel: 'Remove from merged channel',
    });
    if (!ok) return;
    if (byGroup.size > 1) showToast(`Removing from ${counted(byGroup.size, 'merged channel')}...`, { durationMs: 600000 });
    const left = new Map();      // old id -> groups it is still in
    const refused = [];
    for (const [gid, ids] of byGroup) {
      const url = `/api/channel-groups/${gid}/members/remove`;
      let done = false;
      try {
        await jsonFetch(url, { method: 'POST', body: JSON.stringify({ channel_ids: ids }) });
        done = true;
      } catch (e) {
        const ask = e.status === 409 && e.data && e.data.confirm_required;
        if (ask) {
          hideToast();
          const sure = await confirmModal({
            title: 'Remove the last channel it records from?',
            message: `"${groupName(gid)}" would have no channel left to record from.`,
            consequence: ask.in_guide
              ? `It leaves the TV Guide${ask.scheduled_count ? ` and ${counted(ask.scheduled_count, 'scheduled recording')} ${ask.scheduled_count === 1 ? 'is' : 'are'} cancelled` : ''}.`
              : '',
            confirmLabel: 'Remove from merged channel',
            danger: true,
          });
          if (sure) {
            try {
              await jsonFetch(url, { method: 'POST', body: JSON.stringify({ channel_ids: ids, confirm: true }) });
              done = true;
            } catch (e2) {
              refused.push(`${groupName(gid)}: ${e2.message}`);
            }
          } else {
            refused.push(`${groupName(gid)}: left as it was`);
          }
        } else {
          refused.push(`${groupName(gid)}: ${e.message}`);
        }
      }
      if (!done) ids.forEach((id) => left.set(id, [...(left.get(id) || []), gid]));
    }
    hideToast();
    const gone = new Set(inGroups.filter((r) => !left.has(r.old_id)).map((r) => r.old_id));
    rows = rows.filter((r) => !gone.has(r.old_id));
    rows.forEach((r) => { if (left.has(r.old_id)) r.groups = left.get(r.old_id); });
    document.querySelectorAll('.nav-count-replacements').forEach((el) => {
      el.textContent = rows.length;
      el.style.display = rows.length ? '' : 'none';
    });
    table.clearSelection();
    redraw();
    const also = passedOver ? `; ${counted(passedOver, 'other ticked channel')} left as ${passedOver === 1 ? 'it was' : 'they were'}` : '';
    if (refused.length) {
      showToast(`Removed ${counted(gone.size, 'channel')}${also}. Not done: ${refused.join('; ')}.`, { type: 'warning', durationMs: 15000 });
    } else {
      showToast(`Removed ${counted(gone.size, 'channel')} from ${counted(byGroup.size, 'merged channel')}${also}.`,
        { type: passedOver ? 'warning' : 'success', durationMs: passedOver ? 12000 : 5000 });
    }
  }

  // ── Pick a channel by hand: the channel search, one query per keystroke pause ──────
  function openPicker(cid) {
    const old = ch(cid);
    let seq = 0;
    let found = [];
    const body = document.createElement('div');
    body.innerHTML = `<p class="small">Nothing listed carries the same stream as <b>${escHtml(old.name)}</b>. Search for the channel that took its place. Only you can say the two are the same, so it is recorded as picked by hand.</p>
      <input class="form-control" type="search" id="rs-pick-q" placeholder="Channel name" value="${escHtml(old.name)}">
      <ul class="rs-pick-list" id="rs-pick-list"><li class="text-faint small">Searching...</li></ul>`;
    let choice = null;
    const modal = buildModal({
      title: 'Pick a channel',
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Use this channel', class: 'btn btn-primary', onClick: (close) => {
          if (!choice) { showToast('Choose a channel first.', { type: 'warning' }); return false; }
          handPicked.set(cid, choice);
          close();
          refresh();
          return true;
        } },
      ],
    });
    const list = modal.querySelector('#rs-pick-list');
    const run = () => {
      const q = modal.querySelector('#rs-pick-q').value.trim();
      const mine = ++seq;
      const p = new URLSearchParams({ grain: 'channels', per_page: '25', counts: '0' });
      if (q) p.set('q', q);
      fetch(`/api/channels/search?${p.toString()}`).then((r) => r.json()).then((d) => {
        if (mine !== seq) return;
        found = (d.success && d.rows ? d.rows : []).filter((r) => r.id !== cid && r.kind !== 'group');
        choice = null;   // the new list shows nothing ticked
        list.innerHTML = found.length ? found.map((r) => `<li><label><input type="radio" name="rs-pick" value="${r.id}">
          <span>${escHtml(r.name)} <span class="text-faint small">${escHtml((r.account && r.account.name) || '')}</span></span></label></li>`).join('')
          : '<li class="text-faint small">No channel matches.</li>';
      }).catch(() => {
        if (mine === seq) list.innerHTML = '<li class="text-faint small">The search did not answer. Try again.</li>';
      });
    };
    let timer = null;
    modal.querySelector('#rs-pick-q').addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(run, 300); });
    list.addEventListener('change', (e) => {
      const r = found.find((x) => String(x.id) === e.target.value);
      if (r) choice = { id: r.id, name: r.name, account: (r.account && r.account.name) || '' };
    });
    run();
  }

  // Every row was accepted: the page says so, as the server's render does when none waits.
  function redraw() {
    if (rows.length) { refresh(); return; }
    byId('rs-main').innerHTML = `<section class="card"><div class="empty-state">${iconTile('ok', 'green')}<b>Nothing to replace</b><span>Every channel in your merged channels was in its account's last sync.</span></div></section>`;
  }

  byId('rs-main').addEventListener('click', (e) => {
    const el = e.target.closest('[data-act]');
    if (!el) return;
    const cid = Number(el.dataset.cid);
    switch (el.dataset.act) {
      case 'accept': send([rowOf(cid)]); break;
      case 'rechoose': chosen.delete(cid); refresh(); break;
      case 'pick': openPicker(cid); break;
      default: break;
    }
  });

  byId('rs-main').addEventListener('change', (e) => {
    const el = e.target;
    if (el.id === 'rs-target') {
      target = el.value;
      table.clearSelection();
      refresh();
    } else if (el.dataset.carry) {
      refresh();
    } else if (el.dataset.act === 'choose') {
      chosen.set(Number(el.dataset.cid), Number(el.value));
      refresh();
    }
  });

  sortRows();
  table = createPlainTable({
    el: byId('rs-table'), rows, key: (r) => r.old_id, noun: 'channel', per: 100,
    tableClass: 'acts-under', sort: { k: 'acct', dir: 1 }, cols: COLS, dims: DIMS,
    filters: boot.group && rows.some((r) => r.groups.includes(boot.group)) ? [['group', String(boot.group)]] : [],
    search: { hint: 'Find a channel', text: (r) => `${ch(r.old_id).name} ${proposed(r) || ''}` },
    select: { noun: 'channel', acts: [{ act: 'accept', label: 'Accept selected', cls: 'btn-primary' },
      { act: 'remove', label: 'Remove from merged channel' }] },
    onAct: (act, picked) => {
      if (act === 'accept') acceptSelected(picked);
      else if (act === 'remove') removeSelected(picked);
    },
    onPaint: paintStats,
  });
})();
