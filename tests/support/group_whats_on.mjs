/* Drives the REAL group page's What's On card in jsdom: the page /channel-groups/<id>
   rendered, the shipped util.js + guide.js + guide-schedules.js, and the payload the real
   /api/guide/epg?group_id=...&schedules=1 returned. Reports what the card drew after each of
   its controls, as JSON. Called by tests/test_group_whats_on.py, which owns every assertion
   (dev/changelog/1324).

   argv: <fixture dir> <repo root> <width> [many]. The fixture dir holds page.html and epg.json.
   With `many`, the payload's schedules are copied under new ids until there are 15, past the
   card's first 12, and the run reports the Show all button and what it does. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO, WIDTH, MANY] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const EPG = JSON.parse(fs.readFileSync(`${DIR}/epg.json`, 'utf8'));
if (MANY === 'many') {
  const rows = EPG.schedules.rows;
  const extra = rows.filter((r) => !r.lead);
  for (let i = 0; rows.length < 15; i += 1) {
    rows.push({ ...extra[i % extra.length], epg_id: `copy${i}.us` });
  }
}
const PHONE = Number(WIDTH) <= 960;

const JS = ['util.js', 'filter-bar.js', 'guide.js', 'guide-schedules.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

const errors = [];
const requests = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

const fetchStub = (target, opts) => {
  requests.push({ url: String(target), method: (opts && opts.method) || 'GET' });
  const payload = String(target).includes('/api/guide/epg') ? EPG : { success: true, results: [] };
  return Promise.resolve({
    ok: true,
    status: 200,
    headers: { get: () => 'application/json' },
    json: () => Promise.resolve(payload),
    text: () => Promise.resolve(JSON.stringify(payload)),
  });
};

// Only the page's inline scripts run from the markup: its <script src> tags are not loaded,
// so the three files under test are evaluated by hand below.
const dom = new JSDOM(PAGE, {
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  url: 'http://localhost:5000/channel-groups/1',
  virtualConsole: vc,
  beforeParse(w) {
    w.fetch = fetchStub;
    Object.defineProperty(w, 'innerWidth', { value: Number(WIDTH), configurable: true });
    w.matchMedia = (query) => ({
      media: query, matches: PHONE, onchange: null,
      addEventListener() {}, removeEventListener() {},
      addListener() {}, removeListener() {}, dispatchEvent() { return false; },
    });
  },
});
const { window } = dom;
const doc = window.document;
window.scrollTo = () => {};
window.HTMLElement.prototype.scrollIntoView = () => {};
// jsdom fires DOMContentLoaded after this constructor returns, so the scripts evaluated
// here register for it and boot exactly as they do in a browser.
window.eval(JS.join('\n'));

const tick = () => new Promise((r) => setTimeout(r, 0));

function snapshot() {
  const rows = Array.from(doc.querySelectorAll('#guide-program-rows .guide-row'));
  const col = Array.from(doc.querySelectorAll('#guide-channel-col .guide-channel-row'));
  const kinds = {};
  doc.querySelectorAll('#guide-program-rows .guide-program').forEach((el) => {
    const k = Array.from(el.classList).find((c) => c.startsWith('sched-k-'));
    const key = k || (el.classList.contains('sched-ghost') ? 'ghost' : 'none');
    kinds[key] = (kinds[key] || 0) + 1;
  });
  return {
    row_ids: rows.map((r) => r.dataset.channelId),
    col_keys: col.map((c) => c.dataset.sched),
    col_badges: col.map((c) => {
      const b = c.querySelector('.badge');
      return b ? b.textContent.trim() : null;
    }),
    col_rows_match: rows.length === col.length,
    kinds,
    tinted: doc.querySelectorAll('.guide-program.sched-tinted').length,
    gap_marks: Array.from(doc.querySelectorAll('.sched-gapmark')).map((m) => m.className),
    ghosts: doc.querySelectorAll('.sched-ghost').length,
    bands: Array.from(doc.querySelectorAll('.sched-band')).map((b) => b.textContent.trim()),
    descriptions: doc.querySelectorAll('#guide-program-rows .guide-program-desc').length,
    fchips: Array.from(doc.querySelectorAll('#guide-fchips .fb-chip')).map((c) => c.textContent.replace(/\s+/g, ' ').trim()),
    searchall: doc.getElementById('guide-searchall').hidden ? '' : doc.getElementById('guide-searchall').textContent.trim(),
    counts: (doc.getElementById('sched-counts') || {}).textContent || '',
    summary: (doc.getElementById('sched-summary') || {}).textContent || '',
    empty: doc.getElementById('sched-empty').hidden ? '' : doc.getElementById('sched-empty').textContent,
    noid: doc.getElementById('sched-noid').hidden ? '' : doc.getElementById('sched-noid').textContent,
    fold: (doc.querySelector('.sched-fold') || {}).textContent || '',
    legend: Array.from(doc.querySelectorAll('#sched-legend .guide-legend-item')).map((l) => l.textContent.trim()),
    rowh: doc.documentElement.style.getPropertyValue('--guide-rowh'),
    cell_tip: (doc.querySelector('#guide-program-rows .guide-row:nth-child(2) .guide-program') || { dataset: {} }).dataset.tip || '',
  };
}

const click = (sel) => doc.querySelector(sel).dispatchEvent(new window.MouseEvent('click', { bubbles: true }));

const more = () => {
  const b = doc.getElementById('sched-more');
  return b.hidden ? '' : b.textContent.trim();
};

(async () => {
  for (let i = 0; i < 5; i += 1) await tick();
  const out = { errors, phone: PHONE };
  out.boot = snapshot();
  if (MANY === 'many') {
    out.more = more();
    click('#sched-more');
    out.opened = { rows: doc.querySelectorAll('#guide-program-rows .guide-row').length, counts: snapshot().counts, more: more() };
    click('#sched-more');
    out.closed = { rows: doc.querySelectorAll('#guide-program-rows .guide-row').length, more: more() };
    console.log(JSON.stringify(out));
    process.exit(0);
  }

  // The card's Channels and Schedule are Filter's (mockup 105, dev/changelog/2118).
  const bar = window.guideFilterBar();
  out.filter_dims = window.eval('filterDimensions()').map((d) => d.label);
  const filter = (pairs) => { bar.clear(); bar.setFrom(pairs); bar.apply(); };
  filter([['gchan', 'rec']]);
  out.rec = snapshot();
  filter([['gsched', 'same']]);
  out.same = snapshot();
  filter([['gsched', 'different']]);
  out.different = snapshot();
  filter([['gsched', 'same', 'not']]);
  out.not_same = snapshot();
  filter([['gsched', 'same'], ['gsched', 'different']]);
  out.both = snapshot();
  filter([]);
  out.cleared = snapshot();

  // The guide's search box: words narrow the cells, and the line offers the whole guide.
  const box = doc.getElementById('guide-search');
  box.value = 'zzzz-no-such-program';
  box.dispatchEvent(new window.Event('input', { bubbles: true }));
  await new Promise((r) => setTimeout(r, 260));
  out.searched = snapshot();
  box.value = '';
  box.dispatchEvent(new window.Event('input', { bubbles: true }));
  await new Promise((r) => setTimeout(r, 260));

  // The fold is a Layout checkbox: guide.js's own popover wiring saves and re-renders it.
  const fold = doc.querySelector('#guide-layout-pop [data-layout="fold_same"]');
  fold.checked = true;
  fold.dispatchEvent(new window.Event('change', { bubbles: true }));
  out.folded = snapshot();
  out.fold_saved = requests.filter((r) => r.method === 'POST').map((r) => r.url);
  fold.checked = false;
  fold.dispatchEvent(new window.Event('change', { bubbles: true }));

  // A schedule cell in the channel column opens its details.
  click('#guide-channel-col .guide-channel-row[data-sched="s1"]');
  const modal = doc.querySelector('.guide-sheet .modal-body');
  out.details = modal ? modal.textContent.replace(/\s+/g, ' ').trim() : null;
  out.epg_requests = requests.filter((r) => r.url.includes('/api/guide/epg')).map((r) => r.url);
  console.log(JSON.stringify(out));
  process.exit(0);
})();
