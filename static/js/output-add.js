/* The Add channels dialog of a category of the owner's own on the IPTV output
   (DESIGN-collections.md D23, D24, dev/changelog/2466): merged channels, channel collections and
   single channels in one list by name, ticked in any mix, each saying where a player finds it now.
   Adding never moves anything, and the line under the list says so for what is ticked. A
   page-scoped shared component like sort-menu.js; its rows come from app/output_add_view.py.

   outputAdd.open({ categoryId, name, searchUrl, save }): `save(body, picked)` posts
   { channels, merged, collections } the page's own way and answers true when it worked. */
window.outputAdd = (() => {
  'use strict';
  const BANDS = { merged: 'Merged channels', collection: 'Channel collections', channel: 'Channels' };
  const TILES = { merged: ['group', 'blue'], collection: ['collection', 'violet'], channel: ['channel', 'blue'] };
  const LISTS = { merged: 'merged', collection: 'collections', channel: 'channels' };
  // How many names a sentence says before it counts them instead.
  const NAMED = 3;
  const keyOf = (kind, id) => `${kind}:${id}`;
  const named = (rows, one, many) => (rows.length <= NAMED ? `${joinLabels(rows.map((r) => r.name))} ${rows.length === 1 ? one : many}`
    : `${rows.length} of them ${many}`);

  // What adding `rows` leaves as it is, in words.
  function staysText(rows) {
    if (!rows.length) return 'What you add here stays in any category it is already in.';
    const has = rows.filter((r) => r.kind !== 'collection' && r.in.length);
    const own = rows.filter((r) => r.own);
    const out = [];
    if (has.length === 1) out.push(`${has[0].name} stays in ${joinLabels(has[0].in)} too. Players list it in each place, and each place has its own On the output switch.`);
    else if (has.length && has.length <= NAMED) out.push(`${joinLabels(has.map((r) => `${r.name} stays in ${joinLabels(r.in)}`))} too. Players list each in every place, and each place has its own On the output switch.`);
    else if (has.length) out.push(`${has.length} of them stay in the categories they are in too. Players list each in every place, and each place has its own On the output switch.`);
    if (own.length) out.push(`${named(own, 'stays a category of its own', 'stay categories of their own')} too.`);
    if (rows.some((r) => r.kind === 'collection')) out.push('A collection stays live: a channel that joins or leaves it joins or leaves here.');
    return out.join(' ') || 'IPTV players get what you add the next time they refresh their channel list.';
  }

  function open({ categoryId, name, searchUrl, save }) {
    const picked = new Map();
    const st = { q: '', kind: '', sections: [], ask: 0, busy: true };
    const url = (kind, page) => `/api/iptv-output/arrange/categories/${categoryId}/addable?${new URLSearchParams({ q: st.q, kind, page })}`;
    const chips = [['', 'All']].concat(Object.entries(BANDS));
    const body = `<input class="search oa-add-q" id="oa-add-q" type="search" placeholder="Find by name" aria-label="Find a channel, a merged channel or a channel collection">
<div class="chips oa-add-kinds">${chips.map(([k, label]) => `<button type="button" class="chip${k ? '' : ' active'}" data-kind="${k}" aria-pressed="${k ? 'false' : 'true'}">${label}<span class="chip-n" data-kind-n="${k}"></span></button>`).join('')}</div>
<div class="oa-add-list" id="oa-add-list" tabindex="-1"></div>
<div class="oa-add-chosen"><div class="chips" id="oa-add-picked"></div>
<p class="card-note" id="oa-add-stays" aria-live="polite"></p></div>
<p class="card-note">Need more filters? <a href="${escHtml(searchUrl)}">Search Channels ${icon('forward')}</a> finds channels by account, category, health and more.</p>`;
    const modal = buildModal({ title: `Add channels to ${name}`, body, tile: ['category', 'blue'], onClose: () => { st.ask += 1; }, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Add', class: 'btn btn-primary', onClick: (close, btn) => {
        const send = { channels: [], merged: [], collections: [] };
        picked.forEach((r) => send[LISTS[r.kind]].push(r.id));
        btn.disabled = true;
        save(send, [...picked.values()]).then((ok) => { if (ok) close(); else btn.disabled = false; });
        return false;
      } },
    ] });
    const $ = (sel) => modal.querySelector(sel);
    const listEl = $('#oa-add-list');
    const go = $('.modal-foot .btn-primary');

    function rowHtml(kind, r) {
      const key = keyOf(kind, r.id);
      const there = r.here !== null;
      const now = kind === 'collection' ? (r.own ? `a category of its own now, ${r.own}` : 'not a category of its own')
        : r.in.length ? `in ${joinLabels(r.in)} now` : 'not on the output now';
      const sub = there ? `Already in ${name}${r.here ? `, through ${r.here}` : ''}` : [r.what, now].filter(Boolean).join(' · ');
      return `<label class="oa-add-row${there ? ' is-in' : ''}"><input type="checkbox" data-pick="${key}"${there || picked.has(key) ? ' checked' : ''}${there ? ' disabled' : ''}>`
        + `${iconTile(...TILES[kind])}<span class="row-main"><span class="row-name">${escHtml(r.name)}</span><span class="row-sub">${escHtml(sub)}</span></span>`
        + `<span>${kind === 'collection' ? '' : channelTable.scoreHtml(r)}</span></label>`;
    }
    function drawList() {
      const html = st.sections.map((s) => {
        const rows = s.rows.map((r) => rowHtml(s.kind, r)).join('');
        const left = s.total == null ? 0 : s.total - s.rows.length;
        const more = s.next ? `<button type="button" class="fold-row more" data-more="${s.kind}">Show more ${BANDS[s.kind].toLowerCase()}${left ? ` (${left} left)` : ''}</button>` : '';
        const wrong = s.error ? `<p class="oa-add-note">${escHtml(s.error)}</p>` : '';
        return rows || more || wrong ? `<div class="oa-add-band">${BANDS[s.kind]}</div>${rows}${wrong}${more}` : '';
      }).join('');
      listEl.innerHTML = html || (st.busy ? '<p class="oa-add-note">Looking...</p>'
        : `<div class="empty-state"><strong>${st.q ? 'Nothing has that name' : 'There is nothing to add yet'}</strong><span>${st.q ? 'Try fewer words.' : 'Channels come from your accounts.'}</span></div>`);
      // Channels are not counted: a full count takes longer than the list itself.
      st.sections.forEach((s) => { if (s.total != null) $(`[data-kind-n="${s.kind}"]`).textContent = ` ${s.total}`; });
    }
    function drawPicked() {
      const rows = [...picked.values()];
      $('#oa-add-picked').innerHTML = rows.length
        ? rows.map((r) => `<button type="button" class="chip active" data-drop="${keyOf(r.kind, r.id)}" aria-label="Take ${escHtml(r.name)} off the list">${escHtml(r.name)} ${icon('close')}</button>`).join('')
        : '<span class="text-muted">Nothing picked yet.</span>';
      $('#oa-add-stays').textContent = staysText(rows);
      go.textContent = rows.length ? `Add ${rows.length}` : 'Add';
      go.disabled = !rows.length;
    }
    // Only the last ask draws: a slow answer to an earlier word never lands over a later one.
    async function load() {
      const mine = ++st.ask;
      st.busy = true;
      let found;
      try {
        found = (await jsonFetch(url(st.kind, 1))).sections;
      } catch (err) {
        if (mine === st.ask) listEl.innerHTML = `<p class="oa-add-note">${escHtml(err.message || 'That did not work.')}</p>`;
        return;
      }
      if (mine !== st.ask) return;
      st.busy = false;
      st.sections = found;
      // A count belongs to the words it was made for: another kind's goes with the last search's.
      if (st.counted !== st.q) modal.querySelectorAll('[data-kind-n]').forEach((n) => { n.textContent = ''; });
      st.counted = st.q;
      drawList();
      listEl.scrollTop = 0;
    }
    async function more(kind, btn) {
      const mine = st.ask;
      const section = st.sections.find((s) => s.kind === kind);
      btn.disabled = true;
      try {
        const [next] = (await jsonFetch(url(kind, section.next))).sections;
        if (mine !== st.ask) return;
        const at = listEl.scrollTop;
        Object.assign(section, next, { rows: section.rows.concat(next.rows) });
        drawList();
        listEl.scrollTop = at;
      } catch (err) {
        btn.disabled = false;
        showToast(err.message || 'That did not work.', { type: 'error' });
      }
    }

    let timer = null;
    $('#oa-add-q').addEventListener('input', (e) => {
      st.q = e.target.value.trim();
      clearTimeout(timer);
      timer = setTimeout(load, 250);
    });
    modal.addEventListener('change', (e) => {
      const key = e.target.dataset.pick;
      if (!key) return;
      const [kind, id] = key.split(':');
      if (e.target.checked) picked.set(key, { ...st.sections.find((s) => s.kind === kind).rows.find((r) => String(r.id) === id), kind });
      else picked.delete(key);
      drawPicked();
    });
    modal.addEventListener('click', (e) => {
      const chip = e.target.closest('[data-kind]');
      const drop = e.target.closest('[data-drop]');
      const next = e.target.closest('[data-more]');
      if (chip) {
        st.kind = chip.dataset.kind;
        modal.querySelectorAll('[data-kind]').forEach((b) => {
          b.classList.toggle('active', b === chip);
          b.setAttribute('aria-pressed', b === chip ? 'true' : 'false');
        });
        clearTimeout(timer);
        load();
      } else if (drop) {
        picked.delete(drop.dataset.drop);
        const box = modal.querySelector(`[data-pick="${drop.dataset.drop}"]`);
        if (box) box.checked = false;
        drawPicked();
      } else if (next) {
        more(next.dataset.more, next);
      }
    });
    drawList();
    drawPicked();
    load();
    if (!isPhone()) $('#oa-add-q').focus();
    return modal;
  }

  return { open, staysText };
})();
