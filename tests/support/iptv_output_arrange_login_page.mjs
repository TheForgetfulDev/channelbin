/* Drives the REAL Arrange page's login view (static/js/iptv-output-arrange.js over two renders
   the app made: Everyone's, page.html, and one login's, login.html) in jsdom and prints what it
   observed as JSON. Called by tests/test_iptv_output_arrange_js.py::ArrangeLoginScriptTests,
   which owns every assertion. Faked: fetch (every request recorded; a GET of the page answers
   the login's render when the address names a login, else Everyone's) and layout. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const EVERYONE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const LOGIN = fs.readFileSync(`${DIR}/login.html`, 'utf8');
const JS = ['util.js', 'iptv-output-arrange.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

// duplicated from tests/support/iptv_output_arrange_page.mjs - the same fake fetch, answering
// with one of two renders by the address asked for
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { errors.push(e.message); });
const dom = new JSDOM(EVERYONE, { runScripts: 'outside-only', pretendToBeVisual: true,
                                  url: 'http://localhost:5000/iptv-output/arrange', virtualConsole: vc });
const w = dom.window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
const requests = [];
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = String(url).replace('http://localhost:5000', '');
  const body = opts.body ? JSON.parse(opts.body) : null;
  requests.push({ method, path, body });
  const page = path.includes('login=') ? LOGIN : EVERYONE;
  const payload = { success: true, name: body && body.name ? body.name : 'Real', renamed: !!(body && body.name), category: 'News' };
  return Promise.resolve({ ok: true, status: 200, statusText: 'x', json: () => Promise.resolve(payload),
                           text: () => Promise.resolve(page) });
};
w.eval(JS[0]);
w.eval(JS[1]);

const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(); };
const modal = () => d.querySelector('.modal');
const modalButton = (label) => Array.from(modal().querySelectorAll('.btn')).find((b) => b.textContent.trim() === label);
const since = (n) => requests.slice(n).map((r) => ({ method: r.method, path: r.path, body: r.body }));
const posts = (n) => since(n).filter((r) => r.method === 'POST');
const toast = () => (d.getElementById('app-toast') || { textContent: '' }).textContent.trim();
const row = (name) => d.querySelector(`#oa-list tr[data-real="${name}"]`);
const card = (name) => d.querySelector(`#oa-list .oa-cat[data-everyone="${name}"]`);
const chips = () => Array.from(d.querySelectorAll('#oa-chips .chip')).map((c) => c.dataset.show);
const shownRows = () => Array.from(d.querySelectorAll('#oa-list tr[data-item]')).filter((tr) => !tr.hidden && !tr.closest('.oa-cat').hidden).map((tr) => tr.dataset.real);
const pick = async (value) => {
  const sel = d.getElementById('oa-who');
  sel.value = value;
  sel.dispatchEvent(new w.Event('change', { bubbles: true }));
  await wait(40);
};
const out = { errors };

/* Picking a login puts it in the address and swaps in its render. */
out.chips_everyone = chips();
const loginValue = Array.from(d.getElementById('oa-who').options).find((o) => o.textContent.startsWith('Mom')).value;
let mark = requests.length;
await pick(loginValue);
out.pick_requests = since(mark);
out.address = w.location.search;
out.list_login = d.getElementById('oa-list').dataset.login;
out.chips_login = chips();

/* The "Differs for" chip keeps what the login has of its own. */
await click(d.querySelector('[data-show="differs"]'));
out.differs_rows = shownRows();
await click(d.querySelector('[data-show="all"]'));

/* A rename for the login: the dialog says so, its way back is Everyone's name, and it posts the
   login. */
await click(row('Bravo').querySelector('[data-act="item-rename"]'));
out.rename_body = modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim();
out.rename_buttons = Array.from(modal().querySelectorAll('.modal-foot .btn')).map((b) => b.textContent.trim());
mark = requests.length;
modal().querySelector('#oa-name-in').value = 'Bravo for Mom';
await click(modalButton('Save'));
await wait(40);
out.rename_posts = posts(mark);
out.rename_toast = toast();

/* A category's arrow, the login's moves and put-backs. */
mark = requests.length;
await click(card('News').querySelector('[data-act="cat-up"]'));
await wait(40);
out.cat_up = posts(mark);
mark = requests.length;
await click(row('Charlie').querySelector('[data-act="item-back-cat"]'));
await wait(40);
out.item_back = posts(mark);
mark = requests.length;
await click(d.querySelector('[data-act="back-cats"]'));
await wait(40);
out.back_cats = posts(mark);

/* Delete is everyone's: offered disabled, it says why and posts nothing. */
mark = requests.length;
await click(card('Locals').querySelector('[data-act="cat-delete"]'));
out.delete_modal = Boolean(modal());
out.delete_posts = posts(mark);
out.delete_toast = toast();

/* Put everything back asks first. */
mark = requests.length;
await click(d.querySelector('[data-act="back-all"]'));
out.back_all_title = modal() ? modal().querySelector('h2, .modal-title').textContent.trim() : '';
await click(modalButton('Put everything back'));
await wait(40);
out.back_all = posts(mark);

/* Back to Everyone: the address loses the login and the chip that was the login's goes. */
await click(d.querySelector('[data-show="differs"]'));
await pick('');
out.address_everyone = w.location.search;
out.chip_after_everyone = (d.querySelector('#oa-chips .chip.active') || { dataset: {} }).dataset.show;

console.log(JSON.stringify(out));
