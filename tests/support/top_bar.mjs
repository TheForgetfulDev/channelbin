/* Drives the shell's top bar in jsdom against a page the real app rendered, and prints what it
   observed as JSON. Called by tests/test_top_bar_js.py, which owns every assertion - this file
   only reports.

   The page's own <script> blocks are stripped and the shipped files evaluated in their place:
   util.js, nav-alerts.js (the bell, the chips and their lists, wide mode, More), and three of
   base.html's inline blocks lifted out of the rendered HTML - the folded sidebar's, the folds'
   and the nav-status poller's - because the rail tips, the folds' copies and the More sheet's
   counts all read what those write. fetch is stubbed before util.js wraps it; the poll's own
   request never answers, so every payload here is one this file hands in.

   jsdom computes no layout, so where a list sits under its chip, and the phone's sheet, are
   browser work.

   argv: <repo root> <rendered page html path>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, PAGE_PATH] = process.argv;
const rendered = fs.readFileSync(PAGE_PATH, 'utf8');
const js = (f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8');

// The inline <script> holding `anchor` in the rendered page, whole.
function block(anchor) {
  const at = rendered.indexOf(anchor);
  if (at < 0) throw new Error(`no ${anchor} in the rendered page`);
  const open = rendered.lastIndexOf('<script>', at);
  const end = rendered.indexOf('</script>', at);
  if (open < 0 || end < 0) throw new Error(`could not bound the script around ${anchor}`);
  return rendered.slice(open + '<script>'.length, end);
}

const ALERTS = {
  count: 4, error_count: 1, warn_count: 2,
  items: [
    { id: 9, severity: 'ERROR', severity_word: 'Error', severity_cls: 'b-fail', title: 'Move failed: <img src=x onerror="window.__xss=1">', created_age: '2h ago',
      link: '/accounts/2', link_label: 'Account', details: '/alerts?open=9#alert-9' },
    { id: 4, severity: 'WARN', severity_word: 'Warning', severity_cls: 'b-warn', title: 'EPG fetch failed', created_age: '1d ago',
      link: '/alerts?open=4#alert-4', link_label: 'Alerts', details: '/alerts?open=4#alert-4' },
    { id: 5, severity: 'WARN', severity_word: 'Warning', severity_cls: 'b-warn', title: 'Disk filling', created_age: '3d ago', link: '/maintenance', link_label: 'Maintenance',
      details: '/alerts?open=5#alert-5' },
    { id: 6, severity: 'INFO', severity_word: 'Info', severity_cls: 'b-running', title: 'Stream URLs built', created_age: '4d ago', link: '/alerts?open=6#alert-6', link_label: 'Alerts',
      details: '/alerts?open=6#alert-6' },
  ],
};
const REC = (n, sched) => ({
  state: n ? 'active' : (sched ? 'dim' : 'hidden'),
  active: Array.from({ length: n }, (_, i) => ({ id: 10 + i, name: `Game ${i} <b>`, channel: 'NBC', href: `/recordings/${10 + i}`,
    status: 'IN_PROGRESS', ends_at: '9:30 PM', ends_in: 'in 40m' })),
  scheduled_count: sched, next_scheduled: null,
  scheduled: Array.from({ length: Math.min(sched, 4) }, (_, i) => ({ id: 20 + i, name: `Show ${i}`, channel: 'FS1',
    href: `/recordings/${20 + i}`, status: 'SCHEDULED', starts_at: 'Fri 8:00 PM', starts_in: 'in 2d' })),
});
const BG = (tasks, queued) => ({
  state: tasks ? 'active' : 'dim',
  tasks: Array.from({ length: tasks }, (_, i) => ({ kind: 'x', label: `Health check "NBC" ${i}`, detail: 'Testing 4 of 12', href: '/channel-groups/3' })),
  queued: Array.from({ length: queued }, (_, i) => ({ label: `Health check: FS1 ${i}`, detail: 'Starts when the tester is free.', href: '/channel-groups/7' })),
  next_scheduled: { label: 'Daily sync', href: '/jobs', time_et: 'x', relative: 'in 20m' },
});
const STATS = (cpu) => ({ cpu_percent: cpu, memory: { percent: 41, used_gb: 6.5, total_gb: 16 },
  disk_dvr: { path: '/dvr', free_gb: 1200, used_gb: 2000, total_gb: 3200, percent_used: 62 }, same_drive: true, disk_complete: null });

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 5; i++) await tick(); };

async function main() {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

  const html = rendered.replace(/<script\b[\s\S]*?<\/script>/g, '');
  const dom = new JSDOM(html, { runScripts: 'dangerously', pretendToBeVisual: true,
    url: 'http://localhost:5000/', virtualConsole: vc });
  const w = dom.window;
  const d = w.document;

  const calls = [];
  let fetchOk = true;
  // What /api/iptv-output/watching answers: the server draws the rows.
  let watching = { success: true, count: 0, html: '' };
  w.fetch = (url, opts = {}) => {
    const u = String(url);
    if (u.includes('/api/nav-status')) return new Promise(() => {});
    calls.push({ url: u, method: (opts.method || 'GET').toUpperCase(), body: opts.body || null });
    const ok = fetchOk;
    const body = u.includes('/api/iptv-output/watching') ? watching : { success: true };
    return Promise.resolve({ ok, status: ok ? 200 : 500, statusText: ok ? 'OK' : 'Server Error',
      json: async () => (ok ? body : { error: 'boom' }) });
  };
  w.setInterval = () => 0;
  w.matchMedia = w.matchMedia || ((q) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} }));

  w.eval(js('util.js'));
  w.eval(js('nav-alerts.js'));
  w.eval(block('const applyRailTips'));
  w.eval(block('const applyNavFolds'));
  w.eval(block("function applyReadiness"));
  let refreshes = 0;
  w.fetchNavStatus = () => { refreshes++; };

  const shown = (el) => el.style.display !== 'none';
  const click = (el, detail = 1) => {
    const ev = new w.MouseEvent('click', { bubbles: true, cancelable: true, detail });
    el.dispatchEvent(ev);
    return ev.defaultPrevented;
  };
  const panel = d.querySelector('.pop-panel');
  const pop = () => ({
    open: !panel.hidden, cls: panel.className,
    // A row's own link, never one in its menu (the bell's Show details, dev/changelog/2135).
    rows: [...panel.querySelectorAll('.pop-rows a')].filter((a) => !a.closest('.menu'))
      .map((a) => ({ href: a.getAttribute('href'), text: a.textContent.replace(/\s+/g, ' ').trim() })),
    menuLinks: [...panel.querySelectorAll('.pop-rows .menu a')].map((a) => [a.textContent.trim(), a.getAttribute('href')]),
    bands: [...panel.querySelectorAll('.pop-band')].map((b) => b.textContent.replace(/\s+/g, ' ').trim()),
    xs: [...panel.querySelectorAll('[data-read]')].map((b) => b.dataset.read),
    foot: [...panel.querySelectorAll('.pop-foot a')].map((a) => a.getAttribute('href')),
    readAll: !!panel.querySelector('.pop-read-all'),
    queuedChips: panel.querySelectorAll('.pop-rows .badge').length ? [...panel.querySelectorAll('.pop-rows .badge')].map((b) => b.textContent) : [],
    imgs: panel.querySelectorAll('img').length,
    stats: [...panel.querySelectorAll('.pop-stat')].map((r) => r.textContent.replace(/\s+/g, ' ').trim()),
  });
  const deskChip = (k) => d.querySelector(`.topbar [data-pop="${k}"]`);
  const chips = (sel) => [...d.querySelectorAll(sel)].map((el) => ({
    shown: shown(el), n: (el.querySelector('.chip-n') || {}).textContent,
    word: (el.querySelector('.chip-w') || {}).textContent, cls: el.className,
  }));
  const bells = () => [...d.querySelectorAll('.bell')].map((b) => {
    const n = b.querySelector('.bell-n');
    return { shown: shown(n), text: n.textContent, cls: n.className, label: b.getAttribute('aria-label') };
  });
  const out = {};

  // ---------- The bell ----------
  w.__applyAlerts(JSON.parse(JSON.stringify(ALERTS)));
  out.bellCounts = bells();
  w.__applyAlerts({ count: 2, error_count: 0, warn_count: 2, items: ALERTS.items.slice(1, 3) });
  out.bellWarnOnly = bells();
  w.__applyAlerts({ count: 1, error_count: 0, warn_count: 0, items: [ALERTS.items[3]] });
  out.bellNone = bells();

  w.__applyAlerts(JSON.parse(JSON.stringify(ALERTS)));
  const prevented = click(deskChip('bell'));
  out.bellOpen = { prevented, pop: pop(), chipOn: deskChip('bell').classList.contains('on'),
    expanded: deskChip('bell').getAttribute('aria-expanded'), xss: !!w.__xss };

  // A poll with the same payload keeps the very nodes; a changed one redraws.
  const firstRow = panel.querySelector('.pop-rows a');
  w.__applyAlerts(JSON.parse(JSON.stringify(ALERTS)));
  out.samePollKeepsRows = panel.querySelector('.pop-rows a') === firstRow;
  w.__applyAlerts({ ...JSON.parse(JSON.stringify(ALERTS)), items: ALERTS.items.slice(1) });
  out.changedPollRedraws = { same: panel.querySelector('.pop-rows a') === firstRow, rows: pop().rows.length };

  // A counts-only call (the Alerts page) moves the number and keeps the list.
  w.__applyAlerts({ count: 1, error_count: 1, warn_count: 0 });
  out.countsOnly = { bells: bells(), rows: pop().rows.length, xs: pop().xs.length,
    waiting: panel.textContent.includes('Reading your alerts'), nothingToRead: panel.textContent.includes('Nothing to read') };

  // The X marks one read: off the list at once, POSTed, then a refresh.
  w.__applyAlerts(JSON.parse(JSON.stringify(ALERTS)));
  calls.length = 0; refreshes = 0;
  click(panel.querySelector('[data-read="4"]'));
  const goneAtOnce = !pop().xs.includes('4');
  await settle();
  out.markRead = { goneAtOnce, calls: calls.map((c) => [c.method, c.url]), refreshes, stillOpen: !panel.hidden };

  fetchOk = false; calls.length = 0; refreshes = 0;
  click(panel.querySelector('[data-read="5"]'));
  await settle();
  out.markReadFailed = { toast: d.body.textContent.includes('Could not mark that alert read: boom'), refreshes };
  fetchOk = true;

  calls.length = 0;
  click(panel.querySelector('.pop-read-all'));
  await settle();
  out.readAll = { calls: calls.map((c) => [c.method, c.url]), closed: panel.hidden };

  // Open, then closed by: the same chip again, Escape (focus back on the chip), a click outside.
  w.__applyAlerts(JSON.parse(JSON.stringify(ALERTS)));
  click(deskChip('bell'));
  click(deskChip('bell'));
  out.secondClickCloses = { closed: panel.hidden, on: deskChip('bell').classList.contains('on') };
  click(deskChip('bell'));
  d.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  out.escapeCloses = { closed: panel.hidden, focused: d.activeElement === deskChip('bell') };
  click(deskChip('bell'));
  click(d.querySelector('main'));
  out.outsideCloses = panel.hidden;
  // Opened from the keyboard, the list's first link takes focus.
  click(deskChip('bell'), 0);
  out.keyboardFocus = d.activeElement === panel.querySelector('a, button');
  click(d.querySelector('main'));

  // ---------- Recordings ----------
  w.__applyIndicators({ recording: REC(0, 3), background: BG(0, 0) });
  out.recOnlyScheduled = { rec: chips('.chip-rec'), job: chips('.chip-job') };
  w.__applyIndicators({ recording: REC(2, 6), background: BG(0, 0) });
  out.recActive = chips('.chip-rec');
  click(deskChip('rec'));
  out.recOpen = pop();
  w.__applyIndicators({ recording: REC(0, 6), background: BG(0, 0) });
  out.recEndedClosesList = panel.hidden;

  // ---------- Jobs ----------
  w.__applyIndicators({ recording: REC(0, 0), background: BG(1, 2) });
  out.jobs = chips('.chip-job');
  click(deskChip('jobs'));
  out.jobsOpen = pop();
  click(d.querySelector('main'));
  w.__applyIndicators({ recording: REC(0, 0), background: BG(1, 0) });
  out.oneJob = chips('.chip-job');

  // ---------- The IPTV output ----------
  const watchRow = (name, channel) => `<div class="pop-row"><span class="pop-tx"><span class="pop-t"><a href="/channels/1">${name}</a></span>`
    + `<span class="pop-d"><a class="name-link" href="/channels/2">${channel}</a><a class="ch-pill acct-pill" href="/accounts/3">Acct</a></span></span></div>`;
  const watchCalls = () => calls.filter((c) => c.url.includes('/api/iptv-output/watching')).length;
  w.__applyWatching(0, '');
  out.watchNone = chips('.chip-watch');
  w.__applyWatching(1, 'sig-a');
  out.watchOne = chips('.chip-watch');
  w.__applyWatching(3, 'sig-b');
  out.watchThree = chips('.chip-watch');
  out.watchNoReadBeforeOpen = watchCalls();
  watching = { success: true, count: 2, html: watchRow('NFL 10', 'Fox 6') + watchRow('ESPN', 'ESPN HD') };
  calls.length = 0;
  click(deskChip('watch'));
  out.watchReading = { open: !panel.hidden, reading: panel.textContent.includes('Reading who is watching'), calls: watchCalls() };
  await settle();
  out.watchOpen = { ...pop(), head: panel.querySelector('.pop-head').textContent.replace(/\s+/g, ' ').trim(),
    footText: panel.querySelector('.pop-foot span').textContent };
  // A poll with the same plays inside the minute asks nothing; changed plays read the list again.
  calls.length = 0;
  w.__applyWatching(3, 'sig-b');
  await settle();
  out.watchSamePoll = watchCalls();
  watching = { success: true, count: 1, html: watchRow('NFL 10', 'Fox 9') };
  w.__applyWatching(1, 'sig-c');
  await settle();
  out.watchChangedPoll = { calls: watchCalls(), rows: pop().rows.map((r) => r.href) };
  // Closed and opened again on the same plays inside the minute: the last read, no new one.
  click(d.querySelector('main'));
  calls.length = 0;
  click(deskChip('watch'));
  out.watchReopen = { calls: watchCalls(), rows: pop().rows.length };
  // A read again while it is open that fails drops the old rows rather than leave them as now.
  fetchOk = false;
  w.__applyWatching(2, 'sig-e');
  await settle();
  out.watchFailedOpen = { error: panel.textContent.includes('Could not read who is watching: boom'),
    rows: pop().rows.length, head: panel.querySelector('.pop-head').textContent.replace(/\s+/g, ' ').trim() };
  fetchOk = true;
  // A read that fails says so in the list.
  click(d.querySelector('main'));
  fetchOk = false;
  w.__applyWatching(1, 'sig-d');
  click(deskChip('watch'));
  await settle();
  out.watchFailed = panel.textContent.includes('Could not read who is watching: boom');
  fetchOk = true;
  // The output turned off, or the last play ended: the chip goes and its list with it.
  w.__applyWatching(0, '');
  out.watchEnded = { closed: panel.hidden, chips: chips('.chip-watch') };

  // ---------- The box's numbers ----------
  w.__applyStats(STATS(88));
  out.statsBad = chips('.chip-stats').map((c) => ({ ...c, cpu: d.querySelector('.topbar .chip-stats [data-ss="cpu"]').textContent }));
  w.__applyStats(STATS(75));
  out.statsWarn = chips('.chip-stats');
  click(deskChip('stats'));
  out.statsOpen = pop();
  click(d.querySelector('main'));
  out.phoneHasNoStats = d.querySelectorAll('.topnav .chip-stats').length;

  // ---------- Wide mode ----------
  calls.length = 0;
  const wide = d.querySelector('[data-wide]');
  click(wide);
  await settle();
  out.wideOn = { html: d.documentElement.classList.contains('wide'), pressed: wide.getAttribute('aria-pressed'),
    calls: calls.map((c) => [c.method, c.url, c.body]) };
  click(wide);
  await settle();
  out.wideOff = { html: d.documentElement.classList.contains('wide'), pressed: wide.getAttribute('aria-pressed') };

  // ---------- The sidebar: Readiness's counts, the folds, the folded sidebar's tips ----------
  w.__applyReadiness({ blocked: 2, degraded: 1, blocked_labels: ['Record a program'], degraded_labels: ['Search'] });
  const sys = d.querySelector('.sidebar .nav-sec[data-fold="system"]');
  out.foldedSystemCarriesCounts = [...sys.querySelectorAll('.nav-sum .nav-count')].map((c) => c.textContent);
  click(sys.querySelector('.nav-fold'));
  out.openedSystem = { folded: sys.classList.contains('is-folded'), expanded: sys.querySelector('.nav-fold').getAttribute('aria-expanded'),
    sum: sys.querySelectorAll('.nav-sum .nav-count').length, calls: calls.length };
  d.body.classList.add('nav-min');
  w.__applyRailTips();
  out.railTip = d.querySelector('.sidebar .nav-link[href="/readiness"]').getAttribute('data-tip');
  out.railTipSide = d.querySelector('.sidebar .nav-link[href="/readiness"]').getAttribute('data-tip-side');
  d.body.classList.remove('nav-min');
  w.__applyRailTips();
  out.railTipSideUnfolded = d.querySelector('.sidebar .nav-link[href="/readiness"]').getAttribute('data-tip-side');

  // ---------- More ----------
  const sheetCount = () => d.querySelectorAll('.modal .more-sheet, .modal-panel.more-sheet').length;
  out.moreAbsentUntilOpened = sheetCount();
  click(d.querySelector('.tab-more'));
  const sheet = d.querySelector('.modal-panel.more-sheet');
  out.moreOpen = {
    count: sheetCount(),
    links: sheet ? [...sheet.querySelectorAll('a.nav-link')].map((a) => a.getAttribute('href')) : [],
    readyBad: sheet ? (() => { const c = sheet.querySelector('.nav-count-ready-bad'); return { text: c.textContent, shown: shown(c) }; })() : null,
    folds: sheet ? sheet.querySelectorAll('.nav-fold').length : -1,
  };
  d.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  out.moreEscape = { count: sheetCount() };

  out.errors = errors;
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
