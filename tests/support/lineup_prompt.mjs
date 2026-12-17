/* Drives util.js::jsonFetch() against a server that answers a change with the "Turn into a
   lineup?" question (app/lineup_conversion.py::ask_first()) and prints what it observed as
   JSON. Called by tests/test_lineup_conversion.py, which owns every assertion.
   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM('<!doctype html><html><head><meta name="csrf-token" content="t"></head><body></body></html>', {
  runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/', virtualConsole: vc,
});
const w = dom.window;
let sent = [];
const question = (id) => ({ error: 'Nothing was changed.', becomes_lineup: {
  account_id: id, title: `Turn list ${id} into a lineup?`, text: 'It would stream only through alpha.', detail: 'Kept.' } });
let asks = [];
w.fetch = async (url, init = {}) => {
  const body = JSON.parse(init.body || '{}');
  sent.push({ method: init.method, body });
  const open = asks.find((id) => !(body.become_lineup || []).includes(id));
  return open
    ? { ok: false, status: 409, statusText: 'CONFLICT', json: async () => question(open) }
    : { ok: true, status: 200, json: async () => ({ success: true, message: 'Done.' }) };
};
w.eval(fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8'));
const tick = () => new Promise((r) => setTimeout(r, 20));

async function run(ids, answers, opts) {
  asks = ids; sent = [];
  const dialogs = [];
  let result = null; let error = null;
  const p = w.jsonFetch('/api/x', opts).then((r) => { result = r; },
    (e) => { error = { message: e.message, cancelled: !!e.cancelled }; });
  for (const label of answers) {
    await tick();
    const all = [...w.document.querySelectorAll('.modal-panel')];
    const panel = all[all.length - 1];
    const buttons = [...panel.querySelectorAll('.modal-foot .btn')];
    dialogs.push({ text: panel.textContent, buttons: buttons.map((b) => b.textContent.trim()) });
    if (label === 'Escape') w.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    else buttons.find((b) => b.textContent.trim() === label).click();
  }
  await p;
  return { result, error, sent, dialogs };
}

const YES = 'Turn into a lineup';
const post = { method: 'POST', body: JSON.stringify({ enabled: false }) };
const out = {};
out.yes = await run([4], [YES], post);
out.cancel = await run([4], ['Cancel'], post);
out.escape = await run([4], ['Escape'], post);
out.bodyless = await run([4], [YES], { method: 'DELETE' });
out.two = await run([4, 9], [YES, YES], post);
out.errors = errors;
console.log(JSON.stringify(out));
process.exit(0);
