/* Drives the REAL page of an IPTV output category built on a channel collection
   (static/js/iptv-output-category.js with filter-bar.js, column-picker.js, sort-menu.js and
   iptv-output-name.js over the markup the app rendered) in jsdom and prints what it observed as JSON. Called by
   tests/test_dynamic_categories.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; a GET of the page answers the same render) and layout
   (jsdom_layout.mjs). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const URL_ = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const JS = ['util.js', 'filter-bar.js', 'column-picker.js', 'sort-menu.js', 'channel-table.js', 'iptv-output-name.js', 'iptv-output-category.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

// duplicated from tests/support/iptv_output_category_page.mjs - that harness is one script that
// runs its own scenario top to bottom, so its page opener cannot be imported without running it
function open() {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { errors.push(e.message); });
  const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: `http://localhost:5000${URL_}`, virtualConsole: vc });
  const w = dom.window;
  fakeLayout(w);
  w.scrollTo = () => {};
  w.matchMedia = () => ({ matches: false, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
  const requests = [];
  const state = { answer: {} };
  w.fetch = (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const path = String(url).replace('http://localhost:5000', '');
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ method, path, body });
    return Promise.resolve({ ok: true, status: 200, statusText: 'x',
      json: () => Promise.resolve({ success: true, ...state.answer }),
      text: () => Promise.resolve(HTML) });
  };
  w.previewFrom = (el) => { requests.push({ method: 'PREVIEW', path: `channel:${el.dataset.channel}`, body: null }); };
  JS.forEach((src) => w.eval(src));
  return { w, d: w.document, errors, requests, state };
}

const out = {};
const { w, d, errors, requests, state } = open();
out.errors = errors;
const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(40); };
const tr = (name) => Array.from(d.querySelectorAll('#ct-tbody tr')).find((r) => r.querySelector('.gd-c-name').textContent.includes(name));
const posts = (n) => requests.slice(n).filter((r) => r.method !== 'GET').map((r) => ({ method: r.method, path: r.path, body: r.body }));
const toast = () => (d.getElementById('app-toast') || { textContent: '' }).textContent.trim();
const menu = (name) => Array.from(tr(name).querySelectorAll('.menu .menu-item')).map((b) => b.textContent.trim());
const flat = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : '');

out.heads = Array.from(d.querySelectorAll('#ct-thead th')).map((th) => th.textContent.trim());
out.names = Array.from(d.querySelectorAll('#ct-tbody tr .gd-c-name')).map((td) => td.querySelector('a, span').textContent.trim());
out.statuses = Array.from(d.querySelectorAll('#ct-tbody tr')).map((r) => r.querySelector('.badge')?.textContent.trim() || '');
out.numbers = Array.from(d.querySelectorAll('#ct-tbody tr .ct-num')).map((td) => td.textContent.trim());
out.arrows = d.querySelectorAll('#ct-tbody [data-act="item-up"], #ct-tbody [data-act="item-down"]').length;
out.switches = Array.from(d.querySelectorAll('#ct-tbody [data-act="item-on"]')).map((i) => [Number(i.dataset.member), i.checked, i.disabled]);
out.menu_on = menu('Cinema');
out.menu_off = menu('Action');

// The two tabs: Channels holds the table, Settings the cards (DESIGN-collections.md D13).
const panels = () => Array.from(d.querySelectorAll('[data-tab-panel]')).filter((p) => !p.hidden).map((p) => p.dataset.tabPanel);
out.tabs = Array.from(d.querySelectorAll('#ct-tabs .tab')).map((t) => t.dataset.tab);
out.panel_first = panels();
await click(d.querySelector('#ct-tabs [data-tab="settings"]'));
out.panel_settings = panels();
out.settings_address = w.location.search;
out.source_card = flat(d.getElementById('ct-source'));
await click(d.querySelector('#ct-tabs [data-tab="channels"]'));
out.panel_back = panels();

// The On the output switch: the category's own answer about players (D20).
let n = requests.length;
const sw = tr('Cinema').querySelector('[data-act="item-on"]');
sw.checked = false;
sw.dispatchEvent(new w.Event('change', { bubbles: true }));
await wait(40);
out.turn_off = posts(n);
out.turn_off_toast = toast();

n = requests.length;
await click(tr('Action').querySelector('[data-act="item-flip"]'));
out.turn_on = posts(n);

n = requests.length;
await click(tr('Cinema').querySelector('[data-act="preview"]'));
out.preview = posts(n);

// The bar: its dialog, a score typed, saved (DESIGN-output-feed.md 17.7).
const foot = (label) => Array.from(d.querySelectorAll('.modal .modal-foot .btn')).find((b) => b.textContent.trim() === label);
n = requests.length;
state.answer = { name: 'Films', refresh: { queued: false, joined: 0, left: 2 } };
await click(d.querySelector('[data-act="bar-edit"]'));
out.bar_dialog = flat(d.querySelector('.modal'));
d.getElementById('ct-bar-alive').checked = true;
d.getElementById('ct-bar-score').value = '60';
d.getElementById('ct-bar-height').value = '1080';
await click(foot('Save'));
out.bar_saved = posts(n);
out.bar_toast = toast();
out.bar_dialog_closed = !d.querySelector('.modal');

// A score a bar cannot have is refused in the dialog, and nothing is posted.
n = requests.length;
await click(d.querySelector('[data-act="bar-edit"]'));
d.getElementById('ct-bar-score').value = '140';
await click(foot('Save'));
out.bar_bad = posts(n);
out.bar_bad_toast = toast();
await click(foot('Cancel'));

// Rename: one field, the same as its collection or a name of its own (D12).
n = requests.length;
state.answer = { name: 'Movie night' };
await click(d.querySelector('#ct-head [data-act="cat-rename"]'));
out.name_dialog = flat(d.querySelector('.modal'));
const mode = d.getElementById('ct-name-how-mode');
const typed = d.getElementById('ct-name-how-name');
out.name_starts = [mode.value, typed.value, typed.disabled];
mode.value = 'own';
mode.dispatchEvent(new w.Event('change', { bubbles: true }));
out.name_freed = typed.disabled;
typed.value = '';
await click(foot('Save'));
out.name_empty = posts(n);
typed.value = 'Movie night';
await click(foot('Save'));
out.name_own = posts(n);
n = requests.length;
state.answer = { name: 'Films' };
await click(d.querySelector('#ct-head [data-act="cat-rename"]'));
d.getElementById('ct-name-how-mode').value = 'match';
d.getElementById('ct-name-how-mode').dispatchEvent(new w.Event('change', { bubbles: true }));
await click(foot('Save'));
out.name_follows = posts(n);

n = requests.length;
await click(d.querySelector('#ct-head [data-act="cat-delete"]'));
out.delete_text = flat(d.querySelector('.modal'));
const confirm = foot('Take it off');
if (confirm) await click(confirm);
out.deleted = posts(n);

process.stdout.write(JSON.stringify(out));
