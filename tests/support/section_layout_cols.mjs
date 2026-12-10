/* Drives util.js::initSectionLayout() with two columns (design/standard.md 4.4, dev/changelog/1971)
   in jsdom and prints what it observed as JSON. Called by tests/test_section_layout_cols_js.py,
   which owns every assertion - this file only reports.

   A page of the Sports league page's shape: a top card, two in the main column, two in the side
   one. The stored desktop layout has one card moved across and one column it cannot have. Faked:
   fetch, which records each save. argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');

const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
<div class="lg-cols" id="layout">
  <div id="stats" data-section="stats"></div>
  <div data-layout-col="main"><section id="games" data-section="games"></section><section id="notes" data-section="notes"></section></div>
  <div data-layout-col="side"><section id="setsum" data-section="setsum"></section><section id="about" data-section="about"></section></div>
</div></body></html>`;

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
const dom = new JSDOM(PAGE, { runScripts: 'outside-only', pretendToBeVisual: true,
                              url: 'http://localhost:5000/sports/1', virtualConsole: vc });
const w = dom.window;
const d = w.document;
const saves = [];
w.fetch = (url, opts = {}) => {
  saves.push({ url: String(url).replace('http://localhost:5000', ''), body: opts.body ? JSON.parse(opts.body) : null });
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ success: true }) });
};
w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
w.eval(UTIL);
const wait = (ms = 10) => new Promise((r) => setTimeout(r, ms));
const colOf = (id) => {
  const host = d.getElementById(id).parentElement;
  return host.dataset.layoutCol || host.id;
};
const where = () => Object.fromEntries(['stats', 'games', 'notes', 'setsum', 'about'].map((id) => [id, colOf(id)]));
const click = async (sel) => {
  const el = d.querySelector(sel);
  if (!el) return false;
  el.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await wait();
  return true;
};

w.eval(`window.LAYOUT = initSectionLayout({
  config: { sections: ['stats', 'games', 'notes', 'setsum', 'about'],
            sectionCols: { stats: 'top', games: 'main', notes: 'main', setsum: 'side', about: 'side' },
            sectionPref: { order: ['stats', 'games', 'notes', 'setsum', 'about'], hidden: [],
                           cols: { about: 'main', stats: 'side', games: 'nowhere' } },
            sectionPrefPhone: null },
  saveUrl: '/api/user-prefs/sports_league_layout', names: {}, perDevice: true,
  barBefore: document.getElementById('layout'),
});`);

const out = { errors };
out.start = where();
w.LAYOUT.open();
const tools = (id) => Array.from(d.querySelectorAll(`#${id} > .sec-tools button`)).map((b) => ({
  act: Object.keys(b.dataset).find((k) => k.startsWith('sec')), disabled: b.disabled }));
out.tools = { stats: tools('stats'), games: tools('games'), about: tools('about'), setsum: tools('setsum') };
out.bar_words = d.querySelector('.customize-bar').textContent.replace(/\s+/g, ' ');
// setsum is the side column's only card once `about` has moved, so up and down have nowhere to go.
out.moved = await click('#games [data-secacross]');
out.after_move = where();
out.saved_after_move = saves.at(-1);
out.back = await click('#games [data-secacross]');
out.after_back = where();
out.saved_after_back = saves.at(-1);
await click('[data-custreset]');
out.after_reset = where();
out.saved_after_reset = saves.at(-1);
console.log(JSON.stringify(out));
process.exit(0);
