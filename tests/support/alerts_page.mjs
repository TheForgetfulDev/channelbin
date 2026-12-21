/* Drives the REAL /alerts page in jsdom and prints what it observed as JSON.
   Called by tests/test_alerts_page_js.py, which owns every assertion - this file only
   reports. Same shape as tests/support/accounts_page.mjs.

   What it is for: the page keeps itself current by swapping in a fresh server render when
   base.html's /api/nav-status poll hands it an alert signature other than the one its
   cards were rendered at, and its own actions ask for that same swap instead of editing
   rows (dev/changelog/1131). None of that is reachable from Python.

   Real: every page and nav-status payload is what the Flask app answered at five database
   states (base, raised, read, cleared, empty, and the first two as /alerts?open=<id>), base.html's inline poll is what calls the
   hook, and util.js + nav-alerts.js + alerts.js are the shipped files. Faked: the network,
   which answers from whichever state the scenario says the server is in. jsdom implements
   no navigation, so a reload is observed as a "Not implemented: navigation" report.

   argv: <fixture dir> <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const read = (f) => fs.readFileSync(`${DIR}/${f}`, 'utf8');
const STATES = {};
for (const s of ['base', 'raised', 'read', 'cleared', 'empty']) {
  STATES[s] = { html: read(`${s}.html`), nav: JSON.parse(read(`${s}.json`)) };
}
// A page fetched as /alerts?open=<failed> (the bell's Show details), at two states.
for (const [s, at] of [['opened_base', 'base'], ['opened_raised', 'raised']]) {
  STATES[s] = { html: read(`${s}.html`), nav: STATES[at].nav };
}
const IDS = JSON.parse(read('ids.json'));
const JS = ['util.js', 'nav-alerts.js', 'filter-bar.js', 'alerts.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

function boot(start) {
  const errors = [];
  const navigations = [];
  const warnings = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => {
    if (/navigation/i.test(e.message)) navigations.push(e.message);
    else errors.push(`jsdomError: ${e.message}`);
  });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  vc.on('warn', (...a) => warnings.push(a.map(String).join(' ')));

  // `afterPost` is the state a POST moves the server to - what the route really wrote.
  const server = { state: start, pageStatus: 200, afterPost: null };
  const sent = [];
  const posts = [];
  const bodies = [];
  const fetchStub = (target, opts = {}) => {
    const url = new URL(String(target), 'http://localhost:5000/alerts');
    sent.push(url.pathname);
    if ((opts.method || 'GET').toUpperCase() !== 'GET') {
      posts.push(url.pathname);
      bodies.push(opts.body || null);
      if (server.afterPost) server.state = server.afterPost;
    }
    if (url.pathname === '/alerts') {
      const status = server.pageStatus;
      return Promise.resolve({
        ok: status >= 200 && status < 300,
        status,
        headers: { get: () => 'text/html' },
        text: () => Promise.resolve(status === 200 ? STATES[server.state].html : 'Internal Server Error'),
        json: () => Promise.reject(new Error('not json')),
      });
    }
    const nav = STATES[server.state].nav;
    const payload = url.pathname === '/api/nav-status' ? nav
      : url.pathname === '/api/alerts/unread_count' ? nav.alerts
        : { success: true };
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  };

  const dom = new JSDOM(STATES[start].html, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: 'http://localhost:5000/alerts',
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = fetchStub;
      w.matchMedia = (query) => ({
        media: query, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const { window } = dom;
  const { document } = window;
  window.scrollTo = () => {};
  JS.forEach((src) => window.eval(src));

  const $ = (s) => document.querySelector(s);
  const row = (key) => $(`#alert-${IDS[key]}`);
  const c = {
    window, document, server, sent, posts, bodies, errors, navigations, warnings, $, row,
    settle: () => new Promise((r) => setTimeout(r, 60)),
    poll: async () => { window.fetchNavStatus(); await c.settle(); },
    click: (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true })),
    pageFetches: () => sent.filter((p) => p === '/alerts').length,
    liveSig: () => ($('#al-live') || { dataset: {} }).dataset.alertSig,
    unread: () => ($('#al-unread') || { textContent: '' }).textContent.trim(),
    cards: () => ['active', 'past'].filter((k) => $(`#al-card-${k}`)),
    cardRows: (k) => Array.from(document.querySelectorAll(`#alerts-${k} .al-row`))
      .map((r) => Object.keys(IDS).find((key) => String(IDS[key]) === r.dataset.id)),
    isUnread: (key) => (row(key) ? row(key).classList.contains('unread') : null),
    empty: () => Boolean($('#al-live .empty-state')),
  };
  return c;
}

const out = {};
const record = async (name, fn) => {
  let c = null;
  try {
    out[name] = await fn((...a) => { c = boot(...a); return c; });
  } catch (e) {
    out[name] = { error: `${e.message}\n${e.stack}` };
  } finally {
    if (c) c.window.close();
  }
};

/* ── The page as it opens ───────────────────────────────────────────── */
await record('boot', async (start) => {
  const c = start('base');
  await c.settle();
  return {
    errors: c.errors,
    hook: typeof c.window.__applyAlertSignature,
    liveSig: c.liveSig(),
    navSig: STATES.base.nav.alert_signature,
    pageFetches: c.pageFetches(),
  };
});

