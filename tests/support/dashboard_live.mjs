/* Drives the REAL Dashboard's live badge updates in jsdom and prints what it observed as
   JSON. Called by tests/test_dashboard_live_js.py, which owns every assertion and every
   scenario - this file only replays them. Same shape as tests/support/maintenance_restart.mjs.

   Why it exists: which SSE frames move a row's badge is decided entirely in dashboard.js,
   and it was decided from a hand-kept list of event names that drifted from what app/
   actually publishes (dev/changelog/1023). No Python test can see that decision.

   What is real: the markup the Flask route rendered for seeded recordings, and util.js +
   dashboard.js evaluated as shipped. Faked: EventSource (each scenario pushes its frames
   through the page's own onmessage), fetch, timers (shortened), and page reload, which
   jsdom reports as an unimplemented navigation. Two observations: how many times the page
   asked the server for a fresh copy of itself (the re-render a status change triggers,
   dev/changelog/1143), and how many reloads it attempted, which must be none.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html and scenarios.json:
   {name: {page?: another rendered page to boot, health?: what /active-run answers (then the
           accounts' lines are read before and after a countdown's second), frames: [{recording_id, event, data}], watch: [recording ids],
           servePage?: answer the re-render with page.html itself instead of nothing,
           gapMs?: settle this long after each frame,
           steps?: ['open' | 'error' | 'wait', ...] played on the newest stream after the
                   frames; the status chip beside the title is read after each one}}. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const SCENARIOS = JSON.parse(fs.readFileSync(`${DIR}/scenarios.json`, 'utf8'));
const JS = ['util.js', 'dashboard.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

async function run({ page = 'page.html', health = null, frames = [], watch = [], servePage = false, gapMs = 0, steps = [] }) {
  const errors = [];
  let reloads = 0;
  let refreshes = 0;
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => {
    if (/navigation/i.test(e.message)) { reloads += 1; return; }
    errors.push(`jsdomError: ${e.message}`);
  });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

  const sources = [];
  const dom = new JSDOM(page === 'page.html' ? PAGE : fs.readFileSync(`${DIR}/${page}`, 'utf8'), {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: 'http://localhost:5000/',
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (target) => {
        if (new URL(String(target), 'http://localhost:5000/').pathname === '/') refreshes += 1;
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: { get: () => 'application/json' },
          json: () => Promise.resolve(health && String(target).includes('active-run') ? health : { active: false }),
          text: () => Promise.resolve(servePage ? PAGE : '{}'),
        });
      };
      w.EventSource = class {
        constructor(url) { this.url = url; sources.push(this); }
        close() { this.closed = true; }
      };
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
      const realSetTimeout = w.setTimeout.bind(w);
      // Any 3000 ms timer keeps a visible gap, so a scenario can read the status chip before its
      // delay (dashboard.js's STATUS_DELAY_MS) and after it. The health poll's 3-second turn is
      // the other one, and it now runs every 80 ms instead of every 2; every other timer runs at once.
      w.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, ms === 3000 ? 80 : Math.min(ms || 0, 2), ...args);
    },
  });
  const { window } = dom;
  const { document } = window;
  window.scrollTo = () => {};
  // As <script> elements rather than eval: dashboard.js reads util.js's top-level `const`s,
  // which only the shared global lexical scope of real scripts makes visible.
  JS.forEach((src) => {
    const el = document.createElement('script');
    el.textContent = src;
    document.body.appendChild(el);
  });
  // jsdom fires DOMContentLoaded itself once the markup is parsed; waiting for it runs
  // initDashboard() once, as a browser does (a manual dispatch as well ran it twice).
  await new Promise((r) => window.setTimeout(r, 0));

  const stream = sources.find((s) => s.url === '/api/stream');
  if (!stream) throw new Error(`dashboard.js opened no /api/stream EventSource (${errors.join(' | ')})`);
  for (const f of frames) {
    stream.onmessage({ data: JSON.stringify(f) });
    if (gapMs) await new Promise((r) => setTimeout(r, gapMs));
  }
  // The chip is read right after each step, and 'wait' lets the page's shortened timers run.
  const chip = [];
  const readChip = () => {
    const el = document.getElementById('sse-status');
    return { hidden: el.hidden, text: el.textContent.trim(), cls: el.className };
  };
  chip.push(readChip());
  for (const step of steps) {
    // A step reaches every /api/stream source the page holds open (one, since the page now
    // initializes once); a stream that errored is closed and not asked again.
    const live = sources.filter((x) => x.url === '/api/stream' && !x.closed);
    if (step === 'open') live.forEach((x) => x.onopen());
    else if (step === 'error') live.forEach((x) => { x.closed = true; x.onerror(); });
    else await new Promise((r) => setTimeout(r, 200));
    chip.push(readChip());
  }
  await new Promise((r) => setTimeout(r, 60));

  const rows = {};
  for (const rid of watch) {
    const badge = document.getElementById(`badge-${rid}`);
    const row = document.getElementById(`card-${rid}`);
    rows[rid] = {
      text: badge ? badge.textContent.trim() : null,
      cls: badge ? badge.className : null,
      status: row ? row.dataset.status : null,
    };
  }
  // Counted rather than flagged, so a re-render asked for on every repeated frame shows up
  // as more than one. Unless a scenario sets servePage, the stubbed page matches no region,
  // so a swap changes nothing and every badge read below is what SSE wrote.
  const accounts = {};
  if (health) {
    const lines = () => [...document.querySelectorAll('#hc-accts .h-hc-line')];
    const words = () => lines().map((l) => l.querySelector('.h-hc-what').textContent);
    const kept = lines();
    const still = kept[0].querySelector('.h-hc-what').firstChild;
    accounts.first = words();
    await new Promise((r) => setTimeout(r, 1300));
    accounts.later = words();
    accounts.kept = lines().every((l, i) => l === kept[i]) && kept[0].querySelector('.h-hc-what').firstChild === still;
    accounts.heading = document.querySelector('#hc-accts .h-hc-on').textContent;
  }
  return { errors, reloads, refreshes, rows, chip, accounts };
}

const out = {};
for (const [name, sc] of Object.entries(SCENARIOS)) {
  try {
    out[name] = await run(sc);
  } catch (e) {
    out[name] = { error: `${e.message}\n${e.stack}` };
  }
}
process.stdout.write(JSON.stringify(out));
process.exit(0);
