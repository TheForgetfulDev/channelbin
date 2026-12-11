/* Home (design/standard.md, mockup 92, built by dev/changelog/1992).

   WHAT THIS FILE DOES NOT DO: compose the page. templates/dashboard.html is the one composer
   of every region. This file owns the timeline (which has no server-rendered counterpart,
   because every bar is positioned in pixels against a scale only the client knows the viewport
   for), the SSE cell patches inside the recording rows, the running health check's 3s poll,
   and the swaps that keep each region current; Customize this page is util.js's
   initSectionLayout, which MOVES and HIDES the server's cards rather than rebuilding them.

   escHtml/fmtDur/fmtBytes/connectSSE/buildModal/jsonFetch and the time-axis scale constants
   all come from util.js, loaded in base.html <head>. */

'use strict';

const DASH = '-';

function setEl(id, val) {
  const el = document.getElementById(id);
  if (el) el.textContent = val;
}


// ── SSE: recording cells ─────────────────────────────────────────────────────
// setEl on a missing id is a no-op, so a status whose line does not show a given number
// simply skips it.

function setBar(rid, pct) {
  const bar = document.querySelector(`#card-${rid} .row-progress > i`);
  if (bar) bar.style.width = `${Math.max(0, Math.min(100, pct)).toFixed(1)}%`;
}

function handleSnapshot(rid, d) {
  setEl(`elapsed-${rid}`,   fmtDur(d.elapsed_seconds));
  if (d.remaining_seconds != null) setEl(`remaining-${rid}`, `in ${fmtDur(d.remaining_seconds)}`);
  setEl(`bytes-${rid}`,     fmtBytes(d.total_bytes));

  // Stalls have no place of their own on a row, so their warning rides on the byte count
  // they explain - the same rule the server-rendered markup follows. Re-applied here because
  // a live row can cross the threshold without the page reloading.
  const bytesCell = document.getElementById(`bytes-cell-${rid}`);
  if (bytesCell && d.stall_count != null) bytesCell.classList.toggle('text-warning', d.stall_count > 5);

  if (d.elapsed_seconds != null && d.remaining_seconds != null) {
    const total = d.elapsed_seconds + d.remaining_seconds;
    setBar(rid, total > 0 ? (d.elapsed_seconds / total) * 100 : 0);
  }
}

function handleConversionProgress(rid, d) {
  if (d.out_size != null) setEl(`conv-bytes-${rid}`, fmtBytes(d.out_size));
  setEl(`conv-pct-${rid}`, d.pct != null ? `${Math.round(d.pct)}%` : DASH);
  // A parked row renders no conv-eta element at all - the template says what it waits on
  // instead, because an ETA measured before the encoder was stopped is a clock that has
  // stopped (dev/changelog/1053). setEl no-ops on the missing id, which is the point: the
  // absence is the guard, so there is no flag here to get wrong.
  setEl(`conv-eta-${rid}`, d.eta_seconds != null ? `~${fmtDur(d.eta_seconds)} left` : 'estimating...');
  if (d.pct != null) setBar(rid, d.pct);
}

function handleEvent(rid, eventType, d) {
  if (d && d.stall_count !== undefined) {
    const cell = document.getElementById(`bytes-cell-${rid}`);
    if (cell) cell.classList.toggle('text-warning', d.stall_count > 5);
  }
}

// The status (and parked flag) each row last asked the server to re-render for. A row whose
// badge SSE has moved but whose swapped-in copy still shows the old status - the frame was
// published before its commit landed - would otherwise ask again on every repeated frame,
// once a second for as long as the two disagree. One ask per change; the nav poll's
// recording signature is what catches the server up after that.
const _askedFor = new Map();

// Keyed on the `status` a frame carries, never on its event name: every lifecycle publish
// in app/ sends one, and a hand-kept list of names drifted until it matched three events
// nothing sent and missed six that moved a row (dev/changelog/1023). A frame without a
// known status - most of them - says nothing about the badge and leaves it alone.
//
// Acts only on a CHANGE from what the row shows: CONVERSION_PROGRESS and STATS_SNAPSHOT
// repeat the current status every tick. A change relabels the badge at once and asks for
// the recording regions to be re-rendered, which is how a row moves between bands and its
// server-rendered line catches up with the new phase (dev/changelog/1143).
// The word comes from util.js's recStatusLabel - the server's own table (app/fmt_utils.py).
// A status the table does not name is not a status this page can relabel, so the frame is
// left alone rather than badged from its raw enum.
function handleStatus(rid, d) {
  const label = recStatusLabel(d.status);
  if (label === null) return;
  const row = document.getElementById(`card-${rid}`);
  if (!row) return;
  const wasWaiting = row.dataset.waiting === '1';
  // Only the yield/resume frames carry `waiting`. Any other frame keeps the parked flag
  // within one status and drops it across a status change, as the server's stamp does.
  let waiting;
  if (typeof d.waiting === 'boolean') waiting = d.waiting;
  else waiting = d.status === row.dataset.status ? wasWaiting : false;
  if (d.status === row.dataset.status && waiting === wasWaiting) return;

  row.dataset.status = d.status;
  row.dataset.waiting = waiting ? '1' : '';
  const badge = document.getElementById(`badge-${rid}`);
  if (badge) {
    badge.className = `badge ${recStatusClass(d.status) || 'b-abort'}`;
    const parked = recWaitingLabel();
    badge.textContent = (waiting && parked) ? parked : label;
  }
  if (d.status === statusVocab('REC_STATUS').COMPLETED) setBar(rid, 100);
  const ask = `${d.status}|${waiting ? 1 : 0}`;
  if (_askedFor.get(rid) === ask) return;
  _askedFor.set(rid, ask);
  requestRefresh('recordings');
}

