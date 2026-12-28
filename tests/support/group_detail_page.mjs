/* Drives the REAL group page (/channel-groups/<id>) in jsdom and prints what it observed as
   JSON. Called by tests/test_group_detail_page_js.py, which owns every assertion - this file
   only reports.

   Real: the page markup and its detail-rows payload are what the Flask app answered for two
   seeded groups (one with a recurring check, one whose check is stuck RUNNING), and the
   scripts are the shipped files the page loads, in its order, up to group-detail.js. Faked:
   the network. guide.js and the scripts after it are not loaded - the What's on card is its
   own region and none of the dialogs under test reach it.

   argv: <fixture dir> <repo root>. The fixture dir holds meta.json and, per page in
   sched/stuck, <page>.html and <page>-rows.json. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const read = (f) => fs.readFileSync(`${DIR}/${f}`, 'utf8');
const META = JSON.parse(read('meta.json'));

function boot(page, phone, query = '', live = null) {
  const html = read(`${page}.html`);
  const rows = JSON.parse(read(`${page}-rows.json`));
  const srcs = [...html.matchAll(/<script src="\/static\/js\/([\w.-]+\.js)"/g)].map((m) => m[1]);
  const js = srcs.slice(0, srcs.indexOf('group-detail.js') + 1)
    .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
  const errors = [];
  const calls = [];
  // One-shot answers a scenario queues: {match, status, body}.
  const queued = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(html, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: `http://localhost:5000${META[page].path}${query}`,
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (target, opts = {}) => {
        const url = String(target);
        const method = (opts.method || 'GET').toUpperCase();
        calls.push({ url, method, body: opts.body ? JSON.parse(opts.body) : null });
        let status = 200;
        let body = { success: true };
        const q = queued.findIndex((a) => url.includes(a.match) && method !== 'GET');
        if (live && url.endsWith('/api/channel-tests/status')) body = live.status;
        else if (q >= 0) {
          ({ status, body } = queued[q]);
          queued.splice(q, 1);
        } else if (url.includes('/detail-rows')) body = rows;
        else if (url.endsWith('/collection') && method === 'GET') body = JSON.parse(read(`${page}-collection.json`));
        else if (url.endsWith('/members/remove')) {
          body = { success: true, removed: calls[calls.length - 1].body.channel_ids, transferred: [],
            transfer_skipped: [], left_guide: false, cancelled_recordings: 0 };
        }
        return Promise.resolve({
          ok: status < 400, status, statusText: '',
          headers: { get: () => 'application/json' },
          json: () => Promise.resolve(body),
          text: () => Promise.resolve(JSON.stringify(body)),
        });
      };
      // A scenario that feeds the status poll does not wait out its two seconds.
      if (live) {
        const real = w.setTimeout.bind(w);
        w.setTimeout = (fn, ms, ...a) => real(fn, ms === 2000 ? 5 : ms, ...a);
      }
      w.matchMedia = (query) => ({
        media: query, matches: !!phone && /max-width:\s*960px/.test(query), onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const w = dom.window;
  w.scrollTo = () => {};
  w.HTMLElement.prototype.scrollIntoView = () => {};
  w.eval(js.join('\n;\n'));
  return { w, d: w.document, errors, calls, queued, rows };
}

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };

async function run(page, scenarios, phone, query, live) {
  const s = boot(page, phone, query, live);
  const { w, d } = s;
  await settle();
  const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
  const top = () => Array.from(d.querySelectorAll('.modal-panel')).pop() || null;
  const dialog = () => {
    const m = top();
    if (!m) return null;
    const btns = Array.from(m.querySelectorAll('.modal-foot .btn'));
    return {
      title: m.querySelector('.modal-head h2').textContent.trim(),
      body: m.querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
      buttons: btns.map((b) => b.textContent.trim()),
    };
  };
  const confirm = async () => { const m = top(); click(Array.from(m.querySelectorAll('.modal-foot .btn')).pop()); await settle(); };
  const out = { errors: s.errors.slice() };
  const ctx = { ...s, click, dialog, confirm, settle, top };
  for (const [name, fn] of Object.entries(scenarios)) {
    const before = s.calls.length;
    const errsBefore = s.errors.length;
    const obs = {};
    try {
      await fn(ctx, obs);
    } catch (e) {
      obs.threw = String(e && e.stack || e);
    }
    obs.posts = s.calls.slice(before).filter((c) => c.method !== 'GET').map((c) => ({ url: c.url, method: c.method, body: c.body }));
    obs.errors = s.errors.slice(errsBefore);
    // Close anything left open so the next scenario starts from the bare page.
    d.querySelectorAll('.modal').forEach((m) => (m.closeModal ? m.closeModal() : m.remove()));
    await settle();
    out[name] = obs;
  }
  return out;
}

const pageAct = (act) => async (c, obs) => {
  c.click(c.d.querySelector(`[data-act="${act}"]`));
  await c.settle();
  obs.dialog = c.dialog();
  if (obs.dialog) await c.confirm();
};

const select = (c, ids) => {
  ids.forEach((id) => {
    const box = c.d.querySelector(`input[data-ssel="${id}"]`);
    box.checked = true;
    box.dispatchEvent(new c.w.Event('change', { bubbles: true }));
  });
};

const [A, B, C] = META.sched.channel_ids;
const result = {};
result.sched = await run('sched', {
  // Alpha East's latest finished test is another check's, Bravo West's is this check's own.
  sources: async (c, obs) => {
    const status = (id) => {
      const tr = c.d.querySelector(`#gd-tbody tr[data-cid="${id}"]`);
      return tr ? Array.from(tr.querySelectorAll('.gd-sub')).map((e) => ({
        text: e.textContent.trim(), tip: e.getAttribute('data-tip') || '',
        cell: (e.closest('td') || {}).className || '' })) : null;
    };
    obs.alpha = status(A);
    obs.bravo = status(B);
    obs.legend = c.d.getElementById('gd-sum-legend').textContent.replace(/\s+/g, ' ').trim();
    obs.bar_tip = c.d.getElementById('gd-sum-track').getAttribute('data-tip') || '';
  },
  skip_next: pageAct('skip-next'),
  unschedule: pageAct('unschedule'),
  remove_one: async (c, obs) => {
    c.click(c.d.querySelector(`[data-rowmenu="${A}"]`));
    await c.settle();
    const item = c.d.querySelector('.gd-rowmenu [data-rowact="remove"]');
    obs.menu_label = item ? item.textContent.trim() : null;
    c.click(item);
    await c.settle();
    obs.dialog = c.dialog();
    if (obs.dialog) await c.confirm();
  },
  remove_selected: async (c, obs) => {
    const btn = c.d.getElementById('gd-bulk-remove');
    obs.disabled_before = btn ? btn.disabled : null;
    select(c, [B, C]);
    obs.disabled_after = btn ? btn.disabled : null;
    c.click(btn);
    await c.settle();
    obs.dialog = c.dialog();
    if (obs.dialog) await c.confirm();
    obs.still_selected = Array.from(c.d.querySelectorAll('input[data-ssel]:checked')).map((b) => Number(b.dataset.ssel));
  },
  remove_last_recording: async (c, obs) => {
    c.queued.push({
      match: '/members/remove', status: 409,
      body: {
        error: 'confirm', confirm_required: {
          losing: [{ channel_id: B, channel_name: 'Bravo West' }, { channel_id: C, channel_name: 'Charlie HD' }],
          group_name: META.sched.group_name, in_guide: true, scheduled_count: 1,
        },
      },
    });
    select(c, [B, C]);
    c.click(c.d.getElementById('gd-bulk-remove'));
    await c.settle();
    obs.first = c.dialog();
    await c.confirm();
    obs.second = c.dialog();
    if (obs.second) await c.confirm();
  },
  remove_while_recording: async (c, obs) => {
    c.queued.push({
      match: '/members/remove', status: 409,
      body: { error: 'recording', recording_in_progress: { recording_id: 9, name: 'Sharks at Islanders', until: '10:00 PM' } },
    });
    select(c, [B]);
    c.click(c.d.getElementById('gd-bulk-remove'));
    await c.settle();
    await c.confirm();
    obs.dialog = c.dialog();
  },
});
result.stuck = await run('stuck', { force_cancel: pageAct('force-cancel') });

// The fold (dev/changelog/1893): a group holding one stream through two accounts with a third
// as an auto backup, one stream twice on one account, one row with an auto backup, one alone.
const F = META.fold.ids;
const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);
const tableRow = (c, id) => c.d.querySelector(`#gd-tbody tr.gd-row[data-cid="${id}"]`);
const flip = async (c, box, on) => {
  box.checked = on;
  box.dispatchEvent(new c.w.Event('change', { bubbles: true }));
  await c.settle();
};
const lines = (c) => Array.from(c.d.querySelectorAll('.gd-copies .gd-copy:not(.gd-copy-h)')).map((el) => ({
  account: text(el.querySelector('.acct-pill-name')),
  name: text(el.querySelector('.gd-copy-name a')),
  notes: Array.from(el.querySelectorAll('.gd-note, .gd-dup')).map(text),
  badges: Array.from(el.querySelectorAll('.gd-copy-name .badge')).map(text),
  row: el.dataset.copy ? Number(el.dataset.copy) : null,
  other: el.dataset.other ? Number(el.dataset.other) : null,
  switches: Array.from(el.querySelectorAll('input[type=checkbox]')).map((b) => (
    b.dataset.part ? `part:${b.dataset.part}:${b.checked}` : `backup:${b.dataset.apart}:${b.checked}`)),
  menu: !!el.querySelector('[data-rowmenu]'),
}));
const openRow = async (c, id) => {
  if (tableRow(c, id).classList.contains('expanded')) return;
  c.click(tableRow(c, id).querySelector('.gd-name-link'));
  await c.settle();
};
const closeRow = async (c, id) => {
  if (!tableRow(c, id).classList.contains('expanded')) return;
  c.click(tableRow(c, id).querySelector('.gd-name-link'));
  await c.settle();
};
const menuItems = async (c, trigger) => {
  c.click(trigger);
  await c.settle();
  const items = Array.from(c.d.querySelectorAll('.gd-rowmenu .menu-item')).map(text);
  c.click(c.d.body);
  await c.settle();
  return items;
};

result.fold = await run('fold', {
  list: async (c, obs) => {
    obs.names = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-c-name .gd-name-link')).map(text);
    obs.count = text(c.d.getElementById('gd-chan-count'));
    obs.count_tip = c.d.getElementById('gd-chan-count').getAttribute('data-tip');
    obs.showing = text(c.d.getElementById('gd-row-count'));
    obs.lead = text(c.d.getElementById('gd-lead-count'));
    obs.sorted = text(c.d.querySelector('#gd-thead th.sorted'));
    obs.rows = c.d.querySelectorAll('#gd-tbody tr.gd-row').length;
    const fox = tableRow(c, F.fox_a);
    obs.fox = {
      href: fox.querySelector('.gd-c-name .gd-name-link').getAttribute('href'),
      pill: text(fox.querySelector('.gd-acct-pill .acct-pill-name')),
      more: text(fox.querySelector('.gd-acct-more')),
      more_tip: fox.querySelector('.gd-acct-more').getAttribute('data-tip'),
      rec: fox.querySelector('input[data-part="rec"]').checked,
      test: fox.querySelector('input[data-part="test"]').checked,
      other_rows: [F.fox_b, F.fox_c].filter((id) => tableRow(c, id)).length,
    };
    const news = tableRow(c, F.news_1);
    obs.news = { dup: text(news.querySelector('.gd-dup')), more: text(news.querySelector('.gd-acct-more')) };
    const zed = tableRow(c, F.zed);
    obs.zed = { more: text(zed.querySelector('.gd-acct-more')), caret: !!zed.querySelector('.gd-name-link[data-expand]') };
    obs.solo = { more: text(tableRow(c, F.solo).querySelector('.gd-acct-more')) };
    const banner = c.d.getElementById('gd-dup-banner');
    obs.banner = banner.style.display === 'none' ? null : text(banner.querySelector('.notice-banner-title'));
    obs.kebab_dedup_disabled = c.d.getElementById('gd-kebab-dedup').disabled;
    obs.uncarried_banner = c.d.getElementById('gd-uncarried-banner').style.display !== 'none';
  },
  opened: async (c, obs) => {
    await openRow(c, F.fox_a);
    obs.lede = text(c.d.querySelector('.gd-copies-lede'));
    obs.lines = lines(c);
    await closeRow(c, F.fox_a);
    await openRow(c, F.news_1);
    obs.news_lines = lines(c);
    await closeRow(c, F.news_1);
  },
  row_switch: async (c, obs) => {
    await flip(c, tableRow(c, F.fox_a).querySelector('input[data-part="test"]'), false);
  },
  account_off: async (c, obs) => {
    await openRow(c, F.fox_a);
    await flip(c, c.d.querySelector(`.gd-copies input[data-apart][data-acid="${F.fox_c}"]`), false);
    obs.still_open = tableRow(c, F.fox_a).classList.contains('expanded');
  },
  account_on: async (c, obs) => {
    await openRow(c, F.fox_a);
    await flip(c, c.d.querySelector(`.gd-copies input[data-apart][data-acid="${F.fox_a}"]`), true);
    await closeRow(c, F.fox_a);
  },
  remove_channel: async (c, obs) => {
    c.click(tableRow(c, F.fox_a).querySelector('.row-menu [data-rowmenu]'));
    await c.settle();
    obs.menu = Array.from(c.d.querySelectorAll('.gd-rowmenu .menu-item')).map(text);
    const item = c.d.querySelector('.gd-rowmenu [data-rowact="remove-stream"], .gd-rowmenu [data-rowact="remove"]');
    c.click(item);
    await c.settle();
    obs.dialog = c.dialog();
    if (obs.dialog) await c.confirm();
  },
  select_channel: async (c, obs) => {
    const box = tableRow(c, F.fox_a).querySelector('input[data-ssel], input[data-sel], input.gd-sel');
    await flip(c, box, true);
    obs.count = text(c.d.getElementById('gd-sel-count'));
    obs.test_btn = text(c.d.getElementById('gd-test-selected'));
    await flip(c, c.d.getElementById('gd-select-all'), true);
    obs.all = text(c.d.getElementById('gd-sel-count'));
    c.click(c.d.getElementById('gd-bulk-remove'));
    await c.settle();
    obs.dialog = c.dialog();
    c.d.querySelectorAll('.modal').forEach((m) => (m.closeModal ? m.closeModal() : m.remove()));
    c.click(c.d.getElementById('gd-clear-selection'));
    await c.settle();
  },
});
// The banner for channels no subscription carries, when the server counts one.
result.fold_uncarried = await run('fold', {
  banner: async (c, obs) => {
    c.rows.uncarried_count = 2;
    await openRow(c, F.zed);
    const box = c.d.querySelector(`.gd-copies input[data-part="test"][data-cid="${F.zed}"]`);
    await flip(c, box, !box.checked);
    const el = c.d.getElementById('gd-uncarried-banner');
    obs.shown = el.style.display !== 'none';
    obs.title = text(el.querySelector('.notice-banner-title'));
    c.click(el.querySelector('[data-act="remove-uncarried"]'));
    await c.settle();
    obs.dialog = c.dialog();
    if (obs.dialog) await c.confirm();
  },
});
// What the server would send next, edited in place: the page re-reads it after any switch.
const reread = async (c) => {
  await openRow(c, F.zed);
  const box = c.d.querySelector(`.gd-copies input[data-part="test"][data-cid="${F.zed}"]`);
  await flip(c, box, !box.checked);
  await closeRow(c, F.zed);
};
result.fold_changes = await run('fold', {
  // The row is missing from its feed and says so, on the row and on its own line.
  a_rows_warning: async (c, obs) => {
    const row = (id) => c.rows.rows.find((r) => r.channel_id === id);
    Object.assign(row(F.fox_a), { lifecycle: 'missing', lifecycle_date: '2026-11-01' });
    await reread(c);
    const fox = tableRow(c, F.fox_a);
    obs.row_badges = Array.from(fox.querySelectorAll('.gd-c-name .badge')).map(text);
    await openRow(c, F.fox_a);
    obs.lines = lines(c).map((ln) => ({ account: ln.account, notes: ln.notes, badges: ln.badges }));
    await closeRow(c, F.fox_a);
  },
});
result.fold_filter = await run('fold', {
  // The Account filter's counts count channels, and "is not" drops a channel that is on the
  // account at all.
  account_is_not: async (c, obs) => {
    const menu = c.d.getElementById('gd-filter-menu');
    c.click(menu.querySelector('[data-fdim="account"]'));
    await c.settle();
    obs.counts = Array.from(menu.querySelectorAll('.fb-val-row')).map((el) => (
      [text(el.querySelector('.fb-lbl')), text(el.querySelector('.fb-n'))]));
    c.click(menu.querySelector(`[data-fdim="account"][data-fval="${META.fold.accounts.attic}"][data-fop="not"]`));
    await c.settle();
    obs.names = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-c-name .gd-name-link')).map(text);
    obs.chips = Array.from(c.d.querySelectorAll('#gd-filter-chips .chip.active-filter')).map(text);
  },
});
result.failed_filter = await run('fold', {
  // Zed's own row passed while its row on another account failed; Solo failed. The Failed
  // number and the filter it sets count the same channels (dev/changelog/2281).
  failed_number: async (c, obs) => {
    const row = (id) => c.rows.rows.find((r) => r.channel_id === id);
    const zed = row(F.zed);
    zed.last_test = { status: 'COMPLETED' };
    row(F.solo).last_test = { status: 'FAILED' };
    c.rows.rows.push({ ...zed, channel_id: F.zed_b, recording_enabled: false, position: 99, last_test: { status: 'FAILED' } });
    await reread(c);
    const tile = c.d.querySelector('#gd-stats .mtile[data-quick="failed"]');
    obs.tile = text(tile);
    const menu = c.d.getElementById('gd-filter-menu');
    c.click(menu.querySelector('[data-fdim="status"]'));
    await c.settle();
    obs.counts = Object.fromEntries(Array.from(menu.querySelectorAll('.fb-val-row')).map((el) => (
      [text(el.querySelector('.fb-lbl')), text(el.querySelector('.fb-n'))])));
    c.click(c.d.querySelector('#gd-stats .mtile[data-quick="failed"]'));
    await c.settle();
    obs.names = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-c-name .gd-name-link')).map(text);
  },
});
result.fold_phone = await run('fold', {
  cards: async (c, obs) => {
    obs.names = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-name-link')).map(text);
    obs.count = text(c.d.getElementById('gd-chan-count'));
    obs.sort_btn = text(c.d.getElementById('gd-sort-btn'));
    obs.select_chip = !!c.d.getElementById('gd-chip-select');
    const fox = tableRow(c, F.fox_a);
    obs.fox = { chips: Array.from(fox.querySelectorAll('td.pc-chips .badge')).map(text),
      line: text(fox.querySelector('.gd-c-name .row-sub.pc-only')),
      more: text(fox.querySelector('.gd-acct-more')), sub: text(fox.querySelector('.gd-name-sub')) };
    c.click(fox.querySelector('.gd-name-link'));
    await c.settle();
    const opened = c.d.querySelector('#gd-tbody tr.gd-drawer-row');
    obs.open_parts = Array.from(opened.querySelectorAll('.gd-open-parts .gd-open-part > span:last-child')).map(text);
    obs.open_acts = Array.from(opened.querySelectorAll('.gd-open-acts .btn')).map(text);
    obs.copies = lines(c).map((ln) => ({ account: ln.account, name: ln.name }));
    // Every card carries its checkbox, with no Select mode first (dev/changelog/2199), in a
    // cell of its own: a tap beside the box ticks the row (dev/changelog/2198).
    obs.picks = c.d.querySelectorAll('#gd-tbody td.pc-lead .pick-cell input.gd-pc-pick').length;
    obs.bulk_before = !c.d.getElementById('gd-bulk').hidden;
    obs.drawers_before_tick = c.d.querySelectorAll('#gd-tbody tr.gd-drawer-row').length;
    const cell = c.d.querySelector('#gd-tbody td.pc-lead .pick-cell');
    if (cell) { c.click(cell); await c.settle(); }
    obs.ticked = c.d.querySelectorAll('#gd-tbody input.gd-pc-pick:checked').length;
    obs.bulk_shown = !c.d.getElementById('gd-bulk').hidden;
    obs.drawers_after_tick = c.d.querySelectorAll('#gd-tbody tr.gd-drawer-row').length;
  },
  quick: async (c, obs) => {
    // No chip row: a big number puts its filter on + Filter, where it can be seen and taken
    // off (dev/changelog/2199).
    obs.quick_row = !!c.d.getElementById('gd-quick');
    const tile = () => c.d.querySelector('#gd-stats .mtile[data-quick="rec"]');
    obs.rec_tile = tile() ? text(tile().querySelector('.m-v')) : '';
    if (tile()) { c.click(tile()); await c.settle(); }
    obs.rec = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-name-link')).map(text);
    obs.chips = Array.from(c.d.querySelectorAll('#gd-filter-chips .chip.active-filter')).map(text);
    if (tile()) { c.click(tile()); await c.settle(); }
    obs.after_again = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-name-link')).map(text);
    obs.chips_after_again = Array.from(c.d.querySelectorAll('#gd-filter-chips .chip.active-filter')).map(text);
  },
}, true);
// The Settings tab: a change is saved as it is made (dev/changelog/1928, 1969). A schedule
// waits for a pause in the typing before it saves, so a scenario waits past it.
const pause = () => new Promise((r) => setTimeout(r, 800));
const openSettings = async (c) => {
  c.click(c.d.querySelector('#gd-kebab [data-act="settings"]'));
  await c.settle();
};
result.settings_untouched = await run('sched', {
  save: async (c, obs) => {
    await openSettings(c);
    obs.mode = c.d.querySelector('#gd-sched-mode').value;
    await pause();
    await c.settle();
  },
});
result.settings_other_day = await run('sched', {
  save: async (c, obs) => {
    await openSettings(c);
    const day = c.d.querySelector('#gdsched-recur-day');
    day.value = String((Number(day.value) + 1) % 7);
    day.dispatchEvent(new c.w.Event('change', { bubbles: true }));
    await pause();
    await c.settle();
    obs.changed = c.d.querySelector('[data-frow="sched"]').hasAttribute('data-changed');
  },
});
// jsdom computes no CSS, so the list's rule is read here: in Basic, an advanced row or block
// is not drawn (style.css .setlist[data-view="basic"]).
const shownRows = (c) => {
  const basic = c.d.getElementById('gd-settings').dataset.view === 'basic';
  const off = (r) => r.dataset.tier === 'advanced' || r.closest('.set-block').dataset.tier === 'advanced';
  return Array.from(c.d.querySelectorAll('#gd-settings .frow:not(.full)'))
    .filter((r) => !r.hidden && !(basic && off(r)))
    .map((r) => text(r.querySelector('.fl-name')));
};
result.settings_tab = await run('sched', {
  view: async (c, obs) => {
    const panels = c.d.querySelectorAll('.modal-panel').length;
    await openSettings(c);
    obs.dialogs_opened = c.d.querySelectorAll('.modal-panel').length - panels;
    const card = c.d.getElementById('gd-settings');
    obs.tab = text(c.d.querySelector('#gd-tabs .tab.active'));
    obs.panel_shown = !c.d.querySelector('[data-tab-panel="settings"]').hidden;
    obs.view = card.dataset.view;
    obs.blocks = Array.from(card.querySelectorAll('.set-block')).map((b) => [b.dataset.setBlock, b.dataset.tier, text(b.querySelector('.band-name')), text(b.querySelector('.band-n'))]);
    obs.basic_rows = shownRows(c);
    obs.note = text(card.querySelector('.set-note > span'));
    obs.tags = Array.from(card.querySelectorAll('.frow .tier-badge')).map((t) => text(t.closest('.frow').querySelector('.fl-name')));
    c.click(card.querySelector('[data-tier-set="advanced"]'));
    await c.settle();
    obs.view_after = card.dataset.view;
    obs.advanced_rows = shownRows(c);
    obs.note_after = text(card.querySelector('.set-note > span'));
  },
  warning: async (c, obs) => {
    const sw = c.d.querySelector('#gd-settings [data-warn="epg"]');
    sw.checked = false;
    sw.dispatchEvent(new c.w.Event('change', { bubbles: true }));
    await c.settle();
  },
  rec_profile: async (c, obs) => {
    const sel = c.d.getElementById('gd-rec-profile');
    obs.present = !!sel;
    if (!sel || sel.options.length < 2) return;
    c.queued.push({ match: '/default-profile', status: 400, body: { error: 'That recording profile no longer exists' } });
    sel.value = sel.options[1].value;
    sel.dispatchEvent(new c.w.Event('change', { bubbles: true }));
    await c.settle();
    obs.after_refusal = sel.value;
    obs.toast = text(c.d.querySelector('.toast'));
  },
  refused_none: async (c, obs) => {
    c.queued.push({ match: '/unschedule', status: 409, body: { error: 'The check is running; stop it first.' } });
    const sel = c.d.getElementById('gd-sched-mode');
    sel.value = 'manual';
    sel.dispatchEvent(new c.w.Event('change', { bubbles: true }));
    await c.settle();
    await pause();
    await c.settle();
    obs.mode = sel.value;
    obs.when_shown = !c.d.querySelector('[data-frow="sched-when"]').hidden;
  },
  delete_focus: async (c, obs) => {
    c.click(c.d.querySelector('[data-tier-set="basic"]'));
    await c.settle();
    const b = c.d.createElement('button');
    b.dataset.act = 'settings';
    b.dataset.focus = 'delete';
    c.d.getElementById('gd-inline-actions').appendChild(b);
    c.click(b);
    await c.settle();
    obs.view = c.d.getElementById('gd-settings').dataset.view;
    obs.lit = Array.from(c.d.querySelectorAll('.set-block.hi')).map((x) => x.dataset.setBlock);
    const sw = c.d.getElementById('gd-del');
    sw.checked = true;
    sw.dispatchEvent(new c.w.Event('change', { bubbles: true }));
    await c.settle();
    obs.date_row_shown = !c.d.querySelector('[data-frow="del-at"]').hidden;
    obs.waiting = !c.d.getElementById('gd-del-wait').hidden;
  },
});
// Customize this page: in place, a desktop and a phone each with their own layout.
const customize = async (c, obs) => {
  c.click(c.d.getElementById('gd-customize'));
  await c.settle();
  const bar = c.d.querySelector('.customize-bar');
  obs.bar = bar ? text(bar.querySelector('.cb-t b')) : null;
  obs.buttons = bar ? Array.from(bar.querySelectorAll('.cb-acts .btn')).map(text) : [];
  obs.tools = Array.from(c.d.querySelectorAll('[data-section] > .sec-tools b')).map(text);
  // A big number's filter redraws the list and the big numbers whole; their strip has to come
  // back.
  c.click(c.d.querySelector('#gd-stats .mtile[data-quick="rec"]'));
  await c.settle();
  await new Promise((r) => setTimeout(r, 60));
  obs.tools_after_redraw = Array.from(c.d.querySelectorAll('[data-section] > .sec-tools b')).map(text);
  c.click(c.d.querySelector('#gd-stats .mtile[data-quick="rec"]'));
  await c.settle();
  c.click(c.d.querySelector('[data-section="format"] [data-sechide]'));
  await c.settle();
  obs.hidden_list = Array.from(c.d.querySelectorAll('.customize-bar [data-secshow]')).map(text);
  c.click(c.d.querySelector('.customize-bar [data-custdone]'));
  await c.settle();
  obs.bar_after = !!c.d.querySelector('.customize-bar');
  obs.tools_after = c.d.querySelectorAll('.sec-tools').length;
};
result.customize_desktop = await run('sched', { arrange: customize });
result.customize_phone = await run('sched', { arrange: customize }, true);

// A group in the guide with no schedule: Recording off on its third channel.
const P = META.plain.channel_ids;
result.plain = await run('plain', {
  // The banner's count and the rows' "not monitored" notes are the same rows (dev/changelog/1931).
  not_monitored: async (c, obs) => {
    obs.banner = text(c.d.getElementById('gd-unmonitored-banner'));
    obs.noted = P.filter((id) => Array.from(tableRow(c, id).querySelectorAll('.gd-note'))
      .some((n) => text(n) === 'not monitored'));
    obs.participating = c.rows.rows.filter((r) => r.participating).map((r) => r.channel_id);
    obs.unmonitored = c.rows.rows.filter((r) => !r.monitored).map((r) => r.channel_id);
  },
  // The group leaves the guide in place; the next read of the rows says so (dev/changelog/1932).
  left_guide: async (c, obs) => {
    const btn = () => text(c.d.querySelector('[data-act="guide-toggle"]'));
    obs.before = btn();
    c.rows.in_guide = false;
    await flip(c, tableRow(c, P[0]).querySelector('input[data-part="test"]'), false);
    obs.after = btn();
  },
});
// A search hides some of what is picked: the count and every verb read the picked rows in
// view (dev/changelog/1932). Test selected ends in a reload, so it is last on its page.
result.fold_hidden_selection = await run('fold', {
  count_and_test: async (c, obs) => {
    await flip(c, c.d.getElementById('gd-select-all'), true);
    obs.all = text(c.d.getElementById('gd-sel-count'));
    const box = c.d.getElementById('gd-search');
    box.value = 'zed';
    box.dispatchEvent(new c.w.Event('input', { bubbles: true }));
    await c.settle();
    obs.names = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-c-name .gd-name-link')).map(text);
    obs.count = text(c.d.getElementById('gd-sel-count'));
    obs.test_btn = text(c.d.getElementById('gd-test-selected'));
    obs.clear_shown = c.d.getElementById('gd-clear-selection').style.display !== 'none';
    c.click(c.d.getElementById('gd-test-selected'));
    await c.settle();
  },
});

// A group of 120 channels is drawn a page at a time (default 100), through one size menu whose
// choice is stored once for every group.
const names = (c) => Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-c-name .gd-name-link')).map(text);
const pager = (c) => ({
  rows: c.d.querySelectorAll('#gd-tbody tr.gd-row').length,
  first: names(c)[0] || null,
  foot_hidden: c.d.getElementById('gd-row-foot').hidden,
  showing: text(c.d.getElementById('gd-row-count')),
  label: text(c.d.querySelector('#gd-pager .gd-pg-lbl')),
  prev_disabled: (c.d.querySelector('#gd-pager [data-pg="prev"]') || {}).disabled,
  next_disabled: (c.d.querySelector('#gd-pager [data-pg="next"]') || {}).disabled,
  size: (c.d.querySelector('#gd-pager [data-pg-size]') || {}).value || null,
  options: Array.from(c.d.querySelectorAll('#gd-pager [data-pg-size] option')).map(text),
});
const pickSize = async (c, v) => {
  const sel = c.d.querySelector('#gd-pager [data-pg-size]');
  sel.value = v;
  sel.dispatchEvent(new c.w.Event('change', { bubbles: true }));
  await c.settle();
};
const turn = async (c, which) => {
  c.click(c.d.querySelector(`#gd-pager [data-pg="${which}"]`));
  await c.settle();
};
// Each scenario boots its own page: the size and the page a scenario leaves are state.
const bigScenarios = {
  opens_on_the_first_hundred: async (c, obs) => { obs.o = pager(c); },
  next_and_prev: async (c, obs) => {
    await turn(c, 'next');
    obs.second = pager(c);
    await turn(c, 'prev');
    obs.back = pager(c);
  },
  a_new_size_is_stored_for_every_group: async (c, obs) => {
    await pickSize(c, '50');
    obs.fifty = pager(c);
    await pickSize(c, 'all');
    obs.all = pager(c);
  },
  a_new_sort_starts_at_the_top: async (c, obs) => {
    await turn(c, 'next');
    c.click(c.d.querySelector('#gd-thead th[data-sort="name"]'));
    await c.settle();
    obs.sorted = pager(c);
  },
  a_search_starts_at_the_top: async (c, obs) => {
    await turn(c, 'next');
    const box = c.d.getElementById('gd-search');
    box.value = 'Chan 119';
    box.dispatchEvent(new c.w.Event('input', { bubbles: true }));
    await c.settle();
    obs.one = pager(c);
  },
  selection_is_every_match_not_the_page: async (c, obs) => {
    await flip(c, c.d.getElementById('gd-select-all'), true);
    obs.all = text(c.d.getElementById('gd-sel-count'));
    await turn(c, 'next');
    obs.on_second = text(c.d.getElementById('gd-sel-count'));
    obs.ticked = c.d.querySelectorAll('#gd-tbody input[data-ssel]:checked').length;
  },
};
result.big = { errors: [] };
for (const [name, fn] of Object.entries(bigScenarios)) {
  const got = await run('big', { [name]: fn });
  result.big.errors.push(...got.errors);
  result.big[name] = got[name];
}

// The move to a channel collection (static/js/group-move.js): `kept` records nothing and is
// offered whole, `mixed` has most of its channels only tested.
const banner = (c) => {
  const b = c.d.getElementById('gd-move-banner');
  return b && b.style.display !== 'none' ? { text: text(b), buttons: Array.from(b.querySelectorAll('button')).map(text) } : null;
};
const moving = async (c, obs) => {
  obs.banner = banner(c);
  c.click(c.d.querySelector('#gd-move-banner [data-act="move"]'));
  await c.settle();
  obs.dialog = c.dialog();
  obs.name = c.top().querySelector('#mv-name').value;
  c.top().querySelector('#mv-name').value = '  ';
  await c.confirm();
  obs.nameless = text(c.top().querySelector('#mv-err'));
  c.top().querySelector('#mv-name').value = 'Kept to test';
  c.queued.push({ match: '/collection', status: 409, body: { error: 'Its health check is running.' } });
  await c.confirm();
  obs.refused = text(c.top().querySelector('#mv-err'));
  obs.open_after_refusal = !!c.top();
  obs.can_retry = !c.top().querySelector('.modal-foot .btn-primary').disabled;
};
result.move_kept = await run('kept', { move: moving });
result.move_mixed = await run('mixed', { move: moving,
  later: async (c, obs) => { c.click(c.d.querySelector('[data-act="move-later"]')); await c.settle(); obs.banner = banner(c); } });
result.move_menu = await run('kept', { menu: async (c, obs) => {
  c.click(c.d.querySelector('.menu-item[data-act="move"]'));
  await c.settle();
  obs.dialog = c.dialog();
} });
result.move_keep = await run('kept', { keep: async (c, obs) => {
  c.queued.push({ match: '/warnings', status: 200, body: { success: true, muted: ['collection'] } });
  c.click(c.d.querySelector('#gd-move-banner [data-act="mute"]'));
  await c.settle();
  obs.banner = banner(c);
} });
const asked = { asks: async (c, obs) => { obs.dialog = c.dialog(); obs.address = c.w.location.search; } };
// The setup dialog left as it opens, and sent.
const setsUp = { asks: async (c, obs) => {
  await asked.asks(c, obs);
  obs.choices = [...c.d.querySelectorAll('input[name="pm-enable"]')].map((r) => [r.value, r.checked]);
  [...c.d.querySelectorAll('.modal-foot .btn-primary')].find((b) => b.textContent.trim() === 'Set it up').click();
  await new Promise((r) => setTimeout(r, 20));
  obs.sent = c.calls.filter((x) => x.url.endsWith('/promote')).map((x) => [x.body.enable, x.body.add_to_guide]);
} };
result.setup_asked = await run('kept', setsUp, false, '?setup=guide');
result.setup_not_asked = await run('kept', asked);
result.setup_in_guide = await run('plain', asked, false, '?setup=guide');
// A card's link to another tab chooses it in place, through util.js initTabs' goLinks
// (dev/changelog/2272).
result.tab_go = await run('kept', { goes: async (c, obs) => {
  const link = c.d.querySelector('[data-tab-go]');
  const ev = new c.w.MouseEvent('click', { bubbles: true, cancelable: true });
  link.dispatchEvent(ev);
  await c.settle();
  obs.wanted = link.dataset.tabGo;
  obs.prevented = ev.defaultPrevented;
  obs.active = Array.from(c.d.querySelectorAll('#gd-tabs .tab.active')).map((t) => t.dataset.tab);
  obs.search = c.w.location.search;
} });
// A check running on several accounts, then the same page on one (dev/changelog/2436).
const inSecs = (n) => new Date(Date.now() + n * 1000).toISOString().replace('Z', '');
const line = (id, name, more) => ({ account_id: id, name, color: '#112233', kind: 'other', title: '', sub: '', short: '',
  result: '', result_cls: '', channel_id: null, started_at: null, live_bytes: null, drop_count: null, screenshot_url: null, rest_ends_at: null, ...more });
const entry = (seq, msg, id, name) => ({ seq, msg, level: 'INFO', ts: '2026-12-28T10:00:00', account_id: id, account: name });
const liveStatus = {
  is_running: true, run_kind: 'job', current_job_id: META.stuck.job_id, current_phase: 'testing', tests: [], accounts: [],
  completed_channels: 3, total_channels: 9, eta_seconds: 120, run_started_at: inSecs(-90),
  logs: [entry(1, 'Starting run', null, null), entry(2, 'URL: x', 1, 'One <b>'), entry(3, 'Skipped', 2, 'Two')],
  live: { on: '2 of 3 accounts', heading: 'Testing on 2 of 3 accounts', summary: 'Testing on 2 of 3 accounts. 3 of 9 channels done.', lines: [
    line(1, 'One <b>', { kind: 'testing', title: 'CW <East>', sub: 'http://x/***', started_at: inSecs(-12), live_bytes: 2048, drop_count: 1 }),
    line(2, 'Two', { kind: 'cannot', title: 'Not testing', sub: 'Its connection is in use by a recording' }),
    line(3, 'Three', { kind: 'resting', title: 'Resting', sub: 'CW West', result: 'Failed', result_cls: 'text-danger', rest_ends_at: inSecs(20), screenshot_url: '/channel-tests/screenshots/a.jpg' }),
  ] },
};
const feed = { status: liveStatus };
const later = () => new Promise((r) => setTimeout(r, 60));
result.live = await run('stuck', { several: async (c, obs) => {
  const d = c.d;
  const logText = () => [...d.querySelectorAll('#gd-test-log > div')].filter((r) => !r.hidden).map((r) => text(r));
  await later();
  obs.many = d.getElementById('gd-hero').classList.contains('is-many') && d.getElementById('gd-log-card').classList.contains('is-many');
  obs.heading = text(d.getElementById('gd-hero-phase'));
  obs.msg = text(d.getElementById('gd-check-msg'));
  obs.rows = [...d.querySelectorAll('#gd-accs tr')].map((tr) => [...tr.children].map((td) => text(td)));
  obs.pics = [...d.querySelectorAll('#gd-accs .gd-la-shot')].map((td) => (td.querySelector('[data-shot]') ? td.querySelector('[data-shot]').dataset.shot : !!td.querySelector('.is-none')));
  obs.log = logText();
  obs.options = [...d.querySelectorAll('#gd-log-pick option')].map((o) => o.textContent);
  // A poll that changes one line keeps every row's node and the lines' order.
  const nodes = [...d.querySelectorAll('#gd-accs tr')];
  // A countdown's second writes its title and leaves the line under it, which may be selected.
  const [title, under] = nodes[2].children[1].children;
  const before = [title.textContent, under.firstChild];
  await new Promise((r) => setTimeout(r, 1300));
  obs.ticked = [title.textContent !== before[0], under.firstChild === before[1]];
  const lines = liveStatus.live.lines.slice();
  lines[0] = line(1, 'One <b>', { kind: 'resting', title: 'Resting', sub: 'CW <East>', result: 'Passed', result_cls: 'text-success', rest_ends_at: inSecs(-1) });
  feed.status = { ...liveStatus, live: { ...liveStatus.live, lines } };
  await later();
  obs.kept = [...d.querySelectorAll('#gd-accs tr')].every((tr, i) => tr === nodes[i]);
  obs.after = text(nodes[0].children[1]);
  // One account's log lines, a new line of another's included, and Copy takes what is shown.
  const pick = d.getElementById('gd-log-pick');
  pick.value = '1';
  pick.dispatchEvent(new c.w.Event('change', { bubbles: true }));
  feed.status = { ...feed.status, logs: [...liveStatus.logs, entry(4, 'Later', 2, 'Two'), entry(5, 'Mine', 1, 'One <b>')] };
  await later();
  obs.narrowed = logText();
  obs.count = text(d.getElementById('gd-log-count'));
  const copied = [];
  Object.defineProperty(c.w.navigator, 'clipboard', { value: { writeText: (t) => { copied.push(t); return Promise.resolve(); } }, configurable: true });
  Object.defineProperty(c.w, 'isSecureContext', { value: true, configurable: true });
  c.click(d.getElementById('gd-log-copy'));
  await c.settle();
  obs.copied = copied;
}, one: async (c, obs) => {
  feed.status = { ...liveStatus, live: null, tests: [{ account_id: 1, account_name: 'One', channel_id: 5, channel_name: 'Solo', channel_url: 'http://y', started_at: inSecs(-3), drop_count: 0, live_bytes: 1 }] };
  await later();
  obs.many = c.d.getElementById('gd-hero').classList.contains('is-many');
  obs.heading = text(c.d.getElementById('gd-hero-phase'));
  obs.name = text(c.d.getElementById('gd-hero-name'));
} }, false, '', feed);
// A test on Zed's other account, whose row this group does not list: Zed's row says Testing,
// and no other does. Then one on a row the group does list.
const zed = JSON.parse(read('fold-rows.json')).rows.find((r) => r.channel_id === META.fold.ids.zed);
const onRow = (cid, stream) => ({ is_running: true, run_kind: 'job', current_job_id: META.fold.job_id, current_phase: 'testing', accounts: [], live: null,
  completed_channels: 0, total_channels: 4, eta_seconds: 60, run_started_at: inSecs(-9), logs: [],
  tests: [{ account_id: 2, account_name: 'Basement', channel_id: cid, stream, channel_name: 'Zed', channel_url: 'http://y', started_at: inSecs(-3), drop_count: 0, live_bytes: 1 }] });
// A row draws the badge once in the table and once in its phone form, so each row counts once.
const marked = (c) => [...new Set([...c.d.querySelectorAll('.b-running')].map((b) => b.closest('tr')).filter((tr) => tr && tr.dataset.cid).map((tr) => Number(tr.dataset.cid)))];
feed.status = onRow(META.fold.ids.zed_b, zed.stream);
result.fold_testing = await run('fold', { copy: async (c, obs) => {
  await later();
  obs.marked = marked(c);
} }, false, '', feed);
feed.status = onRow(META.fold.ids.solo, null);
result.fold_testing_own = await run('fold', { own: async (c, obs) => { await later(); obs.marked = marked(c); } }, false, '', feed);
process.stdout.write(JSON.stringify(result));
process.exit(0);
