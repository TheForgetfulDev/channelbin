/* Drives the TV Guide's Health check tab (static/js/guide-check.js with util.js and
   schedule-fields.js) over the page the server drew, and prints what it observed as JSON.
   Called by tests/test_guide_check_tab_js.py, which owns every assertion.
   argv: <repo root> <file holding the page's HTML>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, PAGE] = process.argv;
const html = fs.readFileSync(PAGE, 'utf8');
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
// The page without its own scripts: the three files under test are loaded below.
const dom = new JSDOM(html.replace(/<script\b(?![^>]*application\/json)[\s\S]*?<\/script>/g, ''), {
  runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/guide?tab=check', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;
const posts = [];
let gets = 0;
w.fetch = async (url, init = {}) => {
  if ((init.method || 'GET') === 'GET') {
    gets += 1;
    return { ok: true, status: 200, text: async () => html, json: async () => ({}) };
  }
  posts.push({ url: String(url), body: JSON.parse(init.body || '{}') });
  return { ok: true, status: 200, json: async () => ({ success: true }) };
};
w.eval(fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8'));
w.eval(fs.readFileSync(`${REPO}/static/js/schedule-fields.js`, 'utf8'));
w.eval(fs.readFileSync(`${REPO}/static/js/guide-check.js`, 'utf8'));
const tick = () => new Promise((r) => setTimeout(r, 30));
const shown = () => ({
  toolbar: !d.getElementById('guide-toolbar').hidden,
  card: !d.getElementById('guide-card').hidden,
  pane: !d.getElementById('guide-check-pane').hidden,
});
const act = async (name) => { d.querySelector(`[data-gc-act="${name}"]`).click(); await tick(); };
// The page carries the Record dialog's panel already; a dialog this file opens is the last.
const lastPanel = () => [...d.querySelectorAll('.modal-panel')].pop();
const foot = (label) => [...lastPanel().querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === label);

const out = {};
out.opened = shown();
d.querySelector('.tab[data-tab="guide"]').click();
await tick();
out.guide_tab = shown();
out.guide_address = w.location.search;
d.querySelector('.tab[data-tab="check"]').click();
await tick();
out.check_tab = shown();
out.gets_after_check = gets;

let n = posts.length;
await act('resume-schedule');
out.resume = posts.slice(n);
n = posts.length;
await act('start');
out.start = posts.slice(n);
n = posts.length;
await act('schedule');
const panel = lastPanel();
out.dialog_title = panel ? panel.querySelector('.modal-head, h2, h3').textContent.trim() : null;
out.dialog_modes = [...d.querySelectorAll('#gcsched-mode option')].map((o) => `${o.textContent}${o.selected ? '*' : ''}`);
d.getElementById('gcsched-mode').value = 'manual';
foot('Save').click();
await tick();
out.unschedule = posts.slice(n);
out.pane_after = shown();
out.errors = errors;
console.log(JSON.stringify(out));
process.exit(0);
