/* Drives the REAL Notifications tab (/settings/notifications) in jsdom and prints what it
   observed as JSON. Called by tests/test_notifications_page_js.py, which owns every assertion -
   this file only reports. Same shape as tests/support/alerts_page.mjs.

   Real: the page is what the Flask app rendered, and util.js, dropdown.js, sort-menu.js,
   filter-bar.js, plain-table.js and notifications.js are the shipped files. Faked: the network,
   which answers every write with success (or, where a scenario says so, a refusal) and records
   what was sent.

   argv: <fixture dir> <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const NAV = JSON.parse(fs.readFileSync(`${DIR}/nav.json`, 'utf8'));
const JS = ['util.js', 'dropdown.js', 'sort-menu.js', 'filter-bar.js', 'plain-table.js', 'notifications.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

function boot({ refuse = false, refuseFirst = false } = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const posts = [];
  const fetchStub = (target, opts = {}) => {
    const url = new URL(String(target), 'http://localhost:5000/settings/notifications');
    const method = (opts.method || 'GET').toUpperCase();
    if (method !== 'GET') posts.push({ method, path: url.pathname, body: opts.body ? JSON.parse(opts.body) : null });
    const bad = method !== 'GET' && (refuse || (refuseFirst && posts.length === 1));
    const payload = url.pathname === '/api/nav-status' ? NAV
      : bad ? { error: 'Refused for the test' } : { success: true, changed_from_default: true };
    return Promise.resolve({
      ok: !bad, status: bad ? 400 : 200, statusText: bad ? 'Bad Request' : 'OK',
      headers: { get: () => 'application/json' },
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  };
  const dom = new JSDOM(HTML, {
    runScripts: 'dangerously', pretendToBeVisual: true,
    url: 'http://localhost:5000/settings/notifications', virtualConsole: vc,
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
  if (!window.CSS) window.CSS = {};
  if (!window.CSS.escape) window.CSS.escape = (s) => String(s).replace(/[^\w-]/g, (ch) => `\\${ch}`);
  JS.forEach((src) => window.eval(src));
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));
  const c = {
    window, document, posts, errors, $, $$,
    settle: () => new Promise((r) => setTimeout(r, 60)),
    click: (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true })),
    change: (el) => el.dispatchEvent(new window.Event('change', { bubbles: true })),
    kindKeys: () => $$('#nt-kinds-table tbody tr[data-key]').map((r) => r.dataset.key),
    toast: () => ($('#app-toast') || { textContent: '' }).textContent.trim(),
    dialog: () => $$('.modal').pop() || null,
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

/* ── The tab as it opens ─────────────────────────────────────────────── */
await record('boot', async (start) => {
  const c = start();
  await c.settle();
  return {
    errors: c.errors,
    kinds: c.kindKeys(),
    services: c.$$('#nt-svc-rows .nt-svc').map((r) => r.dataset.svc),
    serviceCount: c.$('#nt-svc-n').textContent,
    addMenu: c.$$('#nt-add .menu .menu-item').map((b) => b.textContent.trim()),
    addMenuHtml: c.$('#nt-add').innerHTML,
    tierBar: Boolean(c.$('#nt-tierbar .tierseg')),
    tableClass: c.$('#nt-kinds-table table').className,
    hiddenKindPush: (c.$('[data-push="VIEWER_REFUSED"]') || { textContent: '' }).textContent.trim(),
    shownKindPush: (c.$('[data-push="CONVERSION_FAILED"]') || { textContent: '' }).textContent.trim(),
    shownKindPushDisabled: Boolean(c.$('[data-push="CONVERSION_FAILED"] button[disabled]')),
    descOf: (c.$('#nt-kinds-table tr[data-key="CONVERSION_FAILED"] .nt-desc') || { textContent: '' }).textContent.trim(),
    pushOn: c.posts.length,
  };
});

/* ── A kind's switch: saves at once, only what changed, and moves nothing ── */
await record('hide_kind', async (start) => {
  const c = start();
  await c.settle();
  const before = c.kindKeys();
  const sw = c.$('[data-kind-show="CONVERSION_FAILED"]');
  sw.checked = false;
  c.change(sw);
  await c.settle();
  return {
    errors: c.errors,
    posts: c.posts,
    sameOrder: JSON.stringify(before) === JSON.stringify(c.kindKeys()),
    push: c.$('[data-push="CONVERSION_FAILED"]').textContent.trim(),
    pushDisabled: Boolean(c.$('[data-push="CONVERSION_FAILED"] button[disabled]')),
    toast: c.toast(),
  };
});

/* ── A refused save puts the switch back ─────────────────────────────── */
await record('hide_refused', async (start) => {
  const c = start({ refuse: true });
  await c.settle();
  const sw = c.$('[data-kind-show="CONVERSION_FAILED"]');
  sw.checked = false;
  c.change(sw);
  await c.settle();
  return {
    errors: c.errors,
    checked: c.$('[data-kind-show="CONVERSION_FAILED"]').checked,
    pushDisabled: Boolean(c.$('[data-push="CONVERSION_FAILED"] button[disabled]')),
    toast: c.toast(),
  };
});

