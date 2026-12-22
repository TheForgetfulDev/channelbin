/* Drives the REAL Replacements page in jsdom and prints what it observed as JSON. Called by
   tests/test_replacements_page_js.py, which owns every assertion - this file only reports.

   What it is for: the page is a plain table (plain-table.js) whose rows' states come from the
   chosen target account and the person's picks, with Accept selected on the bulk bar in place
   of Accept all. That is all client-side, so the server markup cannot show it.

   Real: the markup is what the Flask app rendered, the boot block is read as served, and
   util.js, sort-menu.js, filter-bar.js, plain-table.js and replacements.js are the shipped
   files. The accept request is faked and recorded.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const JS = ['util.js', 'sort-menu.js', 'filter-bar.js', 'plain-table.js', 'replacements.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);
const settle = () => new Promise((r) => setTimeout(r, 30));

function boot(group = null, { askFirst = false } = {}) {
  const errors = [];
  const calls = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  let page = PAGE;
  if (group !== null) {
    // The page opens on one group when its address says so (?group=), which the route hands
    // the script in its boot block.
    page = PAGE.replace(/("group": )null/, `$1${group}`);
  }
  const dom = new JSDOM(page, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: 'http://localhost:5000/channels/replacements', virtualConsole: vc });
  const w = dom.window;
  const reply = (status, body) => ({ ok: status < 300, status, statusText: '', headers: { get: () => null },
                                     json: async () => body });
  w.fetch = async (url, init = {}) => {
    const body = JSON.parse(init.body || '{}');
    calls.push({ url: String(url), body });
    if (String(url).endsWith('/members/remove')) {
      // A group's remove route: with askFirst, the group's guard asks before the last
      // channel it records from leaves, as _invariant_gate does.
      if (askFirst && !body.confirm) {
        return reply(409, { error: 'This would leave the group with no member to record from.',
                            confirm_required: { in_guide: true, scheduled_count: 2, losing: [] } });
      }
      return reply(200, { success: true, removed: body.channel_ids });
    }
    return reply(200, { success: true, replaced: body.pairs.map((p) => ({ old_id: p.old_id, summary: 'done' })), skipped: [] });
  };
  w.matchMedia = (query) => ({ media: query, matches: false, addEventListener() {}, removeEventListener() {},
                               addListener() {}, removeListener() {} });
  w.scrollTo = () => {};
  fakeLayout(w);
  JS.forEach((src) => w.eval(src));
  return { w, errors, calls };
}

const click = (ctx, el) => el.dispatchEvent(new ctx.w.MouseEvent('click', { bubbles: true, cancelable: true }));
const $ = (ctx, sel) => ctx.w.document.querySelector(sel);
const $$ = (ctx, sel) => Array.from(ctx.w.document.querySelectorAll(sel));

function pick(ctx, dim, label) {
  click(ctx, $(ctx, '#rs-table [data-pt-filter] [data-menu]'));
  const menu = $(ctx, '#rs-table [data-pt-fmenu]');
  click(ctx, menu.querySelector(`[data-fdim="${dim}"]`));
  const val = Array.from(menu.querySelectorAll('button.fb-val')).find((b) => text(b.querySelector('.fb-lbl')) === label);
  if (!val) throw new Error(`no ${dim} value ${label}`);
  click(ctx, val);
}

function view(ctx) {
  return {
    rows: $$(ctx, '#rs-table tbody tr[data-key]').map((tr) => ({
      old: text(tr.querySelector('td.pc-main a')),
      acct: text(tr.children[2]),
      groups: text(tr.children[3]),
      accept: !!tr.querySelector('[data-act="accept"]'),
      cells: Array.from(tr.children).map((td) => td.className),
    })),
    stats: text($(ctx, '#rs-stats')),
    count: text($(ctx, '#rs-count')),
    bulk_hidden: $(ctx, '[data-pt-bulk]').hidden,
    bulk: text($(ctx, '[data-pt-n]')),
    errors: ctx.errors,
  };
}

const out = {};
const record = async (name, fn) => {
  try { out[name] = await fn(); } catch (e) { out[name] = { error: `${e.message}\n${e.stack}` }; }
};

await record('boot', async () => {
  const ctx = boot();
  return { ...view(ctx), has_accept_all: !!$(ctx, '[data-act="accept-all"]'),
           has_scope_bands: !!$(ctx, 'tr.rs-acct'), headings: $$(ctx, '#rs-table thead th').map(text) };
});

await record('ready_only', async () => {
  const ctx = boot();
  pick(ctx, 'state', 'Ready');
  return view(ctx);
});

await record('needs_a_choice', async () => {
  const ctx = boot();
  pick(ctx, 'state', 'Needs a choice');
  return view(ctx);
});

await record('no_match', async () => {
  const ctx = boot();
  pick(ctx, 'state', 'No match');
  return view(ctx);
});

// Tick one ready row and one that has no match: Accept selected sends the ready one only.
await record('accept_selected', async () => {
  const ctx = boot();
  const keyOf = (tr) => tr.dataset.key;
  const ready = $$(ctx, '#rs-table tbody tr[data-key]').filter((tr) => tr.querySelector('[data-act="accept"]'));
  const notReady = $$(ctx, '#rs-table tbody tr[data-key]').filter((tr) => !tr.querySelector('[data-act="accept"]'));
  // The table redraws its rows on every tick, so each box is looked up again by its row's key.
  [ready[0], notReady[0]].map(keyOf).forEach((key) => {
    const cb = $(ctx, `#rs-table tbody tr[data-key="${key}"] [data-pt-pick]`);
    cb.checked = true;
    cb.dispatchEvent(new ctx.w.Event('change', { bubbles: true }));
  });
  const before = { bulk_hidden: $(ctx, '[data-pt-bulk]').hidden, bulk: text($(ctx, '[data-pt-n]')) };
  click(ctx, $(ctx, '[data-pt-act="accept"]'));
  await settle();
  return { before, ticked: [ready[0], notReady[0]].map(keyOf), calls: ctx.calls, after: view(ctx),
           toast: text($(ctx, '.toast')) };
});

// Select all takes every row the filters let through, not only the ones drawn.
await record('select_all_under_a_filter', async () => {
  const ctx = boot();
  pick(ctx, 'state', 'Ready');
  click(ctx, $(ctx, '[data-pt-all]'));
  return { bulk: text($(ctx, '[data-pt-n]')), all: text($(ctx, '[data-pt-all]')), picked: $$(ctx, '[data-pt-pick]:checked').length };
});

await record('single_accept', async () => {
  const ctx = boot();
  const tr = $$(ctx, '#rs-table tbody tr[data-key]').find((r) => r.querySelector('[data-act="accept"]'));
  click(ctx, tr.querySelector('[data-act="accept"]'));
  await settle();
  const nav = $(ctx, '.nav-count-replacements');
  return { calls: ctx.calls, after: view(ctx), nav: nav ? text(nav) : null, nav_hidden: nav ? nav.style.display === 'none' : null };
});

// A row's account cell says when its account last synced, and a phone's card says it too.
await record('account_cell', async () => {
  const ctx = boot();
  const tr = $$(ctx, '#rs-table tbody tr[data-key]')[0];
  return { acct: text(tr.children[2]), phone_fact: text(tr.querySelector('td.pc-main .pc-fact')) };
});

await record('group_start', async () => {
  const boots = JSON.parse(PAGE.match(/<script type="application\/json" id="rs-boot">(.*?)<\/script>/s)[1]);
  const fox = Object.entries(boots.payload.groups).find(([, name]) => name === 'Fox')[0];
  const ctx = boot(fox);
  return { ...view(ctx), chips: $$(ctx, '#rs-table .active-filter').map(text) };
});

// Remove from group (dev/changelog/2201): the No match row leaves its group through the
// group's own remove route, after a confirm.
const confirmIn = (ctx) => {
  const btns = $$(ctx, '.modal .modal-foot .btn');
  return btns[btns.length - 1];
};
await record('remove_no_match', async () => {
  const ctx = boot();
  pick(ctx, 'state', 'No match');
  click(ctx, $(ctx, '[data-pt-all]'));
  click(ctx, $(ctx, '[data-pt-act="remove"]'));
  await settle();
  const dialog = text($$(ctx, '.modal .modal-body').pop());
  const label = text(confirmIn(ctx));
  click(ctx, confirmIn(ctx));
  await settle();
  const nav = $(ctx, '.nav-count-replacements');
  return { dialog, label, calls: ctx.calls, toast: text($(ctx, '.toast')), nav: nav ? text(nav) : null,
           after: view(ctx) };
});

// The group's guard asks first: a second confirm, then the same request with confirm.
await record('remove_asks_first', async () => {
  const ctx = boot(null, { askFirst: true });
  const key = $$(ctx, '#rs-table tbody tr[data-key]').find((tr) => text(tr.querySelector('td.pc-main a')) === 'CNN').dataset.key;
  const cb = $(ctx, `#rs-table tbody tr[data-key="${key}"] [data-pt-pick]`);
  cb.checked = true;
  cb.dispatchEvent(new ctx.w.Event('change', { bubbles: true }));
  click(ctx, $(ctx, '[data-pt-act="remove"]'));
  await settle();
  const first = text($$(ctx, '.modal .modal-body').pop());
  click(ctx, confirmIn(ctx));
  await settle();
  const second = text($$(ctx, '.modal .modal-body').pop());
  click(ctx, confirmIn(ctx));
  await settle();
  return { first, second, calls: ctx.calls, after: view(ctx), toast: text($(ctx, '.toast')) };
});

// A ticked row with a match is passed over and named, as Accept selected passes over the rest.
await record('remove_passes_over_a_match', async () => {
  const ctx = boot();
  ['CNN', 'ESPN'].forEach((name) => {
    const key = $$(ctx, '#rs-table tbody tr[data-key]').find((tr) => text(tr.querySelector('td.pc-main a')) === name).dataset.key;
    const cb = $(ctx, `#rs-table tbody tr[data-key="${key}"] [data-pt-pick]`);
    cb.checked = true;
    cb.dispatchEvent(new ctx.w.Event('change', { bubbles: true }));
  });
  click(ctx, $(ctx, '[data-pt-act="remove"]'));
  await settle();
  const dialog = text($$(ctx, '.modal .modal-body').pop());
  click(ctx, confirmIn(ctx));
  await settle();
  return { dialog, calls: ctx.calls, after: view(ctx), toast: text($(ctx, '.toast')) };
});

process.stdout.write(JSON.stringify(out));
