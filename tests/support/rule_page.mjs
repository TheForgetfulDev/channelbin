/* Drives the REAL /rules/<id> page (static/js/rule-detail.js over the shared actions in
   static/js/auto-rule-modal.js and util.js) in jsdom and prints what it observed as JSON.
   Called by tests/test_rule_page_conformance.py, which owns every assertion.

   Real: the markup the Flask app rendered (page.html, and skip.html - the same page with
   History filtered to Skipped), the page's RULE_CONFIG script as served, and the shipped
   util.js, auto-rule-modal.js and rule-detail.js. Faked: jsonFetch (answers per scenario),
   showToast (recorded), swapFromServer (recorded, so which regions an action redraws is an
   observation), matchMedia (answers per width), and the page fetch History's swap makes,
   which answers skip.html.

   argv: <fixture dir> <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const read = (f) => fs.readFileSync(`${DIR}/${f}`, 'utf8');
const PAGE = read('page.html');
const SKIP = read('skip.html');
const { rule: RID } = JSON.parse(read('ids.json'));
const JS = ['util.js', 'auto-rule-modal.js', 'rule-detail.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const EV = { queued: false, rule_id: RID, scheduled: 1, skipped: {}, already_scheduled: 0,
             retracked: 0, error: null, problems: null, abandoned: false,
             guide_reach: '2026-10-16T23:00:00' };

function boot({ width = 1280, answers = {}, realSwap = false } = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(PAGE, {
    runScripts: 'outside-only', pretendToBeVisual: true,
    url: `http://localhost:5000/rules/${RID}`, virtualConsole: vc,
  });
  const w = dom.window;
  w.matchMedia = (query) => {
    const max = /max-width:\s*(\d+)px/.exec(query);
    return { media: query, matches: max ? width <= Number(max[1]) : false,
             addEventListener() {}, removeEventListener() {} };
  };
  const fetched = [];
  w.fetch = (url) => {
    fetched.push(String(url));
    return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(SKIP) });
  };
  w.eval(JS[0]);
  w.SWAPPED = [];
  if (!realSwap) {
    w.eval('swapFromServer = function (sel) { SWAPPED.push.apply(SWAPPED, sel); return Promise.resolve(document); };');
  }
  const cfg = Array.from(w.document.querySelectorAll('script:not([src])'))
    .find((s) => s.textContent.includes('window.RULE_CONFIG'));
  w.eval(cfg.textContent);
  w.eval(JS[1]);
  w.SENT = [];
  w.TOASTS = [];
  w.ANSWERS = answers;
  w.eval(`
    jsonFetch = function (url, opts) {
      opts = opts || {};
      SENT.push({ url: url, method: opts.method || 'GET',
                  body: opts.body ? JSON.parse(opts.body) : null });
      const a = ANSWERS[(opts.method || 'GET') + ' ' + url];
      if (!a) return Promise.reject(new Error('unexpected ' + url));
      if (a.reject) return Promise.reject(new Error(a.reject));
      return Promise.resolve(a);
    };
    showToast = function (msg, o) {
      o = o || {};
      TOASTS.push({ msg: msg, type: o.type || 'success' });
    };
  `);
  w.eval(JS[2]);
  return { w, errors, fetched };
}

const settle = async (w) => {
  for (let i = 0; i < 6; i += 1) await new Promise((r) => w.setTimeout(r, 0));
};
const $ = (w, sel) => w.document.querySelector(sel);
const $$ = (w, sel) => Array.from(w.document.querySelectorAll(sel));
const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);
const done = (c, extra = {}) => Object.assign({
  sent: c.w.SENT, toasts: c.w.TOASTS, swapped: c.w.SWAPPED, errors: c.errors,
}, extra);

const out = {};
const host = (c) => $(c.w, '#rule-settings');
{
  const c = boot();
  const h = host(c);
  out.form = {
    host_class: h.className,
    view: h.dataset.view,
    tier_buttons: $$(c.w, '#rule-settings [data-tier-set]').map((b) => [b.dataset.tierSet, b.className.includes('on')]),
    rows: $$(c.w, '#rule-settings .frow').map((r) => [text(r.querySelector('.fl-name')), r.dataset.tier]),
    save: text($(c.w, '#rule-settings [data-ar-save]')),
    note: text($(c.w, '#rule-settings .set-note span')),
    errors: c.errors,
  };
  $(c.w, '#rule-settings [data-tier-set="advanced"]').click();
  out.advanced = { view: h.dataset.view, note: text($(c.w, '#rule-settings .set-note span')),
                   buttons: $$(c.w, '#rule-settings [data-tier-set]').map((b) => [b.dataset.tierSet, b.className.includes('on')]),
                   errors: c.errors };
}
{
  const c = boot();
  const panel = (id) => !$(c.w, `[data-tab-panel="${id}"]`).hidden;
  const before = ['coming', 'history', 'settings'].map(panel);
  $(c.w, '#rule-tabs [data-tab="history"]').click();
  await settle(c.w);
  out.tabs = {
    before, after: ['coming', 'history', 'settings'].map(panel),
    address_bar: c.w.location.pathname + c.w.location.search,
    active: $$(c.w, '#rule-tabs .tab.active').map((t) => t.dataset.tab),
    errors: c.errors,
  };
}
{
  const c = boot({ answers: { [`PUT /api/auto-rules/${RID}`]: { success: true, evaluation: EV } } });
  const h = host(c);
  const prefill = {
    name: h.querySelector('#ar-name').value,
    limit_count: h.querySelector('#ar-limit-count').value,
    limit_hours: h.querySelector('#ar-limit-hours').value,
    cap: h.querySelector('#ar-cap').value,
    repeats: h.querySelector('#ar-repeats').checked,
  };
  h.querySelector('#ar-cap').value = '4';
  h.querySelector('[data-ar-save]').click();
  await settle(c.w);
  out.edit_save = done(c, { prefill });
}
{
  const c = boot({ answers: { [`PUT /api/auto-rules/${RID}`]: { success: true, evaluation: null } } });
  host(c).querySelector('[data-ar-save]').click();
  await settle(c.w);
  out.edit_paused = done(c);
}
{
  const c = boot();
  host(c).querySelector('#ar-name').value = '';
  host(c).querySelector('[data-ar-save]').click();
  await settle(c.w);
  out.edit_blank = done(c, { error: text(host(c).querySelector('#ar-err')), shown: !host(c).querySelector('#ar-err').hidden });
}
{
  const c = boot({ answers: { [`POST /api/auto-rules/${RID}/pause`]: { success: true } } });
  $(c.w, '.ph-acts [data-act="pause"]').click();
  await settle(c.w);
  out.pause = done(c);
}
{
  const c = boot({ answers: { [`POST /api/auto-rules/${RID}/check`]: { success: true, evaluation: EV } } });
  $(c.w, '#rule-checks [data-act="check"]').click();
  await settle(c.w);
  out.check = done(c);
}
{
  const c = boot({ answers: { [`DELETE /api/auto-rules/${RID}`]: { success: true, cancelled: 0, kept: 0 } } });
  $(c.w, '.ph-acts [data-act="delete"]').click();
  $$(c.w, '.modal .modal-foot .btn-danger').pop().click();
  await settle(c.w);
  const navigated = c.errors.some((e) => /navigation/i.test(e));
  out.delete = done(c, { navigated, errors: c.errors.filter((e) => !/navigation/i.test(e)) });
}
{
  const c = boot({ realSwap: true });
  $(c.w, '[data-hist="skip"]').click();
  await settle(c.w);
  out.hist_filter = done(c, {
    fetched: c.fetched,
    swapped: ['#rule-history'].filter(() => c.fetched.length === 1),
    address_bar: c.w.location.pathname + c.w.location.search,
    active_chip: $(c.w, '[data-hist="skip"]').className,
  });
}
{
  const c = boot({ realSwap: true });
  const ev = new c.w.MouseEvent('click', { bubbles: true, cancelable: true, ctrlKey: true });
  $(c.w, '[data-hist="skip"]').dispatchEvent(ev);
  await settle(c.w);
  // Left to the browser, which jsdom cannot be: the link's own navigation is what it tries.
  out.hist_newtab = { fetched: c.fetched, prevented: ev.defaultPrevented,
                      errors: c.errors.filter((e) => !/navigation/i.test(e)) };
}
process.stdout.write(JSON.stringify(out));