function connect() {
  const statusEl = document.getElementById('sse-status');
  const setStatus = (cls, html, tip) => {
    if (!statusEl) return;
    statusEl.className = `badge tip-plain ${cls}`;
    statusEl.innerHTML = html;
    statusEl.setAttribute('data-tip', tip);
  };
  connectSSE('/api/stream', {
    onOpen() {
      setStatus('b-done', '<span class="pulse"></span>Live',
        'This page updates itself as things happen.');
    },
    onMessage(e) {
      let msg;
      try { msg = JSON.parse(e.data); } catch (err) { return; }
      const rid = msg.recording_id;
      const evt = msg.event;
      const d   = msg.data || {};

      if (!document.getElementById(`card-${rid}`)) return;

      if (evt === 'STATS_SNAPSHOT') {
        handleSnapshot(rid, d);
      } else if (evt === 'CONVERSION_PROGRESS') {
        handleConversionProgress(rid, d);
      } else {
        handleEvent(rid, evt, d);
      }

      handleStatus(rid, d);
    },
    onError() {
      setStatus('b-warn', 'Reconnecting',
        'The live updates stopped.\nNumbers on this page may be out of date until they come back.');
    },
  });
}

/* ── The Health check card (polling, not SSE - channel_tester has no pub/sub) ──

   TWO WRITERS, ON TWO SCALES, AND THEY DO NOT OVERLAP. The 3s poll below writes CELLS
   INSIDE the running check's row by id and nothing else. The card itself - whether it holds a
   row at all - is written only by the health region's swap (refreshRegions), the same way the
   template owns a recording row while SSE patches its cells.

   The widget is startable more than once because the card it lives in is swapped out from
   under it: every start after the first has to find either its own live poll (and leave it
   alone) or a fresh row (and adopt it). Both timers are stoppable for the same reason - a poll
   left running against a row that has been replaced is the second writer the rule above
   exists to prevent, and it would keep asking the server forever. */

let _hcRunStartedAt = null;
let _hcPolling = false;
let _hcElapsedTimer = null;

function stopHealthCheckWidget() {
  _hcPolling = false;
  if (_hcElapsedTimer !== null) { clearInterval(_hcElapsedTimer); _hcElapsedTimer = null; }
  _hcRunStartedAt = null;
}

function pollHealthCheck() {
  // Checked before the request and again after it: a swap can land during the round trip,
  // and a chain that outlives its own row must not schedule another turn.
  if (!_hcPolling || !document.getElementById('hc-card')) { stopHealthCheckWidget(); return; }
  fetch('/api/channel-tests/active-run')
    .then(r => r.json())
    .then(data => {
      if (!_hcPolling || !document.getElementById('hc-card')) { stopHealthCheckWidget(); return; }
      if (!data || data.active === false) {
        // The run is over. The chip says so at once - the poll learns it first, ~15s before
        // the nav-status hook could - and then the card is swapped for its server render,
        // which says what runs next (dev/changelog/1082).
        const badge = document.getElementById('hc-status-badge');
        if (badge) { badge.textContent = 'Finished'; badge.className = 'badge b-done'; }
        stopHealthCheckWidget();
        requestRefresh('health');
        return;
      }

      // A DIFFERENT run than the one this row was drawn for: the previous one finished and
      // another started inside a single turn of this poll, so the nav hook saw a health check
      // both times and had nothing to react to (dev/changelog/1082). The live chain keeps
      // running and adopts the swapped-in row by id.
      if (_hcRunStartedAt && data.run_started_at !== _hcRunStartedAt) requestRefresh('health');

      setEl('hc-progress-text', `${data.completed_channels} of ${data.total_channels} channels`);
      const bar = document.getElementById('hc-bar');
      if (bar) {
        const pct = data.total_channels > 0
          ? Math.min(100, (data.completed_channels / data.total_channels) * 100) : 0;
        bar.style.width = `${pct.toFixed(1)}%`;
      }
      const results = document.getElementById('hc-results');
      if (results) {
        results.textContent = `${data.pass_count} work · ${counted(data.warn_count, 'warning')} · ${data.fail_count} failed`;
        results.classList.toggle('text-warning', data.fail_count > 0);
      }
      // A magnitude, not a countdown - the server re-estimates about once per channel, so
      // this holds still between samples while the elapsed ticker keeps moving. Blank until
      // a channel has finished, because until then nothing has been measured.
      setEl('hc-eta', data.eta_seconds != null ? `~${fmtDur(data.eta_seconds, false)} left` : '');
      _hcRunStartedAt = data.run_started_at;

      setTimeout(pollHealthCheck, 3000);
    })
    .catch(() => setTimeout(pollHealthCheck, 5000));
}

function startHealthCheckWidget() {
  if (!document.getElementById('hc-card')) { stopHealthCheckWidget(); return; }
  // Already polling: the row was swapped for another (a second run started, or the card
  // simply re-rendered), and the live chain adopts it by id on its next turn. Starting a
  // second one here is how the row ends up with two writers.
  if (_hcPolling) return;

  _hcElapsedTimer = setInterval(() => {
    if (!_hcRunStartedAt) return;
    const elapsed = (Date.now() - new Date(_hcRunStartedAt + 'Z').getTime()) / 1000;
    setEl('hc-elapsed', fmtDur(elapsed));
  }, 1000);

  _hcPolling = true;
  pollHealthCheck();
}

