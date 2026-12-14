/* Drives the Sports page's Kept off tab (static/js/sports.js and filter-bar.js over the markup the
   app rendered) in jsdom and prints what it observed as JSON. Called by
   tests/test_sports_page_js.py's KeptOffTabTests, which owns every assertion - this file only
   reports. Faked: fetch (records every request, answers success), setInterval and layout. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/list.html`, 'utf8');
const JS = ['util.js', 'sort-menu.js', 'filter-bar.js', 'sports.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { if (!/navigation|reload/i.test(e.message)) errors.push(e.message); });
const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                              url: 'http://localhost:5000/sports?tab=kept', virtualConsole: vc });
const w = dom.window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
w.setInterval = () => 0;
const requests = [];
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = String(url).replace('http://localhost:5000', '');
  requests.push({ method, path, body: opts.body ? JSON.parse(opts.body) : null });
  const payload = path === '/api/channel-avoids/take-back' ? { success: true, message: 'Set back.' } : { success: true };
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload), text: () => Promise.resolve(HTML) });
};
w.eval(JS[0]);
const config = HTML.match(/window\.SPORTS_ALL = \{[\s\S]*?\n\};/);
if (config) w.eval(config[0]);
w.eval(JS[1]);
w.eval(JS[2]);
// Count the filter bars built, so a swap that leaves the card in place is seen not to build a
// second one over it.
w.eval('window.BARS = 0; const madeBar = createFilterBar; createFilterBar = (o) => { BARS += 1; return madeBar(o); };');
w.eval(JS[3]);

const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(); };
const shown = () => Array.from(d.querySelectorAll('#kept-table tbody tr')).filter((r) => !r.hidden)
  .map((r) => r.dataset.kind);
const out = { errors };

out.panel_shown = !d.querySelector('[data-tab-panel="kept"]').hidden;
out.rows = shown();
// + Filter, then Why: only the reasons the rows have, in the card's order.
await click(d.getElementById('kept-filter-add'));
await click(d.querySelector('#kept-fmenu [data-fdim="reason"]'));
out.reason_values = Array.from(d.querySelectorAll('#kept-fmenu .fb-val .fb-lbl')).map((e) => e.textContent);
await click(d.querySelector('#kept-fmenu .fb-val[data-fval="picture"]'));
out.after_reason = shown();
out.chip = (d.querySelector('#kept-chips .active-filter') || {}).textContent || '';
w.eval('closeMenus()');
out.bars_at_load = w.BARS;
// A games link swaps the events' cards only: the Kept off card and its bar stay.
const games = d.querySelector('a[data-games-link]');
out.games_link = Boolean(games);
if (games) await click(games);
await wait(60);
out.bars_after_events_swap = w.BARS;
out.after_events_swap = shown();

// Undo on the -100 row posts its rows to take-back, then the page swaps the card again from the
// server, and the filter that was on stays on over the fresh rows.
const before = requests.length;
const lastRow = d.querySelector('#kept-table tr[data-kind="last"]');
await click(lastRow.querySelector('[data-act="kept-undo"]'));
await wait(60);
out.take_back = requests.slice(before).filter((r) => r.method === 'POST');
out.refetched = requests.slice(before).some((r) => r.method === 'GET' && r.path.startsWith('/sports'));
out.after_swap = shown();
out.chip_after_swap = (d.querySelector('#kept-chips .active-filter') || {}).textContent || '';
out.bars_after_card_swap = w.BARS;
// Undo on an answer that reaches past one game asks first; Undo there posts its own route.
const wide = d.querySelector('#kept-table tr[data-kind="avoid"][data-wide="1"]');
const before2 = requests.length;
await click(wide.querySelector('[data-act="kept-undo"]'));
// The confirm is the newest dialog on the page (the page also holds the record dialog).
const heads = d.querySelectorAll('.modal-head');
out.confirm_title = heads.length ? heads[heads.length - 1].textContent.trim() : '';
out.posted_before_confirm = requests.slice(before2).filter((r) => r.method === 'POST').length;
const ok = Array.from(d.querySelectorAll('.modal-foot .btn')).reverse().find((b) => b.textContent.trim() === 'Undo');
if (ok) await click(ok);
await wait(30);
out.undo = requests.slice(before2).filter((r) => r.method === 'POST').map((r) => r.path);
process.stdout.write(JSON.stringify(out));
