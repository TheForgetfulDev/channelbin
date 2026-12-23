/* Drives a lineup's page and a category's page in jsdom and prints what it observed as JSON.
   Called by tests/test_lineup_pages_js.py, which owns every assertion - this file only
   reports. Same shape as tests/support/jobs_page.mjs.

   Real: both pages and the find answer are what the Flask app rendered, and util.js,
   column-picker.js and provider-lineups.js are the shipped files. Faked: the network (a
   write answers success, the find route answers what the fixture holds).

   argv: <fixture dir> <repo root>. The fixture dir holds lineup.html, category.html and
   find.json. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const read = (f) => fs.readFileSync(`${DIR}/${f}`, 'utf8');
const PAGES = { lineup: read('lineup.html'), category: read('category.html') };
const FIND = JSON.parse(read('find.json'));
const JS = ['util.js', 'column-picker.js', 'provider-lineups.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

function boot(page, { phone = false } = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const sent = [];
  const fetchStub = (target, opts = {}) => {
    const url = new URL(String(target), 'http://localhost:5000/');
    const method = (opts.method || 'GET').toUpperCase();
    sent.push({ method, path: url.pathname, search: url.search, body: opts.body || null });
    if (method === 'GET' && !url.pathname.startsWith('/api/')) {
      return Promise.resolve({ ok: true, status: 200, headers: { get: () => 'text/html' },
        text: () => Promise.resolve(PAGES[page]), json: () => Promise.reject(new Error('not json')) });
    }
    const payload = url.pathname.endsWith('/find') ? FIND : { success: true, message: 'Saved.' };
    return Promise.resolve({ ok: true, status: 200, headers: { get: () => 'application/json' },
      json: () => Promise.resolve(payload), text: () => Promise.resolve(JSON.stringify(payload)) });
  };
  const dom = new JSDOM(PAGES[page], {
    runScripts: 'dangerously', pretendToBeVisual: true, virtualConsole: vc,
    url: 'http://localhost:5000/accounts/lineups/1',
    beforeParse(w) {
      w.fetch = fetchStub;
      w.matchMedia = (query) => ({ media: query, matches: phone && /max-width/.test(query), onchange: null,
        addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
        dispatchEvent() { return false; } });
    },
  });
  const { window } = dom;
  window.scrollTo = () => {};
  fakeLayout(window);
  JS.forEach((src) => window.eval(src));
  const { document } = window;
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));
  return {
    window, document, errors, sent, $, $$,
    settle: (ms = 60) => new Promise((r) => setTimeout(r, ms)),
    click: (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true })),
    type: (el, v) => { el.value = v; el.dispatchEvent(new window.Event('input', { bubbles: true })); },
    change: (el, v) => { el.value = v; el.dispatchEvent(new window.Event('change', { bubbles: true })); },
  };
}

const out = {};
const record = async (name, page, fn, opts = {}) => {
  let c = null;
  try {
    c = boot(page, opts);
    out[name] = await fn(c);
    out[name].errors = c.errors;
  } catch (e) {
    out[name] = { error: `${e.message}\n${e.stack}` };
  } finally {
    if (c) c.window.close();
  }
};

/* ── A category's channels, a page at a time ───────────────────────────── */
await record('category', 'category', async (c) => {
  await c.settle();
  const rows = () => c.$$('#lu-chbody tr.lu-ch');
  const places = () => rows().map((tr) => tr.querySelector('.pc-lead').textContent.trim());
  const label = () => (c.$('#lu-pager .gd-pg-lbl') || { textContent: '' }).textContent.trim();
  const chips = () => c.$$('#lu-chips [data-lu-ch-chip]').map((b) => [b.dataset.luChChip, b.querySelector('.chip-n').textContent]);
  const o = { start: { rows: rows().length, label: label(), first: places()[0], count: c.$('#lu-chcount').textContent,
    heads: c.$$('#lu-chhead th').map((th) => th.textContent), chips: chips() } };
  c.click(c.$('#lu-pager [data-lu-pg="next"]'));
  o.next = { rows: rows().length, label: label(), first: places()[0], count: c.$('#lu-chcount').textContent };
  c.change(c.$('#lu-pager [data-lu-pg-size]'), 'all');
  o.all = { rows: rows().length, label: label(), count: c.$('#lu-chcount').textContent };
  c.click(c.$('#lu-chips [data-lu-ch-chip="hidden"]'));
  o.hidden = { rows: rows().length, off: rows().filter((tr) => tr.classList.contains('lu-off')).length };
  c.click(c.$('#lu-chips [data-lu-ch-chip="dividers"]'));
  o.dividers = { rows: c.$$('#lu-chbody tr[data-state="no_id"]').length, menus: c.$$('#lu-chbody [data-menu]').length };
  c.click(c.$('#lu-chips [data-lu-ch-chip="all"]'));
  c.type(c.$('#lu-q'), 'Elsewhere 3');
  o.search = { names: rows().map((tr) => tr.querySelector('.row-name').firstChild.textContent.trim()), page: label() };
  c.type(c.$('#lu-q'), '');
  // Tags: off until its box under Columns is ticked.
  const names = () => rows().map((tr) => tr.querySelector('.row-name').firstChild.textContent.trim());
  const tagBox = () => c.$$('#lu-col-menu .col-item').find((el) => el.dataset.key === 'tags').querySelector('input');
  const tick = (on) => { const b = tagBox(); b.checked = on; b.dispatchEvent(new b.ownerDocument.defaultView.Event('change', { bubbles: true })); };
  const t = { offered: c.$$('#lu-col-menu .col-item').map((el) => el.textContent.trim()),
    cells_before: c.$$('#lu-chbody td[data-col="tags"]').length };
  tick(true);
  const cell = (i) => rows()[i].querySelector('td[data-col="tags"]');
  t.heads = c.$$('#lu-chhead th').map((th) => th.textContent);
  t.row3 = [...cell(3).querySelectorAll('.lu-tag')].map((el) => el.textContent);
  t.row4 = [...cell(4).querySelectorAll('.lu-tag')].map((el) => el.textContent);
  t.row0 = cell(0).textContent;
  t.fact3 = rows()[3].querySelectorAll('.pc-main .pc-only .lu-tag').length;
  t.fact0 = rows()[0].querySelectorAll('.pc-main .pc-only .lu-tag').length;
  t.markup = rows()[3].querySelectorAll('.lu-tag i').length;
  c.type(c.$('#lu-q'), 'EPL-7');
  t.by_value = names();
  c.type(c.$('#lu-q'), 'dsx-provider-title');
  t.by_key = names();
  c.type(c.$('#lu-q'), '');
  tick(false);
  o.tags = t;
  const first = rows()[0];
  c.click(first.querySelector('[data-act="lu-hide"][data-value="true"]'));
  await c.settle();
  const post = c.sent.find((s) => s.method === 'POST' && s.path.endsWith('/hidden'));
  o.hide = post ? { path: post.path, body: JSON.parse(post.body), entry: first.dataset.entryId } : null;
  o.swapped = c.sent.filter((s) => s.method === 'GET' && !s.path.startsWith('/api/')).length;
  o.after = { rows: rows().length, columns: c.$$('#lu-col-menu .col-item').length };
  return o;
});