/* ═══════════════════════════════════════════════════════════════════════════
   THE TIMELINE  (DESIGN.md 16.3 / 16.4)

   A horizontal SCROLLER, not a window fitted to the viewport. Rounds 1-8 of the
   design fitted it, and paid the trade in reach: at six hours neither nightly
   maintenance job, nor the 3:30am config backup, nor tomorrow morning's recording
   was on the axis at all. Pick a scale, pick a window, and the width falls out.
   ═══════════════════════════════════════════════════════════════════════════ */

const MIN = 60000;
const HOUR = 60 * MIN;

// Two hours back and twelve forward, the SAME window at both breakpoints. Back: far
// enough that a capture which finished recently and is still converting is ON the
// axis rather than missing from it - that row is on this page, so an axis that
// cannot show it is lying by omission. Forward: far enough that every recurring job
// the app schedules lands on it. The two surfaces differ only in how much is on
// screen at once, which is the thing that actually differs between a phone and a
// monitor (16.3).
const TL_BACK_HOURS = 2;
const TL_FWD_HOURS = 12;

// A job is drawn as a LENGTH when its estimated runtime is wide enough to read and
// as a POINT when it is not - never inflated to a legible bar that lies about its
// duration. In pixels rather than percent because with a scroller the window's width
// is no longer what decides legibility; the scale is.
const JOB_BAR_MIN_PX = 14;

const TL = {
  data: null, start: 0, end: 0, width: 0, pxPerMin: 0,
  // Scroll position is state held OUTSIDE the DOM, so every rebuild of the region
  // has to restore it (16.3, and the frontend rule that a rebuild re-applies every
  // piece of active state). null means "not scrolled yet" - the first render lands
  // on NOW rather than at the start of the window, because an axis that opens two
  // hours in the past is an axis whose first screen is already spent.
  scrollLeft: null,
  // The clock the axis is drawn against, as two readings taken at the same instant:
  // the server's `now` from the page blob, and what this browser's clock said when the
  // blob was read. advanceNow() adds the ELAPSED browser time to the server's reading
  // rather than taking Date.now() outright, because every other time on this axis - a
  // bar's start and end, a job's next run - is the server's. A machine whose clock is
  // ten minutes out would otherwise slide the whole drawing ten minutes sideways at the
  // first tick and keep it there, and the row counters beside it are server-timed too.
  serverNow: 0, readAt: 0,
};

// isPhone() is util.js's - the one breakpoint.
const tlPx = t => (t - TL.start) / MIN * TL.pxPerMin;
// Through util.js, so the timeline reads the configured display timezone and clock format.
// This used to be a bare toLocaleTimeString([], ...) with neither, which rendered the
// BROWSER's timezone - five hours off from the guide-derived widgets on this same page for
// anyone whose machine disagreed with the setting (dev/docs/BUGS.md 2026-08-14).
const fmtClock = ms => fmtTimeTz(new Date(ms));

function fmtUntil(ms) {
  const d = ms - Date.now();
  if (d <= 0) return 'now';
  return `in ${fmtDur(d / 1000, false)}`;
}

// A recording is drawn where it was RECORDED, not where it is converting: that is the
// slot it occupied on the schedule.
const recWindow = r => [r.start, r.end];
// A job's window is its start plus its ESTIMATED runtime, so a job with no history
// has a zero-length one. Never widened to a minimum here - the minimum is a drawing
// concern and belongs in jobMark(), not in the arithmetic that decides whether this
// job actually collides with a recording.
const jobWindow = j => [j.start, j.start + (j.est_seconds || 0) * 1000];

/* Why a job is worth flagging, as prose, or null.

   16.4: the timeline exists to surface a decision the app already makes in the dark.
   The scheduler defers a scheduled account sync or health check when a recording is
   capturing at fire time, or when one starts within the job's lead time - and the user
   learns this afterwards, if at all. `job.guard` is that rule as _build_job_list() reads
   it from config (routes/jobs.py::_recording_guard): which kind of job it is, whether the
   capturing guard applies, and the lead time in minutes (0 = off). The wording mirrors
   accounts.py's sync_conflicts, which already names the conflict AND its consequence.

   "Deferred", not "skipped": since dev/changelog/941 the occurrence is not dropped - the
   scheduler queues one retry at the first gap long enough to finish the job in, which
   appears on this same timeline as its own retry mark. A tooltip that still threatened
   a skip would describe a behavior the backend no longer has. */
function jobClash(job, recs) {
  const g = job.guard;
  // Only a job that has not fired yet. Both guards are evaluated by the scheduler AT
  // FIRE TIME, so a run already under way cannot be deferred by them - saying otherwise
  // would put a warning on the axis that the code behind it would never produce.
  if (!g || job.start <= TL.data.now) return null;
  const [js] = jobWindow(job);
  const REC = statusVocab('REC_STATUS');
  const retry = `It retries at the first gap long enough to finish in.`;
  for (const r of recs) {
    const [rs, re] = recWindow(r);
    // A recording booked across the job's start is capturing by the time the job fires,
    // even though it is still SCHEDULED now - that is the guard's most common case, not
    // an edge of it.
    if (g.active && (r.status === REC.IN_PROGRESS || r.status === REC.SCHEDULED)
        && js >= rs && js < re) {
      return `Will be deferred: "${r.name}" ${r.status === REC.IN_PROGRESS ? 'is' : 'will be'} `
           + `recording then, and running this ${g.what} alongside it would count against `
           + `the connection limit. ${retry}`;
    }
    // Measured from the recording's START, not from its estimated finish, because
    // that is what the scheduler compares against.
    if (g.within_minutes > 0 && r.status === REC.SCHEDULED && rs >= js
        && rs - js <= g.within_minutes * MIN) {
      // Each kind's own reason, as its guard words it: sync_conflicts for a sync,
      // imminent_recording_conflict for a health check.
      const why = g.what === 'sync' ? `a sync that late risks the recording's first segment`
        : `a ${g.what} then may compete with it for the connection limit`;
      return `Will be deferred: "${r.name}" starts within ${g.within_minutes} `
           + `minutes of it, and ${why}. ${retry}`;
    }
  }
  return null;
}

