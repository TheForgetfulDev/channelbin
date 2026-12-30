/* Lineups on screen (mockup 101, DESIGN-provider-lineups.md 7.3, 7.4, dev/changelog/2051):
   the lineup rows on a provider's card (the Accounts page) and on the account page of an
   account on no provider, a lineup's own page and a category's page.

   Every write is one request to the lineup API in app/routes/providers.py, then a swap of the
   region the owner container names (data-lu-swap) for the server's render, so the templates
   stay the one renderer of everything but a category's channel table, which this file draws
   from the page's boot block a page at a time. Handlers are delegated from the document, so a
   swapped region needs no rebinding.

   An owner container carries data-lu-owner (its key), data-lu-api (/api/providers/<id> or
   /api/accounts/<id>), data-lu-kind, data-lu-name, data-lu-swap and data-lu-state (its
   settings, the counts its settings dialog says, and the EPG sources a lineup of it may name).
   A lineup row or page carries data-lineup-id and data-name. Every action is a data-act
   starting "lu-"; account-providers.js hands its phone sheet's ones to window.lineupAct.

   Depends on util.js (escHtml, jsonFetch, showToast, showToastAfterLoad, buildModal,
   confirmModal, fieldRow, settingRow, closeMenus, swapFromServer, initTabs, bindNavClicks,
   followHref, icon, iconTile, logoTile, accountPill, readBootJson) and, on a category's page,
   column-picker.js. */
