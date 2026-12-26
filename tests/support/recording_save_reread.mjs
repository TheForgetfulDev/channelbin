/* Drives the REAL recording page's Edit details save in jsdom and prints what it observed
   as JSON. Called by tests/test_recording_metadata_edit.py, which owns every assertion.

   What is real: the markup the Flask route rendered for a finished recording, its inline
   scripts and util.js as shipped. Faked: fetch (the save is answered as saved; the page's
   re-read answers 200 or 500 by argv) and a page reload, which jsdom reports as an
   unimplemented navigation and this counts.

   argv: <fixture dir> <repo root> <ok|fail>. The fixture dir holds page.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO, REREAD] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');

let reloads = 0;
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => {
  if (/navigation/i.test(e.message)) { reloads += 1; return; }
  errors.push(`jsdomError: ${e.message}`);
});
const posts = [];
let rereads = 0;
const answer = (status, payload, text) => Promise.resolve({
  ok: status < 300, status, headers: { get: () => (text ? 'text/html' : 'application/json') },
  json: () => Promise.resolve(payload), text: () => Promise.resolve(text || JSON.stringify(payload)),
});
const fetchStub = (target, init) => {
  const href = String(target);
  if (init && init.method === 'POST') {
    posts.push(href);
    return answer(200, { success: true, changed: ['title'], sidecar_rewritten: false });
  }
  if (/\/recordings\/\d+$/.test(href.split('?')[0])) {
    rereads += 1;
    return REREAD === 'ok' ? answer(200, null, PAGE) : answer(500, { error: 'boom' });
  }
  return answer(200, { success: true });
};

const dom = new JSDOM(PAGE.replace('<head>', `<head><script>${UTIL}</script>`), {
  runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/recordings/1',
  virtualConsole: vc,
  beforeParse(w) {
    w.fetch = fetchStub;
    w.EventSource = function EventSource() { this.close = () => {}; };
    w.matchMedia = (query) => ({
      media: query, matches: false, onchange: null, addEventListener() {}, removeEventListener() {},
      addListener() {}, removeListener() {}, dispatchEvent() { return false; },
    });
  },
});
const { window } = dom;
const doc = window.document;
window.scrollTo = () => {};
const settle = async () => { for (let i = 0; i < 8; i += 1) await new Promise((r) => setTimeout(r, 0)); };
await settle();
const before = rereads;
doc.querySelector('[data-meta-edit]').click();
await settle();
const title = doc.getElementById('md-title');
title.value = 'A corrected title';
title.dispatchEvent(new window.Event('input', { bubbles: true }));
const save = [...title.closest('.modal-panel').querySelectorAll('.modal-foot button')]
  .find((b) => b.textContent.trim() === 'Save');
save.click();
await settle();
await settle();
const toast = [...doc.querySelectorAll('.toast, [class*="toast"]')].map((t) => t.textContent.trim()).filter(Boolean);
console.log(JSON.stringify({
  errors, posts, rereads: rereads - before, reloads, toast,
  dialog_open: Boolean(doc.getElementById('md-title')),
}));
process.exit(0);