/* ── A new alert is raised while the page is open ───────────────────── */
await record('raised', async (start) => {
  const c = start('base');
  await c.settle();
  const before = { past: c.cardRows('past'), unread: c.unread(), node: c.row('failed') };
  c.server.state = 'raised';
  await c.poll();
  const after = {
    errors: c.errors,
    before: { past: before.past, unread: before.unread },
    pageFetches: c.pageFetches(),
    past: c.cardRows('past'),
    active: c.cardRows('active'),
    unread: c.unread(),
    sameNode: c.row('failed') === before.node,
    liveSig: c.liveSig(),
    navSig: STATES.raised.nav.alert_signature,
  };
  await c.poll();
  after.pageFetchesAfterNextPoll = c.pageFetches();
  return after;
});

/* ── A standing problem clears itself ───────────────────────────────── */
await record('cleared', async (start) => {
  const c = start('read');
  await c.settle();
  const before = c.cards();
  c.server.state = 'cleared';
  await c.poll();
  return { errors: c.errors, before, after: c.cards(), active: c.cardRows('active') };
});

/* ── Everything goes: the empty state arrives without a reload ──────── */
await record('emptied', async (start) => {
  const c = start('cleared');
  await c.settle();
  c.server.state = 'empty';
  await c.poll();
  return {
    errors: c.errors, cards: c.cards(), empty: c.empty(),
    navigations: c.navigations.length, pageFetches: c.pageFetches(),
  };
});

/* ── An open row menu holds a poll-driven refresh back ──────────────── */
await record('menu_open', async (start) => {
  const c = start('base');
  await c.settle();
  c.click(c.row('failed').querySelector('[data-menu]'));
  const menuOpen = c.row('failed').querySelector('.menu').classList.contains('open');
  c.server.state = 'raised';
  await c.poll();
  const whileOpen = { pageFetches: c.pageFetches(), past: c.cardRows('past') };
  c.window.closeMenus();
  await c.poll();
  return {
    errors: c.errors, menuOpen, whileOpen,
    afterClose: { pageFetches: c.pageFetches(), past: c.cardRows('past') },
  };
});

/* ── An open "Show details" survives the swap ───────────────────────── */
await record('details_open', async (start) => {
  const c = start('base');
  await c.settle();
  c.click(c.row('failed').querySelector('[data-act="detail"]'));
  const openBefore = !c.row('failed').querySelector('.al-detail').hidden;
  const node = c.row('failed');
  c.server.state = 'raised';
  await c.poll();
  const r = c.row('failed');
  return {
    errors: c.errors,
    openBefore,
    pageFetches: c.pageFetches(),
    sameNode: r === node,
    openAfter: !r.querySelector('.al-detail').hidden,
    toggleLabel: r.querySelector('[data-act="detail"]').textContent.trim(),
  };
});

