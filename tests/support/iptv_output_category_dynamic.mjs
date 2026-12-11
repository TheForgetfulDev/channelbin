/* Drives the REAL page of an IPTV output category a search fills (static/js/iptv-output-category.js
   over the markup the app rendered) in jsdom and prints what it observed as JSON: a desktop pass,
   a phone pass, and the health check's poll racing a saved change. Called by
   tests/test_iptv_output_category_js.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; a GET of the page answers what the test queued, held
   until released when asked), layout (jsdom_layout.mjs), matchMedia, and setInterval, so the
   15-second poll is run by hand. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const URL_ = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const JS = ['util.js', 'filter-bar.js', 'column-picker.js', 'sort-menu.js', 'iptv-output-category.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

function open(phone, html = HTML) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { errors.push(e.message); });
  const dom = new JSDOM(html, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: `http://localhost:5000${URL_}`, virtualConsole: vc });
  const w = dom.window;
  fakeLayout(w);
  w.scrollTo = () => {};
  w.matchMedia = () => ({ matches: phone, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
  const requests = [];
  // pages: what each next GET of the page answers, in order (the last one repeats); held: GETs
  // waiting to be released by hand.
  const state = { pages: [html], held: [], hold: false };
  const polls = [];
  const realInterval = w.setInterval.bind(w);
  w.setInterval = (fn, ms, ...rest) => {
    if (ms === 15000) { polls.push(fn); return 987654; }
    return realInterval(fn, ms, ...rest);
  };
  w.fetch = (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const path = String(url).replace('http://localhost:5000', '');
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ method, path, body });
    if (method !== 'GET') {
      return Promise.resolve({ ok: true, status: 200, statusText: 'x',
        json: () => Promise.resolve({ success: true, name: 'Real', category: 'Films' }) });
    }
    const page = state.pages.length > 1 ? state.pages.shift() : state.pages[0];
    const answer = { ok: true, status: 200, statusText: 'x', text: () => Promise.resolve(page) };
    if (!state.hold) return Promise.resolve(answer);
    state.hold = false;
    return new Promise((resolve) => { state.held.push(() => resolve(answer)); });
  };
  w.previewFrom = () => {};
  JS.forEach((src) => w.eval(src));
  return { w, d: w.document, errors, requests, state, polls };
}

const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : '');
const count = (hay, needle) => hay.split(needle).length - 1;
// What one width shows of an element: the other width's parts taken out (.pc-only is a phone's,
// .pc-desk a desktop's, design/standard.md 4.10).
const shown = (el, phone) => {
  if (!el) return '';
  const c = el.cloneNode(true);
  c.querySelectorAll(phone ? '.pc-desk, .menu' : '.pc-only').forEach((x) => x.remove());
  return text(c);
};
const out = {};
{
  const { d, errors } = open(false);
  out.errors = errors;
  const rows = Array.from(d.querySelectorAll('#ct-tbody tr'));
  out.heads = Array.from(d.querySelectorAll('#ct-thead th')).map((th) => th.textContent.trim());
  out.names = rows.map((r) => r.querySelector('.gd-c-name').querySelector('a, span').textContent.trim());
  out.name_cells = rows.map((r) => shown(r.querySelector('.gd-c-name'), false));
  out.menus = rows.map((r) => Array.from(r.querySelectorAll('.menu .menu-item')).map((b) => b.textContent.trim()));
  out.count = text(d.getElementById('ct-count'));
  out.has_check_card = !!d.getElementById('ct-check');
  out.has_bar_card = !!d.getElementById('ct-barcard');
}
{
  const { d, errors } = open(true);
  out.phone_errors = errors;
  // The table's own rows are the cards: what a card shows is its .pc-* cells.
  const cards = Array.from(d.querySelectorAll('#ct-tbody tr'));
  out.phone_cards = cards.map((c) => text(c.querySelector('td.pc-main .row-name')));
  out.phone_lines = cards.map((c) => text(c.querySelector('td.pc-main .row-sub.pc-only')));
  out.phone_group_says = cards.map((c) => count(['td.pc-main', 'td.pc-chips'].map((q) => shown(c.querySelector(q), true)).join(' '), 'Channel group'));
  out.phone_menus = cards.map((c) => Array.from(c.querySelectorAll('td.pc-menu .menu .menu-item')).map((b) => b.textContent.trim()));
}
{
  /* The check is running, so the page polls. A poll leaves, a change is saved and its refresh
     asked for, and only then does the poll's older answer arrive. */
  const running = HTML.replace('id="ct-check"', 'id="ct-check" data-running="1"');
  const stale = running;
  const fresh = running.replace('"name": "Drama"', '"name": "Drama (after the change)"');
  const { w, d, errors, requests, state, polls } = open(false, running);
  const names = () => Array.from(d.querySelectorAll('#ct-tbody tr .gd-c-name')).map((td) => td.querySelector('a, span').textContent.trim());
  out.race_errors = errors;
  out.race_polls = polls.length;
  out.race_fresh_differs = fresh !== stale;
  if (polls.length) {
    state.pages = [stale, fresh, fresh];
    state.hold = true;
    polls[0]();                                   // the poll's GET is out, and held
    await wait();
    const leave = d.querySelector('#ct-tbody tr [data-act="member-out"]');
    leave.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
    await wait(40);                               // the change is saved; its refresh has been asked for
    out.race_gets_before_release = requests.filter((r) => r.method === 'GET').length;
    out.race_posts = requests.filter((r) => r.method !== 'GET').map((r) => r.path);
    state.held.forEach((release) => release());   // the poll's older answer arrives last
    await wait(60);
    out.race_names = names();
    out.race_gets = requests.filter((r) => r.method === 'GET').length;
  }
}
console.log(JSON.stringify(out));
