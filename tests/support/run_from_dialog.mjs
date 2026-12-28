/* Drives util.js::runFromDialog() through the Delete account dialog in jsdom and prints what
   it observed as JSON. Called by tests/test_run_from_dialog_js.py, which owns every
   assertion. The shipped util.js and account-actions.js are evaluated as base.html's script
   tags would; only fetch is a stand-in, answering when the test says so.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
const dom = new JSDOM('<!doctype html><html><head><meta name="csrf-token" content="t"></head><body></body></html>', {
  runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;

const sent = [];
let answer;      // the pending DELETE's resolver
let poll;        // what the job's poll says
const reply = (status, body) => ({ ok: status < 400, status, statusText: '', json: async () => body });
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  if (method === 'DELETE') {
    sent.push(String(url));
    return new Promise((resolve) => { answer = (status, body) => resolve(reply(status, body)); });
  }
  if (String(url).includes('/long-jobs/')) return Promise.resolve(reply(200, poll()));
  return Promise.resolve(reply(200, { readers: [] }));
};
for (const f of ['util.js', 'account-actions.js']) w.eval(fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
// The poll's second is not worth waiting for here.
const later = w.setTimeout.bind(w);
w.setTimeout = (fn, ms, ...a) => later(fn, ms === 1000 ? 5 : ms, ...a);

const tick = (ms = 0) => new Promise((r) => { setTimeout(r, ms); });
const until = async (fn) => { for (let i = 0; i < 400 && !fn(); i += 1) await tick(5); };
const toastText = () => { const t = d.querySelector('#app-toast.toast-show'); return t ? t.textContent.trim() : ''; };
const overlay = () => d.querySelector('.modal');
const look = () => {
  const o = overlay();
  if (!o) return { open: false };
  const [cancel, del] = o.querySelectorAll('.modal-foot .btn');
  return { open: true, cancel: cancel.textContent, button: del.textContent, disabled: del.disabled,
    toast: toastText(), working: (o.querySelector('.modal-working') || {}).textContent || '', refusals: Array.from(o.querySelectorAll('.modal-refusal')).map((x) => x.textContent) };
};
async function open(log) {
  w.confirmDeleteAccount({ id: 7, name: 'Big', channels: 20000, epg: 5,
    onDone: () => log.push('done'), onError: (m) => log.push(`error: ${m}`) });
  await until(overlay);
}
const press = () => overlay().querySelectorAll('.modal-foot .btn')[1].click();

const out = { errors };
let log = [];
await open(log);
press();
out.pressed = look();
press();
await tick();
out.sentAfterTwoPresses = sent.length;
let done = 500;
let running = true;
poll = () => ({ running, job: { id: 'j', label: 'Deleting the account', done, total: 20000, seconds: 1,
  result: running ? null : { status: 200, body: { message: 'Deleted.' } } } });
answer(202, { running: true, job: { id: 'j', label: 'Deleting the account', done: 0, total: 20000, seconds: 1 } });
await until(() => look().button.includes('500'));
out.counting = look();
running = false;
await until(() => !overlay());
out.finished = { ...look(), log };

log = [];
await open(log);
press();
await tick();
answer(409, { error: 'A sync is <still> running.' });
await until(() => look().refusals.length);
out.refused = { ...look(), log: log.slice() };
press();
out.pressedAgain = look();
await tick();
overlay().querySelectorAll('.modal-foot .btn')[0].click();
answer(409, { error: 'Not now.' });
await until(() => log.length);
out.refusedAfterClose = { ...look(), log };

log = [];
running = true;
await open(log);
press();
await tick();
answer(202, { running: true, job: { id: 'j', label: 'Deleting the account', done: 0, total: 20000, seconds: 1 } });
await until(() => look().button.includes('500'));
overlay().querySelectorAll('.modal-foot .btn')[0].click();
await until(() => toastText().includes('Deleting'));
out.closedWhileRunning = { ...look(), toast: toastText() };
console.log(JSON.stringify(out));
process.exit(0);
