/* argv: <fixture dir> <repo root> [menu]. With `menu` it drives the quick chips and each
   row's Put on / Take off the IPTV output and Delete, and reports what each asked and sent.

   Presses Test on each row of the REAL Channel collections list (static/js/channel-collections.js
   with util.js, filter-bar.js and sort-menu.js over the markup the app rendered) in jsdom and prints
   what was asked and sent as JSON. Called by tests/test_channel_collections_page_conformance.py,
   which owns every assertion. Faked: fetch (every request recorded) and layout. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO, MODE] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const wait = (ms = 40) => new Promise((r) => setTimeout(r, ms));
const out = { errors: [], tests: {} };
const vc = new VirtualConsole();
// A page that reloads or leaves after an action is a navigation jsdom does not implement.
vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) out.errors.push(e.message); });
const w = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
  url: 'http://localhost:5000/channel-collections', virtualConsole: vc }).window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
w.matchMedia = () => ({ matches: false, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
let sent = [];
const calls = [];
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  if (method !== 'GET') calls.push({ url: String(url), method, body: JSON.parse(opts.body || '{}') });
  if (method === 'POST') sent.push(JSON.parse(opts.body));
  return Promise.resolve({ ok: true, status: 200, statusText: 'x',
    json: () => Promise.resolve({ success: true }), text: () => Promise.resolve(HTML) });
};
['util.js', 'filter-bar.js', 'sort-menu.js', 'channel-collections.js']
  .forEach((f) => w.eval(fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8')));
const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(); };
if (MODE === 'menu') {
  delete out.tests;
  const shown = () => Array.from(d.querySelectorAll('#coll-list > .band-row')).filter((r) => !r.hidden).map((r) => r.dataset.label);
  out.quick = {};
  for (const key of ['out', 'search', 'all']) {
    await click(d.querySelector(`#coll-quick [data-quick="${key}"]`));
    out.quick[key] = { rows: shown(), count: d.getElementById('coll-count').textContent.trim(),
      pressed: Array.from(d.querySelectorAll('#coll-quick [data-quick]')).filter((c) => c.getAttribute('aria-pressed') === 'true').map((c) => c.dataset.quick) };
  }
  out.acts = {};
  const ask = async (row, act, confirm) => {
    const before = calls.length;
    await click(row.querySelector(`[data-act="${act}"]`));
    const modal = Array.from(d.querySelectorAll('.modal')).pop();
    const seen = { title: modal.querySelector('.modal-head h2').textContent.trim(),
      text: modal.querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
      before_answer: calls.length - before };
    await click(Array.from(modal.querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === confirm));
    seen.sent = calls.slice(before).map((c) => ({ ...c, url: c.url.replace(/\/\d+/, '/ID') }));
    return seen;
  };
  for (const row of Array.from(d.querySelectorAll('.band-row[data-coll]'))) {
    const on = row.dataset.out === '1';
    out.acts[row.dataset.label] = {
      offered: Array.from(row.querySelectorAll('.menu [data-act]')).map((b) => b.dataset.act).filter((a) => a.endsWith('-output')),
      output: on ? await ask(row, 'off-output', 'Take it off') : await ask(row, 'on-output', 'Put it on'),
      delete: await ask(row, 'delete', 'Delete'),
    };
  }
  console.log(JSON.stringify(out));
  process.exit(0);
}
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
