/* Drives static/js/sort-menu.js::createSortMenu() and util.js::logoTile() in jsdom and prints
   what it observed as JSON. Called by tests/test_sort_menu_js.py, which owns every assertion -
   this file only reports.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');
const SORT = fs.readFileSync(`${REPO}/static/js/sort-menu.js`, 'utf8');

const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
  <div class="menu-wrap"><button id="btn" data-menu>Sort</button><div class="menu" id="menu"></div></div>
  <div id="tiles"></div>
</body></html>`;

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(PAGE, {
  runScripts: 'dangerously', pretendToBeVisual: true,
  url: 'http://localhost:5000/page', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;
const run = (code) => { const s = d.createElement('script'); s.textContent = code; d.body.appendChild(s); };
run(UTIL);
run(SORT);

const changes = [];
w.__changes = changes;
run(`window.__sorter = createSortMenu({
  btnEl: document.getElementById('btn'), menuEl: document.getElementById('menu'),
  keys: [
    { k: 'date', label: 'Date', start: -1, up: 'oldest first', down: 'newest first' },
    { k: 'name', label: 'Name', start: 1, up: 'A to Z', down: 'Z to A' },
  ],
  state: { k: 'date', dir: -1 },
  onChange: (s) => window.__changes.push(s),
});`);
const s = w.__sorter;
const btnText = () => d.getElementById('btn').textContent.replace(/\s+/g, ' ').trim();
const btnIcon = () => d.getElementById('btn').querySelector('[data-icon]').dataset.icon;
const menuState = () => Array.from(d.querySelectorAll('#menu [data-sort-key]')).map((b) => ({
  k: b.dataset.sortKey, on: b.classList.contains('on'), checked: b.getAttribute('aria-checked'),
  dir: (b.querySelector('.sort-dir') || { textContent: '' }).textContent,
}));
const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));

const out = { errors };
out.atStart = { words: s.words(), btn: btnText(), icon: btnIcon(), menu: menuState(),
                note: d.querySelector('#menu .pop-note').textContent };
click(d.querySelector('#menu [data-sort-key="name"]'));
out.afterName = { state: s.get(), btn: btnText(), icon: btnIcon(), menu: menuState() };
click(d.querySelector('#menu [data-sort-key="name"]'));
out.afterNameAgain = { state: s.get(), btn: btnText(), icon: btnIcon() };
s.set('date');
out.afterSetDate = { state: s.get(), btn: btnText() };
out.changes = changes;

/* Manual: a key with no direction, and a list that asks before leaving it. A button and menu of
   its own, so the first sorter's listener hears none of it. */
d.getElementById('tiles').insertAdjacentHTML('beforebegin',
  '<div class="menu-wrap"><button id="btn2" data-menu>Sort</button><div class="menu" id="menu2"></div></div>');
w.__asked = [];
w.__answer = false;
w.__manualChanges = [];
run(`window.__manual = createSortMenu({
  btnEl: document.getElementById('btn2'), menuEl: document.getElementById('menu2'),
  keys: [{ k: 'manual', label: 'Manual', fixed: true },
         { k: 'name', label: 'Name', start: 1, up: 'A to Z', down: 'Z to A' }],
  state: { k: 'manual', dir: 1 },
  beforeChange: (next, was) => { window.__asked.push([next, was]); return Promise.resolve(window.__answer); },
  onChange: (st) => window.__manualChanges.push(st),
});`);
const m = w.__manual;
const settle = () => new Promise((r) => setTimeout(r, 5));
const btn2 = () => d.getElementById('btn2').textContent.replace(/\s+/g, ' ').trim();
out.manual = { btn: btn2(), icon: d.getElementById('btn2').querySelector('[data-icon]').dataset.icon,
               dirs: Array.from(d.querySelectorAll('#menu2 [data-sort-key]')).map((b) => (b.querySelector('.sort-dir') || { textContent: '' }).textContent),
               note: !!d.querySelector('#menu2 .pop-note') };
m.set('manual');
await settle();
out.manualAgain = { asked: w.__asked.length, changes: w.__manualChanges.length };
click(d.querySelector('#menu2 [data-sort-key="name"]'));
await settle();
out.refused = { state: m.get(), btn: btn2(), asked: JSON.parse(JSON.stringify(w.__asked)) };
w.__answer = true;
click(d.querySelector('#menu2 [data-sort-key="name"]'));
await settle();
out.agreed = { state: m.get(), btn: btn2(), changes: w.__manualChanges };

run(`document.getElementById('tiles').innerHTML =
  logoTile('/api/channels/1/logo?v=1', 'FOX') + logoTile('', 'NBC', 'xs') + logoTile(null, '<b>');`);
const tiles = Array.from(d.querySelectorAll('#tiles .logo-tile'));
out.tiles = tiles.map((t) => ({ cls: t.className, text: t.textContent, img: !!t.querySelector('img'), ini: t.dataset.ini || null }));
tiles[0].querySelector('img').dispatchEvent(new w.Event('error'));
out.afterError = { cls: tiles[0].className, text: tiles[0].textContent, img: !!tiles[0].querySelector('img') };

process.stdout.write(JSON.stringify(out));
