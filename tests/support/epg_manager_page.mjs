/* Drives the REAL /epg-manager page in jsdom and prints what it observed as JSON. Called by
   tests/test_epg_manager_page_js.py, which owns every assertion - this file only reports.

   Real: the page the Flask app rendered, every GET answer it gave (routes.json, keyed by path
   and query), util.js, dropdown.js and the two EPG Manager scripts. Faked: the network, which
   answers from routes.json and records every POST, and matchMedia, which reports a phone when
   a scenario asks for one.

   argv: <fixture dir> <repo root> */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const ROUTES = JSON.parse(fs.readFileSync(`${DIR}/routes.json`, 'utf8'));
const META = JSON.parse(fs.readFileSync(`${DIR}/meta.json`, 'utf8'));
const JS = ['util.js', 'dropdown.js', 'epg-manager.js', 'epg-manager-page.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

function boot({ phone = false, list = false, tab = null } = {}) {
  const errors = [];
  const warnings = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  vc.on('warn', (...a) => warnings.push(a.map(String).join(' ')));
  const gets = [];
  const posts = [];
  const respond = (status, payload) => Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => 'application/json' },
    json: () => Promise.resolve(payload),
    text: () => Promise.resolve(JSON.stringify(payload)),
  });
  const fetchStub = (target, opts = {}) => {
    const url = new URL(String(target), `http://localhost:5000${META.path}`);
    const key = url.pathname + url.search;
    if ((opts.method || 'GET').toUpperCase() !== 'GET') {
      posts.push({ path: url.pathname, body: JSON.parse(opts.body || '{}') });
      return respond(200, { success: true, message: 'Done.', changed: 1, skipped: 0, accepted: 1, applied: 1 });
    }
    gets.push(key);
    if (key in ROUTES) return respond(200, ROUTES[key]);
    if (url.pathname in ROUTES) return respond(200, ROUTES[url.pathname]);
    return respond(404, { error: `no fixture for ${key}` });
  };
  // The list of accounts is what the page opens on with no account or provider in its address.
  const page = list ? PAGE.replace(/(<script type="application\/json" id="em-boot">)(.*?)(<\/script>)/s, (_m, a, body, z) => {
    const b = JSON.parse(body);
    b.scope = { account: null, provider: null };
    b.tab = tab;
    return a + JSON.stringify(b) + z;
  }) : PAGE;
  const dom = new JSDOM(page, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: `http://localhost:5000${list ? '/epg-manager' : META.path}`,
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = fetchStub;
      w.matchMedia = (query) => ({
        media: query, matches: phone, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const { window } = dom;
  const { document } = window;
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = () => {};
  JS.forEach((src) => window.eval(src));
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));
  const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);
  return {
    window, document, errors, warnings, gets, posts, $, $$, text,
    settle: () => new Promise((r) => setTimeout(r, 80)),
    click: (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true })),
    tab: async function tab(name) { this.click($(`[data-tab="${name}"]`)); await this.settle(); },
    // Every cell of every phone-reflowing table on the page, and the ones with no label.
    unlabeled: () => $$('table.tbl-cards tbody td').filter((td) => !td.hasAttribute('data-label')
      && !td.closest('tr').classList.contains('em-peek-row')).map((td) => text(td).slice(0, 60)),
    modal: () => {
      const all = $$('.modal');
      const m = all[all.length - 1];
      return m ? { title: text(m.querySelector('.modal-head')), body: text(m.querySelector('.modal-body')),
        items: Array.from(m.querySelectorAll('.confirm-list li')).map(text),
        buttons: Array.from(m.querySelectorAll('.modal-foot .btn')).map(text) } : null;
    },
    confirm: function confirm() {
      const all = $$('.modal');
      const btns = Array.from(all[all.length - 1].querySelectorAll('.modal-foot .btn'));
      this.click(btns[btns.length - 1]);
    },
  };
}

