/* Drives static/js/league-auto-check.js (a league's automatic health checks dialog, mockup 80) in
   jsdom over the shipped util.js, check-modal.js and game-channels.js, and prints what it observed
   as JSON. Called by tests/test_league_auto_check_js.py, which owns every assertion - this file
   only reports.

   fetch: GET /api/sports/leagues/4/auto-check?events=... answers the league's answer and its teams'
   (as the last PUT left them), two games on the page and the profiles; PUT keeps what it was sent.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const read = (f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8');

const SETTINGS = { test_duration_seconds: 30, wait_between_channels_seconds: 30, screenshots_enabled: true,
  connect_retries: 2, connect_timeout_seconds: 15, connect_retry_delay_seconds: 10 };
let league = null;
const teams = {};
const NAMES = { 11: 'Pretend Owls', 12: 'Pretend Hawks', 13: 'Pretend Gulls' };
const DATA = () => ({
  success: true, league: 'PBL', one: 'game', many: 'games', whole: true, followed: true,
  league_answer: league,
  league_words: league ? 'Checks every channel carrying each game as your guide lists them, on the global health check settings.'
    : "Off. Nothing checks a game's channels until the check before a game.",
  teams: Object.entries(teams).map(([id, answer]) => ({ id: Number(id), name: NAMES[id], answer, followed: true })),
  pickable: Object.keys(NAMES).filter((id) => !(id in teams)).map((id) => ({ id: Number(id), name: NAMES[id] })),
  profiles: [{ id: null, name: 'Global defaults (no profile)', settings: SETTINGS, from_default: Object.keys(SETTINGS) },
    { id: 7, name: 'Quick check', settings: { ...SETTINGS, test_duration_seconds: 5 }, from_default: [] }],
  profiles_url: '/health-check-profiles',
  defaults: { rule: 'accounts', count: 2, accounts: 2, max_checks: 6 },
  skip_hours: 24,
  quality: 'Any channel that works counts.',
  // Owls at home to the Hawks on 4 streams over 2 accounts, two of them checked within an hour; a
  // Gulls game nothing lists yet.
  games: [
    { id: 1, name: 'Pretend Hawks at Pretend Owls', home: 11, away: 12, started: false, followed: true,
      order: [[1], [2], [1], [2]], checked_ago: [600, null, 1800, null], checked: 0, worked: 0 },
    { id: 2, name: 'Pretend Gulls at Pretend Hawks', home: 12, away: 13, started: false, followed: true,
      order: [], checked_ago: [], checked: 0, worked: 0 },
  ],
});

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(`<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
  <div id="sp-autocheck" data-ac-url="/api/sports/leagues/4/auto-check" data-league="PBL" data-many="games" data-events="1,2"></div>
  </body></html>`, { runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/sports/4', virtualConsole: vc });
const w = dom.window;
const d = w.document;
const calls = [];
w.fetch = async (u, opts = {}) => {
  const method = opts.method || 'GET';
  const body = opts.body ? JSON.parse(opts.body) : null;
  calls.push({ url: u, method, body });
  let status = 200;
  let out = null;
  if (u.startsWith('/api/sports/leagues/4/auto-check') && method === 'GET') out = DATA();
  else if (u === '/api/sports/leagues/4/auto-check' && method === 'PUT') {
    if (body.team === null) league = body.answer;
    else if (body.answer === null) delete teams[body.team];
    else teams[body.team] = body.answer;
    out = { success: true };
  } else { status = 404; out = { error: 'not here' }; }
  return { ok: status === 200, status, statusText: '', json: async () => out };
};
w.eval(read('util.js'));
w.eval(read('check-modal.js'));
// One eval for the two: game-channels.js's GK_* are top-level consts, which the page's scripts share
// as one global scope but an indirect eval keeps to itself.
w.eval(`${read('game-channels.js')}\n${read('league-auto-check.js')}\nwindow.openAutoCheck = openAutoCheck;\nwindow.removeAutoCheckTeam = removeAutoCheckTeam;\nwindow.gkRunSeconds = gkRunSeconds;\nwindow.gkAtOnce = gkAtOnce;`);

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
const q = (s) => d.querySelector(`.modal ${s}`);
const set = (sel, value) => { const el = q(sel); el.value = String(value); el.dispatchEvent(new w.Event('input', { bubbles: true })); };
const choose = (sel, value) => { const el = q(sel); el.value = String(value); el.dispatchEvent(new w.Event('change', { bubbles: true })); };
const use = (value) => { const el = q(`input[name="ac-use"][value="${value}"]`); el.checked = true; el.dispatchEvent(new w.Event('change', { bubbles: true })); };
const shown = (sel) => { const el = q(sel); return !!el && el.style.display !== 'none'; };
const dialog = () => {
  const ov = d.querySelector('.modal');
  if (!ov) return null;
  return {
    title: ov.querySelector('.modal-head h2').textContent,
    panel: ov.querySelector('.modal-panel').className,
    uses: Array.from(ov.querySelectorAll('input[name="ac-use"]')).map((r) => r.value),
    use: ov.querySelector('input[name="ac-use"]:checked')?.value || null,
    ownShown: shown('#ac-own'),
    rules: Array.from(ov.querySelectorAll('#gk-rule option')).map((o) => o.value),
    all: !!ov.querySelector('[data-gk="all"]'),
    skipShown: shown('[data-frow="skip"]'),
    hoursShown: !q('#ac-skip-hours').closest('.skip-hours').hidden,
    meta: q('#gk-rule-meta')?.textContent || '',
    readout: q('#ac-readout')?.textContent.replace(/\s+/g, ' ').trim() || '',
    teams: Array.from(ov.querySelectorAll('#ac-team option')).map((o) => o.textContent),
    save: { disabled: ov.querySelector('.modal-foot .btn-primary').disabled },
    note: ov.querySelector('.modal-foot-note')?.textContent || '',
  };
};
const save = async () => { click(q('.modal-foot .btn-primary')); await wait(30); };
const toast = () => d.getElementById('app-toast')?.textContent || null;
const card = d.getElementById('sp-autocheck');
let redraws = 0;
const done = () => { redraws++; };
const out = {};

(async () => {
  // The league's dialog, with nothing set.
  w.openAutoCheck(card, null, false, done);
  await wait(30);
  out.opened = dialog();
  use('on');
  choose('#gk-rule', 'all');
  out.all = dialog();
  choose('#ac-skip', 'ever');
  out.skipEver = dialog();
  choose('#ac-skip', 'hours');
  out.skip = dialog();
  choose('#gk-rule', 'working');
  out.working = dialog();
  set('#gk-count', 5);
  set('#gk-max', 3);
  out.refused = dialog();
  set('#gk-max', 8);
  choose('#gk-rule', 'all');
  set('#ac-skip-hours', 48);
  await save();
  out.saved = { put: calls.filter((c) => c.method === 'PUT').pop(), dialog: dialog(), toast: toast(), redraws };

  // Off on the league saves null.
  w.openAutoCheck(card, null, false, done);
  await wait(30);
  out.reopened = dialog();
  use('off');
  out.off = dialog();
  await save();
  out.offPut = calls.filter((c) => c.method === 'PUT').pop();

  // Add a team: Its own on a profile, then Off for another.
  w.openAutoCheck(card, null, true, done);
  await wait(30);
  out.adding = dialog();
  choose('#ac-team', 12);
  choose('#gk-rule', 'checks');
  set('#gk-checks', 3);
  choose('#ac-profile', 7);
  await save();
  out.addPut = calls.filter((c) => c.method === 'PUT').pop();
  w.openAutoCheck(card, 12, false, done);
  await wait(30);
  out.team = dialog();
  use('off');
  await save();
  out.teamOffPut = calls.filter((c) => c.method === 'PUT').pop();

  // Remove asks first.
  w.removeAutoCheckTeam(card, 12, 'Pretend Hawks', done);
  await wait(30);
  const conf = Array.from(d.querySelectorAll('.modal')).pop();
  out.confirm = { text: conf.textContent.replace(/\s+/g, ' ').trim(),
    buttons: Array.from(conf.querySelectorAll('.modal-foot button')).map((b) => b.textContent) };
  click(Array.from(conf.querySelectorAll('.modal-foot button')).find((b) => b.textContent === 'Remove'));
  await wait(30);
  out.removePut = calls.filter((c) => c.method === 'PUT').pop();
  // The estimate both dialogs read (game-channels.js gkRunSeconds): 30 s checks, a 30 s rest.
  const run = (order, n, rule, count, accounts) => w.gkRunSeconds(order.map((a) => [].concat(a)), n, 30, 30, w.gkAtOnce(rule, count, accounts));
  out.runSeconds = {
    fourAccounts: run([1, 2, 3, 4], 4, 'checks', 4, 1),
    twoAccountsTwoEach: run([1, 1, 2, 2], 4, 'checks', 4, 1),
    oneAccount: run([1, 1, 1], 3, 'all', null, 1),
    twoWorkingOfSix: run([1, 2, 3, 4, 5, 6], 6, 'working', 2, 1),
    twoOnThreeAccounts: run([1, 2, 3, 4, 5, 6], 6, 'accounts', 2, 3),
    fewerThanListed: run([1, 1, 2, 3], 2, 'checks', 2, 1),
    threeAccountsCarryAll: run([[1, 2, 3], [1, 2, 3], [1, 2, 3]], 3, 'checks', 3, 1),
  };
  out.errors = errors;
  process.stdout.write(JSON.stringify(out));
})().catch((e) => { process.stdout.write(JSON.stringify({ errors: [...errors, String(e.stack || e)] })); });
