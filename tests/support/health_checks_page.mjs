/* Drives the REAL Health checks page (static/js/health-checks.js with util.js, filter-bar.js and
   sort-menu.js over the markup the app rendered) in jsdom and prints what it observed as JSON.
   Called by tests/test_health_checks_page_conformance.py, which owns every assertion. Faked:
   fetch (every request recorded; a GET of the page answers the same render) and layout. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const wait = (ms = 40) => new Promise((r) => setTimeout(r, ms));
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { errors.push(e.message); });
const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
  url: 'http://localhost:5000/channels/health-checks', virtualConsole: vc });
const w = dom.window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
w.matchMedia = () => ({ matches: false, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
const requests = [];
w.fetch = (url, opts = {}) => {
  requests.push({ method: (opts.method || 'GET').toUpperCase(), path: String(url).replace('http://localhost:5000', ''),
    body: opts.body ? JSON.parse(opts.body) : null });
  return Promise.resolve({ ok: true, status: 200, statusText: 'x',
    json: () => Promise.resolve({ success: true }), text: () => Promise.resolve(HTML) });
};
['util.js', 'filter-bar.js', 'sort-menu.js', 'health-checks.js']
  .forEach((f) => w.eval(fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8')));

const names = () => Array.from(d.querySelectorAll('#hc-lists .band-row')).filter((r) => !r.hidden && !r.parentElement.hidden)
  .map((r) => r.dataset.label);
const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(); };
const find = (q) => { const box = d.getElementById('hc-q'); box.value = q; box.dispatchEvent(new w.Event('input', { bubbles: true })); };
const tile = (k) => d.querySelector(`#hc-stats .mtile[data-dim="${k}"]`);
const pick = async (k, v, op) => {
  await click(d.querySelector('#hc-chips .chip-add'));
  await click(d.querySelector(`#hc-filter-menu [data-fdim="${k}"]`));
  await click(d.querySelector(`#hc-filter-menu [data-fval="${v}"][data-fop="${op}"]`));
};
const sortBy = async (k) => { await click(d.querySelector(`#hc-sort-menu [data-sort-key="${k}"]`)); };
const gets = () => requests.filter((r) => r.method === 'GET').length;

const out = { errors };
out.all = names();
find('film');
out.found = { names: names(), count: d.getElementById('hc-count').textContent,
  sections: Array.from(d.querySelectorAll('#hc-lists [data-section]')).filter((s) => !s.hidden).map((s) => s.dataset.section) };
find('');
await click(tile('result'));
out.failed_tile = { names: names(),
  chips: Array.from(d.querySelectorAll('#hc-chips .fb-chip-edit')).map((c) => c.textContent.replace(/\s+/g, ' ').trim()) };
await click(tile('result'));
out.failed_tile_again = names();
await click(tile('sched'));
out.scheduled_tile = names();
await click(tile('sched'));
await pick('kind', 'group', 'not');
out.is_not = names();
find('zzz');
out.nothing = { names: names(), empty: !d.getElementById('hc-none').hidden };
await click(d.getElementById('hc-clear'));
out.cleared = names();
await sortBy('name');
out.by_name_reversed = names();
await sortBy('next');
out.by_next = names();

await pick('kind', 'group', 'is');
await click(d.getElementById('hc-saved-chip'));
const nameBox = d.querySelector('#hc-saved-menu input');
nameBox.value = 'Mine';
nameBox.dispatchEvent(new w.Event('input', { bubbles: true }));
nameBox.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
await wait();
const pref = requests.filter((r) => r.method === 'POST' && r.path.includes('/api/user-prefs/')).pop();
out.saved = pref ? pref.body.value : null;
w.closeMenus();

const sig = d.getElementById('hc-lists').dataset.hcSig;
let n = gets();
w.__applyHealthCheck({ sig });
await wait();
out.refreshes = [gets() - n];
n = gets();
w.__applyHealthCheck({ sig: 'another' });
await wait();
out.refreshes.push(gets() - n);
out.after_refresh = names();

n = requests.length;
await click(Array.from(d.querySelectorAll('.band-row')).find((r) => r.dataset.label === 'NBC').querySelector('[data-act="test"]'));
const modal = d.querySelector('.modal');
out.asked = modal ? modal.querySelector('.modal-head').textContent.trim() : null;
if (modal) await click(Array.from(modal.querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === 'Run and keep it'));
out.started = requests.slice(n).filter((r) => r.method === 'POST').map(({ path, body }) => ({ path, body }));
console.log(JSON.stringify(out));
process.exit(0);