// Every status the timeline can be handed, named explicitly. A trailing `: 'converting'`
// used to absorb whatever was left, so PAUSED and RETRYING drew as blue conversion bars
// the moment they reached this lane (dev/changelog/663). An unmapped status falls to
// `unknown`, which is visibly not any real state rather than impersonating one.
const TL_BAR_CLASS = {
  IN_PROGRESS: 'live',
  PAUSED: 'stalled',
  RETRYING: 'stalled',
  CONCATENATING: 'converting',
  ANALYZING: 'converting',
  CONVERTING: 'converting',
  SCHEDULED: 'scheduled',
  // Finished rows reach the axis's back half so a recording that just ended is not simply
  // gone (dev/changelog/1270). A finished row that had trouble adds `trouble` (tlBar).
  COMPLETED: 'done',
  FAILED: 'failed',
  ABORTED: 'done',
};

function tlBar(r, now) {
  const [s, e] = recWindow(r);
  const l = Math.max(0, tlPx(s));
  const rt = Math.min(TL.width, tlPx(e));
  const cls = (TL_BAR_CLASS[r.status] || 'unknown') + (r.trouble ? ' trouble' : '');
  // The fill is the captured share of THIS bar, so it is a percentage of the bar's own
  // visible width, not of the window.
  let fill = '';
  if (r.status === statusVocab('REC_STATUS').IN_PROGRESS && e > s && rt > l) {
    const done = (now - s) / (e - s) * 100;
    const visible = (rt - l) / (tlPx(e) - tlPx(s));
    fill = `<span class="tl-fill" style="width:${Math.max(0, Math.min(100, done / visible)).toFixed(2)}%"></span>`;
  }
  const clip = (tlPx(s) < 0 ? ' clip-l' : '') + (tlPx(e) > TL.width ? ' clip-r' : '');
  const tip = `${r.name}\n${r.channel || ''}\n${fmtClock(s)} - ${fmtClock(e)}${r.note ? `\n${r.note}` : ''}`;
  return `<div class="tl-bar ${cls}${clip}" style="left:${l.toFixed(1)}px;width:${(rt - l).toFixed(1)}px"
    data-id="${r.id}" data-tip="${escHtml(tip)}" data-sheet="rec">${fill}
    <span class="tl-name">${escHtml(r.name)}</span>
    <span class="tl-ch">${escHtml(r.channel || '')}</span></div>`;
}

// The server's sentence (routes/jobs.py, the one /jobs shows), so the two pages word an
// estimate - or its absence - identically. None for a job with no history tracked at all.
const jobDurationLine = j => j.duration_line || null;

function jobMark(j, clash) {
  const [s, e] = jobWindow(j);
  const l = tlPx(s);
  const w = Math.min(TL.width, tlPx(e)) - Math.max(0, l);
  const bar = w >= JOB_BAR_MIN_PX;
  const cls = ['tl-job', bar ? 'bar' : '', clash ? 'clash' : '', !j.est_seconds ? 'unknown' : '']
    .filter(Boolean).join(' ');
  const pos = bar
    ? `left:${Math.max(0, l).toFixed(1)}px;width:${w.toFixed(1)}px`
    : `left:${Math.max(0, Math.min(TL.width, l)).toFixed(1)}px`;
  // The first mark is the job's next run; a later occurrence inside the window says so,
  // since the same job is on the rail more than once (dev/changelog/1354).
  const when = j.occurrence ? 'Runs again' : 'Next run';
  const tip = [j.name, `${when} ${fmtClock(s)} (${fmtUntil(s)})`, jobDurationLine(j), clash]
    .filter(Boolean).join('\n');
  return `<span class="${cls}" style="${pos}" data-job="${escHtml(j.id)}"
    data-tip="${escHtml(tip)}" data-sheet="job"><i></i></span>`;
}

// A job is the app's own work, which an install with nothing recorded still has - the count
// line read as something the user had set up (dev/changelog/1292).
const TL_COUNT_TIP = 'A job is ChannelBin\'s own scheduled work: account syncs, backups, '
  + 'health checks and cleanup. They run whether or not anything is being recorded.\n'
  + 'Jobs lists every one and when it runs next.';

