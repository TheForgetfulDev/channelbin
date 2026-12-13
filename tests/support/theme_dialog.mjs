/* Drives the theme dialog (static/js/theme.js) in jsdom against a page the real app rendered,
   and prints what it observed as JSON. Called by tests/test_theme_dialog_js.py, which owns
   every assertion - this file only reports.

   The page's own <script> blocks are stripped and util.js, nav-alerts.js (for More) and
   theme.js evaluated in their place. fetch answers the theme routes: GET /api/theme with the
   real server's answer (handed in), a preview with that answer and a css naming the draft,
   so what the page shows can be traced to the request that drew it.

   argv: <repo root> <rendered page html path> <the GET /api/theme answer, a JSON path>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, PAGE_PATH, CAT_PATH] = process.argv;
const rendered = fs.readFileSync(PAGE_PATH, 'utf8');
const CAT = JSON.parse(fs.readFileSync(CAT_PATH, 'utf8'));
const js = (f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8');
const NORD = { base00: '#2e3440' };
for (const d of '123456789ABCDEF') NORD[`base0${d}`] = '#4c566a';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 8; i++) await tick(); };
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

  const html = rendered.replace(/<script\b[\s\S]*?<\/script>/g, '');
  const dom = new JSDOM(html, { runScripts: 'dangerously', pretendToBeVisual: true,
    url: 'http://localhost:5000/', virtualConsole: vc });
  const w = dom.window;
  const d = w.document;

  const calls = [];
  // A scenario may hold the next answer to a route back, to close the dialog while it waits.
  const held = {};
  let maxSchemes = null;
  const reply = (status, body) => Promise.resolve({ ok: status < 400, status, statusText: status < 400 ? 'OK' : 'Bad Request',
    json: async () => body });
  w.fetch = (url, opts = {}) => {
    const u = String(url);
    const method = (opts.method || 'GET').toUpperCase();
    if (u.includes('/api/nav-status')) return new Promise(() => {});
    const body = opts.body ? JSON.parse(opts.body) : null;
    calls.push({ url: u, method, body });
    if (u.endsWith('/api/theme') && method === 'GET') {
      const r = () => reply(200, { success: true, ...CAT, ...(maxSchemes ? { max_schemes: maxSchemes } : {}) });
      if (held.get) return new Promise((res) => { held.gets.push(() => res(r())); });
      return r();
    }
    if (u.endsWith('/api/theme/preview')) {
      const c = body.choice;
      return reply(200, { success: true, ...CAT, ...(maxSchemes ? { max_schemes: maxSchemes } : {}), choice: c,
        css: `/*preview ${c.theme} ${c.accent}*/` });
    }
    if (u.endsWith('/api/theme/scheme')) {
      if (body.yaml.includes('base0F')) return reply(200, { success: true, scheme: { name: 'Pasted', author: 'me', palette: NORD } });
      return reply(400, { error: 'That has 1 of the 16 colors. Missing: base01.' });
    }
    if (u.endsWith('/api/theme') && method === 'POST') {
      const r = () => reply(200, { success: true, choice: body.choice, css: `/*saved ${body.choice.theme}*/` });
      if (held.save) return new Promise((res) => { held.save = () => res(r()); });
      return r();
    }
    return reply(404, { error: 'no' });
  };
  w.setInterval = () => 0;
  w.matchMedia = (q) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} });

  w.eval(js('util.js'));
  w.eval(js('nav-alerts.js'));
  w.eval(js('theme.js'));

  const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
  const styleText = () => d.getElementById('theme-css').textContent;
  const dialog = () => [...d.querySelectorAll('.modal')].find((m) => m.querySelector('.th-dlg'));
  const foot = (label) => [...dialog().querySelectorAll('.modal-foot button')].find((b) => b.textContent === label);
  const cardOn = () => [...dialog().querySelectorAll('.th-card.on')].map((c) => c.dataset.themePick);
  const out = { initialCss: styleText() };

  // ---------- Open from the sidebar's foot ----------
  click(d.querySelector('.side-foot [data-theme-open]'));
  await settle();
  const dlg = dialog();
  out.open = {
    title: dlg && dlg.querySelector('.modal-head h2').textContent,
    top: [...dlg.querySelectorAll('.th-top .th-card')].map((c) => c.dataset.themePick),
    heads: [...dlg.querySelectorAll('.sec-head')].map((h) => h.textContent.replace(/\s+/g, ' ').trim()),
    on: cardOn(),
    systemMeta: dlg.querySelector('[data-theme-pick="system"] .th-meta').textContent,
    systemLayers: dlg.querySelectorAll('[data-theme-pick="system"] .th-layer').length,
    ownRows: dlg.querySelectorAll('.th-own .frow input[type=color]').length,
    addLine: dlg.querySelector('.th-add .page-intro').textContent,
    startFrom: dlg.querySelector('[data-theme-own-from]').textContent,
  };

  // ---------- Pick, then Cancel ----------
  click(dlg.querySelector('[data-theme-pick="nord"]'));
  await settle();
  out.picked = { css: styleText(), on: cardOn(), lastCall: calls[calls.length - 1] };
  click(foot('Cancel'));
  await settle();
  out.cancelled = { css: styleText(), open: !!dialog(), saves: calls.filter((c) => c.method === 'POST' && c.url.endsWith('/api/theme')).length };

  // ---------- An accent, then Save ----------
  click(d.querySelector('.side-foot [data-theme-open]'));
  await settle();
  click(dialog().querySelector('[data-theme-pick="dracula"]'));
  await settle();
  click(dialog().querySelector('[data-theme-accent="#ec4899"]'));
  await settle();
  out.accent = { css: styleText(), swatchOn: [...dialog().querySelectorAll('.swatch.on')].map((s) => s.dataset.themeAccent) };
  click(foot('Save'));
  await settle();
  const save = calls.filter((c) => c.method === 'POST' && c.url.endsWith('/api/theme')).pop();
  out.saved = { body: save && save.body, css: styleText(), open: !!dialog(), toast: (d.getElementById('app-toast') || {}).textContent };

  // ---------- One of your own colors ----------
  click(d.querySelector('.side-foot [data-theme-open]'));
  await settle();
  const before = calls.length;
  const inp = dialog().querySelector('[data-theme-own="page"]');
  inp.value = '#102030';
  inp.dispatchEvent(new w.Event('input', { bubbles: true }));
  out.ownInput = { on: cardOn(), sameInput: dialog().querySelector('[data-theme-own="page"]') === inp };
  await wait(120);
  await settle();
  const prev = calls.slice(before).filter((c) => c.url.endsWith('/preview')).pop();
  out.ownPreview = { theme: prev && prev.body.choice.theme, page: prev && prev.body.choice.own.page, css: styleText() };

  // ---------- Add a base16 scheme ----------
  const ta = () => dialog().querySelector('[data-theme-yaml]');
  ta().value = 'name: x';
  click(dialog().querySelector('[data-theme-add]'));
  await settle();
  out.addBad = { msg: dialog().querySelector('.th-add-msg').textContent, err: dialog().querySelector('.th-add-msg').classList.contains('err') };
  ta().value = 'name: x\nbase0F: y';
  click(dialog().querySelector('[data-theme-add]'));
  await settle();
  const last = calls.filter((c) => c.url.endsWith('/preview')).pop();
  out.addGood = { msg: dialog().querySelector('.th-add-msg').textContent, schemes: last.body.choice.schemes, theme: last.body.choice.theme };
  click(foot('Cancel'));
  await settle();
  out.afterCancel = styleText();

  // ---------- From More, on a phone ----------
  click(d.querySelector('.tab-more'));
  await settle();
  const more = d.querySelector('.more-sheet');
  const themeInMore = more && more.querySelector('.more-foot [data-theme-open]');
  out.more = { found: !!themeInMore };
  if (themeInMore) {
    click(themeInMore);
    await settle();
    out.more.sheetGone = !d.querySelector('.more-sheet');
    out.more.dialogOpen = !!dialog();
  }

  // ---------- Closed while its Save is on the way ----------
  click(d.querySelector('.side-foot [data-theme-open]'));
  await settle();
  click(dialog().querySelector('[data-theme-pick="everforest"]'));
  await settle();
  held.save = true;
  click(foot('Save'));
  await settle();
  click(dialog().querySelector('.modal-close'));
  await settle();
  const cssWhileWaiting = styleText();
  held.save();
  delete held.save;
  await settle();
  out.closedDuringSave = { cssWhileWaiting, css: styleText(), toast: (d.getElementById('app-toast') || {}).textContent,
    toastErr: (d.getElementById('app-toast') || { className: '' }).className, open: !!dialog() };

  // ---------- Pressed twice while the themes load ----------
  held.get = true;
  held.gets = [];
  click(d.querySelector('.side-foot [data-theme-open]'));
  click(d.querySelector('.side-foot [data-theme-open]'));
  await settle();
  held.gets.forEach((f) => f());
  delete held.get;
  await settle();
  out.doubleOpen = { dialogs: [...d.querySelectorAll('.modal')].filter((m) => m.querySelector('.th-dlg')).length };
  click(foot('Cancel'));
  await settle();

  // ---------- At the most schemes ChannelBin keeps ----------
  maxSchemes = 2;
  click(d.querySelector('.side-foot [data-theme-open]'));
  await settle();
  for (let i = 0; i < 2; i++) {
    ta().value = 'name: x\nbase0F: y';
    click(dialog().querySelector('[data-theme-add]'));
    await settle();
  }
  const before50 = calls.length;
  ta().value = 'name: y\nbase0F: y';
  click(dialog().querySelector('[data-theme-add]'));
  await settle();
  out.atMost = { msg: dialog().querySelector('.th-add-msg').textContent, asked: calls.slice(before50).filter((c) => c.url.endsWith('/scheme')).length };
  click(foot('Cancel'));
  await settle();

  out.errors = errors;
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
