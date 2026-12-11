/* Drives the REAL page of an IPTV output category a search fills
   (static/js/iptv-output-category.js with filter-bar.js, column-picker.js and schedule-fields.js over the markup the
   app rendered) in jsdom and prints what it observed as JSON. Called by
   tests/test_dynamic_categories.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; a GET of the page answers the same render) and layout
   (jsdom_layout.mjs). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const URL_ = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const JS = ['util.js', 'filter-bar.js', 'column-picker.js', 'sort-menu.js', 'schedule-fields.js', 'iptv-output-category.js']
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

out.heads = Array.from(d.querySelectorAll('#ct-thead th')).map((th) => th.textContent.trim());
out.names = Array.from(d.querySelectorAll('#ct-tbody tr .gd-c-name')).map((td) => td.querySelector('a, span').textContent.trim());
out.statuses = Array.from(d.querySelectorAll('#ct-tbody tr')).map((r) => r.querySelector('.badge')?.textContent.trim() || '');
out.numbers = Array.from(d.querySelectorAll('#ct-tbody tr .ct-num')).map((td) => td.textContent.trim());
out.arrows = d.querySelectorAll('#ct-tbody [data-act="item-up"], #ct-tbody [data-act="item-down"]').length;
out.switches = d.querySelectorAll('#ct-tbody [data-act="item-on"]').length;
out.menu_in = menu('Cinema');
out.menu_left_out = menu('Action');

let n = requests.length;
await click(tr('Cinema').querySelector('[data-act="member-out"]'));
out.leave_out = posts(n);
out.leave_out_toast = toast();

n = requests.length;
await click(tr('Action').querySelector('[data-act="member-in"]'));
out.put_back = posts(n);

n = requests.length;
await click(tr('Cinema').querySelector('[data-act="preview"]'));
out.preview = posts(n);

n = requests.length;
state.answer = { queued: false, joined: 2, left: 1, no_longer_match: 0, error: '' };
await click(d.querySelector('[data-act="dyn-refresh"]'));
out.run_now = posts(n);
out.run_now_toast = toast();

// The bar: its dialog, a score typed, saved (DESIGN-output-feed.md 17.7).
const foot = (label) => Array.from(d.querySelectorAll('.modal .modal-foot .btn')).find((b) => b.textContent.trim() === label);
n = requests.length;
state.answer = { name: 'Films', refresh: { queued: false, joined: 0, left: 2 } };
await click(d.querySelector('[data-act="bar-edit"]'));
out.bar_dialog = d.querySelector('.modal') ? d.querySelector('.modal').textContent.replace(/\s+/g, ' ').trim() : '';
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

// The health check: Check now, then its schedule set to None (17.8).
out.check_card = d.getElementById('ct-check').textContent.replace(/\s+/g, ' ').trim();
n = requests.length;
state.answer = {};
await click(d.querySelector('[data-act="check-start"]'));
out.check_started = posts(n);
n = requests.length;
await click(d.querySelector('[data-act="check-schedule"]'));
out.schedule_modes = Array.from(d.querySelectorAll('#ct-sched-mode option')).map((o) => `${o.textContent}${o.selected ? '*' : ''}`);
d.getElementById('ct-sched-mode').value = 'manual';
await click(foot('Save'));
out.unscheduled = posts(n);

n = requests.length;
await click(d.querySelector('#ct-head [data-act="cat-delete"]'));
out.delete_text = d.querySelector('.modal') ? d.querySelector('.modal').textContent.replace(/\s+/g, ' ').trim() : '';
const confirm = Array.from(d.querySelectorAll('.modal .modal-foot .btn')).find((b) => b.textContent.trim() === 'Delete');
if (confirm) await click(confirm);
out.deleted = posts(n);

process.stdout.write(JSON.stringify(out));