function renderTimeline() {
  const host = document.getElementById('tl');
  if (!host || !TL.data) return;

  const now = TL.data.now;
  TL.pxPerMin = isPhone() ? PX_PER_MIN_MOBILE : PX_PER_MIN_DESKTOP;
  TL.start = now - TL_BACK_HOURS * HOUR;
  // The server's reach, since it listed each job's occurrences for exactly that window.
  TL.end = now + (TL.data.horizon_hours || TL_FWD_HOURS) * HOUR;
  TL.width = Math.round((TL.end - TL.start) / MIN * TL.pxPerMin);

  // The timeline reads its data DIRECTLY, never through the section-visibility set:
  // hiding the Upcoming rows must not empty the axis (16.6).
  const recs = TL.data.recordings;
  const inWin = recs.filter(r => { const [s, e] = recWindow(r); return e > TL.start && s < TL.end; });
  const jobsIn = TL.data.jobs.filter(j => {
    const [s, e] = jobWindow(j);
    return e >= TL.start && s <= TL.end;
  });
  // Split by side, so the count line can say "later" rather than an "outside it" that left a
  // reader asking where (dev/changelog/1292).
  const later = recs.filter(r => recWindow(r)[0] >= TL.end).length
    + TL.data.jobs.filter(j => jobWindow(j)[0] > TL.end).length;
  const earlier = (recs.length - inWin.length) + (TL.data.jobs.length - jobsIn.length) - later;

  // Greedy lane packing. Two recordings that overlap in time land in different lanes,
  // which is the whole point - an overlap is a real thing to see.
  const lanes = [];
  inWin.slice().sort((a, b) => a.start - b.start).forEach(r => {
    const [s, e] = recWindow(r);
    let lane = lanes.find(L => L.every(o => { const [os, oe] = recWindow(o); return oe <= s || os >= e; }));
    if (!lane) { lane = []; lanes.push(lane); }
    lane.push(r);
  });

  // One label per hour, all of them. A label centred within half its own width of an
  // end of the track would hang off it and be unreachable at either extreme of the
  // scroll, so those anchor to the edge instead - placement, not suppression.
  const ticks = [];
  const grid = [];
  const first = new Date(TL.start);
  first.setMinutes(0, 0, 0);
  for (let t = first.getTime() + HOUR; t < TL.end; t += HOUR) {
    const px = tlPx(t);
    grid.push(`<i style="left:${px.toFixed(1)}px"></i>`);
    const anchor = px < 30 ? ' first' : px > TL.width - 30 ? ' last' : '';
    ticks.push(`<span class="tl-tick${anchor}" style="left:${px.toFixed(1)}px">${escHtml(fmtClock(t))}</span>`);
  }

  const clashes = jobsIn.map(j => jobClash(j, inWin));
  const nClash = clashes.filter(Boolean).length;
  const laneHtml = lanes.map(L => `<div class="tl-lane">${L.map(r => tlBar(r, now)).join('')}</div>`).join('')
    || '<div class="tl-lane"></div>';
  // One rail, not lanes: jobs are points at this scale, so packing them into lanes
  // would buy nothing and cost the eye a second row height to scan.
  const railHtml = jobsIn.length
    ? `<div class="tl-rail">${jobsIn.map((j, i) => jobMark(j, clashes[i])).join('')}</div>` : '';
  const nowLeft = tlPx(now).toFixed(1);
  const REC = statusVocab('REC_STATUS');
  const counts = `${inWin.length} recording${inWin.length === 1 ? '' : 's'}, `
               + `${jobsIn.length} job${jobsIn.length === 1 ? '' : 's'}`;

  // The axis row and the bars live inside ONE scroller, not two synced ones (16.3):
  // the guide needs two because its hour bar is sticky under a header; nothing here
  // is sticky, and one scroller cannot desync from itself. The legend and the count
  // line sit OUTSIDE it - a legend explains the whole drawing, so it must not be
  // something the reader can scroll away from.
  host.innerHTML = `
    <div class="tl-scroll" id="tl-scroll">
      <div class="tl-track" style="width:${TL.width}px">
        <div class="tl-axis">${ticks.join('')}<span class="tl-now lbl" style="left:${nowLeft}px"></span></div>
        <div class="tl-body">
          <div class="tl-grid">${grid.join('')}</div>
          <span class="tl-now" style="left:${nowLeft}px"></span>
          ${laneHtml}
          ${railHtml}
        </div>
      </div>
    </div>
    <button class="btn btn-sm tl-nowbtn" id="tl-nowbtn" type="button" hidden>Now</button>
    <div class="tl-foot">
      <span class="tl-key"><i class="live"></i>Recording</span>
      <span class="tl-key"><i class="converting"></i>Finishing</span>
      <span class="tl-key"><i class="scheduled"></i>Scheduled</span>
      <span class="tl-key"><i class="done"></i>Finished</span>
      ${inWin.some(r => r.trouble && r.status !== REC.FAILED)
        ? '<span class="tl-key"><i class="trouble"></i>Finished with trouble</span>' : ''}
      ${inWin.some(r => r.status === REC.FAILED) ? '<span class="tl-key"><i class="failed"></i>Failed</span>' : ''}
      <span class="tl-key"><i class="job"></i>Job</span>
      ${nClash ? '<span class="tl-key clash"><i class="jobclash"></i>Job that will be deferred</span>' : ''}
      <span class="tl-off" data-tip="${escHtml(TL_COUNT_TIP)}">${escHtml(counts)} in this window${
        later ? `, ${later} more later` : ''}${earlier ? `, ${earlier} earlier` : ''}</span>
    </div>`;

  wireScroller();
}

// NOW a third of the way in, which is the guide's scrollToNow() rule exactly, from the
// same shared constant: enough past visible to see what just finished, most of the
// width spent on what has not happened yet.
const tlNowScroll = view => Math.max(0, tlPx(TL.data.now) - view / NOW_SCROLL_DIVISOR);

function wireScroller() {
  const sc = document.getElementById('tl-scroll');
  const btn = document.getElementById('tl-nowbtn');
  if (!sc || !btn) return;
  // One writer for the button's visibility and the stored position, so the button
  // cannot claim NOW is off-screen while it is sitting in the middle of the card.
  const sync = () => {
    // Off-screen means off-screen with a margin, so the button does not flicker in and
    // out while NOW sits right on the edge.
    const x = tlPx(TL.data.now) - sc.scrollLeft;
    btn.hidden = x > 24 && x < sc.clientWidth - 24;
  };
  sc.scrollLeft = TL.scrollLeft === null ? tlNowScroll(sc.clientWidth) : TL.scrollLeft;
  sc.addEventListener('scroll', () => { TL.scrollLeft = sc.scrollLeft; sync(); });
  btn.addEventListener('click', () => {
    TL.scrollLeft = tlNowScroll(sc.clientWidth);
    sc.scrollTo({ left: TL.scrollLeft, behavior: 'smooth' });
    sync();
  });
  sync();
}

