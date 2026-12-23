/* Drives the REAL Channels on the IPTV output list page (static/js/iptv-output-arrange.js over
   two renders the app made: Everyone's, page.html, and one login's, login.html) in jsdom and
   prints what it observed as JSON. Called by tests/test_iptv_output_arrange_js.py, which owns
   every assertion - this file only reports. Faked: fetch (every request recorded; a GET of the
   page answers the login's render when the address names a login, else Everyone's) and layout
   (jsdom_layout.mjs). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const EVERYONE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const LOGIN = fs.readFileSync(`${DIR}/login.html`, 'utf8');
const JS = ['util.js', 'sort-menu.js', 'iptv-output-name.js', 'iptv-output-arrange.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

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
const REFUSE = new Set();
let ANSWER = {};
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = String(url).replace('http://localhost:5000', '');
  const body = opts.body ? JSON.parse(opts.body) : null;
  requests.push({ method, path, body });
  const page = path.includes('login=') ? LOGIN : EVERYONE;
  const json = (status, payload) => Promise.resolve({ ok: status < 400, status, statusText: 'x',
    json: () => Promise.resolve(payload), text: () => Promise.resolve(page) });
  if (REFUSE.has(path)) return json(409, { error: 'Refused by the server.' });
  return json(200, { success: true, name: body && body.name ? body.name : 'Real', renamed: !!(body && body.name),
                     category: 'News', manual: false, cut: 0, ...ANSWER });
};
JS.forEach((js) => w.eval(js));

const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(); };
const change = async (el) => { el.dispatchEvent(new w.Event('change', { bubbles: true })); await wait(40); };
const type = (el, value) => { el.value = value; el.dispatchEvent(new w.Event('input', { bubbles: true })); };
const rows = () => Array.from(d.querySelectorAll('#oa-list .oa-catrow'));
const row = (name) => d.querySelector(`#oa-list .oa-catrow[data-name="${name}"]`);
const openRows = () => rows().filter((r) => r.querySelector('.oa-hits') && !r.querySelector('.oa-hits').hidden).map((r) => r.dataset.name);
const shownRows = () => rows().filter((r) => !r.hidden).map((r) => r.dataset.name);
const shownItems = (name) => Array.from(row(name).querySelectorAll('tbody tr')).filter((tr) => !tr.hidden).map((tr) => tr.dataset.name);
const modal = () => d.querySelector('.modal');
const modalButton = (label) => Array.from(modal().querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === label);
const since = (n) => requests.slice(n).map((r) => ({ method: r.method, path: r.path, body: r.body }));
const posts = (n) => since(n).filter((r) => r.method === 'POST');
const toast = () => (d.getElementById('app-toast') || { textContent: '' }).textContent.trim();
const clearToast = () => { if (d.getElementById('app-toast')) d.getElementById('app-toast').textContent = ''; };
const out = { errors };

/* Nothing listed to start; Low score lists what it finds under each row, and its headers sort
   that list, again reversing. */
out.open_at_start = openRows();
await click(d.querySelector('[data-show="low"]'));
out.low_rows = shownRows();
out.open_after_low = openRows();
out.sports_shown = shownItems('Sports');
out.low_found = row('Sports').querySelector('.oa-found').textContent.trim();
await click(row('Sports').querySelector('th[data-k="name"]'));
await click(row('Sports').querySelector('th[data-k="name"]'));
out.sports_by_name_desc = shownItems('Sports');
out.sorted_header = row('Sports').querySelector('th.sorted').dataset.k;
await click(d.querySelector('[data-show="all"]'));

/* A search finds channels across every row, sent or not, and opens the rows they are in. */
const q = d.getElementById('oa-q');
type(q, 'alpha | hd');
out.searched_rows = shownRows();
out.searched_items = shownItems('News');
out.searched_found = row('News').querySelector('.oa-found').textContent.trim();
type(q, 'charlie');
out.searched_unsent = shownItems('Sports');
type(q, 'zzz');
out.none_shown = !d.getElementById('oa-none').hidden;
type(q, 'news');
out.category_hit_rows = shownRows();
type(q, '');
await click(d.querySelector('[data-show="hidden"]'));
out.hidden_rows = shownRows();
out.hidden_items = shownItems('Sports');
out.hidden_found = row('Sports').querySelector('.oa-found').textContent.trim();
out.cannot_play_disabled = d.querySelector('[data-show="problem"]').disabled;

/* While a chip or a search hides rows, the arrows wait and say why. */
out.arrow_waits = row('Sports').querySelector('[data-act="cat-up"]').disabled;
out.arrow_wait_tip = row('Sports').querySelector('[data-act="cat-up"]').dataset.tip;
await click(d.querySelector('[data-show="all"]'));
out.open_after_filters = openRows();
out.pressed = Array.from(d.querySelectorAll('#oa-chips .chip')).map((c) => c.getAttribute('aria-pressed'));
out.arrow_back = row('Sports').querySelector('[data-act="cat-up"]').disabled;

