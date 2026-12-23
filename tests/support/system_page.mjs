/* Drives the System page's number row and its Readiness tab count in jsdom, against a page the
   real app rendered, and prints what it observed as JSON. Called by
   tests/test_system_page_conformance.py, which owns every assertion - this file only reports.

   The page's own <script> blocks are stripped and the shipped files evaluated in their place:
   util.js, nav-alerts.js (the one writer of the box's numbers) and base.html's applyReadiness
   block lifted out of the rendered HTML (the one writer of the Readiness counts). fetch never
   answers, so every payload is one this file hands in.

   argv: <repo root> <rendered page html path>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, PAGE_PATH] = process.argv;
const rendered = fs.readFileSync(PAGE_PATH, 'utf8');
const js = (f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8');

function block(anchor) {
  const at = rendered.indexOf(anchor);
  if (at < 0) throw new Error(`no ${anchor} in the rendered page`);
  const open = rendered.lastIndexOf('<script>', at);
  const end = rendered.indexOf('</script>', at);
  return rendered.slice(open + '<script>'.length, end);
}

// A disk's level is the server's judgment (routes/system.py::disk_level(), dev/changelog/2257),
// sent beside its numbers; these stand in for it at the default 80 / 90.
const LEVEL = (used) => (used >= 90 ? 'bad' : used >= 80 ? 'warn' : 'ok');
const STATS = (cpu, mem, used, second) => ({
  cpu_percent: cpu,
  memory: { percent: mem, used_gb: 6.5, total_gb: 16 },
  disk_dvr: { path: '/dvr', free_gb: 1200, percent_used: used, level: LEVEL(used) },
  same_drive: !second,
  disk_complete: second ? { path: '/mnt/archive', free_gb: 300, percent_used: 91, level: LEVEL(91) } : null,
  disk_limits_text: 'Amber at 80% used, red at 90%.',
});

async function main() {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

  const html = rendered.replace(/<script\b[\s\S]*?<\/script>/g, '');
  const dom = new JSDOM(html, { runScripts: 'dangerously', pretendToBeVisual: true,
    url: 'http://localhost:5000/maintenance', virtualConsole: vc });
  const w = dom.window;
  const d = w.document;
  w.fetch = () => new Promise(() => {});
  w.setInterval = () => 0;
  w.matchMedia = w.matchMedia || ((q) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} }));

  w.eval(js('util.js'));
  w.eval(js('nav-alerts.js'));
  w.eval(block('function applyReadiness'));

  const tiles = () => Object.fromEntries([...d.querySelectorAll('[data-sysnums] [data-sysnum]')].map((t) => [t.dataset.sysnum, {
    k: t.querySelector('.m-k').textContent, v: t.querySelector('.m-v').textContent,
    s: t.querySelector('.m-s').textContent, tip: t.getAttribute('data-tip') || '',
    warn: t.classList.contains('warn'), bad: t.classList.contains('bad'), hidden: t.hidden,
  }]));
  const tabCounts = () => [...d.querySelectorAll('.tabs .tab .count')].map((c) => ({
    cls: c.className, text: c.textContent, shown: c.style.display !== 'none', tip: c.getAttribute('data-tip') || '',
  }));
  const out = {};

  out.firstPaint = tiles();
  w.__applyStats(STATS(12, 41, 62, false));
  out.calm = tiles();
  w.__applyStats(STATS(75, 88, 85, true));
  out.busy = tiles();
  w.__applyStats(STATS(30, 41, 62, false));
  out.secondDiskGone = tiles();
  // Nothing measurable (no psutil) and the recordings folder unreadable: every tile says so.
  w.__applyStats({ cpu_percent: null, memory: null, disk_dvr: null, same_drive: true, disk_complete: null,
    disk_dvr_unread: '/dvr', disk_complete_unread: null });
  out.unreadable = tiles();
  // The move destination unreadable: the server cannot tell its drive, so it sends no second
  // disk and same_drive; only disk_complete_unread says there is one.
  w.__applyStats({ ...STATS(20, 41, 62, false), disk_complete_unread: '/mnt/archive' });
  out.secondUnreadable = tiles();

  // A disk tile opens Maintenance's Storage card; CPU does not navigate. jsdom fires
  // DOMContentLoaded, where the row's clicks are bound, a tick after it is built.
  for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
  const went = [];
  w.followHref = (e, url) => { went.push(url); };
  const clickTile = (key) => d.querySelector(`[data-sysnum="${key}"] .m-v`).dispatchEvent(
    new w.MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }));
  clickTile('disk');
  clickTile('cpu');
  out.tileClicks = went;

  out.countsFirstPaint = tabCounts();
  w.__applyReadiness({ blocked: 2, degraded: 1, blocked_labels: ['Record a program'], degraded_labels: ['Search'] });
  out.countsSet = tabCounts();
  w.__applyReadiness({ blocked: 0, degraded: 0 });
  out.countsCleared = tabCounts();

  out.errors = errors;
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
