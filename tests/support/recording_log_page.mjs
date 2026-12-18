/* Drives the REAL recording page's Segments and Event log tabs in jsdom and prints what it
   observed as JSON. Called by tests/test_recording_detail_page_conformance.py, which owns every
   assertion - this file only reports.

   What is real: the markup the Flask route rendered and the shipped util.js and sort-menu.js,
   inlined where their <script src> tags sit. Faked: fetch (the page's own address answers with
   the same page, so a swap puts back the server's render), EventSource and matchMedia.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');

// duplicated from tests/support/recording_story_page.mjs - each harness is run standalone by its
// own test module, and a shared import would couple two fixtures' lifetimes.
const inlineScripts = (html) => html.replace(
  /<script src="[^"]*\/static\/js\/([\w.-]+\.js)[^"]*"><\/script>/g,
  (tag, name) => {
    const path = `${REPO}/static/js/${name}`;
    return fs.existsSync(path) ? `<script>${fs.readFileSync(path, 'utf8')}</script>` : '';
  });

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(inlineScripts(PAGE), {
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  url: 'http://localhost:5000/recordings/1?tab=log',
  virtualConsole: vc,
  beforeParse(w) {
    w.fetch = () => Promise.resolve({
      ok: true, status: 200, headers: { get: () => null },
      json: () => Promise.resolve({}), text: () => Promise.resolve(PAGE),
    });
    w.EventSource = class { constructor(u) { this.url = u; } close() {} };
    w.matchMedia = () => ({
      media: '', matches: false, onchange: null,
      addEventListener() {}, removeEventListener() {},
      addListener() {}, removeListener() {}, dispatchEvent() { return false; },
    });
    w.scrollTo = () => {};
  },
});
const w = dom.window;
const d = w.document;
const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
const type = (el, v) => { el.value = v; el.dispatchEvent(new w.Event('input', { bubbles: true })); };
const shown = () => Array.from(d.querySelectorAll('#evlog > li')).filter((li) => !li.hidden).map((li) => Number(li.dataset.evId));
const foot = () => {
  const more = d.getElementById('ev-more');
  return { hidden: more.parentElement.hidden, text: more.textContent };
};
const segOrder = () => Array.from(d.querySelectorAll('#seg-table tbody > tr')).map((tr) => Number(tr.dataset.n));
const heads = () => Array.from(d.querySelectorAll('#seg-table th[data-sort]'))
  .filter((th) => th.classList.contains('sorted')).map((th) => [th.dataset.sort, th.getAttribute('aria-sort')]);

const out = {};
out.start = { shown: shown(), foot: foot(), order: d.getElementById('ev-order').textContent.trim() };
click(d.getElementById('ev-more'));
out.more = { shown: shown(), foot: foot() };
click(d.getElementById('ev-order'));
out.oldest = { shown: shown(), order: d.getElementById('ev-order').textContent.trim() };
click(d.getElementById('ev-order'));
type(d.getElementById('ev-q'), 'needle');
out.search = { shown: shown(), none: d.getElementById('ev-none').hidden, foot: foot() };
type(d.getElementById('ev-q'), 'nothing-says-this');
out.nothing = { shown: shown(), none: d.getElementById('ev-none').hidden };

// The 15s refresh swaps the log for the server's copy while someone is typing in its search.
const box = d.getElementById('ev-q');
type(box, 'needle');
box.focus();
await w.swapFromServer(['#panel-eventlog', '#panel-segments-slot']);
w.__applyEvList();
w.__applySegSort();
const fresh = d.getElementById('ev-q');
out.swapped = { replaced: fresh !== box, value: fresh.value, focused: d.activeElement === fresh,
  shown: shown() };

out.segs = { start: segOrder(), heads: heads() };
click(d.querySelector('#seg-table th[data-sort="size"]'));
out.segs.size = { order: segOrder(), heads: heads(), btn: d.getElementById('seg-sort-btn').textContent.trim() };
click(d.querySelector('#seg-table th[data-sort="size"]'));
out.segs.sizeUp = { order: segOrder(), heads: heads() };
await w.swapFromServer(['#panel-segments-slot']);
w.__applySegSort();
out.segs.afterSwap = { order: segOrder(), heads: heads() };
click(d.querySelector('#seg-sort-menu [data-sort-key="n"]'));
out.segs.byMenu = { order: segOrder(), heads: heads() };

out.errors = errors;
process.stdout.write(JSON.stringify(out));
process.exit(0);