/* An arrow moves a category exactly one place, sent or not. */
const arrow = async (name, act) => {
  const m = requests.length;
  await click(row(name).querySelector(`.row-acts > [data-act="${act}"], .menu [data-act="${act}"]`));
  await wait(40);
  return posts(m);
};
out.down_news = await arrow('News', 'cat-down');
out.up_sports = await arrow('Sports', 'cat-up');
out.up_locals = await arrow('Locals', 'cat-up');
out.bottom_news = await arrow('News', 'cat-bottom');
ANSWER = { manual: true };
clearToast();
out.down_sports = await arrow('Sports', 'cat-down');
out.manual_toast = toast();
ANSWER = {};

/* A category's switch hides it; with someone watching it asks first and names how many it
   cuts, and backing out puts the switch back and posts nothing. */
let mark = requests.length;
const sw = row('Sports').querySelector('[data-act="cat-shown"]');
sw.checked = false;
await change(sw);
out.hide_posts = posts(mark);
row('News').dataset.watching = '2';
mark = requests.length;
const sw2 = row('News').querySelector('[data-act="cat-shown"]');
sw2.checked = false;
await change(sw2);
out.hide_confirm = modal() ? modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim() : '';
await click(modalButton('Cancel'));
await wait(40);
out.hide_cancel_posts = posts(mark);
out.hide_cancel_checked = row('News').querySelector('[data-act="cat-shown"]').checked;

/* Sort: the shared part with Manual. Manual again changes nothing; leaving it asks first, and
   backing out posts nothing; then it posts the key and the way it starts. */
out.sort_words = d.getElementById('oa-sort-btn').textContent.replace(/\s+/g, ' ').trim();
out.sort_keys = Array.from(d.querySelectorAll('#oa-sort-menu [data-sort-key]')).map((b) => b.dataset.sortKey);
mark = requests.length;
await click(d.querySelector('#oa-sort-menu [data-sort-key="manual"]'));
out.sort_manual_again = { posts: posts(mark), modal: Boolean(modal()) };
await click(d.querySelector('#oa-sort-menu [data-sort-key="changed"]'));
out.sort_confirm = Boolean(modal());
await click(modalButton('Cancel'));
await wait(40);
out.sort_cancel_posts = posts(mark);
await click(d.querySelector('#oa-sort-menu [data-sort-key="changed"]'));
await click(modalButton('Sort them'));
await wait(40);
out.sort_posts = posts(mark);
/* A refused sort draws Sort again from the server, once: the next pick asks once and posts once. */
REFUSE.add('/api/iptv-output/arrange/sort');
clearToast();
mark = requests.length;
await click(d.querySelector('#oa-sort-menu [data-sort-key="name"]'));
await click(modalButton('Sort them'));
await wait(40);
out.sort_refused = { posts: posts(mark).length, toast: toast() };
REFUSE.clear();
mark = requests.length;
await click(d.querySelector('#oa-sort-menu [data-sort-key="name"]'));
out.sort_again_dialogs = d.querySelectorAll('.modal').length;
await click(modalButton('Sort them'));
await wait(40);
out.sort_after_refusal = posts(mark);

/* Renaming a category, and a refusal keeps the dialog open with the server's words. */
mark = requests.length;
await click(row('Sports').querySelector('[data-act="cat-rename"]'));
out.cat_dialog_title = modal().querySelector('.modal-head h2').textContent;
out.cat_dialog_buttons = Array.from(modal().querySelectorAll('.modal-foot .btn')).map((b) => b.textContent.trim());
REFUSE.add(`/api/iptv-output/arrange/categories/${row('Sports').dataset.cat}/name`);
modal().querySelector('#oa-name-in').value = 'Games';
await click(modalButton('Save'));
await wait(40);
out.cat_refused = { posts: posts(mark), modal_open: Boolean(modal()), toast: toast() };
await click(modalButton('Cancel'));
REFUSE.clear();
mark = requests.length;
await click(row('News').querySelector('[data-act="cat-clear"]'));
await wait(40);
out.cat_clear = posts(mark);

/* New category (dev/changelog/2262): it picks a channel collection, or None for an empty
   category to arrange by hand. The name is one field: the collection's, greyed, or its own. */
mark = requests.length;
ANSWER = { collections: [
  { id: 7, name: 'Films', channels: 3, by_search: true, category: null },
  { id: 8, name: 'Old shows', channels: 1, by_search: false, category: 'Oldies' }] };
await click(d.querySelector('[data-act="cat-new"]'));
await wait(40);
const newName = () => [modal().querySelector('#oa-new-n-mode').value, modal().querySelector('#oa-new-n-name').value,
                       modal().querySelector('#oa-new-n-name').disabled, modal().querySelector('#oa-new-n-mode').disabled];
