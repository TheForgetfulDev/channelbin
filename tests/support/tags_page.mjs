/* Drives the REAL Tags page in jsdom and prints what it observed as JSON. Called by
   tests/test_tags_page_js.py, which owns every assertion - this file only reports.

   What it is for: a tag's row is a band row that opens the tag's dialog (design/standard.md
   4.9), while its kebab and the menu's Edit and Delete each do their own one thing. All of it
   is click handling in tags.js, so the server markup alone cannot show it.

   Real: the markup is what the Flask app rendered, the page's own TAG_CONFIG script is
   evaluated as served, and util.js, tag-modal.js and tags.js are the shipped files. Nothing
   here makes a request.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const JS = ['util.js', 'tag-modal.js', 'tags.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const text = (el) => (el ? el.textContent.replace(/\s+/g, ' ').trim() : null);

function boot(phone = false) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(PAGE, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: 'http://localhost:5000/tags', virtualConsole: vc });
  const w = dom.window;
  w.fetch = () => Promise.reject(new Error('no request expected'));
  w.matchMedia = (query) => ({ media: query, matches: phone && query.includes('max-width: 960px'),
                               addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
  w.scrollTo = () => {};
  fakeLayout(w);
  w.eval(JS[0]);
  const cfg = Array.from(w.document.querySelectorAll('script:not([src])'))
    .find((s) => s.textContent.includes('window.TAG_CONFIG'));
  w.eval(cfg.textContent);
  JS.slice(1).forEach((src) => w.eval(src));
  return { w, errors };
}

const click = (ctx, el) => el.dispatchEvent(new ctx.w.MouseEvent('click', { bubbles: true, cancelable: true }));
const dialogs = (ctx) => Array.from(ctx.w.document.querySelectorAll('.modal')).map((m) => text(m.querySelector('.modal-head h2')));
const closeAll = (ctx) => ctx.w.document.querySelectorAll('.modal .modal-close, .modal [data-close]').forEach((b) => click(ctx, b));

const out = {};
const record = (name, fn) => {
  try { out[name] = fn(); } catch (e) { out[name] = { error: `${e.message}\n${e.stack}` }; }
};

record('row_click', () => {
  const ctx = boot();
  click(ctx, ctx.w.document.querySelector('.tag-row .row-name'));
  return { dialogs: dialogs(ctx), errors: ctx.errors };
});

record('kebab_click', () => {
  const ctx = boot();
  click(ctx, ctx.w.document.querySelector('.tag-row [data-menu]'));
  return { dialogs: dialogs(ctx), errors: ctx.errors };
});

record('menu_edit', () => {
  const ctx = boot();
  click(ctx, ctx.w.document.querySelector('.tag-row [data-act="edit"]'));
  return { dialogs: dialogs(ctx), errors: ctx.errors };
});

record('menu_delete', () => {
  const ctx = boot();
  click(ctx, ctx.w.document.querySelector('.tag-row [data-act="delete"]'));
  return { dialogs: dialogs(ctx), errors: ctx.errors };
});

record('add', () => {
  const ctx = boot();
  click(ctx, ctx.w.document.getElementById('tag-add'));
  return { dialogs: dialogs(ctx), errors: ctx.errors };
});

// On a phone the kebab opens the bottom sheet; its Edit opens the tag's dialog once.
record('phone_menu', () => {
  const ctx = boot(true);
  click(ctx, ctx.w.document.querySelector('.tag-row [data-menu]'));
  const sheet = ctx.w.document.querySelector('.modal .acct-sheet');
  const acts = sheet ? Array.from(sheet.querySelectorAll('.sheet-act')).map(text) : [];
  const edit = sheet && Array.from(sheet.querySelectorAll('.sheet-act')).find((b) => text(b) === 'Edit');
  if (edit) click(ctx, edit);
  return { acts, dialogs: dialogs(ctx), errors: ctx.errors };
});

process.stdout.write(JSON.stringify(out));
