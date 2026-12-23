/* Presses Test on each row of the REAL Channel collections list (static/js/channel-collections.js
   with util.js, filter-bar.js and sort-menu.js over the markup the app rendered) in jsdom and prints
   what was asked and sent as JSON. Called by tests/test_channel_collections_page_conformance.py,
   which owns every assertion. Faked: fetch (every request recorded) and layout. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const wait = (ms = 40) => new Promise((r) => setTimeout(r, ms));
const out = { errors: [], tests: {} };
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { out.errors.push(e.message); });
const w = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
  url: 'http://localhost:5000/channel-collections', virtualConsole: vc }).window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
w.matchMedia = () => ({ matches: false, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
let sent = [];
w.fetch = (url, opts = {}) => {
  if ((opts.method || 'GET').toUpperCase() === 'POST') sent.push(JSON.parse(opts.body));
  return Promise.resolve({ ok: true, status: 200, statusText: 'x',
    json: () => Promise.resolve({ success: true }), text: () => Promise.resolve(HTML) });
};
['util.js', 'filter-bar.js', 'sort-menu.js', 'channel-collections.js']
  .forEach((f) => w.eval(fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8')));
const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(); };
for (const row of Array.from(d.querySelectorAll('.band-row[data-coll]'))) {
  sent = [];
  await click(row.querySelector('[data-act="test"]'));
  const before = sent.slice();
  const keep = Array.from(d.querySelectorAll('.modal .modal-foot .btn')).find((b) => b.textContent.trim() === 'Run and keep it');
  if (keep) await click(keep);
  out.tests[row.dataset.label] = { asked: Boolean(keep), before, sent: sent.slice() };
}
console.log(JSON.stringify(out));
process.exit(0);
