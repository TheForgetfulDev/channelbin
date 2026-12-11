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

function boot(page, phone) {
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
    url: `http://localhost:5000${META[page].path}`,
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (target, opts = {}) => {
        const url = String(target);
        const method = (opts.method || 'GET').toUpperCase();
        calls.push({ url, method, body: opts.body ? JSON.parse(opts.body) : null });
        let status = 200;
        let body = { success: true };
        const q = queued.findIndex((a) => url.includes(a.match) && method !== 'GET');
        if (q >= 0) {
          ({ status, body } = queued[q]);
          queued.splice(q, 1);
        } else if (url.includes('/detail-rows')) body = rows;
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

async function run(page, scenarios, phone) {
  const s = boot(page, phone);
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
    const fox = tableRow(c, F.fox_b);
    obs.fox = {
      href: fox.querySelector('.gd-c-name .gd-name-link').getAttribute('href'),
      sub: text(fox.querySelector('.gd-name-sub')),
      pill: text(fox.querySelector('.gd-acct-pill .acct-pill-name')),
      more: text(fox.querySelector('.gd-acct-more')),
      more_tip: fox.querySelector('.gd-acct-more').getAttribute('data-tip'),
      rec: { mixed: !!fox.querySelector('td.gd-c-part.has-count .switch.mixed input[data-spart="rec"]'),
        count: text(fox.querySelector('.gd-part-count')),
        checked: fox.querySelector('input[data-spart="rec"]').checked },
      test: { mixed: fox.querySelector('input[data-spart="test"]').closest('.switch').classList.contains('mixed'),
        checked: fox.querySelector('input[data-spart="test"]').checked },
      row_ids: Array.from(c.d.querySelectorAll(`#gd-tbody tr.gd-row[data-cid="${F.fox_a}"]`)).length,
    };
    const news = tableRow(c, F.news_1);
    obs.news = { sub: text(news.querySelector('.gd-name-sub')), dup: text(news.querySelector('.gd-dup')),
      more: text(news.querySelector('.gd-acct-more')) };
    const zed = tableRow(c, F.zed);
    obs.zed = { plain: !!zed.querySelector('input[data-part="rec"]'), spart: !!zed.querySelector('input[data-spart]'),
      more: text(zed.querySelector('.gd-acct-more')), caret: !!zed.querySelector('.gd-name-link[data-expand]') };
    const solo = tableRow(c, F.solo);
    obs.solo = { more: text(solo.querySelector('.gd-acct-more')), sub: text(solo.querySelector('.gd-name-sub')) };
    const banner = c.d.getElementById('gd-dup-banner');
    obs.banner = banner.style.display === 'none' ? null : text(banner.querySelector('.notice-banner-title'));
    obs.kebab_dedup_disabled = c.d.getElementById('gd-kebab-dedup').disabled;
  },
  opened: async (c, obs) => {
    await openRow(c, F.fox_b);
    obs.lede = text(c.d.querySelector('.gd-copies-lede'));
    obs.lines = lines(c);
    obs.line_menu = await menuItems(c, c.d.querySelector(`.gd-copies [data-rowmenu="${F.fox_a}"]`));
    obs.row_menu = await menuItems(c, tableRow(c, F.fox_b).querySelector('.row-menu [data-rowmenu]'));
    await closeRow(c, F.fox_b);
    await openRow(c, F.news_1);
    obs.news_lines = lines(c);
    obs.news_line_menu = await menuItems(c, c.d.querySelector(`.gd-copies [data-rowmenu="${F.news_2}"]`));
    await closeRow(c, F.news_1);
  },
  row_switch: async (c, obs) => {
    await flip(c, tableRow(c, F.fox_b).querySelector('input[data-spart="rec"]'), true);
  },
  line_switch: async (c, obs) => {
    await openRow(c, F.fox_b);
    await flip(c, c.d.querySelector(`.gd-copies input[data-part="rec"][data-cid="${F.fox_a}"]`), true);
  },
  backup_off: async (c, obs) => {
    await openRow(c, F.fox_b);
    await flip(c, c.d.querySelector(`.gd-copies input[data-apart][data-acid="${F.fox_c}"]`), false);
    obs.still_open = tableRow(c, F.fox_b).classList.contains('expanded');
    await closeRow(c, F.fox_b);
  },
  remove_channel: async (c, obs) => {
    c.click(tableRow(c, F.fox_b).querySelector('.row-menu [data-rowmenu]'));
    await c.settle();
    c.click(c.d.querySelector('.gd-rowmenu [data-rowact="remove-stream"]'));
    await c.settle();
    obs.dialog = c.dialog();
    if (obs.dialog) await c.confirm();
  },
  select_channel: async (c, obs) => {
    await flip(c, tableRow(c, F.fox_b).querySelector('input[data-ssel]'), true);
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
  show_duplicates: async (c, obs) => {
    c.click(c.d.querySelector('#gd-dup-banner [data-review="dup"]'));
    await c.settle();
    obs.names = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-c-name .gd-name-link')).map(text);
    obs.showing = text(c.d.getElementById('gd-row-count'));
    obs.chips = Array.from(c.d.querySelectorAll('#gd-filter-chips .chip.active-filter')).map(text);
    c.click(c.d.querySelector('#gd-dup-banner [data-act="dedup"]'));
    await c.settle();
    const m = c.top();
    obs.dedup = m ? { title: text(m.querySelector('.modal-head h2')), body: text(m.querySelector('.modal-body')) } : null;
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
  // A copy behind the row (not the one its facts are drawn from) is missing and carries an
  // EPG id of its own.
  a_copys_warning: async (c, obs) => {
    const row = (id) => c.rows.rows.find((r) => r.channel_id === id);
    Object.assign(row(F.fox_a), { lifecycle: 'missing', lifecycle_date: '2026-11-01', epg_channel_id: 'fox.one' });
    row(F.fox_b).epg_channel_id = 'FOX1.us';
    await reread(c);
    const fox = tableRow(c, F.fox_b);
    obs.row_badges = Array.from(fox.querySelectorAll('.gd-c-name .badge')).map(text);
    await openRow(c, F.fox_b);
    obs.lines = lines(c).map((ln) => ({ account: ln.account, notes: ln.notes, badges: ln.badges }));
    await closeRow(c, F.fox_b);
  },
  // A selected channel gains a row (an auto backup turned off): it stays selected, whole.
  selection_follows_the_channel: async (c, obs) => {
    await flip(c, tableRow(c, F.fox_b).querySelector('input[data-ssel]'), true);
    const base = c.rows.rows.find((r) => r.channel_id === F.fox_b);
    c.rows.rows.push({ ...base, channel_id: F.fox_c, channel_name: 'Fox 1 Cellar', account_id: 9999,
      account_name: 'Cellar', recording_enabled: false, test_enabled: false, position: 9, is_best: false });
    delete c.rows.others[String(base.stream)];
    await reread(c);
    obs.count = text(c.d.getElementById('gd-sel-count'));
    obs.box = tableRow(c, F.fox_b).querySelector('input[data-ssel]').checked;
    const before = c.calls.length;
    c.click(c.d.getElementById('gd-bulk-remove'));
    await c.settle();
    obs.dialog = c.dialog();
    await c.confirm();
    obs.removed = c.calls.slice(before).filter((x) => x.url.endsWith('/members/remove')).map((x) => x.body.channel_ids);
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
result.fold_phone = await run('fold', {
  cards: async (c, obs) => {
    obs.names = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-name-link')).map(text);
    obs.count = text(c.d.getElementById('gd-chan-count'));
    obs.sort_btn = text(c.d.getElementById('gd-sort-btn'));
    obs.select_chip = text(c.d.getElementById('gd-chip-select'));
    const fox = tableRow(c, F.fox_b);
    obs.fox = { chips: Array.from(fox.querySelectorAll('td.pc-chips .badge')).map(text),
      line: text(fox.querySelector('.gd-c-name .row-sub.pc-only')),
      more: text(fox.querySelector('.gd-acct-more')), sub: text(fox.querySelector('.gd-name-sub')) };
    c.click(fox.querySelector('.gd-name-link'));
    await c.settle();
    const opened = c.d.querySelector('#gd-tbody tr.gd-drawer-row');
    obs.open_parts = Array.from(opened.querySelectorAll('.gd-open-parts .gd-open-part > span:last-child')).map(text);
    obs.open_acts = Array.from(opened.querySelectorAll('.gd-open-acts .btn')).map(text);
    obs.copies = lines(c).map((ln) => ({ account: ln.account, name: ln.name }));
    c.click(c.d.getElementById('gd-chip-select'));
    await c.settle();
    obs.picks = c.d.querySelectorAll('#gd-tbody td.pc-lead input.gd-pc-pick').length;
    obs.bulk_shown = !c.d.getElementById('gd-bulk').hidden;
  },
  quick: async (c, obs) => {
    obs.chips = Array.from(c.d.querySelectorAll('#gd-quick .chip')).map(text);
    c.click(c.d.querySelector('#gd-quick [data-quick="unchecked"]'));
    await c.settle();
    obs.unchecked = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-name-link')).map(text);
    obs.active = text(c.d.querySelector('#gd-quick .chip.active'));
    c.click(c.d.querySelector('#gd-quick [data-quick="rec"]'));
    await c.settle();
    obs.rec = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row .gd-name-link')).map(text);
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
  // A quick chip redraws the list and the big numbers whole; their strip has to come back.
  c.click(c.d.querySelector('#gd-quick [data-quick="rec"]'));
  await c.settle();
  await new Promise((r) => setTimeout(r, 60));
  obs.tools_after_redraw = Array.from(c.d.querySelectorAll('[data-section] > .sec-tools b')).map(text);
  c.click(c.d.querySelector('#gd-quick [data-quick="rec"]'));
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
process.stdout.write(JSON.stringify(result));
process.exit(0);
