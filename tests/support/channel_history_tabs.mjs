/* Drives the REAL /channels/<id> page's History and Accounts tabs in jsdom and prints what it
   observed as JSON. Called by tests/test_channel_history_tabs_js.py, which owns every assertion -
   this file only reports. Same shape as tests/support/channel_settings_tab.mjs.

   What it is for: History's lists show more and sort on the server, each a link that swaps only
   its own card and changes only its own parameters in the address, so a link drawn before
   another list moved never puts that list back; a phone's Sort button asks the server for the
   order picked; Accounts that carry it sorts in place (dev/changelog/2103). None of that is in
   the markup.

   Real: the page is what the Flask app rendered, and util.js, sort-menu.js and channel-detail.js
   are the shipped files. Faked: the network, which answers every GET of the page with the same
   render, recording the address it was asked for.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const JS = ['util.js', 'sort-menu.js', 'schedule-fields.js', 'check-modal.js', 'missing-modal.js',
  'group-modal.js', 'channel-detail.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');

const settle = (ms = 40) => new Promise((r) => setTimeout(r, ms));

function boot(query) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation|Could not parse CSS/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const gets = [];
  const dom = new JSDOM(PAGE, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: `http://localhost:5000/channels/1${query}`,
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (target) => {
        const url = new URL(String(target), 'http://localhost:5000/channels/1');
        if (url.pathname === '/channels/1') {
          gets.push(url.pathname + url.search);
          return Promise.resolve({ ok: true, status: 200, headers: { get: () => 'text/html' }, text: () => Promise.resolve(PAGE) });
        }
        return Promise.resolve({ ok: true, status: 200, headers: { get: () => 'application/json' }, json: () => Promise.resolve({}) });
      };
      w.matchMedia = (q) => ({
        media: q, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
      w.IntersectionObserver = class { observe() {} disconnect() {} };
    },
  });
  const { window } = dom;
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = function scrollIntoView() {};
  JS.forEach((src) => window.eval(src));
  const click = (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }));
  return { window, doc: window.document, errors, gets, click };
}

const here = (c) => c.window.location.pathname + c.window.location.search;

// Another list moved after the page was drawn (its order is in the address, not in the links
// Activity was drawn with): Activity's Show more keeps it.
async function moreKeepsTheOthers() {
  const c = boot('?tab=history');
  await settle();
  c.window.history.replaceState(null, '', '/channels/1?tab=history&tsort=fps&tdir=asc');
  const more = c.doc.querySelector('#cd-timeline [data-hist-more]');
  const drawnWith = more && more.getAttribute('href');
  if (more) c.click(more);
  await settle();
  return { errors: c.errors, drawnWith, asked: c.gets, address: here(c) };
}

// A chip drops its list's Show more and keeps every other list's parameters.
async function chipKeepsTheOthers() {
  const c = boot('?tab=history&shown=50&tests_shown=50&rsort=name');
  await settle();
  const chip = c.doc.querySelector('#cd-timeline [data-hist="tests"]');
  if (chip) c.click(chip);
  await settle();
  return { errors: c.errors, asked: c.gets, address: here(c) };
}

// A heading on Test history asks the server for that order.
async function headingSorts() {
  const c = boot('?tab=history');
  await settle();
  const th = c.doc.querySelector('#cd-tests th a[data-hist-sort][href*="tsort=bitrate"]');
  if (th) c.click(th);
  await settle();
  return { errors: c.errors, asked: c.gets, address: here(c) };
}

// The phone's Sort button names the order in use and asks the server for the one picked; the
// card it swaps in has a working button again.
async function sortButton() {
  const c = boot('?tab=history&recs_shown=50');
  await settle();
  const btn = c.doc.getElementById('cd-tests-sort-btn');
  const words = btn ? btn.textContent.replace(/\s+/g, ' ').trim() : null;
  const keys = Array.from(c.doc.querySelectorAll('#cd-tests-sort-menu [data-sort-key]')).map((b) => b.dataset.sortKey);
  const pick = c.doc.querySelector('#cd-tests-sort-menu [data-sort-key="drops"]');
  if (pick) c.click(pick);
  await settle();
  const after = c.doc.getElementById('cd-tests-sort-btn');
  return {
    errors: c.errors, words, keys, asked: c.gets, address: here(c),
    reboundAfterSwap: !!(after && after !== btn && after.dataset.sortBound === 'yes'),
  };
}

// Accounts that carry it sorts where it is, by account name to start with.
async function carriers() {
  const c = boot('?tab=accounts');
  await settle();
  const order = () => Array.from(c.doc.querySelectorAll('#cd-carriers-tbl tbody tr')).map((tr) => tr.dataset.acct);
  const first = order();
  c.click(c.doc.querySelector('#cd-carriers-tbl th[data-sort="score"]'));
  const byScore = order();
  const arrow = c.doc.querySelector('#cd-carriers-tbl th[data-sort="score"]').getAttribute('aria-sort');
  return { errors: c.errors, first, byScore, arrow, asked: c.gets };
}

const out = {};
for (const [name, fn] of Object.entries({ moreKeepsTheOthers, chipKeepsTheOthers, headingSorts, sortButton, carriers })) {
  // eslint-disable-next-line no-await-in-loop
  out[name] = await fn();
}
process.stdout.write(JSON.stringify(out));
process.exit(0);