/* ── Where a kind pushes: a tick saves at once ───────────────────────── */
await record('push_tick', async (start) => {
  const c = start();
  await c.settle();
  c.click(c.$('[data-push="CONVERSION_FAILED"] [data-msel]'));
  const box = c.$('#dd-pop input[data-mopt="pushover"]');
  const offered = c.$$('#dd-pop input[data-mopt]').map((b) => b.dataset.mopt);
  box.checked = true;
  c.change(box);
  await c.settle();
  return {
    errors: c.errors, offered, posts: c.posts,
    label: c.$('[data-push="CONVERSION_FAILED"] .mlbl').textContent.trim(),
  };
});

/* ── A service's Edit dialog ─────────────────────────────────────────── */
await record('edit_service', async (start) => {
  const c = start();
  await c.settle();
  c.click(c.$('.nt-svc[data-svc="pushover"] [data-act="edit"]'));
  const dlg = c.dialog();
  const title = dlg.querySelector('.modal-head h2').textContent;
  const url = dlg.querySelector('[data-f="url"]').value;
  const reveal = Boolean(dlg.querySelector('.secret-field [data-secret-path="notifications.services.pushover.url"]'));
  dlg.querySelector('[data-f="rate"]').value = '30';
  const save = Array.from(dlg.querySelectorAll('.modal-foot button')).find((b) => b.textContent.trim() === 'Save');
  c.click(save);
  await c.settle();
  return {
    errors: c.errors, title, url, reveal, posts: c.posts,
    sub: c.$('.nt-svc[data-svc="pushover"] .row-sub').textContent.trim(),
    open: c.$$('.modal').length,
  };
});

/* ── Add a service: names only, and an address before anything is saved ── */
await record('add_service', async (start) => {
  const c = start();
  await c.settle();
  c.click(c.$('#nt-add [data-svc-add="discord"]'));
  const dlg = c.dialog();
  const title = dlg.querySelector('.modal-head h2').textContent;
  const on = dlg.querySelector('[data-f="enabled"]').checked;
  const save = () => c.click(Array.from(dlg.querySelectorAll('.modal-foot button')).find((b) => b.textContent.trim() === 'Save'));
  save();
  await c.settle();
  const postsWithNoAddress = c.posts.length;
  const toastWithNoAddress = c.toast();
  dlg.querySelector('[data-f="url"]').value = 'discord://hook/abc';
  save();
  await c.settle();
  return {
    errors: c.errors, title, on, postsWithNoAddress, toastWithNoAddress, posts: c.posts,
    services: c.$$('#nt-svc-rows .nt-svc').map((r) => r.dataset.svc),
    addMenu: c.$$('#nt-add .menu .menu-item').map((b) => b.textContent.trim()),
  };
});

/* ── A Broken service saved with its address left alone is still Broken ── */
await record('broken_kept', async (start) => {
  const c = start();
  await c.settle();
  const before = c.$('.nt-svc[data-svc="smtp2go"] .badge').textContent.trim();
  c.click(c.$('.nt-svc[data-svc="smtp2go"] [data-act="edit"]'));
  const dlg = c.dialog();
  const notice = Boolean(dlg.querySelector('.notice-warn'));
  dlg.querySelector('[data-f="rate"]').value = '10';
  c.click(Array.from(dlg.querySelectorAll('.modal-foot button')).find((b) => b.textContent.trim() === 'Save'));
  await c.settle();
  return {
    errors: c.errors, before, notice, posts: c.posts,
    after: c.$('.nt-svc[data-svc="smtp2go"] .badge').textContent.trim(),
    note: (c.$('.nt-svc[data-svc="smtp2go"] .row-note') || { textContent: '' }).textContent.trim(),
  };
});

/* ── Two quick ticks, the first refused: the page ends where the server is ── */
await record('two_ticks', async (start) => {
  const c = start({ refuseFirst: true });
  await c.settle();
  c.click(c.$('[data-push="CONVERSION_FAILED"] [data-msel]'));
  for (const svc of ['pushover', 'smtp2go']) {
    const box = c.$(`#dd-pop input[data-mopt="${svc}"]`);
    box.checked = true;
    c.change(box);
  }
  await c.settle();
  return {
    errors: c.errors,
    sent: c.posts.map((p) => p.body),
    label: c.$('[data-push="CONVERSION_FAILED"] .mlbl').textContent.trim(),
  };
});

/* ── Remove a service: asked first, then gone from the list ──────────── */
await record('remove_service', async (start) => {
  const c = start();
  await c.settle();
  c.click(c.$('.nt-svc[data-svc="pushover"] [data-act="remove"]'));
  await c.settle();
  const dlg = c.dialog();
  const asked = dlg.querySelector('.modal-head h2').textContent;
  c.click(Array.from(dlg.querySelectorAll('.modal-foot button')).find((b) => b.textContent.trim() === 'Remove'));
  await c.settle();
  return {
    errors: c.errors, asked, posts: c.posts,
    services: c.$$('#nt-svc-rows .nt-svc').map((r) => r.dataset.svc),
    addMenu: c.$$('#nt-add .menu .menu-item').map((b) => b.textContent.trim()),
  };
});

/* ── Delivery's Basic and Advanced: kept for next time ───────────────── */
await record('tier', async (start) => {
  const c = start();
  await c.settle();
  c.click(c.$('#nt-tierbar [data-tier-set="advanced"]'));
  await c.settle();
  return { errors: c.errors, posts: c.posts, view: c.$('#nt-delivery').dataset.view };
});

process.stdout.write(JSON.stringify(out));
