/* Drives the REAL Readiness check page in jsdom and prints what it observed as
   JSON. Called by tests/test_readiness_card_js.py, which owns every assertion - this file
   only reports. Same shape as tests/support/maintenance_restart.mjs.

   What is real: the markup the /readiness route rendered, the payload readiness.evaluate()
   built on a seeded install, and util.js + readiness.js evaluated as shipped. Faked: the
   network (every /api/readiness answer is that payload).

   argv: <fixture dir> <repo root>. The fixture dir holds page.html and payload.json. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const html = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const payload = JSON.parse(fs.readFileSync(`${DIR}/payload.json`, 'utf8'));
const JS = ['util.js', 'readiness.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

const respond = (body) => Promise.resolve({
  ok: true,
  status: 200,
  headers: { get: () => 'application/json' },
  json: () => Promise.resolve(body),
  text: () => Promise.resolve(JSON.stringify(body)),
});

const dom = new JSDOM(html, {
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  url: 'http://localhost:5000/readiness',
  virtualConsole: vc,
  beforeParse(w) {
    w.fetch = (target) => respond(String(target).includes('/api/readiness') ? payload : {});
  },
});
const { window } = dom;
const { document } = window;
window.scrollTo = () => {};
JS.forEach((src) => window.eval(src));

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const $ = (s) => document.querySelector(s);
const click = (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));
const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);

await wait(20);
const capItem = () => $('[data-item="failover"]');
const out = {
  capName: text(capItem().querySelector('[data-rd="name"]')),
  capWhy: text(capItem().querySelector('[data-rd="why"]')),
  capAction: text(capItem().querySelector('.band-row [data-rd="act"] a')),
  runAllTip: $('#rd-runall').getAttribute('data-tip'),
  runAllLabel: text($('#rd-runall')),
  meta: text($('#rd-verdict [data-rd="meta"]')),
  verdictHead: text($('#rd-verdict [data-rd="head"]')),
  pill: text($('#rd-head-pill')),
  // Mockup 106's body (dev/changelog/2139): the verdict a banner, the capabilities band rows
  // under bands in a card, an ignorable check's Ignore in its menu.
  bannerClass: $('#rd-verdict') ? $('#rd-verdict').className : null,
  bands: Array.from(document.querySelectorAll('#rd-list [data-section]')).map((el) => el.dataset.section),
  bandNames: Array.from(document.querySelectorAll('#rd-list .band-name')).map(text),
  capRows: document.querySelectorAll('#rd-list .band-row.rd-cap').length,
  capCount: payload.capabilities.length,
  capTiles: document.querySelectorAll('#rd-list .band-row.rd-cap > .row-lead > .icon-tile').length,
  oldParts: document.querySelectorAll('.grp-item, .rd-caprow, .rd-verdict, [data-ignore]:not(.menu-item)').length,
};
// Text selected to copy, then the mouse let go over the row: a click on it, not a toggle.
const selectIn = (el) => {
  const range = document.createRange();
  range.selectNodeContents(el);
  window.getSelection().removeAllRanges();
  window.getSelection().addRange(range);
};
// Each step puts the row back the way it found it, so a toggle the guard failed to stop is
// reported by its own field rather than derailing the steps after it.
const capRowEl = () => $('.band-row[data-cap="failover"]');
const capOpen = () => !!capItem().querySelector('.rd-checks');
const rowToggle = () => capItem().querySelector('.rd-c-name[data-rowtoggle="failover:guide_groups"]');
const rowOpen = () => !!capItem().querySelector('[data-row="failover:guide_groups"] .rd-detail');
selectIn(capItem().querySelector('[data-rd="why"]'));
click(capRowEl());
await wait(5);
out.capOpenedOverSelection = capOpen();
out.capSelectionKept = window.getSelection().toString().length > 0;
window.getSelection().removeAllRanges();
if (capOpen()) { click(capRowEl()); await wait(5); }
click(capRowEl());
await wait(5);
out.capOpenedOnClick = capOpen();
selectIn(rowToggle());
click(rowToggle());
await wait(5);
out.rowOpenedOverSelection = rowOpen();
window.getSelection().removeAllRanges();
if (rowOpen()) { click(rowToggle()); await wait(5); }
click(rowToggle());
await wait(5);
const row = capItem().querySelector('[data-row="failover:guide_groups"]');
out.rowAction = text(row.querySelector('[data-rd="act"] a'));
out.rowDetail = text(row.querySelector('.rd-detail'));
const tested = capItem().querySelector('[data-row="failover:channels_tested"]');
// Every Ignore this / Stop ignoring is a menu item, never a button on the row.
out.ignoreOutsideMenus = Array.from(document.querySelectorAll('[data-ignore], [data-unignore]'))
  .filter((el) => !el.closest('.menu')).length;
out.ignoreInMenus = document.querySelectorAll('.menu [data-ignore], .menu [data-unignore]').length;
out.testedLink = tested ? !!tested.querySelector('[data-rd="act"] a, [data-rd="act"] [data-fix]') : null;
// The same card over a payload that is degraded and nothing blocked, for the head pill.
const degraded = { ...payload, nav: { ...payload.nav, blocked: 0, degraded: 1 } };
const dom2 = new JSDOM(html, {
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  url: 'http://localhost:5000/readiness',
  virtualConsole: vc,
  beforeParse(w) {
    w.fetch = (target) => respond(String(target).includes('/api/readiness') ? degraded : {});
  },
});
dom2.window.scrollTo = () => {};
JS.forEach((src) => dom2.window.eval(src));
await wait(20);
out.degradedPill = text(dom2.window.document.querySelector('#rd-head-pill'));
out.errors = errors;
process.stdout.write(JSON.stringify(out));
process.exit(0);