/* ── Opened from the bell, closed by the person, refreshed (dev/changelog/2135) ── */
await record('details_closed', async (start) => {
  const c = start('opened_base');
  await c.settle();
  const openAtLoad = !c.row('failed').querySelector('.al-detail').hidden;
  c.click(c.row('failed').querySelector('[data-act="detail"]'));
  const node = c.row('failed');
  // The address still carries ?open=, so the fresh page draws those details open again.
  c.server.state = 'opened_raised';
  await c.poll();
  const r = c.row('failed');
  return {
    errors: c.errors,
    openAtLoad,
    pageFetches: c.pageFetches(),
    sameNode: r === node,
    openAfter: !r.querySelector('.al-detail').hidden,
    toggleLabel: r.querySelector('[data-act="detail"]').textContent.trim(),
  };
});

/* ── Nothing changed, but the ages have aged ────────────────────────── */
await record('aged', async (start) => {
  const c = start('base');
  await c.settle();
  const fresh = c.pageFetches();
  const realNow = c.window.Date.now.bind(c.window.Date);
  c.window.Date.now = () => realNow() + 61 * 1000;
  Object.defineProperty(c.document, 'hidden', { configurable: true, get: () => true });
  await c.poll();
  const hiddenTab = c.pageFetches();
  Object.defineProperty(c.document, 'hidden', { configurable: true, get: () => false });
  await c.poll();
  const visibleTab = c.pageFetches();
  await c.poll();
  return { errors: c.errors, fresh, hiddenTab, visibleTab, rightAfter: c.pageFetches() };
});

/* ── Mark read: the page asks the server, it does not edit the row ──── */
await record('mark_read', async (start) => {
  const c = start('raised');
  await c.settle();
  // The server's page still says unread after the POST: the row must say what the server
  // says, so this shows the page no longer writes its own rows.
  c.click(c.row('failed').querySelector('[data-act="read"]'));
  await c.settle();
  const stale = { posts: c.posts.slice(), pageFetches: c.pageFetches(), unread: c.isUnread('failed') };
  // Now the POST really lands.
  c.server.afterPost = 'read';
  c.click(c.row('failed').querySelector('[data-act="read"]'));
  await c.settle();
  return {
    errors: c.errors, stale,
    landed: {
      pageFetches: c.pageFetches(), unread: c.isUnread('failed'),
      unreadLabel: c.unread(), liveSig: c.liveSig(), navSig: STATES.read.nav.alert_signature,
      navCountFetched: c.sent.includes('/api/alerts/unread_count'),
      readItem: Boolean(c.row('failed').querySelector('[data-act="read"]')),
    },
  };
});

/* ── The refresh itself fails ───────────────────────────────────────── */
await record('failed_fetch', async (start) => {
  const c = start('base');
  await c.settle();
  c.server.state = 'raised';
  c.server.pageStatus = 500;
  await c.poll();
  const failed = { pageFetches: c.pageFetches(), past: c.cardRows('past'), warnings: c.warnings.slice() };
  c.server.pageStatus = 200;
  await c.poll();
  return { errors: c.errors, failed, retried: { pageFetches: c.pageFetches(), past: c.cardRows('past') } };
});

/* ── The search, + the card counts and "Nothing matches" (dev/changelog/2135) ── */
await record('search', async (start) => {
  const c = start('raised');
  await c.settle();
  const q = c.$('#al-q');
  const typed = (v) => { q.value = v; q.dispatchEvent(new c.window.Event('input', { bubbles: true })); };
  const visible = () => Array.from(c.document.querySelectorAll('#al-live .al-row'))
    .filter((r) => !r.hidden).map((r) => Object.keys(IDS).find((k) => String(IDS[k]) === r.dataset.id));
  typed('concatenation');
  const one = { visible: visible(), activeHidden: c.$('#al-card-active').hidden,
    pastCount: c.$('#al-card-past .cnt').textContent, nomatch: c.$('#al-nomatch').hidden };
  typed('nothing at all like this');
  const none = { visible: visible(), nomatch: c.$('#al-nomatch').hidden };
  // A refresh brings fresh rows; the search still applies to them.
  typed('concatenation');
  c.server.state = 'read';
  await c.poll();
  const afterSwap = { visible: visible(), activeHidden: c.$('#al-card-active').hidden };
  return { errors: c.errors, one, none, afterSwap };
});