/* ── The axis keeps time ──────────────────────────────────────────────────────
   Everything the timeline draws is positioned against TL.data.now: the hour ticks,
   every bar's left edge, and the captured share of a live recording's bar. Without
   a tick that number stays at the server's render time forever, so the whole card
   is a photograph taken at page load while the row beneath it counts up every
   second from SSE - an hour on a dashboard left open is an hour of the axis being
   wrong with nothing saying so.

   The now-line itself does NOT move, and that is correct rather than a symptom:
   TL.start is always now - TL_BACK_HOURS, so tlPx(now) is a constant. NOW is a
   fixed post and the drawing slides leftward underneath it, which is also why the
   restored scroll offset in wireScroller keeps it at the same place on screen.

   renderTimeline stays the ONE writer of #tl (the one-updater-per-region rule) -
   the timer, the visibility handler and the resize listener all call it and none
   of them touches the region itself. */
function advanceNow() {
  if (!TL.data) return;
  TL.data.now = TL.serverNow + (Date.now() - TL.readAt);
}

function startTimelineClock() {
  const tick = () => { advanceNow(); renderTimeline(); };
  setInterval(() => { if (!document.hidden) tick(); }, MIN);
  // A hidden tab skips its ticks, so it owes a render the moment it is looked at
  // again - otherwise coming back to a backgrounded dashboard shows an axis up to a
  // minute stale, which is the same defect in miniature.
  document.addEventListener('visibilitychange', () => { if (!document.hidden) tick(); });
}

/* A phone has no hover, so the desktop tooltip is not a design (16.5 item 1).
   Tapping a bar or a job marker opens a bottom sheet carrying exactly what the
   tooltip carries. The sheet is free: .modal-panel already becomes one at ≤960px,
   so this is buildModal(), not a second component. On desktop the hover tooltip
   already carries that same detail, so a click there goes straight to the item
   instead of showing a sheet only to make the reader tap Open a second time. */
const sheetHref = el => (el.dataset.sheet === 'rec' ? `/recordings/${el.dataset.id}` : '/jobs');
bindNavClicks(document, e => {
  const el = e.target.closest('[data-sheet]');
  return el && !isPhone() ? sheetHref(el) : null;
});
document.addEventListener('click', e => {
  const el = e.target.closest('[data-sheet]');
  if (!el || !isPhone()) return;
  const href = sheetHref(el);
  const lines = (el.getAttribute('data-tip') || '').split('\n').filter(Boolean);
  if (!lines.length) return;
  buildModal({
    title: lines[0],
    body: lines.slice(1).map(l => `<p class="page-intro">${escHtml(l)}</p>`).join(''),
    footer: [
      { label: 'Close', class: 'btn' },
      { label: 'Open', class: 'btn btn-primary', onClick: () => { location.href = href; return false; } },  // nav-ok: the phone sheet's Open button, a tap
    ],
  });
});

/* ── Rows and big numbers that open something ─────────────────────────────────
   A row opens its page (design/standard.md 4.9) through bindNavClicks, so Ctrl/Cmd/middle-
   click open a new tab like a link; a link, button or menu inside it does its own thing, and
   anything tooltip-bearing is the row's dead zone, so a phone's tap that reads a tooltip does
   not leave the page. A big number with data-href opens it; Recording now scrolls to its card. */
const ROW_NO_NAV = 'a, button, .menu-wrap, [data-tip]';
bindNavClicks(document, e => {
  const tile = e.target.closest('.mtile[data-href]');
  if (tile && !e.target.closest('a')) return tile.dataset.href;
  const row = e.target.closest('#h-layout .band-row[data-href]');
  return row && !e.target.closest(ROW_NO_NAV) ? row.dataset.href : null;
});
document.addEventListener('click', e => {
  const tile = e.target.closest('.mtile[data-scroll]');
  if (!tile) return;
  const card = document.getElementById(tile.dataset.scroll);
  if (card && card.scrollIntoView) card.scrollIntoView({ block: 'start', behavior: 'smooth' });
});

/* Watching now's two actions, play-move.js's, as on IPTV Output. A phone's row menu is a sheet
   from the bottom (design/standard.md 4.26). */
document.addEventListener('click', e => {
  const move = e.target.closest('#h-watching [data-act="move-play"]');
  if (move) { closeMenus(); movePlay(move).then(asked => { if (asked) requestRefresh('viewers'); }); return; }
  const stop = e.target.closest('#h-watching [data-act="stop"]');
  if (stop) { closeMenus(); stopPlay(stop).then(asked => { if (asked) requestRefresh('viewers'); }); return; }
  const btn = e.target.closest('#h-watching .row-acts [data-menu]');
  if (!btn || !isPhone()) return;
  e.preventDefault();
  e.stopPropagation();
  const menu = btn.closest('.menu-wrap').querySelector('.menu');
  openMenuSheet(menu, {
    title: btn.getAttribute('aria-label').replace('More actions for ', ''),
    onAct: item => {
      if (!item || !item.dataset) return;
      const run = item.dataset.act === 'move-play' ? movePlay : item.dataset.act === 'stop' ? stopPlay : null;
      if (run) run(item).then(asked => { if (asked) requestRefresh('viewers'); });
    },
  });
}, true);

/* The guide findings, one button in the Accounts card's foot (mockup 92): what the EPG
   sources' last check found for each account, each opening that account's EPG sources. */
