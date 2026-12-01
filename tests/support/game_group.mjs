/* Drives Make a channel group (static/js/game-channels.js::makeGroup) in jsdom over the shipped
   util.js, schedule-fields.js, check-modal.js, group-modal.js and group-create-flow.js, and prints
   what it observed as JSON. Called by tests/test_game_group_js.py, which owns every assertion - this
   file only reports. fetch is answered here: event 1 carries three channels and ends at a known
   time; GET /api/channel-groups has one group with a delete date and one without; the create and the
   add are recorded and answered. #why is the item greyed with a reason (dev/changelog/1839).

   argv: <repo root> <the schedule fields template, as GET /api/sports/events/<id>/group renders it>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const read = (p) => fs.readFileSync(`${REPO}/${p}`, 'utf8');
const SCRIPTS = ['static/js/util.js', 'static/js/schedule-fields.js', 'static/js/check-modal.js',
  'static/js/group-modal.js', 'static/js/group-create-flow.js', 'static/js/game-channels.js'].map(read);

const VOCAB = JSON.stringify({ TEST_STATUS: { COMPLETED: 'COMPLETED', FAILED: 'FAILED' } });
const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t">
  <meta name="status-vocab" content='${VOCAB}'><meta name="display-tz" content="America/New_York"></head><body>
  <button id="make" data-act="make-group" data-event="1">Make a channel group...</button>
  <button id="why" data-act="make-group" data-event="2" aria-disabled="true"
    data-why="Nothing carries this game live, so there are no channels to put in a group.">Make a channel group...</button>
  </body></html>`;

const SETTINGS = { test_duration_seconds: 30, wait_between_channels_seconds: 30, screenshots_enabled: true,
  connect_retries: 2, connect_timeout_seconds: 15, connect_retry_delay_seconds: 10 };
// The schedule fields' template as the route renders it, written by the test that runs this.
const FIELDS = fs.readFileSync(process.argv[3], 'utf8');
const OFFER = {
  success: true, event_id: 1, one: 'game', game: 'Harborview Gulls at Ironvale Bears',
  name: 'Harborview Gulls at Ironvale Bears - Dec 1',
  why: "You don't need to create a group to perform a one-off check, record, or stream this game. You can do all of that from the event list. Creating a group gives those channels a health check of their own.",
  end: '2099-12-02T03:30:00',
  channels: [
    { channel_id: 11, channel_name: 'PHL <11>', account_color: '#3a7', account_name: 'Acct One', health: 90 },
    { channel_id: 12, channel_name: 'PHL 12', account_color: '#a73', account_name: 'Acct Two', health: 40 },
    { channel_id: 13, channel_name: 'PHL 13', account_color: '#3a7', account_name: 'Acct One', health: null },
  ],
  intro_seen_version: 1,
  check: { profiles: [{ id: null, name: 'Global defaults (no profile)', settings: SETTINGS, from_default: Object.keys(SETTINGS) }],
    profiles_url: '/health-check-profiles', tester_busy: false, window_settings_url: '/settings?q=Maintenance+window',
    schedule_fields: FIELDS },
};
const GROUPS = { groups: [
  { id: 5, name: 'PHL usual', member_count: 9, in_guide: false, format_strategy: 'highest_score', delete_at: '2099-12-09T05:00:00' },
  { id: 6, name: 'Keepers', member_count: 4, in_guide: false, format_strategy: 'highest_score', delete_at: null },
] };

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(PAGE, { runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/sports/1', virtualConsole: vc });
const w = dom.window;
const d = w.document;
const calls = [];
w.fetch = async (u, opts = {}) => {
  const method = opts.method || 'GET';
  calls.push({ url: u, method, body: opts.body || null });
  let body = null;
  if (u === '/api/sports/events/1/group') body = OFFER;
  else if (u === '/api/channel-groups') body = GROUPS;
  else if (u.startsWith('/api/channel-tests/formats')) body = { success: true, formats: { 11: { resolution: '1920x1080', fps: 59.94 } } };
  else if (u === '/api/channel-tests/window-plan') body = { days: {} };
  else if (u.startsWith('/api/user-prefs/')) body = { success: true };
  else if (method === 'POST' && u === '/api/channel-tests/on-demand') body = { success: true, group_id: 40, group_name: 'Harborview Gulls at Ironvale Bears - Dec 1', job_id: 41, name: 'x', status: 'QUEUED' };
  else if (method === 'POST' && u === '/api/channel-groups/5/members') body = { success: true, group_id: 5, group_name: 'PHL usual' };
  const ok = body != null;
  return { ok, status: ok ? 200 : 404, statusText: '', json: async () => body || { error: 'nope' } };
};
SCRIPTS.forEach((s) => w.eval(s));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
const change = (el) => el.dispatchEvent(new w.Event('change', { bubbles: true }));
const top = () => Array.from(d.querySelectorAll('.modal-panel')).pop();
const shown = (m, id) => m.querySelector(`[data-frow="${id}"]`).style.display !== 'none';
const screen = () => {
  const m = top();
  return m ? {
    title: m.querySelector('.modal-head h2').textContent,
    cls: m.className,
    lead: m.querySelector('.cg-lead')?.innerHTML || null,
    why: m.querySelector('.cg-picked-why')?.textContent || null,
    rows: Array.from(m.querySelectorAll('.cg-picked-row')).map((r) => ({
      href: r.querySelector('a.cg-picked-name')?.getAttribute('href') || null,
      target: r.querySelector('a.cg-picked-name')?.getAttribute('target') || null,
      name: r.querySelector('.cg-picked-name').textContent,
      health: r.querySelector('.cg-picked-health')?.textContent.trim() ?? null,
      meta: r.querySelector('.cg-picked-meta').textContent })),
    scored: !!m.querySelector('.cg-picked-scored'),
    name: m.querySelector('#cg-name')?.value ?? null,
    delLabel: m.querySelector('[data-frow="del"] .gd-field-lbl')?.textContent || null,
    del: m.querySelector('#cg-del') ? { on: m.querySelector('#cg-del').checked, row: shown(m, 'del'), at: shown(m, 'del-at'),
      value: m.querySelector('#cg-del-at').value } : null,
    options: Array.from(m.querySelectorAll('#cg-mode option')).map((o) => o.textContent),
    notices: m.querySelector('#cg-notices')?.textContent.replace(/\s+/g, ' ').trim() || '',
    error: m.querySelector('#cg-error')?.style.display !== 'none' ? m.querySelector('#cg-error')?.textContent : '',
    primary: m.querySelector('.modal-foot .btn-primary')?.textContent || null,
  } : null;
};

const out = { errors };
w.makeGroup(d.getElementById('make'), { preventDefault() {} });
await wait(60);
out.calls = calls.map((c) => `${c.method} ${c.url.split('?')[0]}`);
out.group = screen();
out.template = !!d.getElementById('cc-schedule-fields');
const m = top();
m.querySelector('#cg-del').checked = true;
change(m.querySelector('#cg-del'));
out.delOn = screen();
m.querySelector('#cg-del-at').value = '2000-01-01T10:00';
change(m.querySelector('#cg-del-at'));
click(m.querySelector('.modal-foot .btn-primary'));
await wait(20);
out.pastRefused = screen();
m.querySelector('#cg-del-at').value = '2099-12-02T03:30';
change(m.querySelector('#cg-del-at'));
const sel = m.querySelector('#cg-mode');
sel.value = '5';
change(sel);
out.existing = screen();
sel.value = 'new';
change(sel);
out.backToNew = screen();
click(top().querySelector('.modal-foot .btn-primary'));
await wait(60);
out.check = screen();
const when = top().querySelector('#cc-when');
when.value = 'queue';
change(when);
calls.length = 0;
click(top().querySelector('.modal-foot .btn-primary'));
await wait(60);
const create = calls.find((c) => c.url === '/api/channel-tests/on-demand');
out.create = create ? JSON.parse(create.body) : null;
out.toast = d.getElementById('app-toast')?.textContent || null;

// Add to an existing group: the add carries the game.
d.querySelectorAll('.modal').forEach((x) => x.remove());
w.makeGroup(d.getElementById('make'), { preventDefault() {} });
await wait(60);
const s2 = top().querySelector('#cg-mode');
s2.value = '5';
change(s2);
calls.length = 0;
click(top().querySelector('.modal-foot .btn-primary'));
await wait(60);
const add = calls.find((c) => c.url === '/api/channel-groups/5/members');
out.add = add ? JSON.parse(add.body) : null;

// Greyed out with a reason: no request, the reason in a toast.
d.querySelectorAll('.modal').forEach((x) => x.remove());
calls.length = 0;
w.makeGroup(d.getElementById('why'), { preventDefault() {} });
await wait(20);
out.why = { calls: calls.length, toast: d.getElementById('app-toast')?.textContent || null };

// The channel search's list, with no health on its rows, keeps three columns.
out.plain = (() => {
  const host = d.createElement('div');
  host.innerHTML = w.cgPickedHtml([{ channel_id: 3, channel_name: 'Fox', account_color: '#333', account_name: 'A' }], () => null, true);
  return { scored: !!host.querySelector('.cg-picked-scored'), health: !!host.querySelector('.cg-picked-health'),
    href: host.querySelector('a.cg-picked-name').getAttribute('href') };
})();

process.stdout.write(JSON.stringify(out));
process.exit(0);
