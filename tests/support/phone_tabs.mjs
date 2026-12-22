/* Drives the phone's tab bar, More and "Choose your tabs" (static/js/phone-tabs.js,
   static/js/nav-alerts.js) in jsdom against pages the real app rendered, and prints what it
   observed as JSON. Called by tests/test_phone_tabs_js.py, which owns every assertion - this
   file only reports.

   The pages' own <script> blocks are stripped, except the JSON boot blocks, and util.js,
   nav-alerts.js and phone-tabs.js evaluated in their place. fetch records each call; a
   scenario can make the next save fail, or hold it back.

   argv: <repo root> <rendered /recordings html path> <rendered /settings html path>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, RECORDINGS_PATH, SETTINGS_PATH] = process.argv;
const js = (f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8');

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 10; i++) await tick(); };

const errors = [];

function load(path, extra = []) {
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const html = fs.readFileSync(path, 'utf8')
    .replace(/<script\b(?![^>]*application\/json)[\s\S]*?<\/script>/g, '');
  const dom = new JSDOM(html, { runScripts: 'dangerously', pretendToBeVisual: true,
    url: 'http://localhost:5000/', virtualConsole: vc });
  const w = dom.window;
  const calls = [];
  const next = { fail: false, hold: false, release: null };
  w.fetch = (url, opts = {}) => {
    const u = String(url);
    if (u.includes('/api/nav-status')) return new Promise(() => {});
    calls.push({ url: u, method: (opts.method || 'GET').toUpperCase(), body: opts.body ? JSON.parse(opts.body) : null });
    const ok = !next.fail;
    next.fail = false;
    const answer = () => ({ ok, status: ok ? 200 : 500, statusText: ok ? 'OK' : 'Server Error',
      json: async () => (ok ? { success: true } : { error: 'boom' }) });
    if (next.hold) {
      next.hold = false;
      return new Promise((res) => { next.release = () => res(answer()); });
    }
    return Promise.resolve(answer());
  };
  w.setInterval = () => 0;
  // jsdom has no CSS.escape, which settings.js uses; every id it escapes is plain.
  w.CSS = { escape: (v) => String(v) };
  w.matchMedia = (q) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} });
  w.eval(js('util.js'));
  w.eval(js('nav-alerts.js'));
  w.eval(js('phone-tabs.js'));
  extra.forEach((f) => w.eval(js(f)));
  return { w, d: w.document, calls, next };
}

async function main() {
  const { w, d, calls, next } = load(RECORDINGS_PATH);
  const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true, detail: 1 }));
  const bar = () => [...d.querySelector('nav.tabbar').children].map((el) => ({
    tag: el.tagName, cls: el.className, href: el.getAttribute('href'), key: el.dataset.barTab || null,
    name: el.querySelector('.tb-t').textContent, size: el.querySelector('.tb-t').getAttribute('style'),
    icon: el.querySelector('.tb-i svg').dataset.icon,
  }));
  const editor = () => [...d.querySelectorAll('.modal')].find((m) => m.querySelector('.tabs-preview'));
  const rows = () => [...editor().querySelectorAll('.tab-row')].map((r) => r.dataset.slot);
  const q = (sel) => editor().querySelector(sel);
  // A control the script failed to draw is left to the assertions, not to a crash here.
  const press = async (sel) => { const el = q(sel); if (el) click(el); await settle(); };
  const toast = () => (d.getElementById('app-toast') || { textContent: '' }).textContent;
  const lastBody = () => (calls.length ? calls[calls.length - 1].body : null);
  const out = { server: bar() };

  // ---------- More ----------
  d.querySelector('.sidebar .nav-count-recordings').textContent = '1280';
  click(d.querySelector('.tab-more'));
  const sheet = d.querySelector('.modal-panel.more-sheet');
  out.more = {
    longCounts: [...sheet.querySelectorAll('.nav-link.count-long')].map((a) => a.getAttribute('href')),
    footOutsideTheList: !!sheet.querySelector(':scope > .more-foot') && !sheet.querySelector('.modal-body .more-foot'),
    foot: [...sheet.querySelectorAll('.more-foot button, .more-foot .more-ver')].map((e) => e.textContent.trim()),
    sizes: Object.fromEntries([...sheet.querySelectorAll('.more-grid .nav-link')]
      .map((a) => [a.querySelector('.nav-t').textContent, a.querySelector('.nav-t').style.getPropertyValue('--n')])),
  };
  click(sheet.querySelector('[data-edit-tabs]'));
  await settle();
  out.open = {
    moreGone: !d.querySelector('.more-sheet'),
    title: editor().querySelector('.modal-head h2').textContent,
    rows: rows(),
    preview: [...q('.tabs-preview').children].map((el) => el.tagName),
    heads: [...editor().querySelectorAll('.tabs-head')].map((h) => h.textContent),
    offered: [...editor().querySelectorAll('[data-tab-add]')].map((b) => b.dataset.tabAdd),
    allAddsDisabled: [...editor().querySelectorAll('[data-tab-add]')].every((b) => b.disabled),
    room: q('.tabs-room').textContent,
  };

  // ---------- Take one off, add one, move More ----------
  const focused = () => ['tabOff', 'tabAdd'].map((k) => d.activeElement.dataset[k] || null);
  q('[data-tab-off="accounts"]').focus();
  await press('[data-tab-off="accounts"]');
  out.focusAfterOff = focused();
  out.off = { bar: bar(), body: lastBody(), url: calls[calls.length - 1].url, room: q('.tabs-room').textContent };
  q('[data-tab-add="recordings"]').focus();
  await press('[data-tab-add="recordings"]');
  out.focusAfterAdd = focused();
  out.added = { bar: bar(), body: lastBody() };
  q('[data-tab-move="more"][data-by="-1"]').focus();
  await press('[data-tab-move="more"][data-by="-1"]');
  out.moved = { rows: rows(), body: lastBody(), focus: d.activeElement.dataset.tabMove || null };
  await press('[data-tab-move="more"][data-by="1"]');
  out.movedBack = { bar: bar(), focus: [d.activeElement.dataset.tabMove || null, d.activeElement.dataset.by || null] };

  // ---------- One tab left ----------
  for (const key of ['home', 'guide', 'search', 'sports']) await press(`[data-tab-off="${key}"]`);
  out.one = { rows: rows(), offDisabled: q('[data-tab-off="recordings"]').disabled, room: q('.tabs-room').textContent };

  // ---------- Reset ----------
  click([...editor().querySelectorAll('.modal-foot button')].find((b) => b.textContent === 'Reset to default'));
  await settle();
  out.reset = { body: lastBody(), bar: bar(), open: !!editor() };

  // ---------- A save that fails puts the bar back ----------
  next.fail = true;
  await press('[data-tab-off="accounts"]');
  out.failed = { bar: bar(), rows: rows(), toast: toast() };

  // ---------- One save at a time ----------
  const before = calls.length;
  next.hold = true;
  await press('[data-tab-off="accounts"]');
  await press('[data-tab-off="sports"]');
  out.held = { sent: calls.length - before, rows: rows() };
  next.release();
  await settle();
  out.released = { sent: calls.length - before, body: lastBody() };

  click([...editor().querySelectorAll('.modal-foot button')].find((b) => b.textContent === 'Done'));
  await settle();
  out.done = { open: !!editor() };

  // ---------- Settings ----------
  const s = load(SETTINGS_PATH, ['settings.js']);
  const now = () => s.d.querySelector('[data-tabs-now]').textContent;
  const sClick = (el) => el.dispatchEvent(new s.w.MouseEvent('click', { bubbles: true, cancelable: true }));
  const display = () => ({ count: s.d.querySelector('[data-cnt="display"]').textContent,
    hidden: s.d.getElementById('sec-display').hidden });
  const search = s.d.getElementById('ssearch');
  const type = async (text) => { search.value = text; search.dispatchEvent(new s.w.Event('input', { bubbles: true })); await settle(); };
  out.settings = { before: now(), display: display() };
  await type('phone tabs');
  out.settings.searched = display();
  await type('');
  sClick(s.d.querySelector('.frow [data-edit-tabs]'));
  await settle();
  out.settings.opened = !!s.d.querySelector('.modal .tabs-preview');
  sClick(s.d.querySelector('.modal [data-tab-off="guide"]'));
  await settle();
  out.settings.after = now();

  out.errors = errors;
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
