/* Drives the Accounts list's Add account dialog in jsdom and prints what it observed as JSON.
   Called by tests/test_add_account_dialog.py, which owns every assertion - this file only
   reports.

   What is real: the /accounts page the app rendered, and util.js, sort-menu.js,
   account-actions.js, account-modal.js, sync-queue.js and accounts.js as shipped. Faked: the
   network, which records every POST to /api/accounts and answers with the new account's page.
   jsdom implements no navigation: going to the page is seen as its "Not implemented" report.

   argv: <page.html> <repo root> <the page's path and query>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , PAGE, REPO, PATH] = process.argv;
const html = fs.readFileSync(PAGE, 'utf8');
const JS = ['util.js', 'sort-menu.js', 'account-actions.js', 'account-modal.js', 'sync-queue.js', 'accounts.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

const errors = [];
const navigations = [];
const posts = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => {
  if (/navigation/i.test(e.message)) navigations.push(e.message);
  else errors.push(`jsdomError: ${e.message}`);
});
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const answer = (body) => Promise.resolve({
  ok: true, status: 200, statusText: 'OK', headers: { get: () => 'application/json' },
  json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)),
});

const dom = new JSDOM(html, {
  runScripts: 'dangerously', pretendToBeVisual: true, url: `http://localhost:5000${PATH}`, virtualConsole: vc,
  beforeParse(w) {
    w.fetch = (target, opts = {}) => {
      const path = new URL(String(target), 'http://localhost:5000').pathname;
      if ((opts.method || 'GET').toUpperCase() !== 'GET') {
        posts.push({ path, body: JSON.parse(opts.body || '{}') });
        return answer({ success: true, id: 7, url: '/accounts/7', message: 'Account "Harbor TV" added.' });
      }
      return answer({ success: true });
    };
    w.matchMedia = (query) => ({
      media: query, matches: false, onchange: null,
      addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
      dispatchEvent() { return false; },
    });
  },
});
const { window } = dom;
const { document } = window;
window.scrollTo = () => {};
JS.forEach((src) => window.eval(src));

const $ = (s) => document.querySelector(s);
const click = (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));
const set = (sel, value) => {
  const el = $(sel);
  if (el.type === 'checkbox') el.checked = value; else el.value = value;
  el.dispatchEvent(new window.Event(el.tagName === 'SELECT' || el.type === 'checkbox' ? 'change' : 'input', { bubbles: true }));
};
const dialog = () => Array.from(document.querySelectorAll('.modal')).find((m) => /Add account/.test(m.querySelector('.modal-head').textContent));
// What the view would show: a row is drawn unless hidden, or advanced while the list is Basic
// (style.css: .setlist[data-view="basic"] .frow[data-tier="advanced"]).
const shown = () => {
  const list = dialog().querySelector('.setlist');
  return Array.from(list.querySelectorAll('.frow')).filter((r) => !r.hidden
    && !(list.dataset.view === 'basic' && r.dataset.tier === 'advanced')).map((r) => r.dataset.frow);
};
const addBtn = () => Array.from(dialog().querySelectorAll('.modal-foot .btn')).find((b) => b.textContent === 'Add account');

async function main() {
  const out = {};
  await wait(20);
  out.openOnLoad = !!dialog();
  out.urlAfterLoad = window.location.pathname + window.location.search;
  if (!dialog()) click($('[data-add-account]'));
  out.title = dialog().querySelector('.modal-head h2').textContent;
  out.basic = shown();
  out.note = dialog().querySelector('.set-note').textContent;
  click(dialog().querySelector('[data-tier-set="advanced"]'));
  out.advanced = shown();
  click(dialog().querySelector('[data-tier-set="basic"]'));
  click(dialog().querySelector('[data-aa-type="m3u"]'));
  out.m3u = shown();
  out.providers = Array.from($('#aa-provider').options).map((o) => [o.value, o.textContent]);
  set('#aa-provider', 'new');
  out.newProvShown = !dialog().querySelector('[data-aa-newprov]').hidden;
  click(addBtn());
  out.emptyError = dialog().querySelector('.modal-foot-note').textContent;
  set('#aa-name', 'Harbor TV');
  set('#aa-m3u', 'http://harbor.test/get.php');
  click(addBtn());
  out.noProviderName = dialog().querySelector('.modal-foot-note').textContent;
  set('#aa-provname', 'Harbor');
  out.postsBefore = posts.length;
  click(addBtn());
  await wait(60);
  out.posts = posts;
  out.navigations = navigations.length;
  out.pendingToast = window.sessionStorage.getItem('app-pending-toast');
  out.errors = errors;
  return out;
}
main().then((out) => process.stdout.write(JSON.stringify(out)))
  .catch((e) => process.stdout.write(JSON.stringify({ errors: [...errors, String(e && e.stack)] })))
  .finally(() => { window.close(); process.exit(0); });
