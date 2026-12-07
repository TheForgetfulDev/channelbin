/* Drives util.js::jsonFetch() against a server that hands back a long job (app/long_jobs.py)
   and prints what it observed as JSON. Called by tests/test_long_jobs.py, which owns every
   assertion - this file only reports. The shipped util.js is evaluated as base.html loads it;
   only fetch is stood in for, and the poll's one-second wait is made immediate.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM('<!doctype html><html><head><meta name="csrf-token" content="t"></head><body></body></html>', {
  runScripts: 'dangerously', pretendToBeVisual: true,
  url: 'http://localhost:5000/', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;

let queue = [];
const calls = [];
const reply = (status, body) => ({
  ok: status >= 200 && status < 300, status, statusText: `HTTP ${status}`,
  headers: { get: () => null }, json: async () => body,
});
w.fetch = async (url, init = {}) => {
  calls.push({ url: String(url), method: (init.method || 'GET').toUpperCase() });
  const next = queue.shift();
  if (next instanceof Error) throw next;
  return next;
};
if (!w.Headers) {
  w.Headers = class { constructor() { this.m = {}; } has(k) { return k in this.m; } set(k, v) { this.m[k] = v; } };
}
w.eval(UTIL);
w.setTimeout = (fn, ms) => { if (ms <= 1000) Promise.resolve().then(fn); return 0; };
w.clearTimeout = () => {};

const job = (extra) => ({ id: 'j1', label: 'Deleting missing channels', done: 0, total: 4, text: '', seconds: 3, ...extra });

async function run(replies) {
  queue = replies.slice();
  calls.length = 0;
  const seen = [];
  const onJob = (j) => {
    const t = d.getElementById('app-toast');
    seen.push({ done: j.done, toast: t ? t.textContent : null, busy: t ? t.className.includes('toast-busy') : false });
  };
  let result = null; let error = null;
  try {
    result = await w.jsonFetch('/channels/missing-delete', { method: 'POST', body: '{}', onJob });
  } catch (e) {
    error = { message: e.message, status: e.status || null };
  }
  const t = d.getElementById('app-toast');
  return { result, error, seen, polls: calls.slice(1).map((c) => c.url), toastLeftUp: !!(t && t.className.includes('toast-show')) };
}

const out = { errors };
out.plain = await run([reply(200, { success: true, deleted_count: 1 })]);
out.finishes = await run([
  reply(202, { success: true, running: true, job: job() }),
  reply(200, { success: true, running: true, job: job({ done: 2 }) }),
  reply(200, { success: true, running: false, job: job({ done: 4, result: { status: 200, body: { success: true, deleted_count: 4 } } }) }),
]);
out.refused = await run([
  reply(202, { success: true, running: true, job: job() }),
  reply(200, { success: true, running: false, job: job({ result: { status: 409, body: { error: 'An account sync is already running' } } }) }),
]);
out.dropped_poll = await run([
  reply(202, { success: true, running: true, job: job() }),
  new TypeError('Failed to fetch'),
  reply(200, { success: true, running: false, job: job({ result: { status: 200, body: { success: true } } }) }),
]);
out.forgotten = await run([
  reply(202, { success: true, running: true, job: job() }),
  reply(404, { error: 'ChannelBin no longer knows about that job' }),
]);
process.stdout.write(JSON.stringify(out));
process.exit(0);
