/* Drives Make a channel collection (static/js/game-channels.js::makeCollection) in jsdom over the
   shipped util.js and group-modal.js, and prints what it observed as JSON. Called by
   tests/test_game_group_js.py, which owns every assertion - this file only reports. fetch is
   answered here: event 1 carries three channels and ends at a known time; the list has one
   collection with a delete date and one without; what is made, added and started is recorded and
   answered. #why is the item greyed with a reason (dev/changelog/1839, 2266).

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const read = (p) => fs.readFileSync(`${REPO}/${p}`, 'utf8');
const SCRIPTS = ['static/js/util.js', 'static/js/group-modal.js', 'static/js/game-channels.js'].map(read);

const VOCAB = JSON.stringify({ TEST_STATUS: { COMPLETED: 'COMPLETED', FAILED: 'FAILED' } });
const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t">
  <meta name="status-vocab" content='${VOCAB}'><meta name="display-tz" content="America/New_York"></head><body>
  <button id="make" data-act="make-collection" data-event="1">Make a channel collection...</button>
  <button id="why" data-act="make-collection" data-event="2" aria-disabled="true"
    data-why="Nothing carries this game live, so there are no channels to put in a channel collection.">Make a channel collection...</button>
  </body></html>`;

const OFFER = {
  success: true, event_id: 1, one: 'game', game: 'Harborview Gulls at Ironvale Bears',
  name: 'Harborview Gulls at Ironvale Bears - Dec 1',
  why: "You don't need this to check, record or stream this game once.",
  end: '2099-12-02T03:30:00',
  channels: [
    { channel_id: 11, channel_name: 'PHL <11>', account_color: '#3a7', account_name: 'Acct One', health: 90 },
    { channel_id: 12, channel_name: 'PHL 12', account_color: '#a73', account_name: 'Acct Two', health: 40 },
    { channel_id: 13, channel_name: 'PHL 13', account_color: '#3a7', account_name: 'Acct One', health: null },
  ],
};
const HAVE = { collections: [
  { id: 5, name: 'PHL usual', channels: 9, job_id: 51, url: '/channels/collections/5', delete_at: '2099-12-09T05:00:00Z' },
  { id: 6, name: 'Keepers', channels: 1, job_id: 61, url: '/channels/collections/6', delete_at: null },
] };

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(PAGE, { runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/sports/1', virtualConsole: vc });
const w = dom.window;
const d = w.document;
const calls = [];
let refuseStart = false;
w.fetch = async (u, opts = {}) => {
  const method = opts.method || 'GET';
  calls.push({ url: u, method, body: opts.body ? JSON.parse(opts.body) : null });
  let body = null;
  let status = 200;
  if (u === '/api/sports/events/1/collection') body = OFFER;
  else if (u === '/api/channel-collections' && method === 'GET') body = HAVE;
  else if (u === '/api/channel-collections') body = { success: true, id: 40, name: OFFER.name, job_id: 41, url: '/channels/collections/40', added: { added: 3, already: 0, skipped: 0 } };
  else if (u === '/api/channel-collections/5/channels') body = { success: true, name: 'PHL usual', added: 2, already: 1, skipped: 0 };
  else if (u.endsWith('/start')) { body = refuseStart ? { error: 'A recording is about to start.' } : { success: true }; status = refuseStart ? 409 : 200; }
  const ok = body != null && status === 200;
  return { ok, status: body ? status : 404, statusText: '', json: async () => body || { error: 'nope' } };
};
SCRIPTS.forEach((s) => w.eval(s));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
const set = (el, v) => {
  if (el.type === 'checkbox') el.checked = v; else el.value = v;
  el.dispatchEvent(new w.Event('change', { bubbles: true }));
};
const top = () => Array.from(d.querySelectorAll('.modal-panel')).pop();
const $ = (sel) => top().querySelector(sel);
const go = () => $('.modal-foot .btn-primary');
const row = (id) => $(`[data-frow="${id}"]`).style.display !== 'none';
const open = async (id = 'make') => {
  d.querySelectorAll('.modal').forEach((x) => x.remove());
  calls.length = 0;
  w.makeCollection(d.getElementById(id), { preventDefault() {} });
  await wait(40);
};
const state = () => ({
  title: $('.modal-head h2').textContent, cls: top().className, lead: $('.cg-lead').textContent,
  name: $('#mc-name').value, options: Array.from(top().querySelectorAll('#mc-pick option')).map((o) => o.textContent),
  shows: { name: row('mc-name'), del: row('mc-del'), at: row('mc-del-at') },
  at: $('#mc-del-at').value, runSays: $('#mc-run-meta').textContent,
  notice: $('#mc-notice').textContent.trim(), error: $('#mc-error').textContent, primary: go().textContent,
  scored: !!$('.cg-picked-scored'),
  rows: Array.from(top().querySelectorAll('.cg-picked-row')).map((r) => ({
    href: r.querySelector('a.cg-picked-name')?.getAttribute('href') || null,
    target: r.querySelector('a.cg-picked-name')?.getAttribute('target') || null,
    name: r.querySelector('.cg-picked-name').textContent,
    health: r.querySelector('.cg-picked-health')?.textContent.trim() ?? null })),
});
const sent = () => calls.filter((c) => c.method === 'POST');
const toast = () => d.getElementById('app-toast')?.textContent || null;

const out = { errors };
await open();
out.calls = calls.map((c) => `${c.method} ${c.url}`).sort();
out.first = state();
set($('#mc-del'), true);
out.delOn = state();
set($('#mc-del-at'), '2000-01-01T10:00');
click(go());
await wait(20);
out.past = { ...state(), sent: sent().length };
set($('#mc-del-at'), '2099-12-02T03:30');
set($('#mc-pick'), '5');
out.existing = state();
set($('#mc-pick'), '');
out.backToNew = state();
set($('#mc-run'), true);
click(go());
await wait(40);
out.made = { sent: sent(), toast: toast(), open: !!d.querySelector('.modal-panel') };

await open();
set($('#mc-pick'), '5');
click(go());
await wait(40);
out.added = { sent: sent(), toast: toast() };

// The check being refused is said, and never undoes what was made.
await open();
refuseStart = true;
set($('#mc-run'), true);
click(go());
await wait(40);
out.refused = { toast: toast(), open: !!d.querySelector('.modal-panel') };

await open();
set($('#mc-name'), '   ');
click(go());
await wait(20);
out.nameless = { error: state().error, sent: sent().length };

// Greyed out with a reason: no request, the reason in a toast.
await open('why');
out.why = { calls: calls.length, toast: toast() };

// The channel search's list, with no health on its rows, keeps three columns.
out.plain = (() => {
  const host = d.createElement('div');
  host.innerHTML = w.cgPickedHtml([{ channel_id: 3, channel_name: 'Fox', account_color: '#333', account_name: 'A' }], () => null, true);
  return { scored: !!host.querySelector('.cg-picked-scored'), health: !!host.querySelector('.cg-picked-health'),
    href: host.querySelector('a.cg-picked-name').getAttribute('href') };
})();

process.stdout.write(JSON.stringify(out));
process.exit(0);
