/* The Arrange page for the IPTV output (templates/iptv_output_arrange.html, mockup 67,
   dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1800).

   A name is saved by a POST and the page's regions are swapped for the server's fresh render
   (swapFromServer), so the template stays the one renderer. What a swap would lose is held
   here and put back after it: which categories are open, the search and the chip. Clicks are
   delegated, since a swap rebuilds the nodes. */
(() => {
  const REGIONS = ['#oa-bar', '#oa-chips', '#oa-list'];
  const view = { q: '', show: 'all', open: new Set() };
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const norm = (s) => String(s || '').trim().replace(/\s+/g, ' ').toLowerCase();
  const post = (url, body) => jsonFetch(url, { method: 'POST', body: JSON.stringify(body) });
  const fail = (err) => showToast(err.message || 'That did not work.', { type: 'error' });
  const nameMax = () => Number(($('#oa-list') || {}).dataset?.nameMax) || 100;

  /* ---- Held state, re-applied after every swap ------------------------------------------- */
  function apply() {
    const q = norm(view.q);
    const filtering = !!q || view.show !== 'all';
    let shownCats = 0;
    $$('#oa-list .oa-cat').forEach((card) => {
      const catHit = !!q && view.show === 'all' && card.dataset.hay.includes(q);
      const catChip = view.show === 'renamed' && card.dataset.renamed === '1' && (!q || card.dataset.hay.includes(q));
      let rows = 0;
      $$('tr[data-item]', card).forEach((tr) => {
        const chipOk = view.show === 'all' || (view.show === 'renamed' && tr.dataset.renamed === '1')
          || (view.show === 'off' && tr.dataset.state === 'off');
        const ok = (catHit || catChip) || (chipOk && (!q || tr.dataset.hay.includes(q)));
        tr.hidden = filtering && !ok;
        if (!tr.hidden) rows++;
      });
      const shown = !filtering || rows > 0 || catHit || catChip;
      card.hidden = !shown;
      if (shown) shownCats++;
      const open = filtering ? shown : view.open.has(card.dataset.cat);
      card.classList.toggle('open', open);
      const tog = $('.oa-tog', card);
      if (tog) tog.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    const none = $('#oa-none');
    if (none) none.hidden = shownCats > 0;
    $$('#oa-chips .chip').forEach((c) => c.classList.toggle('active', c.dataset.show === view.show));
    const fold = $('[data-act="fold"]');
    if (fold) fold.textContent = view.open.size ? 'Close all' : 'Open all';
  }

  async function refresh() {
    try {
      await swapFromServer(REGIONS);
    } catch (err) {
      showToast('Saved. Reload the page to see it.', { type: 'info' });
      return;
    }
    apply();
  }

  /* ---- Renaming ---------------------------------------------------------------------------- */
  // `what` is 'item' or 'cat'. The dialog's "back" button clears the owner's name.
  function askName(what, el) {
    const isCat = what === 'cat';
    const id = isCat ? el.dataset.cat : el.dataset.item;
    const current = el.dataset.name;
    const real = isCat ? el.dataset.source : el.dataset.real;
    const made = isCat && el.dataset.made === '1';
    const renamed = el.dataset.renamed === '1';
    const url = `/api/iptv-output/arrange/${isCat ? 'categories' : 'items'}/${id}/name`;
    const body = `<p class="card-note">${isCat ? 'The name every IPTV player shows for this category.'
      : "The name every IPTV player shows for it. ChannelBin's own pages keep the real name."}</p>
${real ? `<p class="card-note">${isCat ? 'It arrives as' : 'In ChannelBin'}: <strong>${escHtml(real)}</strong></p>` : ''}
<input class="form-control" id="oa-name-in" maxlength="${nameMax()}" value="${escHtml(current)}" aria-label="${isCat ? 'Category name' : 'Name'} on the IPTV output">`;
    const save = async (close, name) => {
      try {
        const done = await post(url, { name });
        close();
        showToast(done.renamed || made ? `Players are sent it as ${done.name}.`
          : `Players are sent its ${isCat ? 'name as it arrives' : 'real name'} again, ${done.name}.`);
        await refresh();
      } catch (err) {
        fail(err);
      }
    };
    const footer = [];
    if (renamed && !made) {
      footer.push({ label: isCat ? 'Use the name it arrives with' : 'Use the real name', class: 'btn',
        onClick: (close) => { save(close, null); return false; } });
    }
    footer.push({ label: 'Cancel', class: 'btn' });
    footer.push({ label: 'Save', class: 'btn btn-primary', onClick: (close) => {
      const value = modal.querySelector('#oa-name-in').value.trim();
      if (!value) { fail({ message: 'Type a name.' }); return false; }
      save(close, value);
      return false;
    } });
    const modal = buildModal({ title: `Rename ${current}`, body, footer });
    const input = modal.querySelector('#oa-name-in');
    input.select();
    input.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      modal.querySelector('.modal-foot .btn-primary').click();
    });
  }

  async function clearName(what, el) {
    const isCat = what === 'cat';
    const id = isCat ? el.dataset.cat : el.dataset.item;
    try {
      const done = await post(`/api/iptv-output/arrange/${isCat ? 'categories' : 'items'}/${id}/name`, { name: null });
      showToast(`Players are sent its ${isCat ? 'name as it arrives' : 'real name'} again, ${done.name}.`);
      await refresh();
    } catch (err) {
      fail(err);
    }
  }

  /* ---- Events ------------------------------------------------------------------------------ */
  const ACTS = {
    toggle: (t) => {
      const id = t.closest('.oa-cat').dataset.cat;
      if (view.open.has(id)) view.open.delete(id); else view.open.add(id);
    },
    fold: () => {
      if (view.open.size) view.open.clear();
      else $$('#oa-list .oa-cat').forEach((c) => view.open.add(c.dataset.cat));
    },
    show: (t) => { view.show = t.dataset.show; },
    'cat-rename': (t) => askName('cat', t.closest('.oa-cat')),
    'cat-clear': (t) => clearName('cat', t.closest('.oa-cat')),
    'item-rename': (t) => {
      if (t.getAttribute('aria-disabled') === 'true') { showToast(t.dataset.why, { type: 'info' }); return; }
      askName('item', t.closest('tr'));
    },
    'item-clear': (t) => clearName('item', t.closest('tr')),
    record: async () => {
      try {
        const done = await post('/api/iptv-output/arrange/record', {});
        showToast(done.written ? 'Recorded.' : 'Nothing was left to record.');
        await refresh();
      } catch (err) {
        fail(err);
      }
    },
  };

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-act]');
    if (!t || !ACTS[t.dataset.act]) return;
    e.preventDefault();
    const out = ACTS[t.dataset.act](t);
    if (!(out instanceof Promise)) apply();
  });
  const q = $('#oa-q');
  if (q) q.addEventListener('input', () => { view.q = q.value; apply(); });
  apply();
})();
