/* Drives the About button (templates/_macros.html::page_about, util.js's delegated handler) in
   jsdom and prints what it observed as JSON. Called by tests/test_page_about.py, which owns every
   assertion - this file only reports. The shipped util.js is evaluated the way base.html's
   <script src> would have been, not stubbed.

   The page header is swapped for a fresh copy halfway, the way rules.js and sports.js swap
   theirs, so the second opening proves the handler is delegated rather than bound to the first
   button.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');

const HEAD = `<div class="page-head"><div class="ph-main"><h1>Tags</h1></div><div class="ph-acts">
  <button class="btn btn-primary" id="add">+ Add Tag</button>
  <button type="button" class="btn" data-about-open aria-label="About Tags">About</button>
  <template data-about-text data-title="About Tags"><p>Tags can be used to match items.</p><p>Second paragraph.</p></template>
</div></div>`;
const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
  <main id="main">${HEAD}</main></body></html>`;

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(PAGE, {
  runScripts: 'dangerously', pretendToBeVisual: true,
  url: 'http://localhost:5000/tags', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;
w.eval(UTIL);

const dialogs = () => Array.from(d.querySelectorAll('.modal'));
const open = () => d.querySelector('[data-about-open]').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
const describe = () => {
  const ov = dialogs()[0];
  if (!ov) return null;
  return {
    title: ov.querySelector('.modal-head h2').textContent,
    panelClass: ov.querySelector('.modal-panel').className,
    tile: (ov.querySelector('.modal-head .icon-tile') || { className: '' }).className,
    paras: Array.from(ov.querySelectorAll('.modal-body p')).map((p) => p.textContent),
    buttons: Array.from(ov.querySelectorAll('.modal-foot .btn')).map((b) => [b.textContent, b.className]),
    hasClose: !!ov.querySelector('.modal-head .modal-close'),
  };
};

open();
const first = describe();
const openAfterOpen = dialogs().length;
// Escape closes it, and only it.
d.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
const afterEscape = dialogs().length;
const templateKept = !!d.querySelector('template[data-about-text]');

// A fresh render of the header, the way swapFromServer() puts one in.
d.getElementById('main').innerHTML = HEAD;
open();
const second = describe();
const footClose = dialogs()[0] && dialogs()[0].querySelector('.modal-foot .btn');
if (footClose) footClose.click();
const afterClose = dialogs().length;

// A click anywhere else opens nothing.
d.getElementById('add').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
const afterOtherClick = dialogs().length;

process.stdout.write(JSON.stringify({
  errors, first, openAfterOpen, afterEscape, templateKept, second, afterClose, afterOtherClick,
}));
