/* Drives static/js/game-channels.js in jsdom over the shipped util.js and prints what it observed as
   JSON. Called by tests/test_channel_now_js.py, which owns every assertion - this file only
   reports. fetch is answered here by event id: 1 fourteen channels and one answer, 2 a group and two
   answers, 3 no channels, 4 a 404; 5 is a greyed-out button. A check of event 1 runs for one poll.
   The list's button opens a game's health check you set up (dev/changelog/1835): its setup is
   GET .../check, and Start posts the choices; #check6 is Run a health check with a reason.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');
const SCRIPT = fs.readFileSync(`${REPO}/static/js/game-channels.js`, 'utf8');
// The health check's profile readout is check-modal.js's, which the pages load beside it.
const CHECK = fs.readFileSync(`${REPO}/static/js/check-modal.js`, 'utf8');
// The list's Preview buttons come from live-preview.js, which the league and IPTV Output pages load.
const PREVIEW = fs.readFileSync(`${REPO}/static/js/live-preview.js`, 'utf8');

const VOCAB = JSON.stringify({ TEST_STATUS: { COMPLETED: 'COMPLETED', FAILED: 'FAILED', CANCELLED: 'CANCELLED', RUNNING: 'RUNNING' },
  REC_STATUS: { SCHEDULED: 'SCHEDULED', IN_PROGRESS: 'IN_PROGRESS' } });
const page = (body) => `<!doctype html><html><head><meta name="csrf-token" content="t">
  <meta name="status-vocab" content='${VOCAB}'></head><body>${body}</body></html>`;
const LEAGUE = page(`
  <button id="one" data-act="channel-now" data-event="1">Channel it would use</button>
  <button id="two" data-act="channel-now" data-event="2">Channel it would use</button>
  <button id="none" data-act="channel-now" data-event="3">Channel it would use</button>
  <button id="gone" data-act="channel-now" data-event="4">Channel it would use</button>
  <button id="why" data-act="channel-now" data-event="5" aria-disabled="true"
    data-why="Your guide does not list this game yet, so there is no channel to show.">Channel it would use</button>
  <button id="check6" data-act="game-check" data-event="6" aria-disabled="true"
    data-why="Not in your guide yet, so there are no channels to check yet.">Run a health check</button>`);
const RECORDING = page(`<span id="status-badge" data-status="SCHEDULED"></span>
  <div class="card" id="gc-card" data-event="1" data-recording="77"><div class="card-head"><h2>Channels for this game</h2>
  <button class="btn btn-sm" data-gc="check">Check now</button></div><div class="card-body" id="gc-card-body"></div></div>`);

const acct = (id, name) => ({ id, name: `${name}<b>`, color: '#3a7', url: `/accounts/${id}` });
const ch = (id, name, a) => ({ id, name, url: `/channels/${id}`, account: a });
const row = (id, extra = {}) => ({ id, stream: 7000 + id, name: `Local ${id}`, category: 'Locals', url: `/channels/${id}`,
  account: acct(id % 2 ? 1 : 2, id % 2 ? 'Acct One' : 'Acct Two'), group: null, health: id === 11 ? 82 : null,
  latest: id === 11 ? { status: 'COMPLETED', at: '2026-11-28T10:00:00Z', resolution: '1920x1080', fps: 59.94, error: '' }
    : id === 12 ? { status: 'FAILED', at: '2026-11-28T10:00:00Z', resolution: null, fps: null, error: 'No data received' } : null,
  out: id === 13 ? 'Health checks are off for this channel.' : '', own: false, ...extra });
const list = (channels, extra = {}) => ({ success: true, game: 'Gulls at Bears', one: 'game', channels, carrying: channels.length,
  plan: 'Nothing checks these channels on its own: its league checks recorded games, and this game is not one of them. Run a health check to check them now.',
  note: 'The league page counts 15 channels carrying this game. 1 channel that lists it is left out: its merged channel has Recording off for it.',
  last: null, running: null, wanted: 2, max_checks: 6, ...extra });
const ANSWERS = {
  1: { success: true, game: 'Gulls at Bears', one: 'game', same: true,
    record: { channel: ch(11, 'Local 11', acct(1, 'Acct One')), group: null, why: '', note: '' },
    play: { channel: ch(11, 'Local 11', acct(1, 'Acct One')), group: null, why: '', note: '', applies: true },
    footnote: '', go: '/channels/11', toast: '' },
  2: { success: true, game: 'Gulls at Bears', one: 'game', same: false,
    record: { channel: ch(21, 'Local <21>', acct(1, 'Acct One')), group: { id: 5, name: 'Locals', url: '/groups/5' }, why: '', note: '' },
    play: { channel: ch(22, 'Local 22', acct(2, 'Acct Two')), group: null, why: '', note: '', applies: true },
    footnote: 'A recording of a merged channel picks its channel as it starts.', go: null, toast: '',
    // ESPN's networks (dev/changelog/2091): words in Details, never a channel.
    networks: { national: 'ESPN lists it on Fox', local: ['Home: WGN <9>', 'Away: NBCS'], nat: ['Fox'],
      home: ['WGN <9>'], away: ['NBCS'], tip: 'Where ESPN says this game airs.' } },
  3: { success: true, game: 'Gulls at Bears', one: 'game', same: false,
    record: { channel: null, group: null, why: 'This game is not in your guide yet.', note: '' },
    play: { channel: null, group: null, why: 'There is nothing for a sports channel to play either.', note: '', applies: true },
    footnote: '', go: null, toast: '' },
};
const SETTINGS = { test_duration_seconds: 30, wait_between_channels_seconds: 30, screenshots_enabled: true,
  connect_retries: 2, connect_timeout_seconds: 15, connect_retry_delay_seconds: 10 };
const SETUP = { success: true, game: 'Gulls at Bears', one: 'game',
  reach: { channels: 13, accounts: 2, order: Array.from({ length: 13 }, (_, i) => [i % 2 ? 2 : 1]), left_out: 1, why: '',
    note: 'The league page counts 14 channels carrying this game. 1 more channel comes from your merged channels, though its own guide does not list it at that time.' },
  profiles: [{ id: null, name: 'Global defaults (no profile)', settings: SETTINGS, from_default: Object.keys(SETTINGS) },
    { id: 7, name: 'Quick <check>', settings: { ...SETTINGS, test_duration_seconds: 5 }, from_default: ['wait_between_channels_seconds'] }],
  profiles_url: '/health-check-profiles', defaults: { rule: 'accounts', count: 2, accounts: 2, max_checks: 6 },
  quality: "NFL's recording quality is Healthiest channel, with no format preference, so any channel that works counts.",
  busy: false };
let checking = 0;   // polls left while event 1's check runs
const LISTS = {
  // 1 carries two quality sides that say the same thing: one line (dev/changelog/1807).
  1: () => list(Array.from({ length: 14 }, (_, i) => row(11 + i)),
    { ...(checking > 0 ? { running: { channel_ids: [12], tests: [{ channel_id: 912, stream: 7012, account: 'Harbor spare' }], done: 1, total: 6 } } : {}),
      quality: { record: { choice: 'healthiest', label: 'Healthiest channel', words: 'Healthiest channel: no channel is passed over for its format.', format: '' },
        output: { choice: 'healthiest', label: 'Healthiest channel', words: 'Healthiest channel: no channel is passed over for its format.', format: '' },
        settings: '' } }),
  // 2 carries the league's two quality choices (dev/changelog/1807): different words per side, and
  // Local 22 passed over for recording only.
  2: () => list([row(21, { name: 'Local <21>', group: { id: 5, name: 'Locals', url: '/groups/5' } }),
    row(22, { passed: { record: 'A recording takes 1920x1080 @ 60 for this game (Highest resolution), and this channel measured 1280x720 @ 60.' } })],
  { quality: { record: { choice: 'highest_resolution', label: 'Highest resolution', words: 'Highest resolution: 1920x1080 @ 60, the largest picture of 2 formats.', format: '1920x1080 @ 60' },
    output: { choice: 'healthiest', label: 'Healthiest channel', words: 'Healthiest channel: no channel is passed over for its format.', format: '' },
    settings: "Set on NFL's game time settings card; a merged channel follows its own format setting." } }),
  3: () => list([]),
};

const errors = [];
function boot(html, url) {
  const vc = new VirtualConsole();
  // Start goes to the game's check page (dev/changelog/1888): jsdom cannot navigate, and says so.
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(html, { runScripts: 'dangerously', pretendToBeVisual: true, url, virtualConsole: vc });
  const w = dom.window;
  w.HTMLMediaElement.prototype.pause = () => {};
  w.HTMLMediaElement.prototype.load = () => {};
  const calls = [];
  w.fetch = async (u, opts = {}) => {
    const method = opts.method || 'GET';
    calls.push({ url: u, method, body: opts.body || null });
    const id = Number(u.split('/')[4]);
    let body = null;
    if (method === 'POST' && u.includes('/check')) { checking = 1; body = { success: true }; }
    else if (u.endsWith('/check')) body = id === 1 ? SETUP : null;
    else if (u.includes('/channel-now')) body = ANSWERS[id];
    else if (u.includes('/channels') && LISTS[id]) { body = LISTS[id](); if (checking > 0) checking -= 1; }
    const ok = body != null;
    return { ok, status: ok ? 200 : 404, statusText: '', json: async () => body || { error: 'That game is no longer stored.' } };
  };
  w.eval(UTIL);
  if (url.includes('/sports/')) { w.eval(PREVIEW); w.eval(CHECK); }
  w.eval(SCRIPT);
  return { w, d: w.document, calls };
}
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const modalOf = (d) => {
  const ov = d.querySelector('.modal');
  return ov ? {
    title: ov.querySelector('.modal-head h2').textContent,
    rows: ov.querySelectorAll('.gc-tbl tbody tr').length,
    first: ov.querySelector('.gc-tbl tbody tr')?.textContent.replace(/\s+/g, ' ').trim() || '',
    text: ov.querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
    html: ov.querySelector('.modal-body').innerHTML,
    buttons: Array.from(ov.querySelectorAll('.modal-foot .btn')).map((b) => ({ text: b.textContent, disabled: b.disabled })),
    more: ov.querySelector('[data-gc="more"]')?.textContent || null,
    previews: ov.querySelectorAll('.modal-body [data-act="preview"]').length,
  } : null;
};

const L = boot(LEAGUE, 'http://localhost:5000/sports/1');
async function run(id) {
  L.calls.length = 0;
  L.d.querySelectorAll('.modal').forEach((m) => m.remove());
  const t = L.d.getElementById('app-toast');
  if (t) t.remove();
  await L.w.channelNow(L.d.getElementById(id), { button: 0, preventDefault() {} });
  await wait(20);
  const toast = L.d.getElementById('app-toast');
  return { calls: L.calls.map((c) => ({ url: c.url, method: c.method })), modal: modalOf(L.d),
    toast: toast ? toast.textContent : null };
}

const out = { errors };
out.one = await run('one');
// Details opened, then the list redrawn (Show all here; a running check's poll the same way).
out.aboutClosedAtFirst = !L.d.querySelector('.modal .gc-about').open;
L.d.querySelector('.modal .gc-about').open = true;
L.d.querySelector('.modal [data-gc="more"]').dispatchEvent(new L.w.MouseEvent('click', { bubbles: true }));
out.oneAll = modalOf(L.d);
out.aboutKeptOpen = L.d.querySelector('.modal .gc-about').open;
L.calls.length = 0;
const click = (el) => el.dispatchEvent(new L.w.MouseEvent('click', { bubbles: true }));
const field = (sel, value) => {
  const el = L.d.querySelector(sel);
  el.value = String(value);
  el.dispatchEvent(new L.w.Event('change', { bubbles: true }));
};
const setupOf = () => {
  const ov = L.d.querySelector('.modal');
  const shown = (id) => ov.querySelector(`[data-frow="${id}"]`).style.display !== 'none';
  return { ...modalOf(L.d), rule: ov.querySelector('#gk-rule').value,
    rows: ['checks', 'count', 'accounts', 'max'].filter(shown),
    readout: ov.querySelector('#gk-readout').textContent.replace(/\s+/g, ' ').trim(),
    note: ov.querySelector('.modal-foot-note').textContent, modals: L.d.querySelectorAll('.modal').length };
};
// The list's button: the setup takes the list's place.
click(L.d.querySelector('.modal .modal-foot .btn-primary'));
await wait(50);
out.setup = { ...setupOf(), calls: L.calls.map((c) => ({ url: c.url, method: c.method })) };
field('#gk-rule', 'working');
field('#gk-count', 9);
out.setupBad = setupOf();
field('#gk-rule', 'checks');
field('#gk-checks', 3);
field('#gk-profile', '7');
out.setupGood = setupOf();
L.calls.length = 0;
click(L.d.querySelector('.modal .modal-foot .btn-primary'));
await wait(700);
out.checking = { calls: L.calls.map((c) => ({ url: c.url, method: c.method, body: c.body })), modal: modalOf(L.d),
  modals: L.d.querySelectorAll('.modal').length,
  pending: JSON.parse(L.w.sessionStorage.getItem('app-pending-toast') || 'null') };
L.w.sessionStorage.removeItem('app-pending-toast');
checking = 0;
out.two = await run('two');
out.none = await run('none');
out.gone = await run('gone');
out.why = await run('why');
L.calls.length = 0;
L.d.querySelectorAll('.modal').forEach((m) => m.remove());
L.w.gameCheck(L.d.getElementById('check6'), { preventDefault() {} });
await wait(20);
out.checkWhy = { calls: L.calls.length, modal: modalOf(L.d), toast: L.d.getElementById('app-toast')?.textContent || null };

checking = 0;
const R = boot(RECORDING, 'http://localhost:5000/recordings/77');
await wait(30);
out.card = { calls: R.calls.map((c) => ({ url: c.url, method: c.method })),
  first: R.d.querySelector('#gc-card .gc-tbl tbody tr')?.textContent.replace(/\s+/g, ' ').trim() || '',
  text: R.d.getElementById('gc-card-body').textContent.replace(/\s+/g, ' ').trim() };
R.calls.length = 0;
R.d.querySelector('[data-gc="check"]').dispatchEvent(new R.w.MouseEvent('click', { bubbles: true }));
await wait(20);
out.cardCheck = R.calls.map((c) => ({ url: c.url, method: c.method, body: c.body }));
// Exit once written: a timer left by the list (its poll) would otherwise keep node alive.
// A running check in the list: Local 12's own row is not the one under test, another account's
// copy of it is (dev/changelog/2439).
checking = 1;
const live = LISTS[1]();
out.live = { status: L.w.gcStatus(live).replace(/<[^>]*>/g, ''),
  now: Array.from(new JSDOM(`<div>${L.w.gcTable(live, {}, true)}</div>`).window.document.querySelectorAll('tr.gc-now .name-link')).map((a) => a.textContent) };
process.stdout.write(JSON.stringify(out), () => process.exit(0));
