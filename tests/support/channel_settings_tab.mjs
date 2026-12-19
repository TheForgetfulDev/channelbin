/* Drives the REAL /channels/<id> page's Settings tab and Overview layout in jsdom and prints what
   it observed as JSON. Called by tests/test_channel_settings_tab_js.py, which owns every
   assertion - this file only reports. Same shape as tests/support/channel_detail_guide_add.mjs.

   What it is for: the Settings tab is a list each setting of which saves as it changes, a refused
   save puts its control back, the guide check's flip route is never sent twice at once, and a
   save swaps the parts of the page it moves (dev/changelog/2101). None of that is in the markup.

   Real: the page is what the Flask app rendered (its save swaps in `after.html`, the same page
   rendered after the save), and util.js + channel-detail.js are the shipped files. Faked: the
   network, answering each settings route as `answers` says.

   argv: <fixture dir> <repo root>. The fixture dir holds before.html and after.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const JS = ['util.js', 'sort-menu.js', 'schedule-fields.js', 'check-modal.js', 'missing-modal.js', 'group-modal.js',
  'channel-detail.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const PAGES = { before: fs.readFileSync(`${DIR}/before.html`, 'utf8'), after: fs.readFileSync(`${DIR}/after.html`, 'utf8') };

const settle = (ms = 30) => new Promise((r) => setTimeout(r, ms));

/* `answers`: {pathname suffix: {status, body} | 'hold'} - 'hold' keeps the request open until
   the scenario calls release(). */
