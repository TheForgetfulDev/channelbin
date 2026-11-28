/* Drives the REAL Arrange page (static/js/iptv-output-arrange.js over the markup the app
   rendered) in jsdom and prints what it observed as JSON. Called by
   tests/test_iptv_output_arrange_js.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; a GET of the page answers the same render) and layout
   (jsdom_layout.mjs). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const JS = ['util.js', 'iptv-output-arrange.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { errors.push(e.message); });
const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                              url: 'http://localhost:5000/iptv-output/arrange', virtualConsole: vc });
const w = dom.window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
const requests = [];
const REFUSE = new Set();
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = String(url).replace('http://localhost:5000', '');
  const body = opts.body ? JSON.parse(opts.body) : null;
  requests.push({ method, path, body });
  const json = (status, payload) => Promise.resolve({ ok: status < 400, status, statusText: 'x',
    json: () => Promise.resolve(payload), text: () => Promise.resolve(HTML) });
  if (REFUSE.has(path)) return json(409, { error: 'Refused by the server.' });
  if (method === 'POST') return json(200, { success: true, name: body && body.name ? body.name : 'Real', renamed: !!(body && body.name) });
  return json(200, { success: true });
};
w.eval(JS[0]);
w.eval(JS[1]);

const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(); };
const type = (el, value) => { el.value = value; el.dispatchEvent(new w.Event('input', { bubbles: true })); };
const cards = () => Array.from(d.querySelectorAll('#oa-list .oa-cat'));
const openCards = () => cards().filter((c) => c.classList.contains('open')).map((c) => c.dataset.name);
const shownCards = () => cards().filter((c) => !c.hidden).map((c) => c.dataset.name);
const shownRows = () => Array.from(d.querySelectorAll('#oa-list tr[data-item]')).filter((tr) => !tr.hidden && !tr.closest('.oa-cat').hidden).map((tr) => tr.dataset.name);
const modal = () => d.querySelector('.modal');
const modalButton = (label) => Array.from(modal().querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === label);
const since = (n) => requests.slice(n).map((r) => ({ method: r.method, path: r.path, body: r.body }));
const toast = () => (d.getElementById('app-toast') || { textContent: '' }).textContent.trim();
const row = (name) => d.querySelector(`#oa-list tr[data-real="${name}"]`);
const card = (name) => d.querySelector(`#oa-list .oa-cat[data-name="${name}"]`);
const out = { errors };

/* Closed to start, nothing filtered; a toggle opens one, Open all opens every one. */
out.open_at_start = openCards();
out.fold_text = d.querySelector('[data-act="fold"]').textContent.trim();
await click(cards()[1].querySelector('[data-act="toggle"]'));
out.open_after_toggle = openCards();
out.toggle_expanded = cards()[1].querySelector('[data-act="toggle"]').getAttribute('aria-expanded');
await click(d.querySelector('[data-act="fold"]'));
out.fold_text_after_toggle = d.querySelector('[data-act="fold"]').textContent.trim();
await click(d.querySelector('[data-act="fold"]'));
out.open_after_open_all = openCards();
await click(d.querySelector('[data-act="fold"]'));
await click(cards()[1].querySelector('[data-act="toggle"]'));

/* The search matches a row's either name; the chip keeps renamed rows only. */
const q = d.getElementById('oa-q');
type(q, 'alpha | hd');
out.searched_rows = shownRows();
out.searched_cards = shownCards();
out.searched_open = openCards();
type(q, 'zzz');
out.none_shown = !d.getElementById('oa-none').hidden;
type(q, '');
await click(d.querySelector('[data-show="renamed"]'));
out.renamed_rows = shownRows();
await click(d.querySelector('[data-show="off"]'));
out.off_rows = shownRows();
await click(d.querySelector('[data-show="all"]'));
out.open_after_filters = openCards();

/* Rename a channel: the dialog holds the name a player gets now and the real one; Save posts
   the trimmed name, then the page is swapped and the open category stays open. */
let mark = requests.length;
await click(row('Bravo').querySelector('[data-act="item-rename"]'));
out.item_dialog = modal() ? { title: modal().querySelector('h2').textContent.trim(),
                              value: modal().querySelector('#oa-name-in').value,
                              body: modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
                              buttons: Array.from(modal().querySelectorAll('.modal-foot .btn')).map((b) => b.textContent.trim()) } : null;
modal().querySelector('#oa-name-in').value = '   ';
await click(modalButton('Save'));
out.blank_posts = since(mark);
out.blank_toast = toast();
modal().querySelector('#oa-name-in').value = '  Bravo East ';
await click(modalButton('Save'));
await wait(40);
out.item_save = since(mark);
out.modal_closed = !modal();
out.open_after_save = openCards();
out.save_toast = toast();

/* A renamed channel's "Use the real name", from the menu: null clears. */
mark = requests.length;
await click(row('ALPHA | HD').querySelector('[data-act="item-clear"]'));
await wait(40);
out.item_clear = since(mark);

/* The dialog of a renamed channel offers the way back too. */
mark = requests.length;
await click(row('ALPHA | HD').querySelector('[data-act="item-rename"]'));
out.renamed_dialog_buttons = Array.from(modal().querySelectorAll('.modal-foot .btn')).map((b) => b.textContent.trim());
await click(modalButton('Use the real name'));
await wait(40);
out.dialog_clear = since(mark);

