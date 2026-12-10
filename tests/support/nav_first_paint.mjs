/* Loads a page the real app rendered, with base.html's own inline scripts running as shipped,
   and reports what the menu's badges, the bell and the box's numbers read before any
   /api/nav-status answer arrives. Called by tests/test_nav_first_paint.py, which owns every
   assertion - this file only reports.

   The external scripts (util.js, nav-alerts.js and the rest) are inlined where their
   <script src> tags sit, so they run in the order a browser runs them. The poll's fetch never
   answers, so everything observed came from the page's boot block.

   argv: <repo root> <rendered page html path>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, PAGE_PATH] = process.argv;
// duplicated from tests/support/menu_revamp.mjs - each harness is run standalone by its own
// test module, and a shared import would couple two fixtures' lifetimes.
const inlineScripts = (page) => page.replace(
  /<script src="[^"]*\/static\/js\/([\w.-]+\.js)[^"]*"><\/script>/g,
  (tag, name) => {
    const path = `${REPO}/static/js/${name}`;
    return fs.existsSync(path) ? `<script>${fs.readFileSync(path, 'utf8')}</script>` : '';
  });
const html = inlineScripts(fs.readFileSync(PAGE_PATH, 'utf8'));

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

const dom = new JSDOM(html, {
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  url: 'http://localhost:5000/',
  virtualConsole: vc,
  beforeParse(w) {
    w.fetch = () => new Promise(() => {});
    w.setInterval = () => 0;
    w.scrollTo = () => {};
    // Home's own script opens a live stream; nothing here reads it.
    w.EventSource = class { constructor() { this.readyState = 0; } addEventListener() {} close() {} };
  },
});
const w = dom.window;
await new Promise((r) => setTimeout(r, 20));

const d = w.document;
const badge = (sel) => {
  const el = d.querySelector(`.sidebar .nav-link ${sel}`);
  return el ? {
    text: el.textContent.trim(),
    shown: el.style.display !== 'none',
    tip: el.getAttribute('data-tip'),
  } : null;
};
// The bell's count, and the box's numbers on the desktop top bar's chip and in its list.
const bell = () => {
  const el = d.querySelector('.topbar .bell .bell-n');
  return el ? { text: el.textContent.trim(), shown: el.style.display !== 'none', cls: el.className } : null;
};
const cpu = () => {
  const el = d.querySelector('.topbar [data-ss="cpu"]');
  return el ? el.textContent.trim() : null;
};
const diskFree = () => {
  d.querySelector('.topbar .chip-stats').click();
  const row = [...d.querySelectorAll('.pop-panel .pop-stat')].find((r) => r.textContent.includes('free'));
  const value = row ? row.querySelector('.num').textContent.replace(/ free$/, '').trim() : '-';
  d.body.click();
  return value;
};

process.stdout.write(JSON.stringify({
  errors,
  readyBad: badge('.nav-count-ready-bad'),
  readyWarn: badge('.nav-count-ready-warn'),
  bell: bell(),
  recordings: badge('.nav-count-recordings'),
  cpu: cpu(),
  disk: diskFree(),
}));
process.exit(0);
