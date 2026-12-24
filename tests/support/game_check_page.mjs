/* Drives the REAL game health check page (/sports/events/<id>/check, dev/changelog/1888) in jsdom
   and prints what it observed as JSON. Called by tests/test_game_check_page_js.py, which owns
   every assertion - this file only reports.

   Real: the page markup and its rows payload are what the Flask app answered for a seeded game,
   once checked and once with its check running, and the scripts are the shipped files the page
   loads, in its order, up to group-detail.js, less the record dialog's guide.js and the dialogs
   no scenario opens. Faked: the network.

   argv: <fixture dir> <repo root>. The fixture dir holds meta.json and, per page in done/running,
   <page>.html and <page>-rows.json. */
// duplicated from tests/support/group_detail_page.mjs - its boot fakes the group page's routes
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const read = (f) => fs.readFileSync(`${DIR}/${f}`, 'utf8');
const META = JSON.parse(read('meta.json'));
const SKIP = new Set(['guide.js', 'live-preview.js', 'check-modal.js', 'schedule-fields.js', 'group-modal.js',
  'group-create-flow.js']);

// What the stop-using dialog is told about the picked channel (avoid-channel.js, dev/changelog/1889).
const REMOVE_OPTIONS = {
  success: true,
  game: { id: 1, name: 'Harborview Gulls at Ironvale Bears', league: 'Pretend Football League', league_id: 1,
    sport: 'Pretend Ball', one: 'game', league_one: 'game', leagues: ['Pretend Football League'] },
  streams: [{ channel_id: META.done.channel_ids[1], name: 'Bravo West',
    copies: [{ account: { id: 1, name: 'Account One', color: null }, channel_ids: [META.done.channel_ids[1]], held: false }] }],
  reasons: [{ code: 'wrong_game', label: 'Not this game', sub: 'The listing names this game.', reach: 'stream' },
    { code: 'other', label: 'Something else', sub: 'Say what in the reminder.', reach: 'one' }],
  keeps: [{ code: 'game', label: 'This game', sub: 'Its listings count nowhere.' },
    { code: 'league', label: 'Every Pretend Football League game', sub: 'Now and later.' }],
};

function boot(page) {
  const html = read(`${page}.html`);
  const rows = JSON.parse(read(`${page}-rows.json`));
  const srcs = [...html.matchAll(/<script src="\/static\/js\/([\w.-]+\.js)"/g)].map((m) => m[1]);
  const js = srcs.slice(0, srcs.indexOf('group-detail.js') + 1).filter((f) => !SKIP.has(f))
    .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
  const errors = [];
  const calls = [];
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
        let body = { success: true };
        if (url.includes('/check/rows')) body = rows;
        else if (url.includes('/channel-tests/status')) body = META[page].status;
        else if (url.includes('/remove-options')) body = REMOVE_OPTIONS;
        else if (url.endsWith('/remove')) body = { success: true, answer_ids: [77], deferred: [] };
        return Promise.resolve({
          ok: true, status: 200, statusText: '',
          headers: { get: () => 'application/json' },
          json: () => Promise.resolve(body),
          text: () => Promise.resolve(JSON.stringify(body)),
        });
      };
      w.matchMedia = (query) => ({
        media: query, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const w = dom.window;
  w.scrollTo = () => {};
  w.HTMLElement.prototype.scrollIntoView = () => {};
  w.eval(js.join('\n;\n'));
  return { w, d: w.document, errors, calls };
}

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };
const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);

async function run(page, scenarios) {
  const s = boot(page);
  const { w, d } = s;
  await settle();
  const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
  const top = () => Array.from(d.querySelectorAll('.modal-panel')).pop() || null;
  const select = (ids) => ids.forEach((id) => {
    // A row is a stream since dev/changelog/2189: its box is data-ssel, a copy's in the drawer data-sel.
    const box = d.querySelector(`input[data-ssel="${id}"]`) || d.querySelector(`input[data-sel="${id}"]`);
    box.checked = true;
    box.dispatchEvent(new w.Event('change', { bubbles: true }));
  });
  const out = { errors: s.errors.slice() };
  const ctx = { ...s, click, top, select, settle };
  for (const [name, fn] of Object.entries(scenarios)) {
    const before = s.calls.length;
    const errsBefore = s.errors.length;
    const obs = {};
    try {
      await fn(ctx, obs);
    } catch (e) {
      obs.threw = String(e && e.stack || e);
    }
    obs.posts = s.calls.slice(before).filter((c) => c.method !== 'GET').map((c) => ({ url: c.url, body: c.body }));
    obs.errors = s.errors.slice(errsBefore);
    d.querySelectorAll('.modal').forEach((m) => (m.closeModal ? m.closeModal() : m.remove()));
    await settle();
    out[name] = obs;
  }
  return out;
}

