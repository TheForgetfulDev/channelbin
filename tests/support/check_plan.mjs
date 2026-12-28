/* Drives static/js/game-channels.js's league plan dialog (openCheckPlan) and a game's health check
   dialog (openGameCheck) in jsdom over the shipped util.js and check-modal.js, and prints what it
   observed as JSON (dev/changelog/1840, mockup 74). Called by tests/test_check_plan_js.py, which
   owns every assertion - this file only reports.

   fetch: GET .../leagues/2/check-plan answers the default and the league's own plan (`own`, null
   until a save); PUT .../leagues/2/game-times keeps what it was sent, or refuses once when
   `refuse` is set; GET .../events/9/check is a game whose league has its own profile and numbers.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');
const CHECK = fs.readFileSync(`${REPO}/static/js/check-modal.js`, 'utf8');
const SCRIPT = fs.readFileSync(`${REPO}/static/js/game-channels.js`, 'utf8');

const DEFAULT = { rule: 'accounts', count: 2, accounts: 2, max_checks: 6 };
let own = null;
let refuse = false;
const PLAN = () => ({ success: true, league: 'NFL', one: 'game',
  intro: "How far ChannelBin's own check of a game's channels goes before it starts, for NFL.",
  default: DEFAULT, own, default_words: 'Until 2 work on different accounts, at most 6 checks.',
  own_words: own ? 'Until 4 work on at least 3 accounts, at most 12 checks.' : 'Choose below.',
  settings_url: '/settings?q=channel_testing.game_check',
  quality: "NFL's recording quality is Highest resolution, so only a channel in the best format the check has measured so far counts." });
const SETTINGS = { test_duration_seconds: 30, wait_between_channels_seconds: 30, screenshots_enabled: true,
  connect_retries: 2, connect_timeout_seconds: 15, connect_retry_delay_seconds: 10 };
const SETUP = { success: true, game: 'Gulls at Bears', one: 'game',
  // checked_ago: seconds since each channel's latest finished check (dev/changelog/1947). Every
  // channel on account 2 is inside 24 hours, so skipping them leaves one account; none is inside
  // an hour.
  reach: { channels: 8, accounts: 2, order: [[1], [2], [1], [2], [1], [2], [1], [2]], left_out: 0, why: '', note: '',
    checked_ago: [null, 3600, 100000, 7200, null, 50000, 90000, 5000] },
  skip_hours: 24,
  profiles: [{ id: null, name: 'Global defaults (no profile)', settings: SETTINGS, from_default: Object.keys(SETTINGS) },
    { id: 7, name: 'Quick check', settings: { ...SETTINGS, test_duration_seconds: 5 }, from_default: [] },
    { id: 8, name: 'New ones', settings: SETTINGS, from_default: [], skip_checked: 'ever', skip_words: 'that were ever checked' }],
  profiles_url: '/health-check-profiles',
  defaults: { rule: 'working', count: 3, accounts: 1, max_checks: 9, profile_id: 7 },
  opens_on: "It opens on NFL's own settings for its check before a game.",
  quality: 'Any channel that works counts.', busy: false };

const errors = [];
const vc = new VirtualConsole();
// Start check moves to the game's check page, which jsdom does not do; that is not an error here.
vc.on('jsdomError', (e) => { if (!/^Not implemented: navigation/.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(`<!doctype html><html><head><meta name="csrf-token" content="t"></head><body></body></html>`,
  { runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/sports/2', virtualConsole: vc });
const w = dom.window;
const d = w.document;
const calls = [];
w.fetch = async (u, opts = {}) => {
  const method = opts.method || 'GET';
  const body = opts.body ? JSON.parse(opts.body) : null;
  calls.push({ url: u, method, body });
  let status = 200;
  let out = null;
  if (u === '/api/sports/leagues/2/check-plan') out = PLAN();
  else if (u === '/api/sports/leagues/2/game-times' && method === 'PUT') {
    if (refuse) { refuse = false; status = 400; out = { error: 'Finding 4 working channels takes at least 4 checks.' }; }
    else { own = body.check_plan; out = { success: true }; }
  } else if (u === '/api/sports/events/9/check') out = SETUP;
  else { status = 404; out = { error: 'not here' }; }
  return { ok: status === 200, status, statusText: '', json: async () => out };
};
w.eval(UTIL);
w.eval(CHECK);
w.eval(SCRIPT);

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
const set = (sel, value) => {
  const el = d.querySelector(`.modal ${sel}`);
  el.value = String(value);
  el.dispatchEvent(new w.Event('input', { bubbles: true }));
};
const pick = (value) => {
  const el = d.querySelector(`.modal input[name="gk-use"][value="${value}"]`);
  el.checked = true;
  el.dispatchEvent(new w.Event('change', { bubbles: true }));
};
const toast = () => d.getElementById('app-toast')?.textContent || null;
const dialog = () => {
  const ov = d.querySelector('.modal');
  if (!ov) return null;
  const q = (s) => ov.querySelector(s);
  const link = Array.from(ov.querySelectorAll('.modal-body a')).find((a) => /Settings, under Health checks/.test(a.textContent));
  return {
    title: q('.modal-head h2').textContent,
    panel: q('.modal-panel').className,
    text: q('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
    use: q('input[name="gk-use"]:checked')?.value || null,
    ownShown: q('#gk-own') ? q('#gk-own').style.display !== 'none' : null,
    ruleWide: q('#gk-rule')?.closest('.gd-field-ctl').classList.contains('wide') || false,
    all: !!q('[data-gk="all"]'),
    rules: Array.from(ov.querySelectorAll('#gk-rule option')).map((o) => [o.value, o.textContent]),
    shown: Object.fromEntries(Array.from(ov.querySelectorAll('[data-frow]'))
      .map((r) => [r.dataset.frow, r.style.display !== 'none'])),
    skip: q('#gk-skip')?.value ?? null,
    hoursShown: q('#gk-skip-hours') ? !q('#gk-skip-hours').closest('.skip-hours').hidden : null,
    meta: q('#gk-rule-meta')?.textContent || '',
    readout: q('#gk-readout')?.textContent.replace(/\s+/g, ' ').trim() || '',
    allText: q('[data-gk="all"]')?.textContent || null,
    skipMeta: q('#gk-skip-meta')?.textContent || null,
    values: Object.fromEntries(['rule', 'count', 'accounts', 'max', 'checks', 'profile', 'skip-hours']
      .filter((k) => q(`#gk-${k}`)).map((k) => [k, q(`#gk-${k}`).value])),
    link: link ? { href: link.getAttribute('href'), target: link.target } : null,
    save: { text: q('.modal-foot .btn-primary').textContent, disabled: q('.modal-foot .btn-primary').disabled },
    note: q('.modal-foot-note')?.textContent || '',
  };
};
const close = () => d.querySelectorAll('.modal').forEach((m) => m.remove());
const choose = (sel, value) => {
  const el = d.querySelector(`.modal ${sel}`);
  el.value = String(value);
  el.dispatchEvent(new w.Event('change', { bubbles: true }));
};
const start = async () => {
  calls.length = 0;
  click(d.querySelector('.modal .modal-foot .btn-primary'));
  await wait(30);
  return calls.filter((c) => c.method === 'POST').map((c) => ({ url: c.url, body: c.body }));
};

const out = { errors };
let saved = 0;
const open = async () => { calls.length = 0; await w.openCheckPlan('/api/sports/leagues/2/check-plan', '/api/sports/leagues/2/game-times', () => { saved += 1; }); await wait(20); };

await open();
out.opened = dialog();
pick('own');
out.own = dialog();
set('#gk-count', 4);
set('#gk-accounts', 3);
set('#gk-max', 3);
out.short = dialog();
set('#gk-max', 12);
out.ready = dialog();
refuse = true;
click(d.querySelector('.modal .modal-foot .btn-primary'));
await wait(30);
out.refused = { dialog: dialog(), toast: toast(), saved, own };
calls.length = 0;
click(d.querySelector('.modal .modal-foot .btn-primary'));
await wait(30);
out.saved = { calls: calls.map((c) => ({ url: c.url, method: c.method, body: c.body })), dialog: dialog(), saved, toast: toast() };
close();

await open();
out.reopened = dialog();
pick('default');
out.backDefault = dialog();
calls.length = 0;
click(d.querySelector('.modal .modal-foot .btn-primary'));
await wait(30);
out.toDefault = { calls: calls.map((c) => ({ url: c.url, method: c.method, body: c.body })), dialog: dialog(), saved };
close();

await w.openGameCheck(9);
await wait(20);
out.game = dialog();
// All eligible channels: a shortcut for a number of channels set to all of them (dev/changelog/1898).
set('#gk-rule', 'all');
out.gameAll = dialog();
calls.length = 0;
click(d.querySelector('.modal .modal-foot .btn-primary'));
await wait(30);
out.gameAllStart = calls.filter((c) => c.method === 'POST').map((c) => ({ url: c.url, body: c.body }));
close();
// The existing route, a number of channels and All N, sends the same.
await w.openGameCheck(9);
await wait(20);
set('#gk-rule', 'checks');
click(d.querySelector('.modal [data-gk="all"]'));
calls.length = 0;
click(d.querySelector('.modal .modal-foot .btn-primary'));
await wait(30);
out.gameAllButtonStart = calls.filter((c) => c.method === 'POST').map((c) => ({ url: c.url, body: c.body }));
close();

// Skip channels checked lately (dev/changelog/1947): with a number of channels only.
await w.openGameCheck(9);
await wait(20);
out.skipOpened = dialog();
set('#gk-rule', 'checks');
out.skipChecks = dialog();
choose('#gk-skip', 'hours');
out.skipOn = dialog();
set('#gk-skip-hours', 1);
out.skipHour = dialog();
set('#gk-skip-hours', 0);
out.skipBadHours = dialog();
set('#gk-skip-hours', 24);
set('#gk-rule', 'all');
out.skipAll = dialog();
out.skipAllStart = await start();
close();
await w.openGameCheck(9);
await wait(20);
set('#gk-rule', 'checks');
choose('#gk-skip', 'hours');
click(d.querySelector('.modal [data-gk="all"]'));
out.skipAllButton = dialog();
out.skipAllButtonStart = await start();
close();
// Turned on, then Enough work chosen: the rows go and nothing is skipped or sent.
await w.openGameCheck(9);
await wait(20);
set('#gk-rule', 'checks');
choose('#gk-skip', 'hours');
set('#gk-rule', 'working');
out.skipWorking = dialog();
out.skipWorkingStart = await start();
close();
// Ever checked, and a profile's own answer, which the control starts on when it is picked and a
// person can still turn off.
await w.openGameCheck(9);
await wait(20);
set('#gk-rule', 'checks');
choose('#gk-profile', 8);
out.skipProfile = dialog();
click(d.querySelector('.modal [data-gk="all"]'));
out.skipEverStart = await start();
close();
await w.openGameCheck(9);
await wait(20);
set('#gk-rule', 'checks');
choose('#gk-profile', 8);
choose('#gk-skip', '');
set('#gk-checks', 4);
out.skipProfileOffStart = await start();
close();
// Off again: a number of channels sends no skip.
await w.openGameCheck(9);
await wait(20);
set('#gk-rule', 'checks');
set('#gk-checks', 4);
out.skipOffStart = await start();
close();

process.stdout.write(JSON.stringify(out), () => process.exit(0));
