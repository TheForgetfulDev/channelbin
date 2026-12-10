/* Drives the REAL league page's two Show the remaining rows and its feed's team search (static/js/sports.js over the
   markup the app rendered) in jsdom and prints what it observed as JSON (mockup 57). Called by
   tests/test_sports_league_paging.py, which owns every assertion - this file only reports. Faked:
   fetch and swapFromServer, which records the regions it was asked for and the address it would read. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/league.html`, 'utf8');
const URL0 = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const JS = ['util.js', 'sort-menu.js', 'sports.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { if (!/navigation|reload/i.test(e.message)) errors.push(e.message); });
const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                              url: `http://localhost:5000${URL0}`, virtualConsole: vc });
const w = dom.window;
const d = w.document;
w.scrollTo = () => {};
const posts = [];
w.fetch = (url, opts = {}) => (opts.method === 'POST' && posts.push({ url: String(url), body: JSON.parse(opts.body) }), Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ success: true }),
                                  text: () => Promise.resolve(HTML) }));
w.eval(JS[0]);
// An address with its query in name order, so a test compares what it says, not how it is spelled.
w.eval(`window.SORTED = function (href) {
  const u = new URL(href, location.href);
  u.searchParams.sort();
  return u.pathname + u.search;
};
window.SWAPS = [];
swapFromServer = function (selectors, url) {
  SWAPS.push({ selectors, url: SORTED(url || location.href) });
  return Promise.resolve();
};`);
w.eval(JS[1]);
w.eval(JS[2]);

const out = { errors };
const here = () => w.SORTED(w.location.href);
const click = async (el, init = {}) => {
  const ev = new w.MouseEvent('click', { bubbles: true, cancelable: true, ...init });
  el.dispatchEvent(ev);
  await wait();
  return ev.defaultPrevented;
};
const swapsSince = (n) => w.SWAPS.slice(n);

let n = w.SWAPS.length;
out.games_next_prevented = await click(d.querySelector('#sp-games a.fold-row.more'));
out.games_next = { url: here(), swaps: swapsSince(n) };

n = w.SWAPS.length;
out.feed_rest_prevented = await click(d.querySelector('#sp-feed-list a.fold-row.more'));
out.feed_rest = { url: here(), swaps: swapsSince(n) };

n = w.SWAPS.length;
out.ctrl_click_prevented = await click(d.querySelector('#sp-feed-list a.fold-row.more'), { ctrlKey: true });
out.ctrl_click_swaps = swapsSince(n).length;

const input = d.getElementById('sp-feed-q');
n = w.SWAPS.length;
for (const value of ['o', 'oh', 'ohi']) {
  input.value = value;
  input.dispatchEvent(new w.Event('input', { bubbles: true }));
  await wait(40);
}
out.typing_before_pause = swapsSince(n).length;
await wait(400);
out.filtered = { url: here(), swaps: swapsSince(n), has_text: d.getElementById('sp-feed-wrap').classList.contains('has-text'),
                 default_matches: input.defaultValue === input.value };

n = w.SWAPS.length;
await click(d.getElementById('sp-feed-clear'));
await wait(30);
out.cleared = { url: here(), swaps: swapsSince(n), value: input.value,
                has_text: d.getElementById('sp-feed-wrap').classList.contains('has-text') };

// The league picker's Sort: a key reorders the tiles in place and keeps the order for the person.
const names = () => Array.from(d.querySelectorAll('#lp-tiles .lp-n')).map((el) => el.textContent);
const before = names();
n = posts.length;
d.querySelector('#lp-sort-menu [data-sort-key="name"]').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
await wait(30);
out.sorted = { before, after: names(), posts: posts.slice(n), button: d.getElementById('lp-sort-btn').textContent.trim() };

// The automatic checks' card links to its block on the Settings tab, which only Advanced shows.
n = posts.length;
d.querySelector('[data-set-focus="sp-autocheck"]').dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
await wait(30);
out.focus = { panel: Array.from(d.querySelectorAll('[data-tab-panel]')).find((p) => !p.hidden).dataset.tabPanel,
              view: d.getElementById('sp-settings').dataset.view,
              lit: d.getElementById('sp-autocheck').classList.contains('hi'),
              saved: posts.slice(n).some((p) => p.url.includes('settings_view')) };

console.log(JSON.stringify(out));
// The page's live refresh keeps a timer running, so node would otherwise wait on it forever.
process.exit(0);
