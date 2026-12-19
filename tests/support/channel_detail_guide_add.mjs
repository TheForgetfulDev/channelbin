/* Drives the REAL /channels/<id> page's Add to Guide in jsdom and prints what it observed as
   JSON. Called by tests/test_channel_detail_guide_add_js.py, which owns every assertion -
   this file only reports. Same shape as tests/support/account_detail_page.mjs.

   What it is for: when another row of the channel's stream is already in the guide, Add to
   Guide asks before it posts, and posts `confirm` only on Add anyway (dev/changelog/1895).
   And the Count its history switch on a replacement's page moves and posts when clicked,
   which the page's click delegate once stopped (dev/changelog/2100). Nothing of that is
   visible in the page's markup.

   Real: each page is what the Flask app rendered, and util.js + channel-detail.js are the
   shipped files evaluated the way their <script src> would have been. Faked: the network,
   and HTMLFormElement.submit(), which jsdom does not implement and which is recorded.

   argv: <fixture dir> <repo root>. The fixture dir holds conflict.html, clean.html and
   replaced.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const JS = ['util.js', 'sort-menu.js', 'channel-detail.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

function boot(page) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const submitted = [];
  const fetched = [];
  const dom = new JSDOM(fs.readFileSync(`${DIR}/${page}.html`, 'utf8'), {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: 'http://localhost:5000/channels/1',
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (url) => { fetched.push(String(url)); return Promise.resolve({
        ok: true, status: 200, headers: { get: () => 'application/json' },
        json: () => Promise.resolve({}), text: () => Promise.resolve('{}'),
      }); };
      w.matchMedia = (query) => ({
        media: query, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
      w.IntersectionObserver = class { observe() {} disconnect() {} };
      w.HTMLFormElement.prototype.submit = function submit() {
        submitted.push({
          action: this.getAttribute('action'),
          confirm: (this.querySelector('input[name="confirm"]') || {}).value || null,
        });
      };
    },
  });
  const { window } = dom;
  window.scrollTo = () => {};
  JS.forEach((src) => window.eval(src));
  return { window, document: window.document, errors, submitted, fetched };
}

const settle = () => new Promise((r) => setTimeout(r, 30));

// A submit event the way a click on the form's button raises one; returns whether the
// page let it through (true) or held it to ask first (false).
function submitEvent(c, form) {
  const ev = new c.window.Event('submit', { bubbles: true, cancelable: true });
  return form.dispatchEvent(ev);
}

async function scenario(page, answer) {
  const c = boot(page);
  const forms = Array.from(c.document.querySelectorAll('form[data-guide-add]'));
  const form = forms[0];
  const out = { forms: forms.length, errors: c.errors };
  if (!form) return out;
  out.passedThrough = submitEvent(c, form);
  await settle();
  const modal = c.document.querySelector('.modal-panel');
  out.dialog = modal ? {
    title: (modal.querySelector('.modal-head') || modal).textContent.replace(/\s+/g, ' ').trim(),
    items: Array.from(modal.querySelectorAll('.confirm-list li')).map((li) => li.textContent),
    buttons: Array.from(modal.querySelectorAll('.modal-foot .btn')).map((b) => b.textContent.trim()),
  } : null;
  if (modal && answer) {
    const btn = Array.from(modal.querySelectorAll('.modal-foot .btn'))
      .find((b) => b.textContent.trim() === answer);
    btn.dispatchEvent(new c.window.MouseEvent('click', { bubbles: true, cancelable: true }));
    await settle();
  }
  out.submitted = c.submitted;
  return out;
}

// A click on the switch itself, then one on its label, the way a person turns it.
async function historySwitch() {
  const c = boot('replaced');
  const sw = c.document.querySelector('input[data-act="history"]');
  const out = { found: !!sw, errors: c.errors };
  if (!sw) return out;
  out.before = sw.checked;
  sw.click();
  out.afterClick = sw.checked;
  await settle();
  out.posted = c.fetched.filter((u) => u.endsWith('/health'));
  return out;
}

const result = {
  historySwitch: await historySwitch(),
  conflictAddAnyway: await scenario('conflict', 'Add anyway'),
  conflictCancel: await scenario('conflict', 'Cancel'),
  clean: await scenario('clean', null),
};
process.stdout.write(JSON.stringify(result), () => process.exit(0));
