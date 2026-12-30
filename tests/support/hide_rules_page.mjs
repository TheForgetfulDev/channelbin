/* Drives the REAL Hide channels page's list in jsdom and prints what it observed as JSON.
   Called by tests/test_hide_rules_page_js.py, which owns every assertion - this file only
   reports.

   What it is for: the rules are a plain table, its + Filter holds Status, Type and Account,
   and the big numbers above it follow the Account filter. "Account is X" lists X's own rules
   and no others, with Matches counted on X alone (dev/changelog/1678, then mockup 100). All of
   it is client-side rendering from HIDE_RULES_CONFIG, so a page that drew every rule's total
   serves exactly the same markup.

   Real: the markup is what the Flask app rendered, the page's own HIDE_RULES_CONFIG script is
   evaluated as served, and util.js, sort-menu.js, filter-bar.js, plain-table.js and
   hide-rules.js are the shipped files. base.html's other inline scripts do not run - they poll
   the server and are not what this is about. Nothing here makes a request: the filter only
   re-renders.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html and ids.json
   ({accounts: {name: id}, rules: {pattern: id}}). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const IDS = JSON.parse(fs.readFileSync(`${DIR}/ids.json`, 'utf8'));
const JS = ['util.js', 'sort-menu.js', 'filter-bar.js', 'plain-table.js', 'hide-rules.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);

function boot(phone = false, opts = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(opts.page || PAGE, { runScripts: 'outside-only', pretendToBeVisual: true,
                                             url: opts.url || 'http://localhost:5000/channels/hide-rules',
                                             virtualConsole: vc });
  const w = dom.window;
  w.fetch = opts.fetch || (() => Promise.reject(new Error('no request expected')));
  w.scrollTo = () => {};   // the filter's popover scrolls to its trigger; jsdom has no layout
  w.matchMedia = (query) => ({ media: query, matches: phone && query.includes('max-width: 960px'),
                               addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
  fakeLayout(w);
  const tilesServed = tiles(w);
  w.eval(JS[0]);
  const cfg = Array.from(w.document.querySelectorAll('script:not([src])'))
    .find((s) => s.textContent.includes('window.HIDE_RULES_CONFIG'));
  w.eval(cfg.textContent);
  JS.slice(1).forEach((src) => w.eval(src));
  return { w, errors, tilesServed };
}

function tiles(w) {
  const t = (id) => text(w.document.getElementById(id));
  return {
    hidden: t('hr-t-hidden'), hidden_sub: t('hr-t-hidden-s'),
    rules_on: t('hr-t-rules-on'), rules: t('hr-t-rules'), rules_sub: t('hr-t-rules-s'),
    deferred: t('hr-t-deferred'),
    deferred_warn: w.document.getElementById('hr-t-deferred-tile').classList.contains('warn'),
    offered: t('hr-t-offered'), offered_sub: t('hr-t-offered-s'),
  };
}

function rows(w) {
  return Array.from(w.document.querySelectorAll('#rules-section tbody tr[data-key]')).map((tr) => {
    const n = tr.querySelector('td.num > span');
    return {
      pattern: text(tr.querySelector('td.pc-main code')),
      matches: text(n),
      tip: n ? n.getAttribute('data-tip') : null,
      kept: text(tr.querySelector('td.num .text-warning')),
      dim: tr.classList.contains('row-dim'),
      // The phone card's pieces (design/standard.md 4.10): which cell is its lead, name, chips
      // and menu, and the one line it keeps of the Matches column.
      cells: Array.from(tr.children).map((td) => td.className),
      card: text(tr.querySelector('td.pc-main .pc-only')),
      card_switches: tr.querySelectorAll('td.pc-chips .pc-only [data-act="toggle-rule"]').length,
    };
  });
}

function chips(w) {
  return Array.from(w.document.querySelectorAll('#rules-section .active-filter')).map(text);
}

function view(ctx) {
  return { chips: chips(ctx.w), rows: rows(ctx.w), tiles: tiles(ctx.w), errors: ctx.errors };
}

const click = (ctx, el) => el.dispatchEvent(new ctx.w.MouseEvent('click', { bubbles: true, cancelable: true }));

// + Filter, the dimension, then the value: the clicks a person makes.
function pick(ctx, dim, label, op = 'is') {
  const doc = ctx.w.document;
  click(ctx, doc.querySelector('#rules-section [data-pt-filter] [data-menu]'));
  const menu = doc.querySelector('#rules-section [data-pt-fmenu]');
  click(ctx, menu.querySelector(`[data-fdim="${dim}"]`));
  const val = Array.from(menu.querySelectorAll('button.fb-val')).find((b) => text(b.querySelector('.fb-lbl')) === label);
  if (!val) throw new Error(`no ${dim} value ${label}`);
  click(ctx, op === 'is' ? val : val.parentElement.querySelector(`[data-fop="${op}"]`));
}

const out = {};
const record = (name, fn) => {
  try {
    out[name] = fn();
  } catch (e) {
    out[name] = { error: `${e.message}\n${e.stack}` };
  }
};

record('boot', () => {
  const ctx = boot();
  return Object.assign(view(ctx), { tiles_served: ctx.tilesServed });
});

record('one_account', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Alpha');
  return view(ctx);
});

record('account_without_rules', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Beta');
  return view(ctx);
});

record('two_accounts', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Alpha');
  pick(ctx, 'acct', 'Gamma');
  return view(ctx);
});

record('every_account', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Every account');
  return view(ctx);
});

record('alpha_and_every_account', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Alpha');
  pick(ctx, 'acct', 'Every account');
  return view(ctx);
});

record('not_alpha', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Alpha', 'not');
  return view(ctx);
});

// On a phone a row's kebab opens the bottom sheet, and a tap on its Delete rule asks the
// delete's own confirm.
record('phone_menu', () => {
  const ctx = boot(true);
  const kebab = ctx.w.document.querySelector('#rules-section td.pc-menu [data-menu]');
  click(ctx, kebab);
  const sheet = ctx.w.document.querySelector('.modal .acct-sheet');
  const acts = sheet ? Array.from(sheet.querySelectorAll('.sheet-act')).map(text) : [];
  const title = sheet ? text(sheet.closest('.modal').querySelector('.modal-head h2')) : null;
  const del = sheet && Array.from(sheet.querySelectorAll('.sheet-act')).find((b) => text(b) === 'Delete rule');
  if (del) click(ctx, del);
  const confirm = Array.from(ctx.w.document.querySelectorAll('.modal')).map((m) => text(m.querySelector('.modal-head h2')));
  return { acts, title, confirm, popover_open: !!ctx.w.document.querySelector('#rules-section .menu.open'), errors: ctx.errors };
});

record('table_class', () => {
  const ctx = boot();
  return { cls: ctx.w.document.querySelector('#rules-section table').className };
});

record('disabled', () => {
  const ctx = boot();
  pick(ctx, 'state', 'Disabled');
  return view(ctx);
});

record('by_type', () => {
  const ctx = boot();
  pick(ctx, 'kind', 'Category');
  return view(ctx);
});

record('cleared', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Alpha');
  pick(ctx, 'acct', 'Alpha');
  return view(ctx);
});

record('sorted_by_matches', () => {
  const ctx = boot();
  pick(ctx, 'acct', 'Alpha');
  pick(ctx, 'acct', 'Every account');
  // The heading's own click sorts it its own way (most first), a second click reverses it.
  const head = () => ctx.w.document.querySelector('#rules-section th[data-pt-sort="matches"]');
  click(ctx, head());
  const first = rows(ctx.w).map((r) => r.pattern);
  click(ctx, head());
  const second = rows(ctx.w).map((r) => r.pattern);
  return { first, second, errors: ctx.errors };
});

// Switching on a rule that hides its whole scope (dev/changelog/1946): the server refuses the
// plain switch with the count, the page asks, and the second request carries `confirm`.
// Navigation after the save is jsdom's "not implemented", so errors are filtered of it.
async function toggleHidesEverything(answer) {
  const ctx = boot();
  const calls = [];
  const reply = (status, body) => ({ ok: status < 300, status, statusText: '', headers: { get: () => null },
                                     json: async () => body });
  ctx.w.fetch = async (url, init = {}) => {
    const body = JSON.parse(init.body || '{}');
    calls.push({ url: String(url), method: init.method, body });
    if (!body.confirm) {
      return reply(409, { error: 'That pattern matches every channel you have - all 5 of them. Send confirm to save it anyway.',
                          preview: { hides_everything: true, matched: 5 } });
    }
    return reply(200, { success: true, materialized: true, rule: { id: 1, match_count: 5 } });
  };
  const cb = ctx.w.document.querySelector('#rules-section tbody tr:first-child [data-act="toggle-rule"]');
  cb.checked = true;
  cb.dispatchEvent(new ctx.w.Event('change', { bubbles: true }));
  const settle = () => new Promise((r) => setTimeout(r, 20));
  await settle();
  const modal = ctx.w.document.querySelector('.modal');
  const seen = {
    title: modal ? text(modal.querySelector('.modal-head h2')) : null,
    body: modal ? text(modal.querySelector('.modal-body')) : null,
    buttons: modal ? Array.from(modal.querySelectorAll('.modal-foot .btn')).map(text) : [],
  };
  if (modal) {
    const btns = Array.from(modal.querySelectorAll('.modal-foot .btn'));
    btns[answer === 'confirm' ? btns.length - 1 : 0].click();
  }
  await settle();
  return { ...seen, calls, checked: cb.checked,
           errors: ctx.errors.filter((e) => !e.includes('Not implemented')) };
}
out.toggle_confirmed = await toggleHidesEverything('confirm');
out.toggle_cancelled = await toggleHidesEverything('cancel');

// Opened from another page's "Hide this category..." (dev/changelog/2233): the page the app
// rendered for that address opens the new-rule form filled in, asks the server what the rule
// would hide, and takes the parameters off its address so the reload after a save does not
// open it again.
async function prefilled() {
  const calls = [];
  const fetch = async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method, body: JSON.parse(init.body || '{}') });
    return { ok: true, status: 200, statusText: '', headers: { get: () => null },
             json: async () => ({ success: true, matched: 1, deferred: 0, scope_total: 5,
                                  hides_everything: false, sample: [{ name: 'BBC' }],
                                  categories: ['UK| News'],
                                  lineups: { lines: 3, channels: 2, lineups: ['Curated'] } }) };
  };
  const ctx = boot(false, { page: fs.readFileSync(`${DIR}/prefill.html`, 'utf8'), fetch,
                            url: 'http://localhost:5000/channels/hide-rules?new=category_exact&pattern=UK%7C%20News' });
  await new Promise((r) => setTimeout(r, 20));
  const modal = ctx.w.document.querySelector('.modal');
  return {
    title: modal ? text(modal.querySelector('.modal-head h2')) : null,
    pattern: modal ? modal.querySelector('#rf-pattern').value : null,
    account: modal ? modal.querySelector('#rf-account').value : null,
    label: modal ? text(modal.querySelector('.rule-form-row label:nth-child(2) .fl-label')) : null,
    headline: modal ? text(modal.querySelector('.preview-headline')) : null,
    lineups: modal ? text(modal.querySelector('.preview-lineups')) : null,
    save_disabled: modal ? modal.querySelector('.modal-foot .btn-primary').disabled : null,
    search: ctx.w.location.search, calls, errors: ctx.errors,
  };
}
out.prefilled = await prefilled();

// A preview that answers while the rule is being saved must not turn Save back on.
async function savedWhileThePreviewAnswers() {
  const saves = [];
  let answerPreview;
  const reply = (body) => ({ ok: true, status: 200, statusText: '', headers: { get: () => null }, json: async () => body });
  const fetch = (url) => {
    if (String(url).endsWith('/preview')) return new Promise((r) => { answerPreview = () => r(reply({ success: true, matched: 1, scope_total: 5, sample: [], categories: [] })); });
    saves.push(String(url));
    return new Promise(() => {});
  };
  const ctx = boot(false, { page: fs.readFileSync(`${DIR}/prefill.html`, 'utf8'), fetch,
                            url: 'http://localhost:5000/channels/hide-rules?new=category_exact&pattern=UK%7C%20News' });
  const settle = () => new Promise((r) => setTimeout(r, 20));
  await settle();
  const save = ctx.w.document.querySelector('.modal .modal-foot .btn-primary');
  save.disabled = false;
  save.click();
  answerPreview();
  await settle();
  const after = { disabled: save.disabled, label: text(save) };
  save.click();
  return { ...after, saves: saves.length, errors: ctx.errors };
}
out.saving = await savedWhileThePreviewAnswers();

// The rule for a lineup's repeated headings: its row, then the wizard's third choice, which opens
// the saved rule since there is one, and the form's preview (dev/changelog/2471).
async function headings() {
  const calls = [];
  const fetch = async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method, body: JSON.parse(init.body || '{}') });
    return { ok: true, status: 200, statusText: '', headers: { get: () => null },
             json: async () => ({ success: true, matched: 0, deferred: 0, hides_everything: false, sample: [],
                                  headings: { lines: 5, lineups: ['Curated'], streams: [
                                    { name: 'NBC', names: 4, lines: 3, hides: ['OHIO', '<b>UTAH</b>'], keeps: ['NBC HD'] },
                                    { name: 'NCAAF 85:', names: 4, lines: 2, hides: ['GOLF'], keeps: [], left_out: true },
                                    { name: 'ELSEWHERE', names: 4, lines: 0, hides: [], keeps: [], left_out: false }] } }) };
  };
  const ctx = boot(false, { page: fs.readFileSync(`${DIR}/headings.html`, 'utf8'), fetch });
  const doc = ctx.w.document;
  const row = Array.from(doc.querySelectorAll('#rules-section tbody tr[data-key]'))
    .find((tr) => text(tr).includes('Repeated headings'));
  const seen = { row: Array.from(row.children).slice(0, 4).map(text), tip: row.querySelector('td.num > span').getAttribute('data-tip') };
  click(ctx, doc.getElementById('hr-add-btn'));
  const radio = doc.querySelector('.modal input[value="headings"]');
  radio.checked = true;
  radio.dispatchEvent(new ctx.w.Event('change', { bubbles: true }));
  click(ctx, doc.querySelector('.modal .modal-foot .btn-primary'));
  await new Promise((r) => setTimeout(r, 20));
  const modal = Array.from(doc.querySelectorAll('.modal')).pop();
  const form = { title: text(modal.querySelector('.modal-head h2')), number: modal.querySelector('#rf-pattern').value,
    account: !!modal.querySelector('#rf-account'), headline: text(modal.querySelector('.preview-headline')),
    warn: text(modal.querySelector('.warn-box')),
    rows: Array.from(modal.querySelectorAll('.hr-headings tbody tr')).map((tr) => Array.from(tr.children).map(text)),
    save_disabled: modal.querySelector('.modal-foot .btn-primary').disabled, calls: calls.slice() };
  const saveOff = {};
  for (const v of ['abc', '0', '', '15']) {
    const box = modal.querySelector('#rf-pattern');
    box.value = v;
    box.dispatchEvent(new ctx.w.Event('input', { bubbles: true }));
    await new Promise((r) => setTimeout(r, 350));   // past the preview's own wait
    saveOff[v] = modal.querySelector('.modal-foot .btn-primary').disabled;
  }
  return { ...seen, ...form, save_off: saveOff, errors: ctx.errors };
}
out.headings = await headings();

out.ids = IDS;
process.stdout.write(JSON.stringify(out));