const out = {};
const record = async (name, fn) => {
  let c = null;
  try {
    out[name] = await fn((...a) => { c = boot(...a); return c; });
    out[name].errors = c.errors;
    out[name].warnings = c.warnings;
  } catch (e) {
    out[name] = { error: `${e.message}\n${e.stack}`, errors: c ? c.errors : [] };
  } finally {
    if (c) c.window.close();
  }
};

await record('sources', async (go) => {
  const c = go();
  await c.settle();
  return {
    gets: c.gets,
    tabs: c.$$('[data-tab]').map((t) => t.dataset.tab),
    active: c.$('.tab.active') ? c.$('.tab.active').dataset.tab : null,
    todoCount: c.text(c.$('[data-tab="todo"] .count')),
    heads: c.$$('.em-cmp-src .em-src-name').map(c.text),
    metrics: c.$$('.em-cmp tbody tr').map((r) => r.dataset.metric),
    stars: c.$$('.em-cmp .em-star').length,
    reachRows: c.$$('.em-reach tbody tr').length,
    unlabeled: c.unlabeled(),
    // style.css hides whole regions by [data-section] on other pages; a card here that
    // carried one would be hidden by them (dev/docs/BUGS.md 2026-11-30 @ 09:58:49 AM).
    dataSections: c.$$('#em-root [data-section]').map((el) => el.dataset.section),
    scope: c.text(c.$('.em-scope')),
    url: c.window.location.search,
  };
});

await record('accounts_list', async (go) => {
  const c = go({ list: true });
  await c.settle();
  const rows = () => c.$$('#em-accounts .em-acct').map((r) => ({
    name: c.text(r.querySelector('.row-name')), sub: c.text(r.querySelector('.row-sub')),
    todo: c.text(r.querySelector('.row-check')), dim: r.classList.contains('row-dim'),
    chip: c.text(r.querySelector('.row-chips')),
  }));
  const first = {
    bands: c.$$('#em-accounts .band').map((b) => ({ name: c.text(b.querySelector('.band-name')), note: c.text(b.querySelector('.band-note')),
      act: c.text(b.querySelector('.em-band-act')) })),
    rows: rows(), tabs: c.$$('[data-tab]').length, scope_bar: Boolean(c.$('.em-scope')), url: c.window.location.search,
    gets: c.gets.slice(),
  };
  // A row opens its account: the picker bar, the tabs and the account's own data.
  c.click(c.$$('#em-accounts .em-acct')[0]);
  await c.settle();
  const opened = { tabs: c.$$('[data-tab]').length, every: c.text(c.$('.em-every')), url: c.window.location.search, accounts: Boolean(c.$('#em-accounts')) };
  // Every account goes back.
  c.click(c.$('.em-every'));
  await c.settle();
  const back = { accounts: Boolean(c.$('#em-accounts')), tabs: c.$$('[data-tab]').length, url: c.window.location.search };
  // A row of an account reading no source says so and stays on the list.
  const gamma = c.$$('#em-accounts .em-acct').find((r) => c.text(r.querySelector('.row-name')) === 'Gamma');
  c.click(gamma);
  await c.settle();
  const toast = c.text(c.$('.toast'));
  const stayed = Boolean(c.$('#em-accounts'));
  // A provider band's button opens that provider's accounts together.
  c.click(c.$('.em-band-act'));
  await c.settle();
  const provider = { url: c.window.location.search, card: c.text(c.$('#em-sources .card-head h2')) };
  return { first, opened, back, toast, stayed, provider };
});

// A link to Similar schedules (a group's What's on, the dashboard, Maintenance) has no account
// in it, and still lands on the tab, with the first account's data behind it.
await record('similar_landing', async (go) => {
  const c = go({ list: true, tab: 'similar' });
  await c.settle();
  return { list: Boolean(c.$('#em-accounts')), active: c.$('.tab.active') ? c.$('.tab.active').dataset.tab : null,
           every: Boolean(c.$('.em-every')), url: c.window.location.search };
});

await record('phone', async (go) => {
  const c = go({ phone: true });
  await c.settle();
  return {
    cardRows: c.$$('.em-rows tbody tr').length,
    hasColumns: Boolean(c.$('.em-cmp')),
    unlabeled: c.unlabeled(),
  };
});