document.addEventListener('click', e => {
  if (!e.target.closest('#h-findings')) return;
  const findings = readBootJson('dash-findings', []);
  buildModal({
    title: 'Guide findings', panelClass: 'modal-xwide',
    body: `<p class="page-intro">What the EPG sources' last check found that you may want to act on.
      Each account's EPG sources card has the detail.</p>
      <div class="card band-list">${findings.map(f => `<div class="band-row side-row">
        <div class="row-lead"></div>
        <div class="row-main"><div class="row-name">${escHtml(f.account)}</div><div class="row-sub">${escHtml(f.text)}</div></div>
        <div class="row-acts"><a class="btn btn-sm" href="${escHtml(f.url)}">EPG sources ${icon('forward')}</a></div></div>`).join('')}</div>`,
    footer: [{ label: 'Close', class: 'btn btn-primary' }],
  });
});

/* ═══════════════════════════════════════════════════════════════════════════
   REGIONS THAT KEEP THEMSELVES CURRENT  (the 2026-08-11 call: polling for the
   row sets, SSE only for the cells inside live rows)

   A page left open goes stale three ways. The accounts rows say "synced 4m ago" an hour
   later and never notice a sync starting, finishing or failing; the health card shows a run
   only if the page happened to load during it (dev/changelog/1001, 1082); and a recording
   that starts stays under Coming up while the big numbers keep their counts, because SSE can
   only write cells into rows that are already on the page (dev/changelog/1143).

   ONE WRITER PER REGION, several triggers into it - the shape accounts.js uses. The writer is
   refreshRegions(), which asks the server for a fresh copy of the page and swaps the requested
   regions in whole, so the template stays the only thing that knows what a row looks like.
   Each region is a card swapped by its own id, never a column, so a card Customize moved
   stays where it is. renderTimeline owns #tl - the swap replaces only the data blob it draws
   from.

   The baseline every trigger compares against is READ BACK OUT OF THE DOM - the signatures the
   regions were rendered at, and whether a health check's row is on the page - rather than
   remembered from the first payload.
   ═══════════════════════════════════════════════════════════════════════════ */

// What each refresh key swaps. `recordings` moves several nodes at once: a start takes a row
// out of Coming up, puts one under Recording now, changes the big numbers and recolors a bar
// on the timeline. #dash-setup rides on it and on accounts: an account's first sync and a
// first recording are each a setup step.
const REGIONS = {
  accounts: ['#h-accounts', '#dash-setup'],
  health: ['#h-health'],
  // Needs attention's alerts ride on it too: one key per node, so two swaps of the big numbers
  // are never in flight at once (ui.md, one writer per region).
  recordings: ['#h-stats', '#dash-timeline', '#h-recordings', '#dash-setup'],
  // Redrawn on its feed signature and minute tick, and after a play is moved or stopped.
  viewers: ['#h-watching'],
};
const RERENDER_MS = 60 * 1000;

const _swapping = new Set();
// Keys asked for while their own swap was in flight. The page that swap fetched may predate
// the change that asked - an SSE status frame can arrive before its commit is readable - so it
// runs once more when it lands rather than waiting a whole nav poll.
const _rerun = new Set();
const _sectionRenderedAt = new Map();

const card = key => document.querySelector(`#h-layout [data-section="${key}"]`);
const healthCardPresent = () => Boolean(document.getElementById('hc-card'));
let LAYOUT = null;

// Everything a swap threw away that this file holds outside the markup: the timeline's data
// (its scroll lives in TL.scrollLeft and survives) and the running check's poll.
const AFTER_SWAP = {
  accounts: () => {},
  health: () => startHealthCheckWidget(),
  recordings: () => { readTimeline(); renderTimeline(); },
  viewers: () => {},
};

function refreshRegions(keys) {
  const todo = keys.filter(k => {
    if (!REGIONS[k] || !REGIONS[k].some(sel => document.querySelector(sel))) return false;
    if (!_swapping.has(k)) return true;
    if (k === 'recordings') _rerun.add(k);
    return false;
  });
  if (!todo.length) return;
  todo.forEach(k => _swapping.add(k));
  // One fetch for every region due at once, so the minute tick costs one render, not two.
  swapFromServer([...new Set(todo.flatMap(k => REGIONS[k]))])
    .then(() => {
      todo.forEach(k => { _sectionRenderedAt.set(k, Date.now()); AFTER_SWAP[k](); });
      // A swapped card loses the tool strip Customize put on it while arranging.
      if (LAYOUT) LAYOUT.redraw();
      allHidden();
    })
    .catch((err) => {
      todo.forEach(k => _rerun.delete(k));
      console.warn(`Home ${todo.join(', ')} refresh failed; the next poll retries.`, err);
    })
    .finally(() => {
      todo.forEach(k => _swapping.delete(k));
      const again = todo.filter(k => _rerun.delete(k));
      if (again.length) refreshRegions(again);
    });
}

// Every trigger asks through here. Asks made in one turn - the nav poll calls several hooks
// back to back - are collected and answered by one refreshRegions() call.
const _due = new Set();
function requestRefresh(key) {
  if (!_due.size) {
    queueMicrotask(() => {
      const keys = [..._due];
      _due.clear();
      refreshRegions(keys);
    });
  }
  _due.add(key);
}

const minuteDue = key => Date.now() - (_sectionRenderedAt.get(key) || 0) >= RERENDER_MS;
const shown = el => Boolean(el) && getComputedStyle(el).display !== 'none';

/* Two triggers per region, each covering what the other cannot - accounts.js's pair, for the
   same two reasons: the signature moves when the thing changes, and the minute tick is what
   stops "synced 4m ago" and "in 23h 44m" drifting while nothing changes. The tick is also the
   only trigger for an account's health line, which moves with health checks, not syncs
   (dev/changelog/1063). Skipped while the tab is in the background or the card is hidden by
   Customize, since the tick is the only unconditional recurring cost here: the next nav poll
   after either comes back finds a render older than a minute and refreshes then. */