out.new_collections = Array.from(modal().querySelectorAll('#oa-new-coll option')).map((o) => o.textContent.trim());
out.new_used = Array.from(modal().querySelectorAll('.card-note')).map((n) => n.textContent.trim()).find((t) => t.startsWith('Already on the output')) || '';
out.new_name_starts = newName();
/* None: the name is its own and has to be typed. A blank one posts nothing. */
modal().querySelector('#oa-new-coll').value = '';
await change(modal().querySelector('#oa-new-coll'));
out.new_name_by_hand = newName();
out.new_empty_note = !modal().querySelector('#oa-new-empty').hidden;
modal().querySelector('#oa-new-n-name').value = '';
await click(modalButton('Make it'));
out.new_blank = posts(mark);
modal().querySelector('#oa-new-n-name').value = ' Kids ';
modal().querySelector('#oa-new-at').value = `after:${row('Sports').dataset.cat}`;
await click(modalButton('Make it'));
await wait(40);
out.new_posts = posts(mark);
/* A collection: nothing typed, the category takes the collection's name. The page then goes to
   the new category, which jsdom reports as navigation it does not do. */
mark = requests.length;
await click(d.querySelector('[data-act="cat-new"]'));
await wait(40);
ANSWER = { name: 'Films', url: '/iptv-output/arrange/9' };
await click(modalButton('Make it'));
await wait(40);
out.new_from_collection = posts(mark);
ANSWER = {};
if (modal()) await click(modalButton('Cancel'));

/* Deleting a category you made, with nothing in it: no destination to pick. */
mark = requests.length;
await click(row('Locals').querySelector('[data-act="cat-delete"]'));
out.delete_has_select = Boolean(modal().querySelector('#oa-del-to'));
await click(modalButton('Delete'));
await wait(40);
out.delete_posts = posts(mark);

/* The unrecorded notice records on a press. */
mark = requests.length;
await click(d.querySelector('[data-act="record"]'));
await wait(40);
out.record = since(mark);

/* Picking a login: its version swapped in, the address keeps it, and every write names it. */
mark = requests.length;
const who = d.getElementById('oa-who');
who.value = who.options[1].value;
await change(who);
out.login_address = w.location.search;
out.login_fetch = since(mark);
out.login_notice = d.querySelector('#oa-bar .notice-info').textContent.replace(/\s+/g, ' ').trim();
clearToast();
mark = requests.length;
await click(row('Games').querySelector('[data-act="cat-hide"]'));
await click(row('Locals').querySelector('[data-act="cat-delete"]'));
out.login_blocked = { posts: posts(mark), toast: toast(), modal: Boolean(modal()) };
mark = requests.length;
await click(row('News').querySelector('.row-acts > [data-act="cat-down"]'));
await wait(40);
out.login_move = posts(mark);
mark = requests.length;
await click(d.querySelector('[data-act="back-all"]'));
out.back_all_confirm = Boolean(modal());
await click(modalButton('Put everything back'));
await wait(40);
out.back_all = posts(mark);

/* ?show= opens the page on that chip: the IPTV Output page's Needs attention number links so. */
const dom2 = new JSDOM(EVERYONE, { runScripts: 'outside-only', pretendToBeVisual: true,
                                   url: 'http://localhost:5000/iptv-output/arrange?show=hidden', virtualConsole: vc });
fakeLayout(dom2.window);
dom2.window.scrollTo = () => {};
dom2.window.fetch = w.fetch;
JS.forEach((js) => dom2.window.eval(js));
await wait();
const d2 = dom2.window.document;
out.show_param = {
  active: Array.from(d2.querySelectorAll('#oa-chips .chip.active')).map((c) => c.dataset.show),
  rows: Array.from(d2.querySelectorAll('#oa-list .oa-catrow')).filter((r) => !r.hidden).map((r) => r.dataset.name),
};

/* On a phone a row's menu is the bottom sheet, and a pick in it acts on that row. */
dom2.window.MOBILE_MQ = { matches: true, addEventListener() {}, removeEventListener() {} };
const sportsRow = d2.querySelector('#oa-list .oa-catrow[data-name="Sports"]');
sportsRow.querySelector('.row-menu [data-menu]').dispatchEvent(new dom2.window.MouseEvent('click', { bubbles: true, cancelable: true }));
await wait();
const sheet = d2.querySelector('.modal .acct-sheet');
out.phone_sheet = {
  title: (d2.querySelector('.modal .modal-head h2') || { textContent: '' }).textContent.trim(),
  items: sheet ? Array.from(sheet.querySelectorAll('.sheet-act')).map((b) => b.textContent.trim()) : [],
  dropdown_open: !!d2.querySelector('.menu.open, .menu.show'),
};
const rename = sheet && Array.from(sheet.querySelectorAll('.sheet-act')).find((b) => b.textContent.trim() === 'Rename');
if (rename) rename.dispatchEvent(new dom2.window.MouseEvent('click', { bubbles: true, cancelable: true }));
await wait();
out.phone_sheet.after_pick = (d2.querySelector('.modal .modal-head h2') || { textContent: '' }).textContent.trim();

console.log(JSON.stringify(out));
