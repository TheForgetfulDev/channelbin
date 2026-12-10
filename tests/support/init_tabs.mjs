/* Drives util.js::initTabs() in jsdom and prints what it observed as JSON. Called by
   tests/test_init_tabs_js.py, which owns every assertion - this file only reports.

   jsdom computes no layout, so the strip's widths and each tab's box are given by hand: a
   300px strip holding five 100px tabs, the chosen one the fourth. That is enough to watch the
   fades and the scroll the helper decides on; how it looks is browser work.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');

const tabs = (active) => ['a', 'b', 'c', 'd', 'e'].map((id) =>
  `<button class="tab${id === active ? ' active' : ''}" data-tab="${id}">${id}</button>`).join('');
const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
  <nav class="tabs" id="plain">${tabs('d')}</nav>
  <nav class="tabs" id="addr">${tabs('a')}</nav>
</body></html>`;

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(PAGE, {
  runScripts: 'dangerously', pretendToBeVisual: true,
  url: 'http://localhost:5000/page?x=1', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;

// The layout jsdom lacks: each strip 300px wide over 500px of tabs.
for (const strip of d.querySelectorAll('.tabs')) {
  Object.defineProperty(strip, 'clientWidth', { value: 300 });
  Object.defineProperty(strip, 'scrollWidth', { value: 500 });
  let left = 0;
  Object.defineProperty(strip, 'scrollLeft', { get: () => left, set: (v) => { left = Math.max(0, Math.min(200, v)); } });
  strip.getBoundingClientRect = () => ({ left: 0, right: 300 });
  Array.from(strip.children).forEach((tab, i) => {
    tab.getBoundingClientRect = () => ({ left: i * 100 - left, right: (i + 1) * 100 - left });
  });
}
w.eval(UTIL);
d.dispatchEvent(new w.Event('DOMContentLoaded'));
const raf = () => new Promise((r) => w.requestAnimationFrame(() => r()));

const plain = d.getElementById('plain');
const addr = d.getElementById('addr');
const state = (s) => ({
  scrollLeft: s.scrollLeft, fadeL: s.classList.contains('fade-l'), fadeR: s.classList.contains('fade-r'),
  active: Array.from(s.querySelectorAll('.tab.active')).map((t) => t.dataset.tab),
});

const out = { errors };
// On open: the chosen fourth tab (300-400px) is past the 300px strip, so it scrolls into view.
out.plainOpen = state(plain);
// A click on a tab the page itself marks active: the strip does not jump back to its start.
plain.querySelector('[data-tab="d"]').classList.remove('active');
plain.querySelector('[data-tab="c"]').classList.add('active');
plain.querySelector('[data-tab="c"]').click();
await raf();
out.plainAfterClick = state(plain);
out.plainChoseNothing = plain.tabsSelect === undefined;

// The address-keeping form.
const picked = [];
w.initTabs(addr, { param: 'tab', onSelect: (id, o) => picked.push([id, o.fromHistory]) });
w.initTabs(addr, { param: 'tab', onSelect: (id, o) => picked.push([id, o.fromHistory]) });
addr.querySelector('[data-tab="e"]').click();
await raf();
out.addrAfterE = { ...state(addr), search: w.location.search, length: w.history.length };
addr.querySelector('[data-tab="b"]').click();
await raf();
out.addrAfterB = { ...state(addr), search: w.location.search, length: w.history.length };
w.history.back();
await new Promise((r) => setTimeout(r, 50));
out.addrAfterBack = { ...state(addr), search: w.location.search };
out.picked = picked;
out.ariaSelected = Array.from(addr.querySelectorAll('.tab')).map((t) => t.getAttribute('aria-selected'));

process.stdout.write(JSON.stringify(out));
