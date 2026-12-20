/* Drives the REAL Hide Channels page's category picker in jsdom and prints what it observed
   as JSON. Called by tests/test_hide_rules_picker_js.py, which owns every assertion - this
   file only reports.

   What it is for: a category an enabled rule already hides is left off the picker (flat and
   grouped alike) with a count line saying how many; "Edit as pattern" and "Hide all" both
   return to the SAME picker (search, view, account filter, both sorts, ticks) on Back rather
   than a fresh one; and the Grouped view's own Sort (name / category count / channel count)
   is independent of the column sort inside each group.

   Real: the markup is what the Flask app rendered, and util.js, sort-menu.js, filter-bar.js, plain-table.js and
   hide-rules.js are the shipped files. The categories list and the pattern preview are faked - this is not
   about the server's own GLOB matching (that is tests/test_channel_hide_rules.py), only about
   what the picker does with the `hidden` flag it is handed.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html and ids.json
   ({account_id}). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const IDS = JSON.parse(fs.readFileSync(`${DIR}/ids.json`, 'utf8'));
const ACC = IDS.account_id;
const JS = ['util.js', 'sort-menu.js', 'filter-bar.js', 'plain-table.js', 'hide-rules.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);

// AR| (3 categories, 6 channels), ZZ| (2, 15), BBC (1, 2), and two already-hidden categories
// that must never reach the picker.
function categoriesCore() {
  return [
    { account_id: ACC, category_name: 'AR| News', channel_count: 2, hidden: false, hidden_reason: null },
    { account_id: ACC, category_name: 'AR| Sports', channel_count: 2, hidden: false, hidden_reason: null },
    { account_id: ACC, category_name: 'AR| Movies', channel_count: 2, hidden: false, hidden_reason: null },
    { account_id: ACC, category_name: 'ZZ| Sports', channel_count: 10, hidden: false, hidden_reason: null },
    { account_id: ACC, category_name: 'ZZ| Movies', channel_count: 5, hidden: false, hidden_reason: null },
    { account_id: ACC, category_name: 'BBC News', channel_count: 2, hidden: false, hidden_reason: null },
    { account_id: ACC, category_name: 'UK| News', channel_count: 4, hidden: true, hidden_reason: 'category_exact' },
    { account_id: ACC, category_name: 'FR| News', channel_count: 7, hidden: true, hidden_reason: 'category_glob' },
  ];
}

// The same list plus a whitespace-only name, which prefixOf() falls back to "(other)" for -
// only the group-sort scenarios need it, to prove "(other)" sorts last.
function categoriesWithOther() {
  return [...categoriesCore(),
         { account_id: ACC, category_name: '   ', channel_count: 1, hidden: false, hidden_reason: null }];
}

function boot(cats) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(PAGE, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: 'http://localhost:5000/channels/hide-rules', virtualConsole: vc });
  const w = dom.window;
  w.fetch = async (url, init = {}) => {
    const u = String(url);
    const reply = (status, body) => ({ ok: status < 300, status, statusText: '', headers: { get: () => null },
                                       json: async () => body });
    if (u.endsWith('/categories')) return reply(200, { success: true, categories: cats });
    if (u.endsWith('/preview')) {
      return reply(200, { success: true, matched: 0, scope_total: 0, hides_everything: false, sample: [] });
    }
    return Promise.reject(new Error(`no fixture for ${u}`));
  };
  w.matchMedia = (query) => ({ media: query, matches: false, addEventListener() {}, removeEventListener() {},
                               addListener() {}, removeListener() {} });
  w.scrollTo = () => {};
  fakeLayout(w);
  w.eval(JS[0]);
  const cfg = Array.from(w.document.querySelectorAll('script:not([src])'))
    .find((s) => s.textContent.includes('window.HIDE_RULES_CONFIG'));
  w.eval(cfg.textContent);
  JS.slice(1).forEach((src) => w.eval(src));
  return { w, errors };
}

const settle = () => new Promise((r) => setTimeout(r, 20));

async function openPicker(cats) {
  const ctx = boot(cats);
  ctx.w.openCategoryPicker(null);
  await settle();
  return ctx;
}

function pkRoot(ctx) { return ctx.w.document.getElementById('pk-table-wrap'); }

function flatNames(ctx) {
  return Array.from(pkRoot(ctx).querySelectorAll('tbody tr .cat-name-cell')).map(text);
}

function leftOutText(ctx) {
  const el = ctx.w.document.querySelector('.picker-left-out');
  return el ? text(el) : '';
}

function groupNames(ctx) {
  return Array.from(ctx.w.document.querySelectorAll('.cat-group .cat-group-name')).map(text);
}

function switchToGrouped(ctx) {
  const btn = Array.from(ctx.w.document.querySelectorAll('#pk-view-toggle .seg-btn'))
    .find((b) => b.dataset.view === 'grouped');
  btn.click();
}

function clickBtnByText(root, label) {
  const btn = Array.from(root.querySelectorAll('.btn, button')).find((b) => text(b) === label);
  if (!btn) throw new Error(`no button labeled "${label}"`);
  btn.click();
}

const out = {};
async function go(name, fn) {
  try {
    out[name] = await fn();
  } catch (e) {
    out[name] = { error: `${e.message}\n${e.stack}` };
  }
}

await go('flat_list', async () => {
  const ctx = await openPicker(categoriesCore());
  return { names: flatNames(ctx), leftOut: leftOutText(ctx), errors: ctx.errors };
});

await go('grouped_list', async () => {
  const ctx = await openPicker(categoriesCore());
  switchToGrouped(ctx);
  await settle();
  const names = Array.from(pkRoot(ctx).querySelectorAll('.cat-name-cell')).map(text);
  return { names, leftOut: leftOutText(ctx), errors: ctx.errors };
});

await go('disabled_rule_shown', async () => {
  const cats = [{ account_id: ACC, category_name: 'DE| Sport', channel_count: 3, hidden: false, hidden_reason: null }];
  const ctx = await openPicker(cats);
  return { names: flatNames(ctx), leftOut: leftOutText(ctx), errors: ctx.errors };
});

await go('edit_as_pattern', async () => {
  const ctx = await openPicker(categoriesCore());
  const key = `${ACC}|AR| Sports`;
  pkRoot(ctx).querySelector(`[data-editpattern="${key}"]`).click();
  await settle();
  const modal = ctx.w.document.querySelector('.modal-panel');
  return {
    form: {
      title: text(modal.querySelector('.modal-head h2')),
      pattern: modal.querySelector('#rf-pattern').value,
      account: modal.querySelector('#rf-account').value,
    },
    errors: ctx.errors,
  };
});

await go('edit_as_pattern_back', async () => {
  const ctx = await openPicker(categoriesCore());
  // Search, switch to grouped, and tick one row before leaving for the pattern form.
  const search = ctx.w.document.getElementById('pk-search');
  search.value = 'ar';
  search.dispatchEvent(new ctx.w.Event('input'));
  switchToGrouped(ctx);
  await settle();
  const cb = pkRoot(ctx).querySelector('[data-act="pick-cat"]');
  cb.checked = true;
  cb.dispatchEvent(new ctx.w.Event('change'));
  await settle();
  const key = `${ACC}|AR| Sports`;
  pkRoot(ctx).querySelector(`[data-editpattern="${key}"]`).click();
  await settle();
  clickBtnByText(ctx.w.document.querySelector('.modal-foot'), 'Back');
  await settle();
  const reopened = ctx.w.document.getElementById('pk-search');
  return {
    pickerReopened: !!reopened,
    search: reopened ? reopened.value : null,
    view: ctx.w.document.querySelector('#pk-view-toggle .seg-btn.active').dataset.view,
    pickedCount: text(ctx.w.document.querySelector('.picked-count')),
    errors: ctx.errors,
  };
});

await go('hideall_back', async () => {
  const ctx = await openPicker(categoriesCore());
  switchToGrouped(ctx);
  await settle();
  pkRoot(ctx).querySelector('[data-hideall="AR| "]').click();
  await settle();
  clickBtnByText(ctx.w.document.querySelector('.modal-foot'), 'Back');
  await settle();
  const toggle = ctx.w.document.querySelector('#pk-view-toggle .seg-btn.active');
  return { pickerReopened: !!toggle, view: toggle ? toggle.dataset.view : null, errors: ctx.errors };
});

// Everything downstream of (other) excluded by design - category_count/channel_count ties
// against it are not the thing under test here.
function withoutOther(names) { return names.filter((n) => n !== '(other)'); }

await go('group_sort_default', async () => {
  const ctx = await openPicker(categoriesWithOther());
  switchToGrouped(ctx);
  await settle();
  return { order: groupNames(ctx), errors: ctx.errors };
});

await go('group_sort_name_reversed', async () => {
  const ctx = await openPicker(categoriesWithOther());
  switchToGrouped(ctx);
  await settle();
  ctx.w.document.getElementById('pk-group-sort-btn').click();
  ctx.w.document.querySelector('[data-sort-key="name"]').click();
  await settle();
  return { order: groupNames(ctx), errors: ctx.errors };
});

await go('group_sort_category_count', async () => {
  const ctx = await openPicker(categoriesWithOther());
  switchToGrouped(ctx);
  await settle();
  ctx.w.document.getElementById('pk-group-sort-btn').click();
  ctx.w.document.querySelector('[data-sort-key="category_count"]').click();
  await settle();
  const first = withoutOther(groupNames(ctx));
  ctx.w.document.getElementById('pk-group-sort-btn').click();
  ctx.w.document.querySelector('[data-sort-key="category_count"]').click();
  await settle();
  const second = withoutOther(groupNames(ctx));
  return { first_click: first, second_click: second, errors: ctx.errors };
});

await go('group_sort_channel_count', async () => {
  const ctx = await openPicker(categoriesWithOther());
  switchToGrouped(ctx);
  await settle();
  ctx.w.document.getElementById('pk-group-sort-btn').click();
  ctx.w.document.querySelector('[data-sort-key="channel_count"]').click();
  await settle();
  return { order: withoutOther(groupNames(ctx)), errors: ctx.errors };
});

await go('inner_column_sort_unaffected', async () => {
  const ctx = await openPicker(categoriesWithOther());
  switchToGrouped(ctx);
  await settle();
  // Reorder the groups themselves first, so the test proves the column click below only
  // touches rows inside one group's own table.
  ctx.w.document.getElementById('pk-group-sort-btn').click();
  ctx.w.document.querySelector('[data-sort-key="channel_count"]').click();
  await settle();
  const groupOrderBefore = withoutOther(groupNames(ctx));
  const findAr = () => Array.from(ctx.w.document.querySelectorAll('.cat-group'))
    .find((g) => text(g.querySelector('.cat-group-name')) === 'AR|');
  findAr().querySelector('th[data-sortcol="category_name"]').click();
  await settle();
  // Re-found: rerenderPickerTable() replaced #pk-table-wrap's children, so the pre-click
  // reference is now detached and would still read the old, unsorted names.
  const innerNames = Array.from(findAr().querySelectorAll('.cat-name-cell')).map(text);
  const groupOrderAfter = withoutOther(groupNames(ctx));
  return { innerNames, groupOrderBefore, groupOrderAfter, errors: ctx.errors };
});

out.ids = IDS;
process.stdout.write(JSON.stringify(out));
