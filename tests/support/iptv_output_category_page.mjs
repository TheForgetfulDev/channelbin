/* Drives the REAL page of one IPTV output category (static/js/iptv-output-category.js with
   filter-bar.js and column-picker.js over the markup the app rendered) in jsdom and prints what
   it observed as JSON: a desktop pass over the table, then a phone pass over the same rows, which
   are the phone's cards (.pcard). Called by
   tests/test_iptv_output_category_js.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; a GET of the page answers the same render), layout
   (jsdom_layout.mjs) and, for the phone pass, matchMedia. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const URL_ = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const JS = ['util.js', 'filter-bar.js', 'column-picker.js', 'sort-menu.js', 'channel-table.js', 'iptv-output-name.js', 'iptv-output-category.js']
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
  out.leads = Array.from(d.querySelectorAll('#ct-tbody tr td.pc-lead .logo-tile')).map((t) => t.textContent.trim());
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

  /* Sort is the headers' other way in: one order, named on its button. */
  await click(d.querySelector('#ct-sort-menu [data-sort-key="name"]'));
  out.sort_menu_names = names();
  out.sort_menu_words = d.getElementById('ct-sort-btn').textContent.trim();
  out.sort_menu_head = d.querySelector('#ct-thead th.sorted').dataset.k;
  await click(d.querySelector('#ct-sort-menu [data-sort-key="num"]'));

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

  /* On ChannelBin TV: the switch, the hours, and hours that will not do, which send nothing. */
  mark = requests.length;
  const tvHide = d.getElementById('ct-tv-hide');
  tvHide.focus();
  tvHide.checked = true;
  await change(tvHide);
  out.tv_focus = d.activeElement.id;
  const tvHours = async (v) => { const el = d.getElementById('ct-tv-hours'); el.value = v; await change(el); };
  await tvHours('3');
  await tvHours('49');
  out.tv_bad_hours = toast();
  out.tv_posts = posts(mark);
  /* Sort by event start is on a league's own category alone, so it is put on this one here. */
  mark = requests.length;
  const tvSort = Object.assign(d.createElement('input'), { type: 'checkbox', id: 'ct-tv-sort', checked: true });
  d.getElementById('ct-tvcard').append(tvSort);
  state.answer = { name: 'NHL', sort: true };
  await change(tvSort);
  state.answer = {};
  out.tv_sort_toast = toast();
  out.tv_sort_posts = posts(mark);
  mark = requests.length;
  out.tv_hours_said = [];
  for (const [hide, one_row, hours] of [[false, true, 3], [true, true, 1], [true, false, 0]]) {
    state.answer = { name: 'NHL', hide, one_row, name_games: false, hours };
    await tvHours(String(hours));
    out.tv_hours_said.push(toast());
  }
  state.answer = {};
  /* And the two about games, which are on the same categories. */
  out.tv_games = [];
  for (const [id, key] of [['ct-tv-names', 'name_games'], ['ct-tv-one-row', 'one_row']]) {
    for (const checked of [true, false]) {
      mark = requests.length;
      const input = Object.assign(d.createElement('input'), { type: 'checkbox', id, checked });
      d.getElementById('ct-tvcard').append(input);
      state.answer = { name: 'NHL', [key]: checked };
      await change(input);
      state.answer = {};
      out.tv_games.push([posts(mark), toast()]);
      input.remove();
    }
  }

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
  out.order_words = d.getElementById('ct-order-btn').textContent.trim();
  out.order_keys = Array.from(d.querySelectorAll('#ct-order-menu .sort-key')).map((b) => b.textContent.trim());
  mark = requests.length;
  await click(d.querySelector('#ct-order-menu [data-sort-key="score"]'));
  await wait(40);
  out.sort_posts = posts(mark);

  /* Hiding the category from the bar's menu, with someone watching, asks first. */
  mark = requests.length;
  await click(d.querySelector('#ct-head .menu [data-act="cat-hide"]'));
  out.hide_confirm = modal() ? modal().querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim() : '';
  await click(modalButton('Hide'));
  await wait(40);
  out.hide_posts = posts(mark);
}
{
  /* A phone: the same rows are the cards; what a card shows is its .pc-* cells, and inside them
     what is not .pc-desk. */
  const { w, d, errors, requests } = open(true);
  out.phone_errors = errors;
  const rows = Array.from(d.querySelectorAll('#ct-tbody tr'));
  const seen = (el) => {
    const c = el.cloneNode(true);
    c.querySelectorAll('.pc-desk').forEach((x) => x.remove());
    return c.textContent.replace(/\s+/g, ' ').trim();
  };
  out.phone_cards = rows.map((r) => r.querySelector('td.pc-main .row-name').textContent.trim());
  out.phone_lines = rows.map((r) => seen(r.querySelector('td.pc-main .row-sub.pc-only')));
  out.phone_menu = Array.from(rows[0].querySelectorAll('td.pc-menu .menu .menu-item')).map((b) => b.textContent.trim());
  const menuCell = rows[0].querySelector('td.pc-menu').cloneNode(true);
  menuCell.querySelectorAll('.pc-desk, .menu').forEach((x) => x.remove());
  out.phone_menu_buttons = Array.from(menuCell.querySelectorAll('button')).map((b) => b.getAttribute('aria-label'));
  out.phone_charlie_badge = seen(rows[1].querySelector('td.pc-chips'));
  out.phone_bravo_chips = seen(rows[0].querySelector('td.pc-chips'));
  out.phone_sort_menu = Array.from(d.querySelectorAll('#ct-sort-menu .sort-key')).map((b) => b.textContent.trim());
  /* A row's menu and the category's own open as the bottom sheet, and a pick runs on the row. */
  const tap = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(); };
  await tap(rows[0].querySelector('td.pc-menu [data-menu]'));
  const sheet = () => d.querySelector('.modal');
  out.phone_sheet_title = sheet() ? sheet().querySelector('.modal-head h2').textContent.trim() : '';
  out.phone_sheet = sheet() ? Array.from(sheet().querySelectorAll('.sheet-act')).map((b) => b.textContent.trim()) : [];
  out.phone_dropdown_open = !!d.querySelector('.menu.open, .menu.show');
  const mark = requests.length;
  const prev = sheet() && Array.from(sheet().querySelectorAll('.sheet-act')).find((b) => b.textContent.trim() === 'Preview');
  if (prev) await tap(prev);
  out.phone_sheet_preview = requests.slice(mark).map((r) => r.path);
  await tap(d.querySelector('#ct-head .ph-acts > .menu-wrap > [data-menu]'));
  out.phone_head_sheet_title = sheet() ? sheet().querySelector('.modal-head h2').textContent.trim() : '';
  out.phone_head_sheet = sheet() ? Array.from(sheet().querySelectorAll('.sheet-act')).map((b) => b.textContent.trim()) : [];
}
console.log(JSON.stringify(out));