window.__applyAccountSync = (sig) => {
  const sec = card('accounts');
  if (!sec || typeof sig !== 'string') return;
  if (sig !== sec.dataset.syncSig) { requestRefresh('accounts'); return; }
  if (document.hidden || !shown(sec)) return;
  if (minuteDue('accounts')) requestRefresh('accounts');
};

/* The recording regions. /api/nav-status's recording_signature moves when a recording starts,
   ends, is scheduled or edited from anywhere, or starts waiting on something
   (app/routes/dashboard.py::recording_signature) - the SSE trigger in handleStatus only hears
   about rows already on the page. The minute tick keeps "starts in 5m", Next recording and the
   counts true while nothing changes. */
window.__applyRecordingSignature = (sig) => {
  const stats = document.getElementById('h-stats');
  if (!stats || typeof sig !== 'string') return;
  if (sig !== stats.dataset.recSig) { requestRefresh('recordings'); return; }
  if (document.hidden) return;
  if (minuteDue('recordings')) requestRefresh('recordings');
};

/* Needs attention counts the bell's unread alerts: a new alert, or one marked read from the
   bell, moves the alert signature (dev/changelog/1131), and the big numbers are swapped. */
window.__applyAlertSignature = (sig) => {
  const stats = document.getElementById('h-stats');
  if (!stats || typeof sig !== 'string') return;
  if (sig !== stats.dataset.alertSig) requestRefresh('recordings');
};

/* Watching now. /api/nav-status's feed_signature moves when a play starts, ends, or changes
   state or channel. The minute tick keeps a play's elapsed time true, so it runs only while
   the card lists one. An empty signature means the IPTV output was turned off: the server
   renders no card then, and a swap only replaces a node both pages have, so the card is taken
   off here or every poll would fetch the page again. */
window.__applyFeedSignature = (sig) => {
  const sec = card('watching');
  if (!sec || typeof sig !== 'string') return;
  if (sig === '') { sec.remove(); allHidden(); return; }
  if (sig !== sec.dataset.feedSig) { requestRefresh('viewers'); return; }
  if (document.hidden || !shown(sec) || !sec.querySelector('.band-row')) return;
  if (minuteDue('viewers')) requestRefresh('viewers');
};

// Which task row means "a health check is running", from the server's own vocabulary
// (app/routes/dashboard.py). Keyed on `kind` and never on `label`, which is display text
// and has been reworded twice on this payload already.
const BG_HEALTH_KIND = readBootJson('dash-bg-health-kind');

window.__applyBackgroundTasks = (bg) => {
  if (!BG_HEALTH_KIND || !card('health')) return;
  const tasks = (bg && Array.isArray(bg.tasks)) ? bg.tasks : [];
  const running = tasks.some(t => t && t.kind === BG_HEALTH_KIND);
  // The card already shows the truth on both edges, which is also what keeps this quiet on
  // every steady poll and stops it racing the swap the 3s poll just asked for.
  if (running !== healthCardPresent()) { requestRefresh('health'); return; }
  // With nothing running, "Next: ..., (in 3h)" ages like any relative time, and a check that
  // was put off moves: the minute tick, in a visible tab and a shown card only.
  if (!running && !document.hidden && shown(card('health')) && minuteDue('health')) requestRefresh('health');
};

// The blob and the moment it was read, together - see TL.serverNow. Called at load and again
// after every swap of the recording regions, which replaces the blob with a fresh render.
function readTimeline() {
  TL.data = readBootJson('dash-timeline');
  TL.serverNow = TL.data ? TL.data.now : 0;
  TL.readAt = Date.now();
}

// Every card hidden is a state Customize can reach, so it gets a real answer rather than a
// blank page.
function allHidden() {
  const note = document.getElementById('h-allhidden');
  if (!note) return;
  const cards = [...document.querySelectorAll('#h-layout [data-section]')];
  note.hidden = !cards.length || cards.some(shown);
}

function initDashboard() {
  // Customize this page (design/standard.md 4.4): a desktop and a phone each their own layout,
  // a desktop's in two columns. The server drew the first paint with the same rules
  // (#h-layout-first), which this takes over from.
  const cfg = readBootJson('dash-layout');
  const host = document.getElementById('h-layout');
  if (cfg && host) {
    LAYOUT = initSectionLayout({
      config: { sections: cfg.sections, sectionCols: cfg.cols, sectionPref: cfg.pref,
        sectionPrefPhone: cfg.pref_phone },
      saveUrl: `/api/user-prefs/${cfg.key}`,
      names: cfg.names,
      perDevice: true,
      barBefore: host,
    });
    const first = document.getElementById('h-layout-first');
    if (first) first.remove();
    const btn = document.getElementById('h-customize');
    if (btn) btn.addEventListener('click', () => LAYOUT.open());
    document.addEventListener('click', () => setTimeout(allHidden, 0));
    allHidden();
  }

  readTimeline();
  renderTimeline();
  // The scale is a property of the breakpoint, and the breakpoint can change under a
  // live page. Re-rendering restores the saved scroll position by way of TL.scrollLeft.
  window.addEventListener('resize', renderTimeline);
  startTimelineClock();

  connect();
  startHealthCheckWidget();
  // The minute tick measures from the SERVER RENDER, not from the first swap, so a page
  // left open from the moment it loaded is refreshed a minute later like any other.
  Object.keys(REGIONS).forEach(key => _sectionRenderedAt.set(key, Date.now()));
}

document.addEventListener('DOMContentLoaded', initDashboard);