await record('todo', async (go) => {
  const c = go();
  await c.settle();
  await c.tab('todo');
  return {
    groups: c.$$('.em-todo-group').map((g) => g.dataset.group),
    items: c.$$('.em-todo').map((li) => ({ kind: li.dataset.kind, head: c.text(li.querySelector('.em-todo-head')),
      sub: c.text(li.querySelector('.em-todo-sub')),
      buttons: Array.from(li.querySelectorAll('.em-todo-acts .btn')).map(c.text) })),
    url: c.window.location.search,
  };
});

await record('useBetter', async (go) => {
  const c = go();
  await c.settle();
  await c.tab('todo');
  c.click(c.$('[data-act="use-better"]'));
  await c.settle();
  const modal = c.modal();
  c.confirm();
  await c.settle();
  return { modal, posts: c.posts };
});

await record('acceptAll', async (go) => {
  const c = go();
  await c.settle();
  await c.tab('todo');
  c.click(c.$('[data-act="accept-all"]'));
  await c.settle();
  return { gets: c.gets.filter((g) => g.includes('/name-matches')), modal: c.modal() };
});

await record('stopShared', async (go) => {
  const c = go();
  await c.settle();
  await c.tab('todo');
  c.click(c.$('[data-act="stop-shared"]'));
  await c.settle();
  const modal = c.modal();
  c.confirm();
  await c.settle();
  return { modal, posts: c.posts };
});

await record('move', async (go) => {
  const c = go();
  await c.settle();
  const btn = c.$$('[data-act="move"][data-dir="up"]').find((b) => !b.disabled);
  c.click(btn);
  await c.settle();
  const modal = c.modal();
  c.confirm();
  await c.settle();
  return { modal, posts: c.posts };
});

await record('channels', async (go) => {
  const c = go();
  await c.settle();
  await c.tab('channels');
  const chips = c.$$('[data-chfilter]').map((b) => ({ k: b.dataset.chfilter, active: b.classList.contains('active'), text: c.text(b) }));
  c.click(c.$('[data-chfilter="all"]'));
  await c.settle();
  const rows = c.$$('.em-ch tbody tr[data-channel]').length;
  const unlabeled = c.unlabeled();
  // The phone card: which facts each row's main cell says again (design/standard.md 4.10).
  const cardFacts = c.$$('.em-ch tbody tr[data-channel]').map((tr) => Array.from(tr.querySelectorAll('td.pc-main .pc-fact-k')).map(c.text));
  const cardCells = c.$$('.em-ch tbody tr[data-channel]:first-child > td').map((td) => td.className);
  const phoneCards = c.$$('table.em-ch.pcard').length;
  const dataSections = c.$$('#em-root [data-section]').map((el) => el.dataset.section);
  c.click(c.$('[data-act="peek"]'));
  await c.settle();
  const peek = c.$$('.em-peek li').map(c.text);
  const box = c.$('[data-act="sel"]');
  box.checked = true;
  box.dispatchEvent(new c.window.Event('change', { bubbles: true }));
  await c.settle();
  const bar = c.$('.bulk-bar');
  c.click(c.$('[data-act="use-selected"]'));
  await c.settle();
  const modal = c.modal();
  c.confirm();
  await c.settle();
  return { chips, rows, unlabeled, cardFacts, cardCells, phoneCards, dataSections, peek, barShown: bar && !bar.hidden, modal, posts: c.posts };
});

await record('similar', async (go) => {
  const c = go();
  await c.settle();
  await c.tab('similar');
  await c.settle();
  const heads = c.$$('.em-cluster-head').length;
  c.click(c.$('[data-act="cluster"]'));
  await c.settle();
  return {
    heads,
    copies: c.$$('.em-cluster table tbody tr').length,
    unlabeled: c.unlabeled(),
    scan: Boolean(c.$('[data-act="epg-scan"]')),
    selectColor: c.$('#em-sim-scope') ? c.$('#em-sim-scope').tagName : null,
    note: c.text(c.$('#em-similar .card-note')),
  };
});

process.stdout.write(JSON.stringify(out));