/* ── A category's channel menu on a phone: the bottom sheet ──────────────── */
await record('category_phone', 'category', async (c) => {
  await c.settle();
  const tr = c.$('#lu-chbody tr.lu-ch');
  c.click(tr.querySelector('td.pc-menu [data-menu]'));
  await c.settle();
  const sheet = c.$('.acct-sheet');
  const o = { sheet: Boolean(sheet), dropdownOpen: Boolean(c.$('.menu.open')),
    acts: sheet ? c.$$('.acct-sheet .sheet-act').map((b) => b.textContent.trim()) : [] };
  const hide = sheet && Array.from(sheet.querySelectorAll('button.sheet-act')).find((b) => b.textContent.includes('Always hide'));
  if (hide) c.click(hide);
  await c.settle();
  const post = c.sent.find((s) => s.method === 'POST');
  o.hide = post ? { path: post.path, body: JSON.parse(post.body), entry: tr.dataset.entryId } : null;
  return o;
}, { phone: true });

/* ── A lineup's page: its tabs, its settings and the category search ──────── */
await record('lineup', 'lineup', async (c) => {
  await c.settle();
  const o = { settings: c.$$('#lu-settings [data-lu-set]').map((el) => el.dataset.luSet),
    url: (c.$('#lu-settings [data-lu-set="url"]') || {}).value };
  c.type(c.$('#lu-catq'), 'Channel');
  await c.settle(400);
  const find = c.sent.find((s) => s.path.endsWith('/find'));
  o.find = find ? `${find.path}${find.search}` : null;
  o.shownCats = c.$$('.lu-catrow').filter((r) => !r.hidden).map((r) => r.dataset.cat);
  o.hits = c.$$('.lu-catrow .oa-hits').filter((h) => !h.hidden).map((h) => h.querySelectorAll('tbody tr').length);
  c.click(c.$('[data-lu-act-chip="hiding"]'));
  o.activity = c.$$('#lu-act-list > li').filter((li) => !li.hidden).map((li) => li.dataset.group);
  c.$('#lu-settings [data-lu-set="refresh_interval_hours"]').value = '12';
  c.$('#lu-settings [data-lu-set="refresh_interval_hours"]').dispatchEvent(new c.window.Event('change', { bubbles: true }));
  await c.settle();
  const post = c.sent.find((s) => s.method === 'POST');
  o.saved = post ? { path: post.path, body: JSON.parse(post.body) } : null;
  return o;
});

process.stdout.write(JSON.stringify(out));