const [A, B, C] = META.done.channel_ids;
const result = {};
result.done = await run('done', {
  table: async (c, obs) => {
    obs.headers = Array.from(c.d.querySelectorAll('#gd-thead th')).map(text);
    obs.order = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row')).map((tr) => Number(tr.dataset.cid));
    const row = (id) => c.d.querySelector(`#gd-tbody tr[data-cid="${id}"]`);
    obs.stars = Array.from(c.d.querySelectorAll('#gd-tbody .gd-best')).map((el) => Number(el.closest('tr').dataset.cid));
    obs.sub_a = text(row(A).querySelector('.gd-namewrap .gd-sub'));
    obs.source_b = text(row(B).querySelector('td .gd-sub a'));
    // Last checked is the last column; after it come the menu and the phone card's chips cell.
    obs.tested_c = text(row(C).querySelector('td:nth-last-child(3)'));
    obs.legend = text(c.d.getElementById('gd-sum-legend'));
    obs.label = text(c.d.getElementById('gd-sum-lbl-run'));
    obs.plan = text(c.d.getElementById('gd-sum-plan'));
  },
  test_selected: async (c, obs) => {
    const btn = c.d.getElementById('gd-test-selected');
    obs.disabled_before = btn.disabled;
    c.select([C, A]);
    obs.disabled_after = btn.disabled;
    c.click(btn);
    await c.settle();
  },
  remove: async (c, obs) => {
    c.d.querySelectorAll('input[data-sel]:checked, input[data-ssel]:checked').forEach((b) => { b.checked = false; b.dispatchEvent(new c.w.Event('change', { bubbles: true })); });
    c.click(c.d.getElementById('gd-clear-selection'));
    await c.settle();
    const btn = c.d.getElementById('gd-remove-game-selected');
    obs.disabled_before = btn.disabled;
    c.select([B]);
    obs.disabled_after = btn.disabled;
    c.click(btn);
    await c.settle();
    const m = c.top();
    obs.dialog = m ? { title: text(m.querySelector('.modal-head h2')), body: text(m.querySelector('.modal-body')),
      buttons: Array.from(m.querySelectorAll('.modal-foot .btn')).map(text),
      note: text(m.querySelector('.modal-foot-note')) } : null;
    if (m) {
      const reason = m.querySelector('select[data-av="reason"]');
      reason.value = 'wrong_game';
      reason.dispatchEvent(new c.w.Event('change', { bubbles: true }));
      obs.what = text(m.querySelector('[data-av-what]'));
      c.click(Array.from(m.querySelectorAll('.modal-foot .btn')).pop());
      await c.settle();
    }
    obs.toast = text(c.d.getElementById('app-toast'));
    obs.open_after = !!c.top();
  },
  row_menu: async (c, obs) => {
    c.click(c.d.querySelector(`[data-rowmenu="${A}"]`));
    await c.settle();
    obs.items = Array.from(c.d.querySelectorAll('.gd-rowmenu [data-rowact]')).map(text);
    c.d.body.click();
    await c.settle();
  },
});
result.folded = await run('folded', {
  table: async (c, obs) => {
    obs.order = Array.from(c.d.querySelectorAll('#gd-tbody tr.gd-row')).map((tr) => Number(tr.dataset.cid));
    obs.stars = Array.from(c.d.querySelectorAll('#gd-tbody .gd-best')).map((el) => Number(el.closest('tr').dataset.cid));
    obs.legend = text(c.d.getElementById('gd-sum-legend'));
  },
  opened: async (c, obs) => {
    c.click(c.d.querySelector(`#gd-tbody [data-expand="${A}"]`));
    await c.settle();
    const block = c.d.querySelector('.gd-copies');
    obs.lede = text(block && block.querySelector('.gd-copies-lede'));
    obs.lines = block ? Array.from(block.querySelectorAll('.gd-copy:not(.gd-copy-h)')).map((el) => ({
      own: el.dataset.copy ? Number(el.dataset.copy) : null, other: el.dataset.other ? Number(el.dataset.other) : null,
      text: text(el), switches: el.querySelectorAll('input[type="checkbox"]').length })) : null;
  },
});
result.running = await run('running', {
  stop: async (c, obs) => {
    obs.hero = !!c.d.getElementById('gd-hero') && c.d.getElementById('gd-hero').style.display !== 'none';
    c.click(c.d.querySelector('#gd-inline-actions [data-act="stop"]'));
    await c.settle();
  },
});
process.stdout.write(JSON.stringify(result));
process.exit(0);