/* ── Hide alerts like this: a dialog with two scopes, posting the one chosen ── */
await record('hide', async (start) => {
  const c = start('raised');
  await c.settle();
  c.click(c.row('failed').querySelector('[data-act="hide"]'));
  await c.settle();
  const modal = c.document.querySelector('.modal');
  const opts = Array.from(modal.querySelectorAll('.sd-opt input')).map((i) => [i.value, i.checked]);
  const kindWords = modal.querySelector('.sd-opt input[value="kind"]').closest('.sd-opt').textContent;
  modal.querySelector('.sd-opt input[value="kind"]').checked = true;
  const hide = Array.from(modal.querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === 'Hide');
  c.click(hide);
  await c.settle();
  return { errors: c.errors, title: modal.querySelector('h2').textContent, opts, kindWords,
    posts: c.posts.slice(), bodies: c.bodies.slice(), closed: !c.document.querySelector('.modal.open, .modal:not([hidden])') };
});

/* ── The bell: a menu beside each row's X, and no destination words ── */
await record('bell', async (start) => {
  const c = start('raised');
  await c.settle();
  await c.poll();
  const chip = c.document.querySelector('[data-pop="bell"]');
  if (!chip) return { errors: c.errors, noBell: true };
  c.click(chip);
  await c.settle();
  const panel = c.document.querySelector('.pop-panel');
  const rows = Array.from(panel.querySelectorAll('.pop-row'));
  const failedRow = rows.find((r) => r.querySelector(`[data-hide="${IDS.failed}"]`));
  const out = {
    rows: rows.length,
    goWords: panel.querySelectorAll('.pop-go').length,
    menus: panel.querySelectorAll('.pop-row .bell-acts [data-menu]').length,
    xs: panel.querySelectorAll('.pop-row .bell-acts .pop-x').length,
    details: failedRow ? Array.from(failedRow.querySelectorAll('.menu a')).map((a) => [a.textContent, a.getAttribute('href')]) : null,
    chipWord: failedRow ? failedRow.querySelector('.pop-d .badge').textContent : null,
  };
  c.click(failedRow.querySelector(`[data-hide="${IDS.failed}"]`));
  await c.settle();
  out.panelClosed = panel.hidden;
  out.dialog = (c.document.querySelector('.modal h2') || {}).textContent || null;
  return { errors: c.errors, ...out };
});

/* ── The bell: a poll never closes a row's open menu (dev/changelog/2135) ── */
await record('bell_menu_poll', async (start) => {
  const c = start('base');
  await c.settle();
  await c.poll();
  const chip = c.document.querySelector('[data-pop="bell"]');
  if (!chip) return { errors: c.errors, noBell: true };
  c.click(chip);
  await c.settle();
  const panel = c.document.querySelector('.pop-panel');
  const rows = () => panel.querySelectorAll('.pop-row').length;
  const rowsBefore = rows();
  c.click(panel.querySelector('.pop-row .bell-acts [data-menu]'));
  const menu = panel.querySelector('.menu.open');
  const openBefore = Boolean(menu);
  c.server.state = 'raised';
  await c.poll();
  const now = panel.querySelector('.menu.open');
  const out = { openBefore, openAfterPoll: Boolean(now), sameMenu: now === menu,
    rowsBefore, rowsWhileOpen: rows() };
  c.window.closeMenus();
  await c.poll();
  out.rowsAfterClose = rows();
  return { errors: c.errors, ...out };
});

process.stdout.write(JSON.stringify(out), () => process.exit(0));