(() => {
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const n = (v) => Number(v || 0).toLocaleString('en-US');
  const SHOW_OUTSIDE = 'show_outside_lineups';
  const SHOW_UNCARRIED = 'show_uncarried';
  const LABELS = {
    [SHOW_OUTSIDE]: 'Show channels outside your lineups',
    [SHOW_UNCARRIED]: 'Show channels not on your accounts',
  };

  function ownerOf(el) {
    const box = el && el.closest('[data-lu-owner]');
    if (!box) return null;
    let state = {};
    try { state = JSON.parse(box.dataset.luState || '{}'); } catch (e) { state = {}; }
    return {
      box, key: box.dataset.luOwner, api: box.dataset.luApi, kind: box.dataset.luKind,
      name: box.dataset.luName, swap: (box.dataset.luSwap || '').split(',').filter(Boolean), state,
    };
  }

  function lineupOf(el) {
    const row = el && el.closest('[data-lineup-id]');
    if (!row) return null;
    return {
      row, id: row.dataset.lineupId, name: row.dataset.name, enabled: row.dataset.enabled === '1',
      channels: Number(row.dataset.channels || 0), setByHand: Number(row.dataset.setByHand || 0),
      guide: row.dataset.guide || '',
    };
  }

  // An entry's states as provider_lineups.ENTRY_STATES spells them, from the page.
  let entryStates = null;
  const ENTRY = () => {
    if (!entryStates) {
      const page = $('[data-lu-entry-states]');
      try { entryStates = JSON.parse(page ? page.dataset.luEntryStates : '{}'); } catch (e) { entryStates = {}; }
    }
    return entryStates;
  };

  // The words for who carries the owner's channels: "your accounts", or an account's name.
  const onWho = (owner) => (owner.kind === 'provider' ? 'your accounts' : owner.name);

  // After a write: say what the server said, then swap the owner's region for the server's
  // render. On a category's page that brings the category's boot block too, and the table is
  // drawn again from it.
  function send(owner, url, opts = {}) {
    return jsonFetch(url, opts)
      .then((res) => {
        showToast(res.message || 'Done.', { durationMs: 7000 });
        return swapFromServer(owner.swap.length ? owner.swap : ['#lu-page']).then(afterSwap);
      })
      .catch((e) => {
        showToast(e.message || 'Request failed.', { type: 'error' });
        throw e;
      });
  }

  // ── The lineup dialog: add and edit ───────────────────────────────────────
  const hoursOptions = (hours, cur) => (hours.length ? hours : [6, 12, 24, 48]).map((h) =>
    `<option value="${h}"${String(h) === String(cur) ? ' selected' : ''}>Every ${h} hour${h === 1 ? '' : 's'}</option>`).join('');
  const guideOptions = (sources, cur) => ['<option value="">None</option>'].concat(sources.map((s) =>
    `<option value="${s.id}"${String(s.id) === String(cur || '') ? ' selected' : ''}>${escHtml(s.name)}</option>`)).join('');

  function lineupForm(owner, lu, hours) {
    const sources = owner.state.sources || [];
    return fieldRow({
      label: 'Name', stack: true, meta: 'How the lineup is named in ChannelBin.',
      control: `<input type="text" id="lu-f-name" maxlength="255" autocomplete="off" value="${escHtml(lu ? lu.name : '')}" placeholder="e.g. ${escHtml(owner.name)} curated">`,
    }) + fieldRow({
      label: 'Address', stack: true,
      meta: lu ? 'The lineup\'s address (M3U). A new address is fetched at once.'
        : 'The lineup\'s address (M3U). ChannelBin uses it only for names, logos and categories: channels always play through your own accounts.',
      control: `<input type="url" id="lu-f-url" autocomplete="off" value="${escHtml(lu ? lu.url : '')}" placeholder="https://">`,
    }) + fieldRow({
      label: 'Refresh', meta: 'How often ChannelBin fetches the lineup again. One that comes back empty, or with under half its channels, is not used until you say so.',
      control: `<select id="lu-f-hours">${hoursOptions(hours, lu ? lu.refresh_interval_hours : 24)}</select>`,
    }) + fieldRow({
      label: 'Its guide',
      meta: sources.length ? `The guide made for this lineup, from ${escHtml(owner.name)}'s EPG sources. Its channels read their guide from it first, by the ids the lineup gives them.`
        : `${escHtml(owner.name)} has no EPG source of its own. Add the lineup's guide as one first, then pick it here.`,
      control: `<select id="lu-f-guide"${sources.length ? '' : ' disabled'}>${guideOptions(sources, lu ? lu.epg_source_id : '')}</select>`,
    });
  }

  const hoursOf = (owner) => {
    const page = $('[data-lu-page]');
    if (page) { try { return JSON.parse(page.dataset.luPage).hours || []; } catch (e) { return []; } }
    return (owner.state.hours || []);
  };

  function openAdd(owner) {
    const others = owner.state.lineups || 0;
    const body = document.createElement('div');
    body.innerHTML = `<div class="notice notice-info"><div>${others
      ? `It goes after ${escHtml(owner.name)}'s other lineups, so a channel they already name keeps its name.`
      : `Once it is in, channels it does not list are left out of search and the channel pickers, unless ${escHtml(owner.name)}'s settings show them.`}</div></div>${lineupForm(owner, null, hoursOf(owner))}`;
    const $m = (sel) => body.querySelector(sel);
    buildModal({
      title: `Add a lineup to ${owner.name}`,
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        {
          label: 'Add lineup', class: 'btn btn-primary',
          onClick: (close) => {
            const url = $m('#lu-f-url').value.trim();
            if (!url) { showToast('A lineup needs its address.', { type: 'error' }); return false; }
            send(owner, `${owner.api}/provider-lineups`, {
              method: 'POST',
              body: JSON.stringify({ name: $m('#lu-f-name').value.trim(), url,
                refresh_interval_hours: Number($m('#lu-f-hours').value),
                epg_source_id: $m('#lu-f-guide').value ? Number($m('#lu-f-guide').value) : null }),
            }).then(() => close()).catch(() => {});
            return false;
          },
        },
      ],
    });
    setTimeout(() => $m('#lu-f-name').focus(), 50);
  }

  function openEdit(owner, lu) {
    jsonFetch(`/api/provider-lineups/${lu.id}?limit=1`)
      .then((res) => {
        const cur = { ...res.lineup, url: res.lineup.full_url };
        const body = document.createElement('div');
        body.innerHTML = lineupForm(owner, cur, hoursOf(owner));
        const $m = (sel) => body.querySelector(sel);
        buildModal({
          title: `Edit ${cur.name}`,
          body,
          footer: [
            { label: 'Cancel', class: 'btn', onClick: (c) => c() },
            {
              label: 'Save', class: 'btn btn-primary',
              onClick: (close) => {
                const url = $m('#lu-f-url').value.trim();
                if (!url) { showToast('A lineup needs its address.', { type: 'error' }); return false; }
                send(owner, `/api/provider-lineups/${lu.id}`, {
                  method: 'POST',
                  body: JSON.stringify({ name: $m('#lu-f-name').value.trim(), url,
                    refresh_interval_hours: Number($m('#lu-f-hours').value),
                    epg_source_id: $m('#lu-f-guide').value ? Number($m('#lu-f-guide').value) : null }),
                }).then(() => close()).catch(() => {});
                return false;
              },
            },
          ],
        });
      })
      .catch((e) => showToast(e.message || 'Could not load the lineup.', { type: 'error' }));
  }

  // What turning off or deleting the owner's last lineup in use brings back into search.
  function lastOneWords(owner, lu) {
    const rows = $$('.lu-row[data-lineup-id]', owner.box);
    const page = $('[data-lu-page]');
    let others; let outside = owner.state.outside || 0;
    if (rows.length) {
      others = rows.filter((r) => r.dataset.lineupId !== String(lu.id) && r.dataset.enabled === '1').length;
    } else if (page) {
      const p = JSON.parse(page.dataset.luPage || '{}');
      outside = p.last_one_outside || 0;
      others = outside ? 0 : 1;
    } else {
      others = 1;
    }
    return !others && outside && owner.state.in_force
      ? ` It is ${owner.name}'s only lineup in use, so the ${n(outside)} channels outside it show in search and the channel pickers again.`
      : '';
  }

  function confirmDelete(owner, lu) {
    const rows = $$('.lu-row[data-lineup-id]', owner.box);
    let others = rows.filter((r) => r.dataset.lineupId !== String(lu.id)).map((r) => r.dataset.name);
    const page = $('[data-lu-page]');
    if (!rows.length && page) others = (JSON.parse(page.dataset.luPage || '{}').others || []);
    const names = others.length
      ? `the next lineup that lists them (${others.join(', ')}), else from their accounts`
      : 'their accounts';
    const hand = lu.setByHand
      ? ` The ${counted(lu.setByHand, 'channel')} you set to always show or always hide in it go back to following your hide rules.` : '';
    const was = page && JSON.parse(page.dataset.luPage || '{}').was_account
      ? ' The usage counted while it was an account, and the report of what moved, are deleted with it.' : '';
    const guide = lu.guide ? ` Its guide, ${lu.guide}, stays in ${owner.name}'s EPG sources.` : '';
    confirmModal({
      title: `Delete ${lu.name}`,
      message: `Delete the lineup ${lu.name}?`,
      consequence: `Its channels take their names and categories from ${names}.${lastOneWords(owner, lu)}${hand}${guide}${was} Your recordings, merged channels and rules keep their channels.`,
      confirmLabel: 'Delete lineup',
      danger: true,
    }).then((ok) => {
      if (!ok) return;
      jsonFetch(`/api/provider-lineups/${lu.id}`, { method: 'DELETE' })
        .then((res) => {
          if (owner.swap.includes('#lu-page')) {
            // The lineup's own page is gone: back to where it was listed.
            showToastAfterLoad(res.message || 'Deleted.');
            const back = $('#lu-head .ph-back');
            window.location.href = back ? back.getAttribute('href') : '/accounts';  // nav-ok: the page's lineup was deleted
            return null;
          }
          showToast(res.message || 'Deleted.');
          return swapFromServer(owner.swap).then(afterSwap);
        })
        .catch((e) => showToast(e.message || 'The lineup could not be deleted.', { type: 'error' }));
    });
  }

  function setUse(owner, lu, on, input) {
    send(owner, `/api/provider-lineups/${lu.id}`, { method: 'POST', body: JSON.stringify({ enabled: on }) })
      .then(() => { if (!on) { const w = lastOneWords(owner, lu); if (w) showToast(w.trim(), { durationMs: 9000 }); } })
      .catch(() => { if (input) input.checked = !on; });
  }

  function forceRefresh(owner, lu) {
    confirmModal({
      title: 'Use the smaller lineup',
      message: `Refresh ${lu.name} and keep what comes back, however much smaller it is?`,
      consequence: `The channels it no longer lists take their names from the next lineup, or their accounts, and are left out of search and the channel pickers unless ${owner.name}'s settings show them. Only do this if the lineup really is smaller now.`,
      confirmLabel: 'Use it',
    }).then((ok) => {
      if (ok) send(owner, `/api/provider-lineups/${lu.id}/refresh`, { method: 'POST', body: JSON.stringify({ force: true }) }).catch(() => {});
    });
  }

  // ── The owner's settings: both for a provider, the first for an account ────
  function outsideDesc(owner) {
    const count = owner.state.in_force ? (owner.state.outside || 0) : 0;
    return `Off: search and the channel pickers show only the channels ${escHtml(owner.name)}'s lineups list` +
      `${count ? `, and leave out the other ${n(count)}` : ''}. A channel you already record, watch or have in a merged channel keeps working either way.`;
  }
  function uncarriedDesc(owner) {
    return `Channels a lineup lists that none of your accounts on ${escHtml(owner.name)} carries. They cannot play. ` +
      `Off: they stay out of search and the channel pickers until an account carries them (${n(owner.state.uncarried || 0)} right now).`;
  }
  const switchHtml = (key, on) => `<label class="switch"><input type="checkbox" data-lu-switch="${key}" aria-label="${escHtml(LABELS[key])}"${on ? ' checked' : ''}><span class="knob"></span></label>`;

  function openSettings(owner) {
    const sw = owner.state.switches || {};
    const keys = owner.kind === 'provider' ? [SHOW_OUTSIDE, SHOW_UNCARRIED] : [SHOW_OUTSIDE];
    const desc = { [SHOW_OUTSIDE]: outsideDesc(owner), [SHOW_UNCARRIED]: uncarriedDesc(owner) };
    const body = document.createElement('div');
    body.className = 'setlist';
    body.dataset.view = 'basic';
    body.innerHTML = `<p class="card-note">${owner.kind === 'provider' ? `For every account on ${escHtml(owner.name)}. ` : ''}A change is saved as you make it.` +
      `${owner.state.lineups ? '' : ` ${keys.length > 1 ? 'Neither does' : 'It does'} anything until ${escHtml(owner.name)} has a lineup.`}</p>` +
      `<div class="set-block"><div class="band"><b class="band-name">Lineups</b></div>${keys.map((k) => settingRow({
        label: LABELS[k], desc: desc[k], def: 'Off', tier: 'basic', changed: !!sw[k], control: switchHtml(k, !!sw[k]),
      })).join('')}</div>`;
    body.addEventListener('change', (e) => {
      const input = e.target.closest('[data-lu-switch]');
      if (!input) return;
      const key = input.dataset.luSwitch;
      input.disabled = true;
      jsonFetch(`${owner.api}/listing-switches`, { method: 'POST', body: JSON.stringify({ switch: key, value: input.checked }) })
        .then((res) => {
          showToast(res.message || 'Saved.');
          input.closest('.frow').toggleAttribute('data-changed', input.checked);
          return swapFromServer(owner.swap.length ? owner.swap : ['#lu-page']).then(afterSwap);
        })
        .catch((err) => { input.checked = !input.checked; showToast(err.message || 'Could not save it.', { type: 'error' }); })
        .finally(() => { input.disabled = false; });
    });
    buildModal({ title: `${owner.name}'s settings`, body, footer: [{ label: 'Done', class: 'btn btn-primary', onClick: (c) => c() }] });
  }

  // ── Every action, from a click or the phone's sheet ────────────────────────
  function run(act, el) {
    const owner = ownerOf(el);
    if (!owner) { console.warn('a lineup action outside an owner', act); return; }
    const lu = lineupOf(el);
    switch (act) {
      case 'lu-add': openAdd(owner); return;
      case 'lu-settings': openSettings(owner); return;
      case 'lu-edit': openEdit(owner, lu); return;
      case 'lu-delete': confirmDelete(owner, lu); return;
      case 'lu-refresh':
        send(owner, `/api/provider-lineups/${lu.id}/refresh`, { method: 'POST' }).catch(() => {});
        return;
      case 'lu-force': forceRefresh(owner, lu); return;
      case 'lu-use': setUse(owner, lu, el.checked, el); return;
      case 'lu-use-toggle': setUse(owner, lu, el.dataset.to === '1', null); return;
      case 'lu-move':
        send(owner, `${owner.api}/listing-order/${el.dataset.orderId}/move`,
          { method: 'POST', body: JSON.stringify({ direction: el.dataset.direction }) }).catch(() => {});
        return;
      case 'lu-hide': setOverride(owner, lu, el); return;
      default:
        console.warn('unhandled lineup action', act);
    }
  }
  window.lineupAct = run;

  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-act^="lu-"]');
    if (!el || el.disabled || el.matches('input[type=checkbox]')) return;
    e.preventDefault();
    closeMenus();
    run(el.dataset.act, el);
  });
  document.addEventListener('change', (e) => {
    const el = e.target.closest('input[type=checkbox][data-act^="lu-"]');
    if (el) run(el.dataset.act, el);
  });
  // A click on a lineup's or a category's row outside its own controls opens its page.
  bindNavClicks(document, (e) => {
    const row = e.target.closest('.lu-row[data-href], .lu-catrow .band-row[data-href]');
    if (!row || e.target.closest('.row-acts, a, button, input, label, .menu, [data-tip]')) return null;
    return row.dataset.href;
  });

  // ── A lineup's page ─────────────────────────────────────────────────────────
  // The tabs (design/standard.md 4.5): each its own address (?tab=), switched in place.
  function initLineupTabs() {
    const strip = $('#lu-tabs');
    if (!strip || !strip.querySelector('[data-tab]')) return;
    initTabs(strip, {
      param: 'tab',
      onSelect: (id) => { $$('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; }); },
    });
  }

  // The Settings tab: each control saves on its own change, with a toast; a refused save
  // puts the control back (design/standard.md 4.14, as a group's Settings tab does).
  function drawSettings() {
    const host = $('#lu-settings');
    const page = $('[data-lu-page]');
    if (!host || !page) return;
    const owner = ownerOf(page);
    const lu = lineupOf(page);
    const p = JSON.parse(page.dataset.luPage || '{}');
    const sources = p.guides || [];
    host.innerHTML = '<div class="set-block"><div class="band"><b class="band-name">The lineup</b></div>' +
      settingRow({ label: 'Use', tier: 'basic', def: 'On', changed: !lu.enabled,
        desc: 'Off: ChannelBin ignores this lineup, and its channels take their names from the next lineup, or their accounts. It keeps refreshing.',
        control: `<label class="switch"><input type="checkbox" data-lu-set="enabled" aria-label="Use ${escHtml(lu.name)}"${lu.enabled ? ' checked' : ''}><span class="knob"></span></label>` }) +
      settingRow({ label: 'Name', tier: 'basic', desc: 'How the lineup is named in ChannelBin.',
        control: `<input type="text" class="form-control" data-lu-set="name" maxlength="255" value="${escHtml(lu.name)}">` }) +
      settingRow({ label: 'Address', tier: 'basic', desc: 'The lineup\'s address (M3U), kept secret like an account\'s own. A new address is fetched at once.',
        control: `<div class="lu-addr"><input type="text" class="form-control" data-lu-set="url" value="${escHtml(p.url || '')}" readonly aria-label="The lineup's address"><button type="button" class="btn btn-sm" data-lu-reveal>Change</button></div>` }) +
      '</div><div class="set-block"><div class="band"><b class="band-name">Refresh and guide</b></div>' +
      settingRow({ label: 'Refresh', tier: 'basic', def: 'Every 24 hours', changed: Number(p.interval) !== 24,
        desc: 'How often ChannelBin fetches the lineup again. One that comes back empty, or with under half its channels, is not used until you say so.',
        control: `<select class="form-control" data-lu-set="refresh_interval_hours">${hoursOptions(p.hours || [], p.interval)}</select>` }) +
      settingRow({ label: 'Its guide', tier: 'basic', def: 'None', changed: !!p.guide_id,
        desc: sources.length ? `The guide made for this lineup, from ${escHtml(owner.name)}'s EPG sources. Its channels read their guide from it first, by the ids the lineup gives them.`
          : `${escHtml(owner.name)} has no EPG source of its own. Add the lineup's guide as one first, then pick it here.`,
        control: `<select class="form-control" data-lu-set="epg_source_id"${sources.length ? '' : ' disabled'}>${guideOptions(sources, p.guide_id)}</select>` }) +
      '</div>';
  }

  function saveSetting(input) {
    const page = $('[data-lu-page]');
    const owner = ownerOf(page);
    const lu = lineupOf(page);
    const key = input.dataset.luSet;
    let value;
    if (key === 'enabled') value = input.checked;
    else if (key === 'refresh_interval_hours') value = Number(input.value);
    else if (key === 'epg_source_id') value = input.value ? Number(input.value) : null;
    else value = input.value.trim();
    if ((key === 'name' || key === 'url') && !value) { showToast('It cannot be blank.', { type: 'error' }); return; }
    send(owner, `/api/provider-lineups/${lu.id}`, { method: 'POST', body: JSON.stringify({ [key]: value }) })
      .catch(() => drawSettings());
  }

  document.addEventListener('change', (e) => {
    const input = e.target.closest('#lu-settings [data-lu-set]');
    if (input) saveSetting(input);
  });
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#lu-settings [data-lu-reveal]');
    if (!btn) return;
    const lu = lineupOf(btn);
    jsonFetch(`/api/provider-lineups/${lu.id}?limit=1`).then((res) => {
      const input = btn.parentElement.querySelector('input');
      input.value = res.lineup.full_url;
      input.readOnly = false;
      input.focus();
      btn.remove();
    }).catch((err) => showToast(err.message || 'Could not load the address.', { type: 'error' }));
  });

  // The Activity tab's chips: one kind at a time, the list filtered in place.
  document.addEventListener('click', (e) => {
    const chip = e.target.closest('[data-lu-act-chip]');
    if (!chip || chip.disabled) return;
    $$('[data-lu-act-chip]').forEach((c) => c.classList.toggle('active', c === chip));
    const want = chip.dataset.luActChip;
    $$('#lu-act-list > li').forEach((li) => { li.hidden = !!want && li.dataset.group !== want; });
  });

  // ── The categories card: a search or a chip lists what it finds under each row ─
  const catView = { q: '', chip: 'all', seq: 0 };
  let catTimer = null;
  const carriersHtml = (e, accounts, ownerAccounts, owner) => {
    if (e.state === ENTRY().NO_ID) return '';
    if (e.state !== ENTRY().CARRIED) return `<span class="badge b-warn tip-plain" data-tip="Not on ${escHtml(onWho(owner))}.&#10;Nothing plays it until ${owner.kind === 'provider' ? 'an account carries it' : `${escHtml(owner.name)} lists it`}.">None</span>`;
    const ids = e.accounts || [];
    if (ownerAccounts > 1 && ids.length === ownerAccounts) {
      const names = Object.values(accounts).map((a) => a.name).join(', ');
      return `<span class="badge b-neutral tip-plain" data-tip="All ${ownerAccounts} accounts.&#10;${escHtml(names)}">All ${ownerAccounts}</span>`;
    }
    return ids.map((id) => accounts[id] ? accountPill(accounts[id]) : '').join(' ');
  };
  const initials = (s) => (s || '').replace(/[^A-Za-z0-9 ]/g, ' ').trim().split(/\s+/).slice(0, 2).map((w) => w[0] || '').join('').toUpperCase();

  function drawHits(row, found, res, owner) {
    const hits = row.querySelector('.oa-hits');
    const name = row.dataset.cat || 'No category';
    const href = row.querySelector('.band-row').dataset.href;
    const more = found.total > found.hits.length ? ` The first ${found.hits.length} are listed.` : '';
    hits.innerHTML = `<p class="card-note">${counted(found.total, 'channel')} found in ${escHtml(name)}.${more} <a href="${escHtml(href)}">Open ${escHtml(name)}</a> for all its channels.</p>` +
      '<div class="table-scroll"><table class="tbl pcard"><thead><tr><th>Channel</th><th>On accounts</th></tr></thead><tbody>' +
      found.hits.map((e) => `<tr><td class="pc-main row-main"><div class="lu-chname">${logoTile(e.logo, initials(e.name), 'sm')}<div class="row-name">${e.url ? `<a class="name-link" href="${escHtml(e.url)}">${escHtml(e.name)}</a>` : escHtml(e.name)}</div></div></td>` +
        `<td class="pc-chips">${carriersHtml(e, res.accounts || {}, Object.keys(res.accounts || {}).length * (owner.kind === 'provider' ? 1 : 0), owner)}</td></tr>`).join('') +
      '</tbody></table></div>';
    hits.hidden = false;
  }

  function applyCats() {
    const list = $('#lu-catlist');
    if (!list) return;
    const rows = $$('.lu-catrow', list);
    const q = catView.q.trim().toLowerCase();
    if (!q && catView.chip === 'all') {
      rows.forEach((r) => { r.hidden = false; r.querySelector('.oa-hits').hidden = true; });
      $('#lu-cat-none').hidden = true;
      return;
    }
    const seq = ++catView.seq;
    const owner = ownerOf(list);
    const url = `${list.dataset.findUrl}?q=${encodeURIComponent(catView.q.trim())}&chip=${encodeURIComponent(catView.chip)}`;
    jsonFetch(url).then((res) => {
      if (seq !== catView.seq) return;
      const by = {};
      (res.categories || []).forEach((c) => { by[c.category] = c; });
      let shown = 0;
      rows.forEach((r) => {
        const found = by[r.dataset.cat];
        const named = q && catView.chip === 'all' && (r.dataset.hay || '').includes(q);
        r.hidden = !found && !named;
        if (found) drawHits(r, found, res, owner);
        else r.querySelector('.oa-hits').hidden = true;
        if (!r.hidden) shown += 1;
      });
      $('#lu-cat-none').hidden = shown > 0;
    }).catch((err) => showToast(err.message || 'Could not search the lineup.', { type: 'error' }));
  }

  document.addEventListener('input', (e) => {
    if (e.target.id !== 'lu-catq') return;
    catView.q = e.target.value;
    clearTimeout(catTimer);
    catTimer = setTimeout(applyCats, 250);
  });
  document.addEventListener('click', (e) => {
    const chip = e.target.closest('[data-lu-chip]');
    if (!chip || chip.disabled) return;
    catView.chip = chip.dataset.luChip;
    $$('[data-lu-chip]').forEach((c) => c.classList.toggle('active', c === chip));
    applyCats();
  });

  // ── A category's page: its channels, a page at a time ──────────────────────
  // The group page's pager (design/standard.md 4.8): Prev, Page x of y, Next, and how many a
  // page holds; the table and the foot are redrawn, never the search box, so it keeps focus.
  const PAGE_SIZES = [50, 100, 250, 500, 'all'];
  const COLUMNS = ['accounts', 'sid', 'guide', 'tags'];
  const COL_LABELS = { accounts: 'On accounts', sid: 'Stream id', guide: 'Guide id', tags: 'Tags' };
  // A line's tags are whatever its file wrote on it, key and value, shown as written: no key
  // means anything here. A long value is cut by the cell's width and said whole in its tip.
  const tagsHtml = (e) => (e.tags || []).map(([k, v]) =>
    `<span class="lu-tag tip-plain" data-tip="${escHtml(k)}.&#10;${escHtml(v || 'No value.')}"><b>${escHtml(k)}</b>${v ? ` ${escHtml(v)}` : ''}</span>`).join('');
  const tagsText = (e) => (e.tags || []).map(([k, v]) => `${k} ${v}`).join(' ');
  const chView = { q: '', chip: 'all', page: 1, size: 100 };
  let boot = null;
  let picker = null;
  const isHidden = (e) => !!e.hidden;
  const WHY = { manual: 'you hid it by hand', name_glob: 'its name matches a hide rule',
    category_glob: 'its category matches a hide rule', category_exact: 'its whole category is hidden',
    lineup_repeat: 'it is one of many names the lineup gives one stream, so it reads as a heading' };

  const chipsOf = (entries, owner) => {
    const ch = entries.filter((e) => e.state !== ENTRY().NO_ID);
    return [
      ['all', 'Shown', ch.filter((e) => !isHidden(e)).length, 'Every channel but the hidden ones.'],
      ['uncarried', `Not on ${onWho(owner)}`, ch.filter((e) => e.state === ENTRY().UNCARRIED && !isHidden(e)).length, 'Nothing plays it until an account carries it.'],
      ['hidden', 'Hidden', ch.filter(isHidden).length, 'Channels your hide rules hide, or you hid by hand. The other chips and the search leave them out.'],
      ['set', 'Set by hand', ch.filter((e) => e.set !== null && e.set !== undefined).length, 'Channels you set to always show or always hide.'],
      ['dividers', 'Dividers', entries.length - ch.length, 'Labels in the lineup that are not channels.'],
    ];
  };
  const wanted = (e) => {
    if (chView.chip === 'dividers') return e.state === ENTRY().NO_ID;
    if (e.state === ENTRY().NO_ID) return false;
    if (chView.chip === 'hidden') return isHidden(e);
    if (chView.chip === 'set') return e.set !== null && e.set !== undefined;
    if (isHidden(e)) return false;
    return chView.chip === 'all' || e.state === ENTRY().UNCARRIED;
  };

  function channelRow(e, place, owner) {
    const hideChip = isHidden(e) && e.set !== true
      ? `<span class="badge b-neutral tip-plain" data-tip="Hidden.&#10;Hidden because ${escHtml(WHY[e.why] || 'a hide rule matches it')}. It stays out of search, the channel pickers and this list unless you pick Hidden.">Hidden</span>` : '';
    const setWord = e.set === true ? 'Always hidden' : e.set === false ? 'Always shown' : '';
    const setChip = setWord ? `<span class="badge b-auto tip-plain" data-tip="${setWord}.&#10;You set it by hand. It stays set while the lineup keeps the channel.">${setWord}</span>` : '';
    const also = (e.also || []);
    const sub = also.length ? `<div class="row-sub">Also in ${also.slice(0, 2).map((c) => escHtml(c || 'No category')).join(', ')}${also.length > 2 ? ` and ${n(also.length - 2)} more` : ''}</div>` : '';
    const items = e.state === ENTRY().NO_ID ? '' : [
      e.url ? `<a class="menu-item" href="${escHtml(e.url)}">Open channel</a>` : '',
      '<div class="sep"></div>',
      e.set === false ? '<button class="menu-item" data-act="lu-hide" data-value="null">Stop always showing this channel</button><button class="menu-item" data-act="lu-hide" data-value="true">Always hide this channel</button>'
        : e.set === true ? '<button class="menu-item" data-act="lu-hide" data-value="null">Stop always hiding this channel</button><button class="menu-item" data-act="lu-hide" data-value="false">Always show this channel</button>'
          : '<button class="menu-item" data-act="lu-hide" data-value="false">Always show this channel</button><button class="menu-item" data-act="lu-hide" data-value="true">Always hide this channel</button>',
    ].join('');
    const cells = {
      accounts: `<td class="pc-chips" data-col="accounts">${carriersHtml(e, boot.accounts || {}, boot.owner_accounts || 0, owner)}</td>`,
      sid: `<td data-col="sid" data-label="Stream id"><code>${escHtml(e.sid || '-')}</code></td>`,
      guide: `<td data-col="guide" data-label="Guide id">${e.guide_id ? `<code>${escHtml(e.guide_id)}</code>` : '<span class="text-faint">-</span>'}</td>`,
      tags: `<td class="lu-tags" data-col="tags" data-label="Tags">${tagsHtml(e) || '<span class="text-faint">-</span>'}</td>`,
    };
    // The phone card has no Tags cell, so a line's tags are said again under its name.
    const tagsFact = picker.isOn('tags') && (e.tags || []).length
      ? `<div class="pc-fact pc-only lu-tags"><span class="pc-fact-k">Tags</span>${tagsHtml(e)}</div>` : '';
    const name = e.url && e.state !== ENTRY().NO_ID ? `<a class="name-link" href="${escHtml(e.url)}">${escHtml(e.name)}</a>` : escHtml(e.name);
    return `<tr class="lu-ch${isHidden(e) ? ' lu-off' : ''}" data-entry-id="${e.id}" data-state="${e.state}">` +
      `<td class="pc-lead num">${place || '-'}</td>` +
      `<td class="pc-main row-main"><div class="lu-chname">${logoTile(e.logo, initials(e.name), 'sm')}<div><div class="row-name">${name} ${hideChip}${setChip}</div>${sub}${tagsFact}</div></div></td>` +
      picker.shown().map((k) => cells[k]).join('') +
      `<td class="row-menu pc-menu">${items ? `<span class="menu-wrap"><button type="button" class="btn btn-sm btn-icon" data-menu aria-label="More for ${escHtml(e.name)}">${icon('more')}</button><div class="menu pop-left">${items}</div></span>` : ''}</td></tr>`;
  }

  function drawChannels() {
    const card = $('#lu-chans');
    if (!card || !boot) return;
    const owner = ownerOf(card);
    const entries = boot.entries || [];
    // A channel's place counts channels only: a divider takes none.
    let place = 0;
    const numbered = entries.map((e) => [e, e.state === ENTRY().NO_ID ? 0 : ++place]);
    const q = chView.q.trim().toLowerCase();
    const picked = numbered.filter(([e]) => wanted(e) && (!q || `${e.name} ${e.sid} ${e.guide_id} ${tagsText(e)}`.toLowerCase().includes(q)));
    const total = entries.filter((e) => e.state !== ENTRY().NO_ID).length;
    const size = chView.size === 'all' ? Math.max(1, picked.length) : chView.size;
    const pages = Math.max(1, Math.ceil(picked.length / size));
    chView.page = Math.min(Math.max(1, chView.page), pages);
    const from = (chView.page - 1) * size;
    const slice = picked.slice(from, from + size);
    $('#lu-chhead').innerHTML = '<th class="num">#</th><th>Channel</th>' +
      picker.shown().map((k) => `<th data-col="${k}">${COL_LABELS[k]}</th>`).join('') + '<th></th>';
    $('#lu-chbody').innerHTML = slice.length ? slice.map(([e, p]) => channelRow(e, p, owner)).join('')
      : `<tr><td colspan="${3 + picker.shown().length}"><div class="empty-state">${iconTile('channel', 'blue')}<b>Nothing matches</b><span>Clear the search or pick Shown.</span></div></td></tr>`;
    const chips = chipsOf(entries, owner).filter(([k, , c]) => k === 'all' || k === chView.chip || c);
    $('#lu-chips').innerHTML = chips.map(([k, l, c, tip]) =>
      `<button type="button" class="chip tip-plain${chView.chip === k ? ' active' : ''}" data-lu-ch-chip="${k}" data-tip="${escHtml(l)}.&#10;${escHtml(tip)}">${escHtml(l)} <span class="chip-n">${n(c)}</span></button>`).join('');
    const paged = pages > 1;
    const range = picked.length ? `${from + 1}-${from + slice.length} of ${n(picked.length)}` : '0';
    $('#lu-chcount').textContent = `Showing ${range}${chView.chip !== 'dividers' && picked.length !== total ? ` (${n(total)} in the category)` : ''}`;
    $('#lu-pager').innerHTML = (paged
      ? `<button type="button" class="btn btn-sm" data-lu-pg="prev"${chView.page <= 1 ? ' disabled' : ''}>${icon('back')} Prev</button>` +
        `<span class="gd-pg-lbl">Page ${chView.page} of ${pages}</span>` +
        `<button type="button" class="btn btn-sm" data-lu-pg="next"${chView.page >= pages ? ' disabled' : ''}>Next ${icon('forward')}</button>` : '') +
      (picked.length > PAGE_SIZES[0] || chView.size !== 100
        ? `<select class="form-control gd-pg-size" data-lu-pg-size aria-label="Channels per page">${PAGE_SIZES.map((s) =>
          `<option value="${s}"${s === chView.size ? ' selected' : ''}>${s === 'all' ? 'All' : `${s} per page`}</option>`).join('')}</select>` : '');
  }

  // A channel's menu is the bottom sheet on a phone (design/standard.md 4.26), copied from the
  // .menu beside the button; a pick runs on the original item, which is still in its row.
  // Capture phase, so util.js does not open the dropdown as well.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#lu-chbody td.pc-menu [data-menu]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: btn.getAttribute('aria-label') || '',
      onAct: (act, copy, original) => { if (act && act.startsWith('lu-')) run(act, original || copy); },
    });
  }, true);

  function setOverride(owner, lu, el) {
    const tr = el.closest('[data-entry-id]');
    const raw = el.dataset.value;
    const value = raw === 'null' ? null : raw === 'true';
    send(owner, `/api/provider-lineups/${lu.id}/entries/${tr.dataset.entryId}/hidden`,
      { method: 'POST', body: JSON.stringify({ value }) }).catch(() => {});
  }

  function initCategory() {
    if (!$('#lu-chans')) return;
    boot = readBootJson('lu-cat-boot', { entries: [], accounts: {} });
    // A swap after a write brings a new Columns menu, so the picker is built again on it, from
    // what the person has picked since the page loaded.
    const stored = picker ? { order: picker.order(), hidden: picker.order().filter((k) => !picker.isOn(k)) }
      : readBootJson('lu-col-prefs', null);
    picker = createColumnPicker({
      menuEl: $('#lu-col-menu'), columns: COLUMNS, labels: COL_LABELS, off: ['sid', 'guide', 'tags'],
      stored, prefKey: 'lineup_category_columns', onChange: drawChannels,
    });
    const q = $('#lu-q');
    if (q) q.value = chView.q;
    drawChannels();
  }

  document.addEventListener('input', (e) => {
    if (e.target.id !== 'lu-q') return;
    chView.q = e.target.value;
    chView.page = 1;
    drawChannels();
  });
  document.addEventListener('click', (e) => {
    const pg = e.target.closest('[data-lu-pg]');
    if (pg && !pg.disabled) { chView.page += pg.dataset.luPg === 'next' ? 1 : -1; drawChannels(); return; }
    const chip = e.target.closest('[data-lu-ch-chip]');
    if (chip) { chView.chip = chip.dataset.luChChip; chView.page = 1; drawChannels(); }
  });
  document.addEventListener('change', (e) => {
    const sel = e.target.closest('[data-lu-pg-size]');
    if (!sel) return;
    chView.size = sel.value === 'all' ? 'all' : Number(sel.value);
    chView.page = 1;
    drawChannels();
  });

  // After a swap, whatever this file draws is drawn again, and the categories card keeps its
  // search and chip.
  function afterSwap() {
    initLineupTabs();
    drawSettings();
    initCategory();
    const q = $('#lu-catq');
    if (q && catView.q) q.value = catView.q;
    if ($('#lu-catlist') && (catView.q || catView.chip !== 'all')) {
      $$('[data-lu-chip]').forEach((c) => c.classList.toggle('active', c.dataset.luChip === catView.chip));
      applyCats();
    }
    watchBusy();
  }

  // While a refresh runs, the page asks the server again every few seconds until it ends, so
  // the chip, the counts and the names change without a reload. A poll waits while a dialog
  // or a menu is open or a setting is being typed, so it never throws away what a person is doing.
  const BUSY_POLL_MS = 5000;
  const BUSY_POLL_MAX = 120;
  let busyTimer = null;
  let busyPolls = 0;
  function watchBusy() {
    clearTimeout(busyTimer);
    if (!$('[data-lu-busy]')) { busyPolls = 0; return; }
    if (busyPolls >= BUSY_POLL_MAX) return;
    busyTimer = setTimeout(function poll() {
      const busy = $('[data-lu-busy]');
      const owner = busy && ownerOf(busy);
      if (!owner) return;
      const active = document.activeElement;
      if (overlayOpen() || (active && active.closest && active.closest('#lu-settings'))) {
        busyTimer = setTimeout(poll, BUSY_POLL_MS);
        return;
      }
      busyPolls += 1;
      swapFromServer(owner.swap.length ? owner.swap : ['#lu-page']).then(afterSwap).catch(() => watchBusy());
    }, BUSY_POLL_MS);
  }

  // A link that names a chip opens the lineup with it on: the lineups list's "N not" count
  // lands on the channels that are not on the accounts, by category.
  function chipFromAddress() {
    const want = new URLSearchParams(window.location.search).get('show');
    const chip = want && $$('#lu-cat-chips [data-lu-chip]').find((c) => c.dataset.luChip === want);
    if (!chip) return;
    if (chip.disabled) {
      // The lineups list counts hidden channels too; the chip lists the shown ones.
      if (want === 'uncarried') showToast('Every channel here that is not on your accounts is hidden. Pick Hidden to see them.', { durationMs: 7000 });
      return;
    }
    catView.chip = want;
    $$('[data-lu-chip]').forEach((c) => c.classList.toggle('active', c === chip));
    applyCats();
  }

  initLineupTabs();
  drawSettings();
  initCategory();
  chipFromAddress();
  watchBusy();
})();
