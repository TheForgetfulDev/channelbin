/* Drives util.js::buildModal() with one dialog opened from another, in jsdom, and prints
   what Escape did as JSON. Called by tests/test_stacked_modal_escape_js.py, which owns every
   assertion - this file only reports. The shipped util.js is evaluated as base.html loads it.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
const dom = new JSDOM('<!doctype html><html><head><meta name="csrf-token" content="t"></head><body></body></html>', {
  runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;
w.eval(UTIL);

const titles = () => Array.from(d.querySelectorAll('.modal .modal-head h2')).map((h) => h.textContent);
const escape = () => d.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
const out = {};
w.buildModal({ title: 'Under', body: 'x' });
const over = w.buildModal({ title: 'Over', body: 'y' });
out.open = titles();
escape();
out.afterOne = titles();
escape();
out.afterTwo = titles();
// A dialog closed by its own button leaves the one under it answering Escape.
w.buildModal({ title: 'Under', body: 'x' });
const top = w.buildModal({ title: 'Top', body: 'z' });
top.closeModal();
escape();
out.afterButtonThenEscape = titles();
out.overClosed = !over.isConnected;
out.errors = errors;
process.stdout.write(JSON.stringify(out));
w.close();
