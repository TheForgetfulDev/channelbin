/* The top bar (design/standard.md §4.16, §5.2, §5.3; dev/changelog/1964): the bell, the
   recordings, jobs, IPTV output and box chips with the list each opens in place, wide mode,
   and the phone's More sheet. Loaded by base.html on every page.

   Four updaters, one per kind of fact, each fed by /api/nav-status:
     window.__applyAlerts(alerts)        the bell's count and list (app/routes/alerts.py::
                                         _unread_alert_summary). The Alerts page calls it
                                         with just the counts, so they move on a click.
     window.__applyIndicators(activity)  the recordings and jobs chips and their lists.
     window.__applyWatching(n, signature) the IPTV output chip. Its list alone is not in the
                                         payload: it is asked for while it is open (below).
     window.__applyStats(stats)          the box chip, its list and the System page's numbers.
   Each chip exists twice (the desktop top bar and the phone's), so every write selects by
   class and reaches both. The open list is the one .pop-panel, rebuilt from the last payload
   whenever a poll changes what it would show, and never otherwise: its rows are links, and
   rewriting them under the pointer would lose the click.

   A chip opens its list and never navigates (dev/changelog/949): a tap is all a phone has,
   so a chip that navigated could never be read there. The rows and the foot are the links. */
(() => {
  'use strict';

  const panel = document.querySelector('.pop-panel');
  const scrim = document.querySelector('.pop-scrim');
  let alerts = null;
  let activity = null;
  let stats = null;
  // The IPTV output's plays: `count` and `sig` from every poll, `rows` (server-drawn) and `n`
  // from the last read of /api/iptv-output/watching, at `readSig` and `readAt`.
  const watch = { count: 0, sig: '', rows: null, n: 0, readSig: null, readAt: 0, loading: false, failed: '' };
  let openKind = null;
  let openChip = null;
  let shownHtml = null;

  const setShown = (el, on) => { el.style.display = on ? '' : 'none'; };
  const refresh = () => { if (window.fetchNavStatus) window.fetchNavStatus(); };

  // ---------- The lists ----------
  const chip = (label, cls) => `<span class="badge ${cls || 'b-sched'}">${escHtml(label)}</span>`;
  const band = (label, n) => `<div class="pop-band"><span>${escHtml(label)}</span><span class="cnt">${n}</span></div>`;
  const more = (href, label) => `<a class="pop-more" href="${escHtml(href)}">${escHtml(label)} ${icon('forward')}</a>`;

  function shell({ tile, tone, title, n, right = '', rows, foot }) {
    return `<div class="pop-head">${iconTile(tile, tone)}<h2>${escHtml(title)}${n != null ? ` <span class="cnt">${n}</span>` : ''}</h2>${right}</div>`
      + `<div class="pop-rows">${rows}</div><div class="pop-foot">${foot}</div>`;
  }

  function bellHtml() {
    if (!alerts) return null;
    if (alerts.items === null) {
      return shell({ tile: 'nav-alerts', tone: 'amber', title: 'Alerts', n: null,
        rows: '<div class="pop-none">Reading your alerts...</div>', foot: more('/alerts', 'All alerts') });
    }
    const items = alerts.items || [];
    const needs = (alerts.error_count || 0) + (alerts.warn_count || 0);
    const info = Math.max(0, (alerts.count || 0) - needs);
    const rows = items.length ? items.map((a) => {
      // The row opens what the alert is about (dev/changelog/2135: no "Lineup ->" words under
      // it). Its menu hides alerts like it or opens it on the Alerts page with its details
      // open; the X marks it read: out of the bell and the count, kept on the Alerts page. It is
      // not Dismiss, which the server refuses for a problem still happening.
      return `<div class="pop-row"><a class="pop-main" href="${escHtml(a.link)}">`
        + `<span class="pop-t">${escHtml(a.title)}</span>`
        + `<span class="pop-d">${chip(a.severity_word || a.severity, a.severity_cls)} <span>${escHtml(a.created_age || '')}</span></span></a>`
        + '<span class="bell-acts"><span class="menu-wrap row-menu">'
        + `<button type="button" class="btn btn-icon" data-menu aria-label="More for: ${escHtml(a.title)}">${icon('more')}</button>`
        + `<div class="menu"><button type="button" class="menu-item" data-hide="${a.id}">Hide alerts like this...</button>`
        + `<a href="${escHtml(a.details)}">Show details</a></div></span>`
        + `<button type="button" class="btn btn-icon pop-x" data-read="${a.id}" aria-label="Mark read: ${escHtml(a.title)}"`
        + ` data-tip="Mark read.&#10;Takes it out of the bell and the count. It stays on the Alerts page.">${icon('close')}</button></span></div>`;
    }).join('') : `<div class="empty-state pop-empty"><b>Nothing to read</b><span>No unread alerts.</span></div>`;
    return shell({
      tile: 'nav-alerts', tone: 'amber', title: 'Alerts', n: needs || null,
      right: items.length ? '<button type="button" class="btn btn-sm pop-read-all">Mark all read</button>' : '',
      rows,
      foot: `<span>${needs} need you · ${info} for your information</span>${more('/alerts', 'All alerts')}`,
    });
  }

  function recHtml() {
    const r = activity && activity.recording;
    if (!r || !(r.active || []).length) return null;
    const row = (x, verb, at, rel) => `<a class="pop-row pop-main" href="${escHtml(x.href)}">`
      + `<span class="pop-t">${escHtml(x.name)}</span>`
      + `<span class="pop-d"><span class="ellipsis">${x.channel ? logoTile(x.logo, x.initials, 'xs') : ''}${escHtml(x.channel || '')}</span><span class="nowrap">${x.channel ? ' · ' : ''}${verb} ${escHtml(at)} (${escHtml(rel)})</span></span>`
      + `<span class="pop-st">${chip(recStatusLabel(x.status), recStatusClass(x.status))}</span></a>`;
    const sched = r.scheduled || [];
    return shell({
      tile: 'record', tone: 'red', title: 'Recordings', n: null,
      rows: band('Recording now', r.active.length)
        + r.active.map((x) => row(x, 'ends', x.ends_at, x.ends_in)).join('')
        + band('Scheduled', r.scheduled_count || 0)
        + (sched.length ? sched.map((x) => row(x, 'starts', x.starts_at, x.starts_in)).join('')
          : '<div class="pop-none">Nothing is scheduled.</div>'),
      foot: `<span>${r.active.length} recording now · ${r.scheduled_count || 0} scheduled</span>${more('/recordings', 'Recordings')}`,
    });
  }

  // The IPTV output's plays (dev/changelog/2019): the chip counts the plays Watching now lists,
  // from the poll; the list is Watching now's own rows, drawn by the server, and asked for only
  // while it is open, since building them reads the catalog and the listings.
  function watchHtml() {
    if (!watch.count) return null;
    let rows;
    let n = watch.n;
    if (watch.rows === null) {
      n = watch.count;
      rows = watch.failed ? `<div class="pop-none">Could not read who is watching: ${escHtml(watch.failed)}</div>`
        : '<div class="pop-none">Reading who is watching...</div>';
    } else if (!watch.n) {
      rows = '<div class="empty-state pop-empty"><b>Nobody is watching</b><span>The play just ended.</span></div>';
    } else {
      rows = watch.rows;
    }
    return shell({
      tile: 'nav-iptv-output', tone: 'blue', title: 'Watching now', n,
      rows, foot: `<span>${counted(n, 'play')} through ChannelBin</span>${more('/iptv-output', 'IPTV Output')}`,
    });
  }

  // A read is stale when the plays changed since, or a minute has passed (how long each has
  // played moves on).
  const watchStale = () => watch.readSig !== watch.sig || Date.now() - watch.readAt > 60000;

  function loadWatching() {
    if (watch.loading) return;
    watch.loading = true;
    const sig = watch.sig;
    jsonFetch('/api/iptv-output/watching')
      .then((d) => {
        watch.rows = d.html || '';
        watch.n = d.count || 0;
        watch.failed = '';
        watch.readSig = sig;
        watch.readAt = Date.now();
      })
      .catch((err) => {
        // The rows of the read before are not shown on: they may name a play that ended.
        watch.rows = null;
        watch.failed = err.message || 'no answer';
      })
      .finally(() => { watch.loading = false; if (openKind === 'watch') render(); });
  }

  // Only running and queued work: a job scheduled for later is on the Jobs page (dev/changelog/1964).
  function jobsHtml() {
    const b = activity && activity.background;
    const running = (b && b.tasks) || [];
    const queued = (b && b.queued) || [];
    if (!running.length && !queued.length) return null;
    const row = (t, waiting) => `<a class="pop-row pop-main pop-lead" href="${escHtml(t.href || '/jobs')}">`
      + `${iconTile(waiting ? 'nav-jobs' : 'active', waiting ? 'violet' : 'blue')}`
      + `<span class="pop-tx"><span class="pop-t">${escHtml(t.label)}</span>`
      + `<span class="pop-d">${waiting ? `${chip('Queued')} ` : ''}<span>${escHtml(t.detail || '')}</span></span></span></a>`;
    return shell({
      tile: 'nav-jobs', tone: 'violet', title: 'Background jobs', n: running.length + queued.length,
      rows: running.map((t) => row(t, false)).join('') + queued.map((t) => row(t, true)).join(''),
      foot: `<span>Running and queued. Scheduled for later: on Jobs</span>${more('/jobs', 'Jobs')}`,
    });
  }

  // The disk API sends binary GB; util.js fmtBytes is the one formatter, so this reads the
  // same as Home's Disk free tile (dev/docs/BUGS.md 2026-10-26 09:35:02 AM).
  const fmtGb = (gb) => (gb === null || gb === undefined ? '-' : fmtBytes(gb * 1073741824));
  // Each reading turns amber, then red, at the thresholds the old sidebar readout used.
  const tone = (pct, warnAt, badAt) => (pct >= badAt ? 'v-bad' : pct >= warnAt ? 'v-warn' : '');
  // A disk is judged by the server against the one pair a person sets in Settings
  // (routes/system.py::disk_limits(), dev/changelog/2257), never by numbers kept here.
  const diskTone = (disk) => ({ warn: 'v-warn', bad: 'v-bad' })[disk.level] || '';

  function statsHtml() {
    if (!stats) return null;
    const d = stats;
    const rows = [];
    const line = (name, value, detail, cls) => rows.push(`<div class="pop-row pop-stat"><span class="pop-tx"><span class="pop-t">${escHtml(name)}</span>`
      + `<span class="pop-d">${escHtml(detail)}</span></span><b class="num ${cls}">${escHtml(value)}</b></div>`);
    if (d.cpu_percent !== null && d.cpu_percent !== undefined) {
      line('CPU', `${d.cpu_percent.toFixed(0)}%`, 'Amber at 70%, red at 85%', tone(d.cpu_percent, 70, 85));
    }
    if (d.memory) {
      line('Memory', `${d.memory.percent.toFixed(0)}%`, `${d.memory.used_gb} GB of ${d.memory.total_gb} GB`,
        tone(d.memory.percent, 70, 85));
    }
    if (d.disk_dvr) {
      line(d.same_drive ? 'Disk' : d.disk_dvr.path, `${fmtGb(d.disk_dvr.free_gb)} free`,
        `${d.disk_dvr.percent_used}% used`, diskTone(d.disk_dvr));
    }
    if (d.disk_complete) {
      line(d.disk_complete.path, `${fmtGb(d.disk_complete.free_gb)} free`,
        `${d.disk_complete.percent_used}% used`, diskTone(d.disk_complete));
    }
    const ver = document.querySelector('.side-ver');
    if (ver) line('Version', ver.textContent.trim(), 'This copy of ChannelBin', '');
    return shell({
      tile: 'stats', tone: 'teal', title: 'This box', n: null, rows: rows.join(''),
      foot: '<span>Read every few seconds while a page is open</span>',
    });
  }

  const BUILD = { bell: bellHtml, rec: recHtml, jobs: jobsHtml, stats: statsHtml, watch: watchHtml };

  // ---------- Opening and closing ----------
  function place() {
    if (!openChip) return;
    // A phone shows the list as a sheet from the bottom (style.css); a desktop under its chip,
    // its right edge at the chip's and never past the window's.
    if (isPhone()) { panel.style.top = ''; panel.style.right = ''; return; }
    const r = openChip.getBoundingClientRect();
    panel.style.top = `${Math.round(r.bottom + 8)}px`;
    panel.style.right = `${Math.max(8, Math.round(window.innerWidth - r.right))}px`;
  }

  function render() {
    if (!openKind) return;
    const html = BUILD[openKind]();
    if (!html) { close(); return; }
    // A row's menu open in the list is never swapped out from under the person; the next
    // poll after it closes brings the list up to date.
    if (html !== shownHtml && !panel.querySelector('.menu.open')) {
      panel.innerHTML = html;
      shownHtml = html;
    }
  }

  function close() {
    if (!openKind) return;
    document.querySelectorAll(`[data-pop="${openKind}"]`).forEach((c) => {
      c.classList.remove('on');
      c.setAttribute('aria-expanded', 'false');
    });
    panel.hidden = true;
    if (scrim) scrim.hidden = true;
    panel.innerHTML = '';
    panel.className = 'pop-panel';
    openKind = null;
    openChip = null;
    shownHtml = null;
  }

  function open(kind, chipEl, byKeyboard) {
    close();
    // A stale list is never shown as if it were now: it waits for its read.
    if (kind === 'watch' && watchStale()) {
      watch.rows = null;
      watch.failed = '';
      loadWatching();
    }
    const html = BUILD[kind] && BUILD[kind]();
    if (!html) return;
    openKind = kind;
    openChip = chipEl;
    panel.className = `pop-panel pop-${kind}`;
    panel.setAttribute('aria-label', chipEl.getAttribute('aria-label') || kind);
    panel.innerHTML = html;
    shownHtml = html;
    panel.hidden = false;
    if (scrim) scrim.hidden = false;
    chipEl.classList.add('on');
    chipEl.setAttribute('aria-expanded', 'true');
    place();
    // The list sits apart from its chip in the document, so a keyboard user is handed its
    // first link rather than left to Tab past it.
    if (byKeyboard) {
      const first = panel.querySelector('a, button');
      if (first) first.focus();
    }
  }

  if (panel) {
    document.addEventListener('click', (e) => {
      const chipEl = e.target.closest('[data-pop]');
      if (chipEl) {
        const kind = chipEl.dataset.pop;
        if (openKind === kind && openChip === chipEl) close();
        else open(kind, chipEl, e.detail === 0);
        return;
      }
      if (!panel.contains(e.target)) { close(); return; }
      const x = e.target.closest('[data-read]');
      if (x) { e.preventDefault(); markRead(Number(x.dataset.read)); return; }
      const h = e.target.closest('[data-hide]');
      if (h) { e.preventDefault(); hideLike(Number(h.dataset.hide)); return; }
      // A row's menu opens inside the list; util.js's own listener does the opening.
      if (e.target.closest('[data-menu]')) return;
      if (e.target.closest('.pop-read-all')) { markAllRead(); return; }
      // A row or the foot's link navigates; the list goes with the page.
    });
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || !openKind) return;
      const chipEl = openChip;
      close();
      if (chipEl) chipEl.focus();
    });
    window.addEventListener('resize', () => { if (openKind) place(); });
  }

  // ---------- The bell ----------
  // Off the list at once; the refresh that follows the POST brings the counts in line, or
  // puts the row back if the POST failed.
  function markRead(id) {
    if (alerts && alerts.items) {
      alerts = { ...alerts, items: alerts.items.filter((a) => a.id !== id) };
      render();
    }
    jsonFetch(`/api/alerts/${id}/read`, { method: 'POST' })
      .catch((err) => showToast(`Could not mark that alert read: ${err.message}`, { type: 'error' }))
      .finally(refresh);
  }

  // Hide alerts like this (util.js::openHideAlerts): the list closes first, since the dialog
  // takes the screen; the count and the list move on the next read.
  function hideLike(id) {
    const a = ((alerts && alerts.items) || []).find((x) => x.id === id);
    close();
    if (!a) return;
    openHideAlerts({ id: a.id, title: a.title, kind: a.type_label }, refresh);
  }

  function markAllRead() {
    jsonFetch('/api/alerts/read_all', { method: 'POST' })
      .then(() => { close(); showToast('Every alert is marked read. They stay on the Alerts page.'); })
      .catch((err) => showToast(`Could not mark the alerts read: ${err.message}`, { type: 'error' }))
      .finally(refresh);
  }

  // The bell's number counts errors and warnings, red while any is an error; INFO is never
  // counted (dev/changelog/923). Hidden at zero.
  function applyBellCount(d) {
    const red = d.error_count || 0;
    const warn = d.warn_count || 0;
    const n = red + warn;
    document.querySelectorAll('.bell').forEach((bell) => {
      const badge = bell.querySelector('.bell-n');
      badge.textContent = n;
      badge.className = `bell-n ${red ? 'bell-bad' : 'bell-warn'}`;
      setShown(badge, n > 0);
      bell.setAttribute('aria-label', n ? `Alerts: ${counted(red, 'error')}, ${counted(warn, 'warning')} unread` : 'Alerts');
    });
  }

  window.__applyAlerts = (d) => {
    if (!d) return;
    applyBellCount(d);
    // A counts-only payload (the boot block at first paint, the Alerts page after a click)
    // moves the number and drops the list, which it cannot vouch for: the bell then says it
    // is waiting for the list until the next poll brings one, never "nothing to read" beside
    // a count.
    alerts = 'items' in d ? d : { ...d, items: null };
    if (openKind === 'bell') render();
  };

  // ---------- The recordings, jobs and IPTV output chips ----------
  // Shown while something is recording, running or waiting, or someone watches; hidden
  // otherwise. The server's 'dim' state (something scheduled, nothing running) is hidden here
  // on purpose: the chips are for what is happening now (dev/changelog/1964).
  function applyChip(sel, count, word, words = `${word}s`) {
    document.querySelectorAll(sel).forEach((el) => {
      el.querySelector('.chip-n').textContent = count;
      el.querySelector('.chip-w').textContent = ` ${count === 1 ? word : words}`;
      setShown(el, count > 0);
    });
  }

  window.__applyIndicators = (d) => {
    if (!d) return;
    activity = d;
    const rec = d.recording || {};
    const bg = d.background || {};
    applyChip('.chip-rec', (rec.active || []).length, 'recording');
    applyChip('.chip-job', (bg.tasks || []).length + (bg.queued || []).length, 'job');
    if (openKind === 'rec' || openKind === 'jobs') render();
  };

  // Every play through ChannelBin, its waiting screen and card included; 0 while the output is
  // off. Never a play sent straight to the provider, which ChannelBin cannot see end.
  window.__applyWatching = (count, sig) => {
    watch.count = count || 0;
    watch.sig = sig || '';
    applyChip('.chip-watch', watch.count, 'watching', 'watching');
    if (openKind !== 'watch') return;
    if (watch.count && watchStale()) loadWatching();
    render();
  };

  // The System page's number row (templates/_system_tabs.html), from the same reading as the
  // chip, so a phone has the numbers its top bar does not show (design/standard.md §5.3).
  // The line under a number stays short enough for a phone's tile; a disk's path, when there
  // are two, is its label, and its tooltip names it too. Every reading is drawn each time,
  // a missing one as a dash that says why, never left showing the last numbers.
  const sysRow = () => document.querySelector('[data-sysnums]');
  function sysNum(key, value, sub, cls, label = null, tip = null) {
    const tile = sysRow().querySelector(`[data-sysnum="${key}"]`);
    if (!tile) return;
    tile.querySelector('.m-v').textContent = value;
    tile.querySelector('.m-s').textContent = sub;
    if (label !== null) tile.querySelector('.m-k').textContent = label;
    if (tip !== null) tile.setAttribute('data-tip', tip);
    tile.classList.toggle('warn', cls === 'v-warn');
    tile.classList.toggle('bad', cls === 'v-bad');
  }
  const LIMITS = 'Amber at 70%, red at 85%.';
  function sysDisk(key, what, disk, unread, label, limits) {
    if (disk) {
      sysNum(key, fmtGb(disk.free_gb), `${disk.percent_used}% used`, diskTone(disk), label,
        `${what}: ${disk.path}\n${fmtGb(disk.free_gb)} free, ${disk.percent_used}% used.${limits ? `\n${limits}` : ''}`);
    } else {
      sysNum(key, '-', 'Could not read', 'v-bad', label,
        `${what}${unread ? `: ${unread}` : ''}\nThe folder could not be read: a mount that has gone away, or no permission. Maintenance's Storage card says more.`);
    }
  }
  function applySysNums(d) {
    if (!sysRow()) return;
    const cpu = d.cpu_percent !== null && d.cpu_percent !== undefined;
    sysNum('cpu', cpu ? `${d.cpu_percent.toFixed(0)}%` : '-', cpu ? 'Right now' : 'Not measured',
      cpu ? tone(d.cpu_percent, 70, 85) : '', null,
      cpu ? `Read every few seconds.\n${LIMITS}` : 'This box cannot be measured: the psutil package is missing.');
    sysNum('memory', d.memory ? `${d.memory.percent.toFixed(0)}%` : '-',
      d.memory ? `${d.memory.used_gb} of ${d.memory.total_gb} GB` : 'Not measured',
      d.memory ? tone(d.memory.percent, 70, 85) : '', null,
      d.memory ? `${d.memory.used_gb} GB of ${d.memory.total_gb} GB in use, read every few seconds.\n${LIMITS}`
        : 'This box cannot be measured: the psutil package is missing.');
    // Two folders on two drives each get a tile named by its path; one drive is "Disk free".
    const two = !!(d.disk_complete || d.disk_complete_unread);
    sysDisk('disk', 'Where recordings are written', d.disk_dvr, d.disk_dvr_unread,
      two && d.disk_dvr ? d.disk_dvr.path : (two ? d.disk_dvr_unread || 'Disk free' : 'Disk free'),
      d.disk_limits_text);
    const second = sysRow().querySelector('[data-sysnum="disk2"]');
    if (second) second.hidden = !two;
    if (two) {
      sysDisk('disk2', 'Where finished recordings are moved to', d.disk_complete, d.disk_complete_unread,
        d.disk_complete ? d.disk_complete.path : d.disk_complete_unread, d.disk_limits_text);
    }
  }
  // A disk tile opens Maintenance's Storage card; CPU and memory have no page about them.
  const bindSysRow = () => bindNavClicks(sysRow(), (e) => {
    const tile = e.target.closest('.mtile[data-href]');
    return tile ? tile.dataset.href : null;
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bindSysRow);
  else bindSysRow();

  // ---------- The box's numbers ----------
  window.__applyStats = (d) => {
    if (!d) return;
    stats = d;
    applySysNums(d);
    if (d.cpu_percent !== null && d.cpu_percent !== undefined) {
      const cls = tone(d.cpu_percent, 70, 85);
      document.querySelectorAll('.chip-stats').forEach((el) => {
        el.querySelector('[data-ss="cpu"]').textContent = d.cpu_percent.toFixed(0);
        el.classList.toggle('v-warn', cls === 'v-warn');
        el.classList.toggle('v-bad', cls === 'v-bad');
      });
    }
    if (openKind === 'stats') render();
  };

  // ---------- Wide mode ----------
  // One switch for the whole app, kept for the person (design/standard.md §3.5). The class
  // is server-rendered on <html> from the wide_mode pref, so the first paint has it.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-wide]');
    if (!btn) return;
    const on = !document.documentElement.classList.contains('wide');
    document.documentElement.classList.toggle('wide', on);
    document.querySelectorAll('[data-wide]').forEach((b) => {
      b.classList.toggle('on', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
      b.setAttribute('data-tip', on
        ? 'Wide mode is on.\nEvery page fills the screen. Click to stop at 1680 wide again.'
        : 'Wide mode.\nEvery page fills the screen instead of stopping at 1680 wide. Kept for you.');
    });
    jsonFetch('/api/user-prefs/wide_mode', { method: 'POST', body: JSON.stringify({ value: on }) })
      .catch((err) => showToast(`Could not keep wide mode: ${err.message}`, { type: 'error' }));
  });

  // ---------- More, on a phone ----------
  // Built fresh from base.html's <template> each time it opens, so no second copy of the
  // menu sits in the document. The sidebar holds the live counts (the appliers write only
  // it); each count in the sheet takes its sidebar twin's number, tip and visibility, and Get
  // started its link's. The foot goes under the sheet's scrolling body, so it is on screen
  // however long the list is (design/standard.md §4.36).
  const moreTpl = document.getElementById('more-nav');
  let moreSheet = null;
  function mirrorCounts(root) {
    root.querySelectorAll('.nav-count, .nav-gs').forEach((el) => {
      const kind = el.classList.contains('nav-gs') ? 'nav-gs'
        : [...el.classList].find((c) => c.startsWith('nav-count-'));
      const twin = kind && document.querySelector(`.sidebar .${kind}`);
      if (!twin) return;
      if (!el.classList.contains('nav-gs')) {
        el.textContent = twin.textContent;
        if (twin.hasAttribute('data-tip')) el.setAttribute('data-tip', twin.getAttribute('data-tip'));
      }
      el.style.display = twin.style.display;
    });
  }
  // A count of four or more figures reaches the icon from its corner on a narrow tile, so that
  // tile's picture and name sit lower.
  function roomForLongCounts(root) {
    root.querySelectorAll('.more-grid .nav-count').forEach((el) => {
      if (el.style.display !== 'none' && el.textContent.trim().length > 3) el.closest('.nav-link').classList.add('count-long');
    });
  }
  const TILE_MIN = 52;   // a tile's smallest height, the CSS's own fallback
  const TOP_GAP = 8;     // what the sheet leaves of the screen above it
  // Says when the list goes on under the foot. A few pixels of the body's own padding hide
  // nothing, and the button would cover a tile for them.
  function cueMore() {
    const panelEl = moreSheet.querySelector('.more-sheet');
    const body = panelEl.querySelector('.modal-body');
    panelEl.classList.toggle('more-below', body.scrollHeight - body.scrollTop - body.clientHeight > 12);
  }
  // Tiles grow into whatever screen the sheet leaves unused, each taking an equal share, never
  // past its own width. Held sideways they are one line each and do not grow: the stylesheet
  // sets their height there and never reads --tile-h.
  function sizeTiles() {
    const panelEl = moreSheet.querySelector('.more-sheet');
    panelEl.style.removeProperty('--tile-h');
    if (!panelEl.offsetHeight) return;
    const grids = [...panelEl.querySelectorAll('.more-grid')];
    const tile = grids[0] && grids[0].querySelector('.nav-link');
    if (!tile || !tile.offsetWidth) return;
    const cols = getComputedStyle(grids[0]).gridTemplateColumns.split(' ').length;
    const rows = grids.reduce((n, g) => n
      + Math.ceil([...g.children].filter((c) => c.style.display !== 'none').length / cols), 0);
    const spare = window.innerHeight - TOP_GAP - panelEl.offsetHeight;
    if (spare <= 0 || !rows) return;
    panelEl.style.setProperty('--tile-h', `${Math.min(tile.offsetWidth, TILE_MIN + Math.floor(spare / rows))}px`);
  }
  function fitMore() {
    if (!moreSheet) return;
    sizeTiles();
    cueMore();
  }
  function openMore() {
    if (!moreTpl || moreSheet) return;
    close();
    const body = moreTpl.content.cloneNode(true);
    mirrorCounts(body);
    roomForLongCounts(body);
    body.querySelectorAll('.more-grid .nav-t').forEach((t) => t.style.setProperty('--n', longestWord(t.textContent)));
    const foot = body.querySelector('.more-foot');
    foot.insertAdjacentHTML('afterbegin',
      `<button type="button" class="btn btn-sm more-hint">${icon('more-below')}<span>More below</span></button>`);
    moreSheet = buildModal({ title: 'More', body, panelClass: 'more-sheet', onClose: () => { moreSheet = null; } });
    const panelEl = moreSheet.querySelector('.more-sheet');
    const scroller = panelEl.querySelector('.modal-body');
    panelEl.appendChild(foot);
    foot.querySelector('.more-hint').addEventListener('click', () => {
      scroller.scrollTo({ top: scroller.scrollHeight, behavior: 'smooth' });
    });
    scroller.addEventListener('scroll', () => { if (moreSheet) cueMore(); });
    fitMore();
  }
  document.addEventListener('click', (e) => {
    if (e.target.closest('.tab-more')) openMore();
  });
  window.addEventListener('resize', fitMore);
  // Widening past the phone breakpoint leaves no tab bar to close it from.
  MOBILE_MQ.addEventListener('change', (e) => {
    if (!e.matches && moreSheet) moreSheet.closeModal();
  });
})();
