/* Drives the REAL page of a category of the owner's own (static/js/iptv-output-category.js and
   output-add.js over the markup the app rendered) in jsdom and prints what it observed as JSON:
   the blocks, the arrows, the writes, and the Add channels dialog. Called by
   tests/test_own_category_js.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; the add list's answers come from addable.json, held until
   released when asked), layout (jsdom_layout.mjs) and matchMedia. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const URL_ = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const ADDABLE = JSON.parse(fs.readFileSync(`${DIR}/addable.json`, 'utf8'));
const JS = ['util.js', 'filter-bar.js', 'column-picker.js', 'sort-menu.js', 'channel-table.js', 'output-add.js', 'iptv-output-name.js', 'iptv-output-category.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : '');

function open({ phone = false, query = '', html = HTML } = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { errors.push(e.message); });
  const dom = new JSDOM(html, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: `http://localhost:5000${URL_}${query}`, virtualConsole: vc });
  const w = dom.window;
  fakeLayout(w);
  w.scrollTo = () => {};
  w.matchMedia = () => ({ matches: phone, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
  const requests = [];
  const state = { answer: {}, hold: false, held: [], fail: '' };
  w.fetch = (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const path = String(url).replace('http://localhost:5000', '');
    requests.push({ method, path, body: opts.body ? JSON.parse(opts.body) : null });
    if (path.includes('/addable')) {
      const p = new URLSearchParams(path.split('?')[1]);
      const q = p.get('q');
      let sections = ADDABLE.sections.filter((s) => !p.get('kind') || s.kind === p.get('kind'));
      sections = sections.map((s) => ({ ...s, rows: s.rows.filter((r) => !q || r.name.toLowerCase().includes(q)) }));
      const answer = { ok: true, status: 200, statusText: 'x', json: () => Promise.resolve({ success: true, sections }) };
      if (!state.hold) return Promise.resolve(answer);
      state.hold = false;
      return new Promise((resolve) => { state.held.push(() => resolve(answer)); });
    }
    if (method !== 'GET' && state.fail) {
      return Promise.resolve({ ok: false, status: 400, statusText: 'x', json: () => Promise.resolve({ success: false, error: state.fail }) });
    }
    return Promise.resolve({ ok: true, status: 200, statusText: 'x', text: () => Promise.resolve(HTML),
      json: () => Promise.resolve({ success: true, category: 'Sports', name: 'Real', ...state.answer }) });
  };
  w.previewFrom = () => {};
  JS.forEach((src) => w.eval(src));
  const d = w.document;
  return { w, d, errors, requests, state,
    click: async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(40); },
    change: async (el, on) => { el.checked = on; el.dispatchEvent(new w.Event('change', { bubbles: true })); await wait(40); },
    // Each row of the table: a block by its name, a channel as "  name" when it is under one.
    rows: () => [...d.querySelectorAll('#ct-tbody tr')].map((r) => (r.dataset.block ? `[${text(r.querySelector('.gd-name-link'))}]`
      : `${r.classList.contains('oc-under') ? '  ' : ''}${text(r.querySelector('.gd-c-name .row-name a, .gd-c-name .row-name span'))}`)),
    tr: (name) => [...d.querySelectorAll('#ct-tbody tr')].find((r) => text(r.querySelector('.gd-name-link, .row-name a, .row-name span')) === name),
    posts: (n) => requests.slice(n).filter((r) => r.method !== 'GET'),
    toast: () => text(d.getElementById('app-toast')),
    modal: () => d.querySelector('.modal'),
    button: (label) => [...d.querySelectorAll('.modal .modal-foot .btn')].find((b) => text(b).startsWith(label)) };
}

const out = {};
{
  const p = open();
  out.errors = p.errors;
  out.rows = p.rows();
  out.block_line = text(p.tr('Films').querySelector('.row-sub'));
  out.heads = [...p.d.querySelectorAll('#ct-thead th')].map(text).filter(Boolean);
  out.menu = [...p.tr('Films').querySelectorAll('.menu .menu-item')].map(text);
  out.inside_arrows = !!p.tr('Cinema').querySelector('[data-act="item-up"]');

  /* Folding a block hides its channels, writes nothing and says how many are still there. */
  let mark = p.requests.length;
  await p.click(p.tr('Films').querySelector('[data-act="fold"]'));
  out.folded = p.rows();
  out.fold_requests = p.requests.length - mark;
  await p.click(p.tr('Films').querySelector('[data-act="fold"]'));
  out.unfolded = p.rows();

  /* Sorted by a fact, the channels stand alone: no block has a place there. */
  await p.click(p.d.querySelector('#ct-sort-menu [data-sort-key="name"]'));
  out.by_name = p.rows();
  await p.click(p.d.querySelector('#ct-sort-menu [data-sort-key="num"]'));

  /* An arrow moves one place among the things in it: a whole block is one place. */
  mark = p.requests.length;
  await p.click(p.tr('Local 2').querySelector('[data-act="item-up"]'));
  out.up_past_block = p.posts(mark);
  mark = p.requests.length;
  await p.click(p.tr('Films').querySelector('[data-act="item-up"]'));
  out.block_up = p.posts(mark);

  /* A switch is this place's own: watched, it asks; the answer goes to the listing. */
  mark = p.requests.length;
  await p.change(p.tr('Cinema').querySelector('[data-act="item-on"]'), false);
  out.off_asks = text(p.modal().querySelector('.modal-body'));
  await p.click(p.button('Turn off'));
  out.off_posts = p.posts(mark);

  /* Rename of a channel in a block goes to that place alone. */
  mark = p.requests.length;
  await p.click(p.tr('Cinema').querySelector('[data-act="item-rename"]'));
  p.modal().querySelector('#ct-name-in').value = 'Movies One';
  await p.click(p.button('Save'));
  out.rename_posts = p.posts(mark);

  /* Take out: one added by hand, and a whole collection. */
  mark = p.requests.length;
  await p.click(p.tr('Local 1').querySelector('[data-act="item-out"]'));
  out.out_asks = text(p.modal().querySelector('.modal-body'));
  await p.click(p.button('Take it out'));
  out.out_posts = p.posts(mark);
  mark = p.requests.length;
  await p.click(p.tr('Films').querySelector('[data-act="item-out"]'));
  out.block_out_asks = text(p.modal().querySelector('.modal-body'));
  await p.click(p.button('Cancel'));
  out.block_out_cancelled = p.posts(mark);

  /* Add channels: nothing ticked says what adding does, and what is here is ticked and fixed. */
  await p.click(p.d.querySelector('[data-act="cat-add"]'));
  const m = () => p.modal();
  const list = () => [...m().querySelectorAll('.oa-add-row')].map((r) => text(r.querySelector('.row-name')));
  const box = (name) => [...m().querySelectorAll('.oa-add-row')].find((r) => text(r.querySelector('.row-name')) === name).querySelector('input');
  out.add_title = text(m().querySelector('.modal-head h2'));
  out.add_list = list();
  out.add_here = [box('Local 1').checked, box('Local 1').disabled];
  out.add_empty = [text(m().querySelector('#oa-add-stays')), p.button('Add').disabled];
  await p.change(box('News'), true);
  out.add_one = [text(m().querySelector('#oa-add-stays')), text(p.button('Add'))];
  /* A pick outlives a search that no longer shows it, and only the last search draws. */
  const type = (v) => { const el = m().querySelector('#oa-add-q'); el.value = v; el.dispatchEvent(new p.w.Event('input', { bubbles: true })); };
  p.state.hold = true;
  type('news');
  await wait(300);
  type('drama');
  await wait(300);
  out.search_list = list();
  p.state.held.forEach((go) => go());
  await wait(40);
  out.search_list_after_late = list();
  out.picked_still = text(m().querySelector('#oa-add-picked'));
  await p.change(box('Drama'), true);
  /* A refused add leaves the dialog and what was picked. */
  p.state.fail = 'It is gone.';
  await p.click(p.button('Add'));
  out.refused = [!!m(), text(p.button('Add')), p.button('Add').disabled, p.toast()];
  p.state.fail = '';
  p.state.answer = { added: 2, skipped: 0 };
  mark = p.requests.length;
  await p.click(p.button('Add'));
  await wait(60);
  out.add_posts = p.posts(mark);
  out.add_closed = !m();
  out.add_toast = p.toast();

  /* One of two could not be added yet, then one alone. */
  const add = async (names, answer) => {
    await p.click(p.d.querySelector('[data-act="cat-add"]'));
    for (const n of names) await p.change(box(n), true);
    p.state.answer = answer;
    await p.click(p.button('Add'));
    await wait(60);
    return p.toast();
  };
  out.add_some = await add(['News', 'HBO'], { added: 1, skipped: 1 });
  out.add_none = await add(['News'], { added: 0, skipped: 1 });

  /* A new search with one kind chosen takes the other kinds' old counts away. */
  await p.click(p.d.querySelector('[data-act="cat-add"]'));
  const counts = () => [...m().querySelectorAll('[data-kind-n]')].map((n) => `${n.dataset.kindN}${text(n)}`);
  out.counts_all = counts();
  await p.click(m().querySelector('[data-kind="merged"]'));
  out.counts_kind = counts();
  type('hbo');
  await wait(300);
  out.counts_new_search = counts();
}
{
  /* As many channels as one page draws, then a collection that holds nothing: its row is there. */
  const at = HTML.indexOf('id="ct-boot">') + 'id="ct-boot">'.length;
  const end = HTML.indexOf('</script>', at);
  const boot = JSON.parse(HTML.slice(at, end));
  const one = boot.items.find((r) => r.id);
  boot.items = Array.from({ length: 100 }, (_, i) => ({ ...one, id: 1000 + i, feed_id: 9000 + i, name: `Channel ${i}` }));
  boot.blocks = [{ ...boot.blocks[0], n: 0, sent: 0, range: [] }];
  boot.things = boot.items.map((r) => r.id).concat(boot.blocks[0].id);
  const p = open({ html: HTML.slice(0, at) + JSON.stringify(boot).replace(/</g, '\\u003c') + HTML.slice(end) });
  out.full_page_last = [p.rows().length, p.rows().at(-1)];
}
{
  const p = open({ query: '?add=1' });
  await wait(40);
  out.asked_open = [text(p.modal() && p.modal().querySelector('.modal-head h2')), p.w.location.search];
}
{
  /* Arranging for one login: what is in the category is locked, and says why. */
  const p = open({ html: HTML.replace('"login": {}', '"login": {"id": 7, "name": "Mom"}').replace('"login": null', '"login": {"id": 7, "name": "Mom"}') });
  out.login_locked = ['Films', 'Local 1'].map((n) => ['item-move', 'item-out', 'item-down'].map((a) => p.tr(n).querySelector(`.menu [data-act="${a}"]`).getAttribute('aria-disabled')));
  out.login_why = p.tr('Films').querySelector('.menu [data-act="item-move"]').dataset.why;
}
{
  const p = open({ phone: true });
  out.phone_errors = p.errors;
  out.phone_rows = p.rows();
  await p.click(p.tr('Films').querySelector('[data-menu]'));
  out.phone_sheet = [...p.d.querySelectorAll('.modal .sheet-act')].map(text);
}
console.log(JSON.stringify(out));