/* ChannelBin's own channel: no dialog, the reason in a toast, nothing posted. */
mark = requests.length;
const pip = d.querySelector('#oa-list [data-act="item-rename"][aria-disabled="true"]');
await click(pip);
out.pip_modal = Boolean(modal());
out.pip_posts = since(mark);
out.pip_toast = toast();

/* A renamed category's way back, and the unrecorded notice's button. */
mark = requests.length;
await click(card('News').querySelector('[data-act="cat-clear"]'));
await wait(40);
out.cat_clear = since(mark);
mark = requests.length;
await click(d.querySelector('[data-act="record"]'));
await wait(40);
out.record = since(mark);

/* A category's rename, and a refusal kept in the dialog with the server's words. */
const cat = card('News');
mark = requests.length;
REFUSE.add(`/api/iptv-output/arrange/categories/${cat.dataset.cat}/name`);
await click(cat.querySelector('[data-act="cat-rename"]'));
out.cat_dialog_body = modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim();
modal().querySelector('#oa-name-in').value = 'Sports';
await click(modalButton('Save'));
await wait(40);
out.cat_refused = { posts: since(mark), modal_open: Boolean(modal()), toast: toast() };
await click(modalButton('Cancel'));
REFUSE.clear();

/* A category's arrows step past the categories a player is not sent; with none sent that way
   they move one place. While a search is on they say why and post nothing. */
const arrow = async (name, act) => {
  const m = requests.length;
  await click(card(name).querySelector(`[data-act="${act}"]`));
  await wait(40);
  return since(m).filter((r) => r.method === 'POST');
};
out.down_news = await arrow('News', 'cat-down');
out.down_sports = await arrow('Sports', 'cat-down');
out.up_locals = await arrow('Locals', 'cat-up');
out.up_sports = await arrow('Sports', 'cat-up');
out.top_locals = await arrow('Locals', 'cat-top');
type(q, 'bravo');
out.filtered_arrow = await arrow('Sports', 'cat-down');
out.filtered_toast = toast();
type(q, '');

/* A channel's arrows inside its category step past the channels a player is not sent (Charlie
   is off); top and bottom from its menu. While a search is on they post nothing. */
const rowAct = async (name, act) => {
  const m = requests.length;
  await click(row(name).querySelector(`[data-act="${act}"]`));
  await wait(40);
  return since(m).filter((r) => r.method === 'POST');
};
out.item_down_bravo = await rowAct('Bravo', 'item-down');
out.item_up_echo = await rowAct('Echo', 'item-up');
out.item_down_charlie = await rowAct('Charlie', 'item-down');
out.item_up_charlie = await rowAct('Charlie', 'item-up');
out.item_top_echo = await rowAct('Echo', 'item-top');
out.item_bottom_bravo = await rowAct('Bravo', 'item-bottom');
out.item_up_disabled = row('Bravo').querySelector('[data-act="item-up"]').disabled;
out.item_down_disabled = row('Echo').querySelector('[data-act="item-down"]').disabled;
type(q, 'echo');
if (d.getElementById('app-toast')) d.getElementById('app-toast').textContent = '';
out.item_filtered = await rowAct('Echo', 'item-up');
out.item_filtered_toast = toast();
type(q, '');

/* Move to...: every recorded category, and "Where in it" follows the category picked. */
mark = requests.length;
await click(row('Bravo').querySelector('[data-act="item-move"]'));
const sel = (id) => modal().querySelector(id);
const opts = (id) => Array.from(sel(id).options).map((o) => o.textContent.trim());
out.move_cats = opts('#oa-move-cat');
out.move_at_here = opts('#oa-move-at');
const pick = (id, value) => { sel(id).value = value; sel(id).dispatchEvent(new w.Event('change', { bubbles: true })); };
pick('#oa-move-cat', card('News').dataset.cat);
out.move_at_news = opts('#oa-move-at');
pick('#oa-move-at', Array.from(sel('#oa-move-at').options).find((o) => o.textContent.includes('Alpha')).value);
await click(modalButton('Move'));
await wait(40);
out.move_posts = since(mark);
out.move_closed = !modal();

/* New category: a name and a place in the list. A blank name posts nothing. */
mark = requests.length;
await click(d.querySelector('[data-act="cat-new"]'));
await click(modalButton('Make it'));
out.new_blank = since(mark);
sel('#oa-new-name').value = ' Kids ';
sel('#oa-new-at').value = `after:${card('Sports').dataset.cat}`;
await click(modalButton('Make it'));
await wait(40);
out.new_posts = since(mark);

/* Deleting a category you made, with nothing in it: no destination to pick. */
mark = requests.length;
await click(card('Locals').querySelector('[data-act="cat-delete"]'));
out.delete_has_select = Boolean(sel('#oa-del-to'));
out.delete_body = modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim();
await click(modalButton('Delete'));
await wait(40);
out.delete_posts = since(mark);

/* "It is fine here" and "They are fine". */
mark = requests.length;
await click(row('Bravo').querySelector('[data-act="item-fine"]'));
await wait(40);
await click(d.querySelector('[data-act="all-fine"]'));
await wait(40);
out.fine_posts = since(mark).filter((r) => r.method === 'POST');

console.log(JSON.stringify(out));