function boot({ answers = {}, query = '?tab=settings' } = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation|Could not parse CSS/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const posts = [];
  const gets = [];
  const held = [];
  const dom = new JSDOM(PAGES.before, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: `http://localhost:5000/channels/1${query}`,
    virtualConsole: vc,
    beforeParse(w) {
      const reply = (status, body) => ({
        ok: status < 400, status, statusText: String(status), headers: { get: () => 'application/json' },
        json: () => Promise.resolve(body), text: () => Promise.resolve(typeof body === 'string' ? body : JSON.stringify(body)),
      });
      w.fetch = (target, opts = {}) => {
        const url = new URL(String(target), 'http://localhost:5000/channels/1');
        const method = (opts.method || 'GET').toUpperCase();
        if (method === 'GET') {
          gets.push(url.pathname);
          if (url.pathname === '/channels/1') {
            return Promise.resolve({ ok: true, status: 200, headers: { get: () => 'text/html' }, text: () => Promise.resolve(PAGES.after) });
          }
          return Promise.resolve(reply(200, {}));
        }
        posts.push({ path: url.pathname, body: opts.body ? JSON.parse(opts.body) : null });
        const key = Object.keys(answers).find((k) => url.pathname.endsWith(k));
        const a = key ? answers[key] : null;
        if (a === 'hold') return new Promise((resolve) => held.push(() => resolve(reply(200, { success: true, disabled: true }))));
        if (a) return Promise.resolve(reply(a.status, a.body));
        return Promise.resolve(reply(200, { success: true }));
      };
      w.matchMedia = (q) => ({
        media: q, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
      w.IntersectionObserver = class { observe() {} disconnect() {} };
    },
  });
  const { window } = dom;
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = function scrollIntoView() {};
  // A menu or dialog open is what overlayOpen() measures, which jsdom cannot lay out: the
  // scenario says when one is open instead.
  const busy = { open: false };
  JS.forEach((src, i) => {
    window.eval(src);
    if (i === 0) window.overlayOpen = () => busy.open;
  });
  const doc = window.document;
  const change = (el, value) => {
    if (el.type === 'checkbox') el.checked = value;
    else el.value = value;
    el.dispatchEvent(new window.Event('change', { bubbles: true }));
  };
  const toasts = () => Array.from(doc.querySelectorAll('.toast')).map((t) => t.textContent.trim());
  return { window, doc, errors, posts, gets, held, change, toasts, busy };
}

async function rows() {
  const c = boot();
  await settle();
  const card = c.doc.getElementById('cd-settings');
  return {
    errors: c.errors,
    view: card.dataset.view,
    rows: Array.from(card.querySelectorAll('.frow')).map((r) => ({ id: r.dataset.frow || null, tier: r.dataset.tier })),
    bands: Array.from(card.querySelectorAll('.set-block')).map((b) => b.querySelector('.band-name').textContent),
    tierBar: !!card.querySelector('[data-tier-set="advanced"]'),
  };
}

async function saves() {
  const c = boot();
  await settle();
  const $ = (id) => c.doc.getElementById(id);
  c.change($('cd-profile'), $('cd-profile').options[1].value);
  await settle();
  c.change($('cd-pace'), 'on');
  await settle();
  c.change($('cd-adjust'), '-250');
  await settle();
  c.change($('cd-notes'), 'Blacks out on Sundays');
  await settle();
  // Leaving the notes box unchanged sends nothing.
  c.change($('cd-notes'), 'Blacks out on Sundays');
  await settle(200);
  const text = (sel) => ((c.doc.querySelector(sel) || {}).textContent || '').replace(/\s+/g, ' ').trim();
  return {
    errors: c.errors,
    posts: c.posts,
    sigAfter: c.doc.getElementById('cd-banners').dataset.hcSig,
    timelineSwapped: !!c.doc.querySelector('#cd-timeline[data-fixture="after"]'),
    inguideAfter: text('#cd-inguide'),
    checksRow: text('#cd-settings [data-frow="checks"]'),
    bandCounts: Array.from(c.doc.querySelectorAll('#cd-settings .band-n')).map((n) => n.textContent),
    swaps: c.gets.filter((p) => p === '/channels/1').length,
    toasts: c.toasts(),
    setsumAfter: (c.doc.getElementById('cd-setsum') || {}).textContent || '',
    adjustShown: $('cd-adjust').value,
    profileChanged: c.doc.querySelector('[data-frow="profile"]').hasAttribute('data-changed'),
  };
}

// A save made while a menu is open swaps nothing until it closes, then swaps once.
async function waitsForMenu() {
  const c = boot();
  await settle();
  c.busy.open = true;
  c.change(c.doc.getElementById('cd-pace'), 'off');
  await settle(700);
  const whileOpen = c.gets.filter((p) => p === '/channels/1').length;
  c.busy.open = false;
  await settle(700);
  return { errors: c.errors, whileOpen, afterClose: c.gets.filter((p) => p === '/channels/1').length };
}

// The reason typed while the adjustment's save is out is kept.
async function typingKept() {
  const c = boot({ answers: { '/health-adjustment': 'hold' } });
  await settle();
  const adj = c.doc.getElementById('cd-adjust');
  const note = c.doc.getElementById('cd-adjust-note');
  c.change(adj, '-30');
  note.value = 'Drops every';
  c.held.forEach((r) => r());
  await settle(60);
  return { errors: c.errors, note: note.value, adjust: adj.value };
}

async function refused() {
  const c = boot({ answers: { '/default-profile': { status: 400, body: { error: 'That profile is gone.' } } } });
  await settle();
  const sel = c.doc.getElementById('cd-profile');
  const before = sel.value;
  c.change(sel, sel.options[1].value);
  await settle(60);
  return { errors: c.errors, before, after: sel.value, toasts: c.toasts(), swaps: c.gets.filter((p) => p === '/channels/1').length };
}

async function guideCheck() {
  const c = boot({ answers: { '/toggle': 'hold' } });
  await settle();
  const sw = c.doc.getElementById('cd-test-enabled');
  if (!sw) return { found: false, errors: c.errors };
  const before = sw.checked;
  c.change(sw, !before);
  const disabledWhileOut = sw.disabled;
  // Two more changes while the first save is out (back, and off again) send nothing: the
  // route flips, so a second request would undo the first.
  c.change(sw, before);
  c.change(sw, !before);
  await settle();
  const sentWhileOut = c.posts.filter((p) => p.path.endsWith('/toggle')).length;
  c.held.forEach((r) => r());
  await settle(60);
  return {
    found: true, errors: c.errors, before, disabledWhileOut, sentWhileOut,
    sent: c.posts.filter((p) => p.path.endsWith('/toggle')).length, after: sw.checked, enabledAfter: !sw.disabled,
  };
}

async function tierView() {
  const c = boot();
  await settle();
  const card = c.doc.getElementById('cd-settings');
  card.querySelector('[data-tier-set="advanced"]').dispatchEvent(new c.window.MouseEvent('click', { bubbles: true }));
  await settle();
  return { errors: c.errors, view: card.dataset.view, posts: c.posts };
}

async function focusLink() {
  const c = boot({ query: '' });
  await settle();
  // Kept off games' "Change it in Settings", as the template draws it (the card itself needs a
  // kept-off answer, which test_channel_detail_page_conformance seeds).
  const link = c.doc.createElement('a');
  link.href = '?tab=settings';
  link.dataset.tabGo = 'settings';
  link.dataset.setFocus = 'adjust';
  c.doc.body.append(link);
  link.dispatchEvent(new c.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  await settle(60);
  const block = c.doc.querySelector('[data-frow="adjust"]').closest('.set-block');
  return {
    errors: c.errors,
    settingsShown: !c.doc.querySelector('[data-tab-panel="settings"]').hidden,
    view: c.doc.getElementById('cd-settings').dataset.view,
    lit: block.classList.contains('hi'),
    posts: c.posts,
  };
}

async function overview() {
  const c = boot({ query: '' });
  await settle();
  return {
    errors: c.errors,
    firstPaintGone: !c.doc.getElementById('cd-layout-first'),
    cards: Array.from(c.doc.querySelectorAll('#cd-layout [data-section]')).map((el) => el.dataset.section),
    allHiddenShown: !c.doc.getElementById('cd-allhidden').hidden,
  };
}

const result = {
  rows: await rows(),
  saves: await saves(),
  refused: await refused(),
  waitsForMenu: await waitsForMenu(),
  typingKept: await typingKept(),
  guideCheck: await guideCheck(),
  tierView: await tierView(),
  focusLink: await focusLink(),
  overview: await overview(),
};
process.stdout.write(JSON.stringify(result), () => process.exit(0));
