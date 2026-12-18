/* Drives the name-match review page in jsdom and prints what it observed as JSON. Called by
   tests/test_epg_review_page.py, which owns every assertion - this file only reports.

   What is real: the pages the app rendered (before a decision and after it), util.js,
   sort-menu.js, filter-bar.js, plain-table.js and epg-source-review.js as shipped. Faked:
   the network, which records every POST and answers a GET with the page as the app renders
   it for that address (?single=1 or not) before any POST, or after one.

   argv: <before.html> <before-single.html> <after.html> <after-single.html> <repo root>
   <the page's path and query>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , BEFORE, BEFORE1, AFTER, AFTER1, REPO, PATH] = process.argv;
const URL_ = `http://localhost:5000${PATH}`;
const before = fs.readFileSync(BEFORE, 'utf8');
const pages = [[before, fs.readFileSync(BEFORE1, 'utf8')],
  [fs.readFileSync(AFTER, 'utf8'), fs.readFileSync(AFTER1, 'utf8')]];
const gets = [];
const JS = ['util.js', 'sort-menu.js', 'filter-bar.js', 'plain-table.js', 'epg-source-review.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

const errors = [];
const posts = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const answer = (status, body, type = 'application/json') => Promise.resolve({
  ok: status < 400, status, statusText: 'x',
  headers: { get: () => type },
  json: () => Promise.resolve(body),
  text: () => Promise.resolve(typeof body === 'string' ? body : JSON.stringify(body)),
});

const dom = new JSDOM(before, {
  runScripts: 'dangerously', pretendToBeVisual: true, url: URL_, virtualConsole: vc,
  beforeParse(w) {
    w.fetch = (target, opts = {}) => {
      const method = (opts.method || 'GET').toUpperCase();
      if (method !== 'GET') {
        posts.push({ path: new URL(String(target), URL_).pathname, body: JSON.parse(opts.body || '{}') });
        return answer(200, { success: true, message: 'Accepted 2 name matches.' });
      }
      const u = new URL(String(target), URL_);
      const single = u.searchParams.get('single') === '1';
      if (u.pathname.endsWith('/review')) gets.push(single);
      return answer(200, pages[posts.length ? 1 : 0][single ? 1 : 0], 'text/html');
    };
    w.matchMedia = (query) => ({
      media: query, matches: false, onchange: null,
      addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
      dispatchEvent() { return false; },
    });
  },
});
const { window } = dom;
const { document } = window;
window.scrollTo = () => {};
JS.forEach((src) => window.eval(src));

const $ = (s) => document.querySelector(s);
const click = (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));
const tick = (el) => { el.checked = !el.checked; el.dispatchEvent(new window.Event('change', { bubbles: true })); };
const rows = () => Array.from(document.querySelectorAll('#nm-table tbody tr[data-key]')).map((tr) => ({
  key: tr.dataset.key,
  channel: tr.querySelector('td.pc-main a') ? tr.querySelector('td.pc-main a').textContent : '',
  accounts: tr.querySelector('td.pc-chips') ? tr.querySelector('td.pc-chips').textContent.trim() : '',
}));
const bulk = () => {
  const b = $('#nm-table [data-pt-bulk]');
  return b ? { hidden: b.hidden, n: $('[data-pt-n]').textContent, all: $('[data-pt-all]').textContent } : null;
};
const chips = () => Array.from(document.querySelectorAll('#nm-table [data-pt-toggle]')).map((b) =>
  ({ k: b.dataset.ptToggle, on: b.classList.contains('active'), n: b.querySelector('.chip-n').textContent }));
const filterChips = () => Array.from(document.querySelectorAll('#nm-table .active-filter')).map((c) => c.textContent.replace(/\s+/g, ' ').trim());

async function main() {
  const out = {};
  await wait(20);
  out.start = { rows: rows(), bulk: bulk(), chips: chips(), filters: filterChips(), foot: $('[data-pt-count]').textContent };
  out.hasAcceptAll = /Accept all/.test(document.body.textContent);

  // The one-program chip brings its channels in, loading them the first time.
  click($('[data-pt-toggle="one"]'));
  await wait(40);
  out.withOne = rows().map((r) => r.channel);
  out.withOneAddress = window.location.search;
  click($('[data-pt-toggle="one"]'));
  out.getsAfterOne = gets.slice();

  // A heading sorts; a second click reverses it.
  const th = $('#nm-table th[data-pt-sort="channel"]');
  out.sortStart = th.getAttribute('aria-sort');
  click(th);
  out.sortAfter = { aria: th.getAttribute('aria-sort'), rows: rows().map((r) => r.channel) };
  click(th);

  // Ticking a row brings the bulk bar; Select all takes every row the filters let through.
  tick(document.querySelector('#nm-table tbody input[data-pt-pick]'));
  out.oneTicked = bulk();
  click($('[data-pt-all]'));
  out.allTicked = bulk();
  click(Array.from(document.querySelectorAll('#nm-table [data-pt-act]')).find((b) => b.dataset.ptAct === 'accept'));
  await wait(60);
  out.posts = posts.slice();
  out.after = { rows: rows(), bulk: bulk(), tabs: $('#nm-tabs').textContent.replace(/\s+/g, ' ').trim() };

  // The fresh rows answer the chips, and a ticked row a search hides stays ticked, said so.
  const one = $('[data-pt-toggle="one"]');
  const wasOn = one.classList.contains('active');
  if (!wasOn) { click(one); await wait(40); }
  out.afterOne = rows().map((r) => r.channel);
  const pick = document.querySelector('#nm-table tbody input[data-pt-pick]');
  if (pick) {
    tick(pick);
    const q = $('#nm-table [data-pt-q]');
    q.value = 'nothing like it';
    q.dispatchEvent(new window.Event('input', { bubbles: true }));
    out.hiddenTick = $('[data-pt-n]').textContent;
    q.value = '';
    q.dispatchEvent(new window.Event('input', { bubbles: true }));
    click($('[data-pt-none]'));
  }
  if (!wasOn) click(one);

  // A row's own Accept sends that row's one pick.
  posts.length = 0;
  const btn = document.querySelector('#nm-table tbody button[data-act="accept"]');
  if (btn) { click(btn); await wait(60); }
  out.rowPosts = posts.slice();
  out.errors = errors;
  process.stdout.write(JSON.stringify(out));
}
// base.html's polls keep timers alive: close the window and leave once the answer is out.
main().catch((e) => { process.stdout.write(JSON.stringify({ errors: [...errors, String(e && e.stack)] })); })
  .finally(() => { window.close(); process.exit(0); });
