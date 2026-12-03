/* Drives the REAL page of one IPTV output category (static/js/iptv-output-category.js with
   filter-bar.js and column-picker.js over the markup the app rendered) in jsdom and prints what
   it observed as JSON: a desktop pass over the table, then a phone pass over the cards. Called by
   tests/test_iptv_output_category_js.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; a GET of the page answers the same render), layout
   (jsdom_layout.mjs) and, for the phone pass, matchMedia. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const URL_ = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const JS = ['util.js', 'filter-bar.js', 'column-picker.js', 'iptv-output-category.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

function open(phone) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { errors.push(e.message); });
  const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: `http://localhost:5000${URL_}`, virtualConsole: vc });
  const w = dom.window;
  fakeLayout(w);
  w.scrollTo = () => {};
  w.matchMedia = () => ({ matches: phone, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
  const requests = [];
  const state = { answer: {} };
  w.fetch = (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const path = String(url).replace('http://localhost:5000', '');
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ method, path, body });
    return Promise.resolve({ ok: true, status: 200, statusText: 'x',
      json: () => Promise.resolve({ success: true, name: body && body.name ? body.name : 'Real', renamed: !!(body && body.name),
                                    category: 'News', manual: false, cut: 0, ...state.answer }),
      text: () => Promise.resolve(HTML) });
  };
  // live-preview.js is not loaded: Preview is asserted by what it hands it.
  w.previewFrom = (el) => { requests.push({ method: 'PREVIEW', path: el.dataset.feed ? `feed:${el.dataset.feed}` : `channel:${el.dataset.channel}`, body: null }); };
  JS.forEach((src) => w.eval(src));
  return { w, d: w.document, errors, requests, state };
}

const out = {};
{
  const { w, d, errors, requests, state } = open(false);
  out.errors = errors;
  const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(); };
  const change = async (el) => { el.dispatchEvent(new w.Event('change', { bubbles: true })); await wait(40); };
  const type = (el, value) => { el.value = value; el.dispatchEvent(new w.Event('input', { bubbles: true })); };
  const heads = () => Array.from(d.querySelectorAll('#ct-thead th')).map((th) => th.textContent.trim());
  const names = () => Array.from(d.querySelectorAll('#ct-tbody tr .gd-c-name')).map((td) => td.querySelector('a, span').textContent.trim());
  const tr = (name) => Array.from(d.querySelectorAll('#ct-tbody tr')).find((r) => r.querySelector('.gd-c-name').textContent.includes(name));
  const posts = (n) => requests.slice(n).filter((r) => r.method !== 'GET').map((r) => ({ method: r.method, path: r.path, body: r.body }));
  const toast = () => (d.getElementById('app-toast') || { textContent: '' }).textContent.trim();
  const modal = () => d.querySelector('.modal');
  const modalButton = (label) => Array.from(modal().querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === label);

  /* The table: # and Channel, the five columns in their default order, then the buttons. */
  out.heads = heads();
  out.names = names();
  out.count = d.getElementById('ct-count').textContent;
  out.statuses = Array.from(d.querySelectorAll('#ct-tbody tr')).map((r) => r.querySelector('.badge')?.textContent.trim() || '');
  out.cards_on_desktop = d.querySelectorAll('#ct-list .gm-card').length;
  out.arrows_live = !tr('Bravo').querySelector('[data-act="item-down"]').disabled;

  /* A header sorts; while sorted by anything but # the arrows wait and say why. */
  await click(d.querySelector('#ct-thead th[data-k="status"]'));
  out.by_status = names();
  out.arrow_waits = tr('Bravo').querySelector('[data-act="item-down"]').disabled;
  out.arrow_wait_tip = tr('Bravo').querySelector('[data-act="item-down"]').dataset.tip;
  await click(d.querySelector('#ct-thead th[data-k="status"]'));
  out.by_status_desc = names();
  await click(d.querySelector('#ct-thead th[data-k="name"]'));
  await click(d.querySelector('#ct-thead th[data-k="name"]'));
  out.by_name_desc = names();
  await click(d.querySelector('#ct-thead th[data-k="num"]'));

  /* The search, and the + Filter bar's Status. */
  type(d.getElementById('ct-q'), 'ech');
  out.searched = names();
  out.searched_count = d.getElementById('ct-count').textContent;
  type(d.getElementById('ct-q'), '');
  await click(d.querySelector('#ct-fmenu [data-fdim="status"]') || d.getElementById('ct-filter-add'));
  if (!d.querySelector('#ct-fmenu [data-fval="off"]')) await click(d.querySelector('#ct-fmenu [data-fdim="status"]'));
  await click(d.querySelector('#ct-fmenu [data-fval="off"]'));
  out.filtered = names();
  out.filter_chips = Array.from(d.querySelectorAll('#ct-chips .chip')).map((c) => c.textContent.replace(/\s+/g, ' ').trim()).filter((t) => !t.startsWith('+'));
  await click(d.querySelector('#ct-fmenu [data-fval="off"]'));
  out.unfiltered = names();

  /* Columns: turning one off redraws the table and saves the layout for the user. */
  let mark = requests.length;
  const score = Array.from(d.querySelectorAll('#ct-colmenu .col-item')).find((l) => l.textContent.includes('Score')).querySelector('input');
  score.checked = false;
  score.dispatchEvent(new w.Event('change', { bubbles: true }));
  await wait(40);
  out.heads_without_score = heads();
  out.column_save = posts(mark);
  out.column_items = Array.from(d.querySelectorAll('#ct-colmenu .col-item')).map((l) => l.textContent.trim());

  /* An arrow moves a channel one place; on a sorted category the toast says it is Manual now. */
  mark = requests.length;
  state.answer = { manual: true };
  await click(tr('Echo').querySelector('[data-act="item-up"]'));
  await wait(40);
  out.up_echo = posts(mark);
  out.manual_toast = toast();
  state.answer = {};
  mark = requests.length;
  await click(tr('Bravo').querySelector('[data-act="item-down"]'));
  await wait(40);
  out.down_bravo = posts(mark);

  /* A channel's switch: off with someone watching asks first; on posts at once. */
  mark = requests.length;
  const sw = tr('Bravo').querySelector('[data-act="item-on"]');
  sw.checked = false;
  await change(sw);
  out.off_confirm = modal() ? modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim() : '';
  await click(modalButton('Turn off'));
  await wait(40);
  out.off_posts = posts(mark);
  mark = requests.length;
  const csw = tr('Charlie').querySelector('[data-act="item-on"]');
  csw.checked = true;
  await change(csw);
  out.on_posts = posts(mark);

  /* Preview hands its button to the shared player; one that cannot play says why first. */
  mark = requests.length;
  await click(tr('Bravo').querySelector('[data-act="preview"]'));
  out.preview = requests.slice(mark).map((r) => r.path);

  /* Rename and Move to another category, from a channel's menu. */
  mark = requests.length;
  await click(tr('Bravo').querySelector('[data-act="item-rename"]'));
  out.rename_title = modal().querySelector('.modal-head h2').textContent;
  modal().querySelector('#ct-name-in').value = 'Bravo East';
  await click(modalButton('Save'));
  await wait(40);
  out.rename_posts = posts(mark);
  mark = requests.length;
  await click(tr('Bravo').querySelector('[data-act="item-move"]'));
  const sel = (id) => modal().querySelector(id);
  const opts = (id) => Array.from(sel(id).options).map((o) => o.textContent.trim());
  out.move_cats = opts('#ct-move-cat');
  out.move_at_here = opts('#ct-move-at');
  sel('#ct-move-cat').value = sel('#ct-move-cat').options[0].value;
  sel('#ct-move-cat').dispatchEvent(new w.Event('change', { bubbles: true }));
  out.move_at_other = opts('#ct-move-at');
  await click(modalButton('Move'));
  await wait(40);
  out.move_posts = posts(mark);

  /* Players get them by: leaving the provider's order needs no confirm, a key posts its sort. */
  mark = requests.length;
  const order = d.getElementById('ct-order');
  order.value = 'score';
  await change(order);
  out.sort_posts = posts(mark);

  /* Hiding the category from the bar's menu, with someone watching, asks first. */
  mark = requests.length;
  await click(d.querySelector('#ct-bar .menu [data-act="cat-hide"]'));
  out.hide_confirm = modal() ? modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim() : '';
  await click(modalButton('Hide'));
  await wait(40);
  out.hide_posts = posts(mark);
}
{
  /* A phone: one card per channel, its switch and Preview in its menu, and the Sort sheet. */
  const { w, d, errors } = open(true);
  out.phone_errors = errors;
  out.phone_cards = Array.from(d.querySelectorAll('#ct-list .gm-card .gm-name')).map((n) => n.textContent.trim());
  out.phone_table_rows = d.querySelectorAll('#ct-tbody tr').length;
  out.phone_menu = Array.from(d.querySelectorAll('#ct-list .gm-card')[0].querySelectorAll('.menu .menu-item')).map((b) => b.textContent.trim());
  out.phone_charlie_badge = Array.from(d.querySelectorAll('#ct-list .gm-card'))[1].querySelector('.gm-flags').textContent.trim();
  d.getElementById('ct-chip-sort').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await wait();
  out.phone_sort_sheet = Array.from(d.querySelectorAll('.modal .sheet-act')).map((b) => b.textContent.trim());
}
console.log(JSON.stringify(out));
