'use strict';

// Time scale. PX_PER_MIN_DESKTOP / PX_PER_MIN_MOBILE and NOW_SCROLL_DIVISOR are declared in
// util.js, not here: the Live Dashboard's timeline draws a second time axis at the same
// scale, and DESIGN.md 16.3 requires one definition rather than a copy on each page.
// PIXELS_PER_MINUTE below stays a `let` because the scale is a property of the breakpoint,
// and the breakpoint can change under a live page (rotation, a resized window) - every
// reader takes it at call time.
const SLOT_MINUTES = 30;        // label every 30 min
const CUT_WIDTH_PX = 8;         // width of the "gap collapsed" cut divider

// MOBILE_MQ is util.js's one breakpoint declaration; the `change` listener below is on it.

// True at phone widths on any page that has opted in by sending a `layoutMobile` dict.
// The guide always does; channel detail's "What's On" card did not until its own revamp
// approved a mobile design for it (dev/changelog/345 explains the opt-out, 349 flips it).
// The test stays because the opt-in is what a page uses to say DESIGN.md 13's behaviours -
// 3px/min, the logo-only channel column, the bottom sheets - are ones it actually wants; a
// page embedding this grid without a mobile design must not get them silently.
function isMobileGuide() {
  return MOBILE_MQ.matches && !!GUIDE_CONFIG.layoutMobile;
}

// Where this grid is drawn - one value, and every branch over it names each state:
//   'page'       the TV Guide itself.
//   'channel'    channel detail's What's On card: ONE known channel. It draws no channel
//                column and cannot sort or hide channels, so every control over those is
//                omitted rather than rendered inert.
//   'schedules'  a group page's What's On card: the group's own row and every distinct EPG
//                schedule its channels carry, each with a channel column of its own built by
//                guide-schedules.js. No sort, no health filter, no search (dev/changelog/1324).
// Declared once here because the row height, the health filter, the status bar and the
// mobile Layout sheet all have to agree about it.
const EMBEDS = ['page', 'channel', 'schedules'];
const EMBED = GUIDE_CONFIG.embed || 'page';
if (!EMBEDS.includes(EMBED)) console.error(`guide: unknown embed mode ${EMBED}`);

let PIXELS_PER_MINUTE = isMobileGuide() ? PX_PER_MIN_MOBILE : PX_PER_MIN_DESKTOP;

// How many days the grid spans. Server-supplied from sync.epg_days_ahead, so the grid can
// never promise more time than the EPG importer stored - and so no visible string has to
// carry a typed day count (DESIGN.md 12.1). The literal is the fallback for pages that
// embed the grid without the setting (channel detail).
const WINDOW_DAYS = GUIDE_CONFIG.windowDays || 3;

// The display timezone, from util.js's page-wide source rather than a guide-specific
// config key - the grid is embedded on four pages and each one used to inject its own copy.
const TZ = displayTz();

let windowStart = null;  // Date (UTC) - start of rendered span
let windowEnd   = null;  // Date (UTC) - end of rendered span
let channelData = [];    // last API response
let EPG_META = {};       // the rest of it: `accounts` for Filter's Account and Provider
let fetchTimer  = null;

// ── Layout state (DESIGN.md 12.3) ────────────────────────────────────────────
// Server-side per-user state via /api/user-prefs, never localStorage (DESIGN.md 3.11).
// GUIDE_CONFIG.layout is the SAME dict the Layout popover's checkboxes were rendered from,
// so a checkbox's markup cannot drift from its JS default. These literals are only the
// fallback for pages that embed the grid without the popover (channel detail) - the guide
// page always overrides them, and app/routes/guide.py's GUIDE_LAYOUT_FIELD_DEFAULTS is the
// authority. Keep the two in step.
const LAYOUT_FALLBACK = {
  collapse_gaps: true, show_failed: false,
  rec_status: true, subtitle: true, description: true,
  start_time: false, end_time: false, duration: false,
  tag_dots: true,
  ch_resolution: true, ch_fps: true, ch_bitrate: true, ch_audio: true,
  sort_key: 'guide', sort_reversed: false, ch_logo_only: false,
};

// The program cell's orderable fields (13.9). Desktop renders them in 12.5's fixed order;
// mobile renders them in the user's stored order, which is why the order is state rather
// than a constant there. Must stay equal to GUIDE_CELL_FIELDS in app/routes/guide.py.
const CELL_FIELDS = ['rec_status', 'title', 'subtitle', 'time', 'tag_dots'];
const CELL_ORDER_DESKTOP = ['rec_status', 'title', 'subtitle', 'description', 'time', 'tag_dots'];
LAYOUT_FALLBACK.field_order = CELL_FIELDS.slice();

// Which breakpoint's stored Layout applies. Both dicts are rendered into the page because
// the breakpoint is a media query the server cannot see; pages that embed the grid without
// a Layout surface (channel detail) send neither and fall through to the literals above.
function activeLayoutSource() {
  if (isMobileGuide() && GUIDE_CONFIG.layoutMobile) return GUIDE_CONFIG.layoutMobile;
  return GUIDE_CONFIG.layout || {};
}

function activeLayoutPrefKey() {
  if (isMobileGuide() && GUIDE_CONFIG.layoutMobilePrefKey) return GUIDE_CONFIG.layoutMobilePrefKey;
  return GUIDE_CONFIG.layoutPrefKey;
}

// Every page that renders this grid now sends a full `layout` dict, so the literals above
// are a fallback and nothing else. collapse_gaps used to arrive separately from channel
// detail (GUIDE_CONFIG.collapseGapsDefault) because that page had no Layout surface; it has
// one now, and the server seeds the SAME field from display.guide_collapse_gaps for both
// pages inside read_guide_layout(), so the configured value still lands - through one path
// instead of two (BUGS.md 2026-07-26 11:04 PM, re-pointed in dev/changelog/349).
const LAYOUT = Object.assign({}, LAYOUT_FALLBACK, activeLayoutSource());

// LAYOUT is mutated in place by every control on the page, so crossing the breakpoint
// rewrites its contents rather than rebinding it - a rebind would leave every closure that
// captured the old object writing to a dict nothing reads.
function reloadLayoutForBreakpoint() {
  Object.keys(LAYOUT).forEach(k => { delete LAYOUT[k]; });
  Object.assign(LAYOUT, LAYOUT_FALLBACK, activeLayoutSource());
  sortKey = LAYOUT.sort_key;
  sortReversed = !!LAYOUT.sort_reversed;
}

let collapsedSegments = [];  // last computed {start, end, leftPx, widthPx} list, when collapse mode is active
let leadingCut = false;      // true when the first collapsed segment starts after windowStart

// ── Sort state (DESIGN.md 12.4 as amended 2026-07-20) ────────────────────────
// Keys and behaviour are shared verbatim with mobile (13.7); only the entry point differs.
// Each key declares its own natural direction, because direction resets to that default
// whenever the key changes - guide order ascending, name A-Z, health good-first.
const SORT_KEYS = [
  { key: 'guide',  label: 'Guide order',  natural: 'Normal',    reversed: 'Reversed' },
  { key: 'name',   label: 'Name',         natural: 'A-Z',       reversed: 'Z-A' },
  { key: 'health', label: 'Health score', natural: 'Good first', reversed: 'Bad first' },
];
// Seeded from the stored Layout pref, so the sort survives a reload on BOTH breakpoints
// (2026-07-26 - 13.6 requires it for the mobile Layout sheet, and desktop was ruled to
// behave the same rather than forgetting its sort). Only the entry point differs.
let sortKey = LAYOUT.sort_key;
let sortReversed = !!LAYOUT.sort_reversed;

// Per-line heights of everything a program cell can render, and of the channel column's two
// lines. These MUST match the line-height/height values in guide.css - they are what
// computeRowHeight() adds up to size rows to the tallest cell either side produces, so a
// cell can never clip (DESIGN.md 12.5). Change one and you must change the other.
const CELL_LINE = { rec: 13, title: 18, subtitle: 15, description: 28, meta: 14, gap: 1, padV: 8, offset: 7 };
const CHAN_LINE = { top: 30, tech: 15, gap: 3, padV: 8 };
// Mobile's mini-column stacks the logo over a two-line name instead (13.5). `logo` is the
// logo box, `name` the two clamped name lines - both must match .guide-channel-row's mobile
// rules in guide.css.
const CHAN_LINE_MOBILE = { logo: 28, name: 22, gap: 3, padV: 6 };

// ── Window management ────────────────────────────────────────────────────────

function initWindow() {
  const now = new Date();
  const ms = now.getTime();
  const halfHour = 30 * 60 * 1000;
  windowStart = new Date(Math.floor(ms / halfHour) * halfHour);
  windowEnd   = new Date(windowStart.getTime() + WINDOW_DAYS * 24 * 60 * 60 * 1000);
}

// ── Scroll helpers ────────────────────────────────────────────────────────────

function scrollGuide(minutes) {
  const area = document.getElementById('guide-program-area');
  if (area) area.scrollLeft += minutes * PIXELS_PER_MINUTE;
}

function scrollToNow() {
  const area = document.getElementById('guide-program-area');
  if (!area) return;
  const now = new Date();
  const offsetMin = (now - windowStart) / 60000;
  const nowPx = offsetMin * PIXELS_PER_MINUTE;
  const viewWidth = area.clientWidth;
  area.scrollLeft = Math.max(0, nowPx - viewWidth / NOW_SCROLL_DIVISOR);
}

// ── Layout popover + persistence (DESIGN.md 12.3) ────────────────────────────

function saveLayout() {
  const key = activeLayoutPrefKey();
  if (!key) return;
  jsonFetch(`/api/user-prefs/${key}`, {
    method: 'POST',
    body: JSON.stringify({ value: LAYOUT }),
  }).catch((err) => {
    showToast(`The layout was not saved: ${(err && err.message) || 'try again'}. The next time the page loads it goes back to the one that was.`,
      { type: 'error' });
  });
}

// Sort is Layout state now, so the two are written together rather than the sort control
// keeping a private copy that the stored dict never learns about.
function saveSortState() {
  LAYOUT.sort_key = sortKey;
  LAYOUT.sort_reversed = sortReversed;
  saveLayout();
}

// The health filter is a CSS class on the grid body, so the server-rendered markup already
// carries the user's stored choice and this only re-asserts it.
//
// Applied on the guide page only. "Include failed channels" is off by default and neither
// card offers a control to turn it on: on the channel embed it would blank the row on the
// detail page of every channel whose last check failed - the one page where you most need
// to see it - and on the schedules embed its rows are schedules, not channels.
// isChannelHealthHidden() carries the same guard; both are needed, because this is a CSS
// rule and that is the JS predicate, and neither goes through the other.
function healthFilterApplies() {
  switch (EMBED) {
    case 'page': return true;
    case 'channel': return false;
    case 'schedules': return false;
  }
  return false;
}

function applyShowFailed() {
  const body = document.getElementById('guide-wrap');
  if (body) body.classList.toggle('hide-failed-channels', healthFilterApplies() && !LAYOUT.show_failed);
}

function wireLayoutPopover() {
  const wrap = document.getElementById('guide-layout-wrap');
  const pop = document.getElementById('guide-layout-pop');
  const btn = document.getElementById('btn-layout');
  if (!wrap || !pop || !btn) return;

  btn.addEventListener('click', e => {
    e.stopPropagation();
    // The same Layout control opens the desktop popover or mobile's Layout sheet (13.6) - one
    // button, one stored fact, two surfaces.
    if (isMobileGuide()) { pop.hidden = true; openLayoutSheet(); return; }
    closePopovers(pop);
    pop.hidden = !pop.hidden;
    syncScrollLock();
  });
  // util.js's backstop listener is registered while base.html's <head> loads, so it runs
  // BEFORE this one and would read a DOM that has not been updated yet - the lock would only
  // release on the following click. Every guide close path syncs for itself.
  document.addEventListener('click', e => {
    if (!wrap.contains(e.target)) { pop.hidden = true; syncScrollLock(); }
  });

  pop.querySelectorAll('input[data-layout]').forEach(cb => {
    cb.addEventListener('change', () => {
      LAYOUT[cb.dataset.layout] = cb.checked;
      saveLayout();
      if (cb.dataset.layout === 'show_failed') applyShowFailed();
      if (cb.dataset.layout === 'collapse_gaps') {
        const area = document.getElementById('guide-program-area');
        if (LAYOUT.collapse_gaps) {
          if (area) area.scrollLeft = 0;
        } else {
          scrollToNow();
        }
      }
      renderGuide();
    });
  });
}

function closePopovers(except) {
  ['guide-layout-pop', 'guide-sort-pop', 'guide-daypicker'].forEach(id => {
    const el = document.getElementById(id);
    if (el && el !== except) el.hidden = true;
  });
  syncScrollLock();
}

// ── Sort control (DESIGN.md 12.4 as amended; shared with mobile per 13.7) ─────

function sortSpec() {
  return SORT_KEYS.find(s => s.key === sortKey) || SORT_KEYS[0];
}

// Lifetime score with the manual adjustment folded in, clamped to 0-100; null when the
// channel has never produced one. This is the single source for both the badge's number and
// its colour, which is what makes it impossible for the two to disagree (DESIGN.md 12.4).
function effectiveHealthScore(ch) {
  if (ch.health_score === null || ch.health_score === undefined) return null;
  const raw = Math.round(ch.health_score + (ch.manual_health_adjustment || 0));
  return Math.max(0, Math.min(100, raw));
}

// The band key ('great' | 'good' | 'fair' | 'poor' | 'untested') from util.js's shared
// reader, which bands from the same declared list the server does (app/health_bands.py).
function healthState(ch) {
  return healthBand(effectiveHealthScore(ch));
}

// Health's "natural" order is good-first, i.e. descending score - so the raw comparator is
// negated for that key and `sortReversed` then flips whatever the natural order was.
//
// A never-tested channel ranks BELOW the worst score rather than sorting last in both
// directions: bottom when good-first, TOP when bad-first (12.4 as amended 2026-07-20,
// superseding the original nulls-last rule and mockup 07's implementation of it). Mapping a
// null score to -Infinity is exactly that statement - it sits below every real score on the
// value axis, and the direction does the rest, so the two directions can never disagree
// about where untested channels go.
function sortValue(ch) {
  if (sortKey === 'name') return (ch.name || '').toLowerCase();
  if (sortKey === 'health') {
    const score = effectiveHealthScore(ch);
    return score === null ? -Infinity : score;
  }
  return null;  // guide order - the server's order, no value needed
}

function sortedChannelIds() {
  const withOrder = channelData.map((ch, i) => ({ ch, i }));
  if (sortKey === 'guide') {
    return (sortReversed ? withOrder.slice().reverse() : withOrder).map(o => String(o.ch.id));
  }
  const dirSign = (sortKey === 'health' ? -1 : 1) * (sortReversed ? -1 : 1);
  return withOrder.slice().sort((A, B) => {
    const a = sortValue(A.ch), b = sortValue(B.ch);
    if (a < b) return -1 * dirSign;
    if (a > b) return 1 * dirSign;
    return A.i - B.i;   // stable: equal keys keep guide order
  }).map(o => String(o.ch.id));
}

// Reorders the existing row nodes rather than rebuilding them - the channel column is
// server-rendered and the program rows hold the renderer's own child nodes.
function applySort() {
  const col = document.getElementById('guide-channel-col');
  const rows = document.getElementById('guide-program-rows');
  if (!col || !rows) return;
  const order = sortedChannelIds();
  order.forEach(id => {
    const crow = col.querySelector(`.guide-channel-row[data-channel-id="${id}"]`);
    const prow = rows.querySelector(`.guide-row[data-channel-id="${id}"]`);
    if (crow) col.appendChild(crow);
    if (prow) rows.appendChild(prow);
  });
  updateSortLabel();
}

// The single sort mutator, shared by desktop's corner-cell menu and mobile's Layout sheet
// (13.7: the behaviour is defined once and identical on both, only the entry point differs).
// Picking the active key flips direction; picking a different one resets direction to that
// key's natural default.
function setSort(key) {
  if (key === sortKey) {
    sortReversed = !sortReversed;
  } else {
    sortKey = key;
    sortReversed = false;
  }
  saveSortState();
  applySort();
}

function updateSortLabel() {
  const spec = sortSpec();
  const fieldEl = document.getElementById('guide-sort-field');
  const arrowEl = document.getElementById('guide-sort-arrow');
  if (fieldEl) fieldEl.textContent = sortKey === 'guide' && !sortReversed ? '' : spec.label;
  if (arrowEl) {
    arrowEl.innerHTML = sortKey === 'guide' && !sortReversed ? '' : icon(sortReversed ? 'sort-asc' : 'sort-desc');
  }
}

function renderSortOptions() {
  const box = document.getElementById('guide-sort-opts');
  if (!box) return;
  const spec = sortSpec();
  box.innerHTML = SORT_KEYS.map(s => {
    const active = s.key === sortKey;
    const dirLabel = active ? (sortReversed ? s.reversed : s.natural) : '';
    return `<button type="button" class="guide-pop-row${active ? ' is-active' : ''}" data-sort-key="${s.key}">` +
      `${escHtml(s.label)}` +
      (active ? `<span class="guide-pop-row-arrow">${escHtml(dirLabel)} ${icon(sortReversed ? 'sort-asc' : 'sort-desc')}</span>` : '') +
      '</button>';
  }).join('');
}

function wireSortControl() {
  const btn = document.getElementById('guide-sort-btn');
  const pop = document.getElementById('guide-sort-pop');
  if (!btn || !pop) return;

  btn.addEventListener('click', e => {
    e.stopPropagation();
    closePopovers(pop);
    renderSortOptions();
    pop.hidden = !pop.hidden;
    syncScrollLock();
  });
  document.addEventListener('click', e => {
    if (!btn.parentElement.contains(e.target)) { pop.hidden = true; syncScrollLock(); }
  });

  pop.addEventListener('click', e => {
    const row = e.target.closest('[data-sort-key]');
    if (!row) return;
    const key = row.dataset.sortKey;
    setSort(key);
    renderSortOptions();
  });

  updateSortLabel();
}

// ── Row height (DESIGN.md 12.5) ──────────────────────────────────────────────

// Rows size to the tallest cell EITHER side produces - program cells and the channel column -
// so no enabled combination of fields can clip. Recomputed on every render because the field
// set, the filter and the data all move it.
const CELL_FIELD_HEIGHT = {
  rec_status: CELL_LINE.rec, title: CELL_LINE.title, subtitle: CELL_LINE.subtitle,
  description: CELL_LINE.description, time: CELL_LINE.meta, tag_dots: CELL_LINE.meta,
};

// The order fields render in: 12.5's fixed sequence on desktop, the user's own on mobile
// (13.6/13.9). A stored order is repaired rather than trusted - an unknown name is dropped
// and a missing one appended - so a pref written by an older build can neither hide a field
// nor name one that no longer exists.
function cellFieldOrder() {
  if (!isMobileGuide()) return CELL_ORDER_DESKTOP;
  const stored = Array.isArray(LAYOUT.field_order) ? LAYOUT.field_order : [];
  const order = stored.filter((f, i) => CELL_FIELDS.includes(f) && stored.indexOf(f) === i);
  CELL_FIELDS.forEach(f => { if (!order.includes(f)) order.push(f); });
  return order;
}

// The ordered list of fields a cell will actually render. Both the markup builder and the
// row-height calculation go through this, so the height can never be computed for a
// different field set than the one drawn - which is the whole basis of 12.5's no-clip rule.
function cellActiveFields(prog) {
  const real = !prog.is_dummy && prog.title;
  const on = new Set(['title']);
  // On the schedules card a recording is the group's, so its chip is drawn on the group's
  // own row only, and tag dots are not offered there.
  const schedules = EMBED === 'schedules';
  if (LAYOUT.rec_status && (prog.has_recording || prog.failed_recording_id)
      && !(schedules && prog.on_schedule)) {
    on.add('rec_status');
  }
  if (LAYOUT.subtitle && real && prog.sub_title) on.add('subtitle');
  // 13.9 is a hard rule, not a default: a description never renders in a phone-width cell,
  // it lives in the record modal the cell opens. There is no checkbox to turn it on there.
  if (!isMobileGuide() && LAYOUT.description && real && prog.description) on.add('description');
  if (LAYOUT.start_time || LAYOUT.end_time || LAYOUT.duration) on.add('time');
  // Tag dots always take their own line when shown (12.5).
  if (LAYOUT.tag_dots && !schedules && (prog.matched_tags || []).length) on.add('tag_dots');
  return cellFieldOrder().filter(f => on.has(f));
}

function cellContentHeight(prog) {
  const fields = cellActiveFields(prog);
  return fields.reduce((n, f) => n + CELL_FIELD_HEIGHT[f], 0) +
    Math.max(0, fields.length - 1) * CELL_LINE.gap;
}

function techFieldsEnabled() {
  // The tech readout is desktop-only (13.5) - at mobile the numbers live in the channel
  // sheet, so the second row is not rendered and must not be counted into the row height.
  return !isMobileGuide() &&
    (LAYOUT.ch_resolution || LAYOUT.ch_fps || LAYOUT.ch_bitrate || LAYOUT.ch_audio);
}

function channelContentHeight() {
  // A single-channel embed draws no channel column, so it must not be held open by one -
  // the ch_* fields are still at their defaults there because the card offers no control
  // over them, and honouring those would size every row for a column nobody can see. The
  // schedules embed's column is its own (guide-schedules.js), and so is its height.
  if (EMBED === 'channel') return 0;
  if (EMBED === 'schedules') return schedColumnHeight();
  if (isMobileGuide()) {
    return LAYOUT.ch_logo_only
      ? CHAN_LINE_MOBILE.logo + CHAN_LINE_MOBILE.padV
      : CHAN_LINE_MOBILE.logo + CHAN_LINE_MOBILE.gap + CHAN_LINE_MOBILE.name + CHAN_LINE_MOBILE.padV;
  }
  return CHAN_LINE.top + (techFieldsEnabled() ? CHAN_LINE.gap + CHAN_LINE.tech : 0) + CHAN_LINE.padV;
}

function computeRowHeight(terms) {
  let max = 0;
  const collapsing = isCollapseActive();
  channelData.forEach(ch => {
    if (isChannelHealthHidden(ch)) return;
    (ch.programs || []).forEach(prog => {
      if (collapsing && !programMatches(prog, terms, ch)) return;
      const h = cellContentHeight(prog);
      if (h > max) max = h;
    });
  });
  // The schedules embed also draws outlines of programs a schedule lacks, two lines each.
  if (EMBED === 'schedules') max = Math.max(max, schedOutlineHeight());
  return Math.max(44, max + CELL_LINE.padV + CELL_LINE.offset, channelContentHeight());
}

// ── Header track sync (DESIGN.md 12.6) ───────────────────────────────────────

// The header track sits outside the horizontal scroller so the whole grid header can stick to
// the viewport; that means its horizontal position has to be driven from the scroller.
function syncHeadTrack() {
  const area = document.getElementById('guide-program-area');
  const track = document.getElementById('guide-head-track');
  if (!area || !track) return;
  const x = area.scrollLeft;
  track.style.transform = `translateX(${-x}px)`;

  // Keep each day's label visible while any part of its day is still on screen, instead of
  // it scrolling away with the day's start. The nested `position: sticky` that did this
  // cannot work here (a transformed track never scrolls, so sticky has nothing to resolve
  // against), so the same offset is applied directly.
  const vpWidth = area.clientWidth;
  track.querySelectorAll('.guide-day-segment').forEach(seg => {
    const label = seg.querySelector('.guide-day-segment-label');
    if (!label) return;
    const segLeft = seg.offsetLeft;
    const room = seg.offsetWidth - label.offsetWidth;
    const offset = Math.max(0, Math.min(x - segLeft, room));
    label.style.transform = offset > 0 ? `translateX(${offset}px)` : '';
  });
}

// The grid header sticks below the toolbar, so its offset is the toolbar's REAL rendered
// height read from the DOM. The toolbar's height legitimately varies (it wraps at narrow
// widths), and a hardcoded constant is exactly how the row-height / sticky-offset pairs in
// this codebase have desynced before.
function measureToolbarHeight() {
  const bar = document.getElementById('guide-toolbar');
  if (!bar) return;
  const h = Math.round(bar.getBoundingClientRect().height);
  if (h > 0) document.documentElement.style.setProperty('--guide-tbh', `${h}px`);
}

// The shell's sticky top bar (the desktop's or the phone's, dev/changelog/1964) is the FIRST
// thing in the sticky stack, so the guide toolbar has to start below it, not at 0. Measured,
// not hardcoded: a bar that changes height (a phone held sideways) is followed, and a hidden
// one measures 0.
function measureTopBarHeight() {
  const bar = [...document.querySelectorAll('.topbar, .topnav')]
    .find((el) => getComputedStyle(el).display !== 'none');
  const h = bar ? Math.round(bar.getBoundingClientRect().height) : 0;
  document.documentElement.style.setProperty('--guide-topbarh', `${h}px`);
}

// Everything the breakpoint decides, re-decided. Crossing it changes the time scale, which
// stored Layout applies, and the whole sticky stack - so the grid is rebuilt rather than
// left half in one mode.
function applyBreakpoint() {
  PIXELS_PER_MINUTE = isMobileGuide() ? PX_PER_MIN_MOBILE : PX_PER_MIN_DESKTOP;
  reloadLayoutForBreakpoint();
  applyChannelColumnStyle();
  applyShowFailed();
  measureTopBarHeight();
  measureToolbarHeight();
}

// 13.5's logo-only channel column is a class on the grid wrapper, so the width lives in one
// CSS rule rather than being written onto every row.
function applyChannelColumnStyle() {
  const outer = document.querySelector('.guide-outer');
  if (outer) outer.classList.toggle('guide-logo-only', isMobileGuide() && !!LAYOUT.ch_logo_only);
}

// ── Fetch & render ───────────────────────────────────────────────────────────

// The newest grid request's number. Requests overlap - the 5-minute refresh, a nav-poll
// re-read, the re-read after a save or a cancel, a day change - and their answers can come
// back in any order, so only the newest request's answer is drawn. Drawing whichever came
// last put a just-cancelled recording back in its cell (dev/docs/BUGS.md 2026-11-16).
let _gridRequest = 0;
// A grid first drawn while it had no width (a channel page opened on another of its tabs):
// nothing on it was measured and it never scrolled to now, so the page's `guide:shown` event
// draws it again the first time it shows.
let _drawnHidden = false;
document.addEventListener('guide:shown', () => {
  if (!_drawnHidden) return;
  _drawnHidden = false;
  measureTopBarHeight();
  measureToolbarHeight();
  renderGuide();
  scrollToNow();
  updateReadout();
});

// True from the first failed grid fetch until the next good one (see the .catch below).
let _gridFailing = false;

function fetchAndRender() {
  // No-op on pages that embed only the search/record modals, not the guide grid
  // (recording detail) - their GUIDE_CONFIG has no epgUrl and initWindow() never ran.
  if (!GUIDE_CONFIG.epgUrl || !windowStart) return;
  const request = ++_gridRequest;
  const area = document.getElementById('guide-program-area');
  const savedScroll = area ? area.scrollLeft : 0;
  const isInitial = savedScroll === 0 && !channelData.length;

  const startIso = windowStart.toISOString().replace('Z', '');
  const endIso   = windowEnd.toISOString().replace('Z', '');
  let url = `${GUIDE_CONFIG.epgUrl}?start=${encodeURIComponent(startIso)}&end=${encodeURIComponent(endIso)}`;
  if (GUIDE_CONFIG.channelId) url += `&channel_id=${GUIDE_CONFIG.channelId}`;
  if (EMBED === 'schedules') url += `&group_id=${GUIDE_CONFIG.groupId}&schedules=1`;

  fetch(url)
    .then(r => {
      if (!r.ok) throw new Error(`EPG API ${r.status}`);
      return r.json();
    })
    .then(data => {
      if (request !== _gridRequest) return;
      _gridFailing = false;
      // The schedules card keeps the whole payload and shows the rows its own controls pick;
      // channelData is always exactly what is on screen, so every consumer below agrees.
      channelData = EMBED === 'schedules' ? schedLoad(data) : (data.channels || []);
      EPG_META = { accounts: data.accounts || {} };
      renderGuide();
      // The program chooser's side panel holds no refresh (util.js::openSidePanel), so it
      // re-reads its program from the new data rather than going on showing the old state.
      document.dispatchEvent(new CustomEvent('guide:data'));
      if (isInitial) {
        if (area && !area.clientWidth) _drawnHidden = true;
        scrollToNow();
      } else {
        if (area) area.scrollLeft = savedScroll;
      }
    })
    .catch(err => {
      console.error('EPG fetch failed:', err);
      // Said once per run of failures, so a server that stays down does not toast every five
      // minutes; the next good load ends the run (_gridFailing in the .then above).
      if (request !== _gridRequest || _gridFailing) return;
      _gridFailing = true;
      showToast(isInitial
        ? 'The program listings could not be loaded. They are tried again in a few minutes; reload the page to try now.'
        : 'The program listings could not be refreshed, so what is shown may be out of date. They are tried again in a few minutes.',
        { type: 'error', durationMs: 10000 });
    });
}

// ── Day header ───────────────────────────────────────────────────────────────

function getDayBoundariesInRange(rangeStart, rangeEnd) {
  if (!rangeStart || !rangeEnd) return [];
  const boundaries = [];

  // Calendar arithmetic, not display: the y/m/d of the range's first day in the display
  // timezone, walked forward below. Through util.js's cached formatter because the mobile
  // day bar calls this once per collapsed segment.
  const p = {};
  tzFormatter({ year: 'numeric', month: '2-digit', day: '2-digit' })
    .formatToParts(rangeStart).forEach(({ type, value }) => { p[type] = value; });
  let y = +p.year, m = +p.month, d = +p.day;

  let segStart = rangeStart;
  while (segStart < rangeEnd) {
    const nd = new Date(Date.UTC(y, m - 1, d, 12, 0, 0));
    nd.setUTCDate(nd.getUTCDate() + 1);
    const dayEnd = tzInputValueToDate(
      `${nd.getUTCFullYear()}-${String(nd.getUTCMonth() + 1).padStart(2, '0')}-${String(nd.getUTCDate()).padStart(2, '0')}T00:00`,
      TZ);
    const segEnd = dayEnd < rangeEnd ? dayEnd : rangeEnd;

    boundaries.push({ start: segStart, end: segEnd });

    segStart = segEnd;
    y = nd.getUTCFullYear(); m = nd.getUTCMonth() + 1; d = nd.getUTCDate();
  }
  return boundaries;
}

function getDayBoundariesInWindow() {
  return getDayBoundariesInRange(windowStart, windowEnd);
}

function renderDayHeader() {
  const bar = document.getElementById('guide-day-header');
  if (!bar) return;
  bar.innerHTML = '';
  const totalMin = (windowEnd - windowStart) / 60000;
  bar.style.width = (totalMin * PIXELS_PER_MINUTE) + 'px';

  getDayBoundariesInWindow().forEach(({ start, end }) => {
    const widthPx = ((end - start) / 60000) * PIXELS_PER_MINUTE;
    const seg = document.createElement('div');
    seg.style.width = widthPx + 'px';

    const full = fmtDateTz(start);
    const isNarrow = widthPx < 150;
    seg.className = 'guide-day-segment' + (isNarrow ? ' narrow' : '');
    seg.title = full;

    // Label is a nested sticky element so it stays visible (pinned to the left edge of the
    // scroll viewport) for as long as any part of its day is still in view, instead of
    // scrolling away with the segment's start.
    const label = document.createElement('span');
    label.className = 'guide-day-segment-label';
    label.textContent = isNarrow
      ? fmtDateTz(start, { weekday: 'short', month: 'short', day: 'numeric' })
      : full;
    seg.appendChild(label);

    bar.appendChild(seg);
  });
}

// ── Time header ──────────────────────────────────────────────────────────────

function renderTimeHeader() {
  const header = document.getElementById('guide-time-header');
  header.innerHTML = '';
  const totalMin = (windowEnd - windowStart) / 60000;
  header.style.width = (totalMin * PIXELS_PER_MINUTE) + 'px';

  for (let m = 0; m < totalMin; m += SLOT_MINUTES) {
    const slotDate = new Date(windowStart.getTime() + m * 60000);
    const slot = document.createElement('div');
    slot.style.width = (SLOT_MINUTES * PIXELS_PER_MINUTE) + 'px';
    slot.className = 'guide-time-slot';
    slot.textContent = fmtTimeTz(slotDate);
    header.appendChild(slot);
  }
}

// ── Recording state helpers ───────────────────────────────────────────────────

// How the guide draws one Recording.status, and ONLY the parts that are the guide's own:
// the cell's edge colour, the chip's colour, the icon, and the sentence explaining the
// phase. The WORD is not here - it comes from the server's one status vocabulary
// (app/fmt_utils.py, via util.js::recStatusLabel), because a status is stored under one
// name and shown under another and a page that spells its own ends up disagreeing with the
// Recordings list. This page did: CONCATENATING and ANALYZING both read "Recorded" while
// CONVERTING, the phase after them, read "Converting" - so the guide called a program
// recorded during the two phases that can still fail (dev/changelog/1083).
//
// Every status in that vocabulary appears below, including the two this table draws nothing
// for: app/routes/guide.py never hands a cell a FAILED or ABORTED recording as ITS
// recording, since that is what takes Record off a program. `null` says that deliberately -
// an absent entry is a status nobody decided about, and recChipFor says so out loud. A
// failed recording reaches the cell another way: `failed_recording_id` and REC_CHIP_FAILED.
const REC_CHIP = {
  SCHEDULED:     { cls: 'rec-scheduled', badge: 'rec-badge-scheduled', icon: '',
                   detail: 'A recording is set up for this program but has not started yet.' },
  IN_PROGRESS:   { cls: 'rec-active', badge: 'rec-badge-active', icon: 'record',
                   detail: 'Capture is running for this program.' },
  PAUSED:        { cls: 'rec-paused', badge: 'rec-badge-paused', icon: 'pause',
                   detail: 'The recording for this program is paused and is not capturing.' },
  RETRYING:      { cls: 'rec-retry', badge: 'rec-badge-retry', icon: 'retrying',
                   detail: 'The stream reconnected but immediately died - waiting to try again.' },
  CONCATENATING: { cls: 'rec-done', badge: 'rec-badge-done', icon: 'finishing',
                   detail: 'Capture finished; the segments are being joined into the final file.' },
  ANALYZING:     { cls: 'rec-done', badge: 'rec-badge-done', icon: 'finishing',
                   detail: 'Capture finished and joined; the file is being checked before conversion.' },
  CONVERTING:    { cls: 'rec-done', badge: 'rec-badge-done', icon: 'finishing',
                   detail: 'Capture finished; the file is being converted to its final format.' },
  // The one place the guide deliberately says a different word than the Recordings list:
  // a finished recording is "Recorded" here, not "Completed". Whether that is the right
  // word is a naming call nobody has made; overriding it in one line keeps the question
  // askable without reopening a second table (dev/changelog/1083).
  COMPLETED:     { cls: 'rec-done', badge: 'rec-badge-done', icon: 'ok', word: 'Recorded',
                   detail: 'This program was recorded and the file is in your library.' },
  FAILED:  null,
  ABORTED: null,
};

// A COMPLETED recording whose file is not the whole program. Not a status of its own, so
// it sits beside the table rather than in it: `partial` is the server's sentence saying why
// (app/recording_story.py::partial_note), and a green "Recorded" over 3 minutes of a
// 100-minute program read as all good (dev/changelog/1270).
const REC_CHIP_PARTIAL = { cls: 'rec-partial', badge: 'rec-badge-partial', icon: 'warning', word: 'Partial' };
// A COMPLETED recording the user stopped early, with nothing else missing: `stopped` is the
// server's sentence (app/recording_story.py::stopped_early_note). Said, but quiet - the amber
// Partial over the user's own Stop read as a fault (dev/changelog/1287). The cell keeps Done's
// wash, which is drawn only over the part that was recorded.
const REC_CHIP_STOPPED = { cls: 'rec-done', badge: 'rec-badge-stopped', icon: 'stop', word: 'Stopped early' };

// A program a recording FAILED on, with nothing since recording it (`failed_recording_id`,
// dev/changelog/1457). Not `has_recording`: the program is still offered Record, so it can be
// recorded again, and every reader of that flag goes on meaning "a recording holds this slot".
// A cancelled (ABORTED) recording gets no mark at all.
const REC_CHIP_FAILED = { badge: 'rec-badge-failed', icon: 'failed', word: 'Failed',
                          detail: 'A recording of this program failed, and nothing has recorded it since. '
                            + 'You can still record it. Open the program to see the failed recording.' };

// A SCHEDULED recording whose start time has come. Not a status of its own either: the
// recorder flips it to IN_PROGRESS within seconds, and until it does "Scheduled" over a
// program already being started read as if the click had not worked (dev/changelog/1290).
const REC_CHIP_STARTING = { cls: 'rec-scheduled', badge: 'rec-badge-scheduled', icon: '', word: 'Starting',
                            detail: 'The start time has come and the capture is starting. This changes to Recording within a few seconds.' };

// True for a SCHEDULED recording whose own start time is not in the future.
function recStarting(status, startIso) {
  if (status !== statusVocab('REC_STATUS').SCHEDULED || !startIso) return false;
  return utcIsoToDate(startIso).getTime() <= Date.now();
}

function recChipFor(status, partial, stopped, starting) {
  if (starting && status === statusVocab('REC_STATUS').SCHEDULED) return REC_CHIP_STARTING;
  if (partial && status === statusVocab('REC_STATUS').COMPLETED) return REC_CHIP_PARTIAL;
  if (stopped && status === statusVocab('REC_STATUS').COMPLETED) return REC_CHIP_STOPPED;
  if (Object.prototype.hasOwnProperty.call(REC_CHIP, status)) return REC_CHIP[status];
  // No trailing fallback that renders a real state: a status added to app/fmt_utils.py and
  // not to the table above would otherwise inherit whichever colour and word sat in the
  // default branch, which is exactly how this page came to call a join "Recorded".
  console.error(`guide: no chip defined for recording status ${status}`);
  return null;
}

function recCssClass(status, partial) {
  const chip = recChipFor(status, partial);
  return chip ? chip.cls : '';
}

// The server's word for a chip, from the one table (app/fmt_utils.py), never a second copy
// in the guide's own casing, which is the thing that drifted. The table is sentence case,
// as the guide's chips are, since dev/changelog/1966.
function recChipWord(status, partial, stopped, starting) {
  const chip = recChipFor(status, partial, stopped, starting);
  if (!chip) return null;
  if (chip.word) return chip.word;
  return recStatusLabel(status) || null;
}

// The chip's meaning is carried by its colour, so it carries a tooltip with a distinct text
// per state rather than relying on the colour alone (DESIGN.md 12.7). The tooltip's heading
// is the chip's own word rather than a second copy of it - typing the two separately is how
// "Converting" ended up over a tooltip headed "Converting" while "Recorded" sat over
// one headed "Recorded" for a phase that had not finished.
//
// `cellPx` is the program cell's drawn width, when there is one. A cell too narrow for the
// icon and the word keeps the icon alone, with the word in the tooltip and the label: the
// clipped "RECORDIN" a phone showed for a program already half over said less than the
// icon does (dev/changelog/1290). The fit is worked out from the badge's own type size
// rather than measured, so drawing a grid never reads layout back once per cell.
const REC_BADGE_CHAR_PX = 6.2;   // .rec-badge: 9px bold uppercase, letter-spacing .04em
const REC_BADGE_ICON_PX = 12;    // the icon and the space after it
const REC_CELL_PAD_PX = 16;      // .guide-program's side padding and borders, both sides

function recBadgeFits(word, hasIcon, cellPx) {
  if (!(cellPx > 0)) return true;
  const need = word.length * REC_BADGE_CHAR_PX + (hasIcon ? REC_BADGE_ICON_PX : 0);
  return need <= cellPx - REC_CELL_PAD_PX;
}

function recStatusBadge(status, partial, stopped, starting, cellPx) {
  const chip = recChipFor(status, partial, stopped, starting);
  const word = recChipWord(status, partial, stopped, starting);
  if (!chip || !word) return '';
  let detail = chip.detail;
  if (chip === REC_CHIP_PARTIAL) {
    detail = `Recorded, but not the whole program: ${partial}\nOpen the recording to see what happened.`;
  } else if (chip === REC_CHIP_STOPPED) {
    detail = `${stopped} The file holds what was recorded up to then.`;
  }
  return recBadgeHtml(chip, word, detail, cellPx);
}

// One chip's markup, for a recording's status and for the failed mark alike.
function recBadgeHtml(chip, word, detail, cellPx) {
  const iconOnly = Boolean(chip.icon) && !recBadgeFits(word, true, cellPx);
  const text = iconOnly ? icon(chip.icon) : (chip.icon ? `${icon(chip.icon)} ${escHtml(word)}` : escHtml(word));
  const tip = `${word}\n${detail}`;
  const label = iconOnly ? ` aria-label="${escHtml(word)}"` : '';
  return `<div class="rec-badge ${chip.badge} tip-plain" data-tip="${escTipAttr(tip)}"${label}>${text}</div>`;
}

// The chip a program gets from `failed_recording_id`: a recording of it failed and nothing
// since has recorded it.
function recFailedBadge(cellPx) {
  return recBadgeHtml(REC_CHIP_FAILED, REC_CHIP_FAILED.word, REC_CHIP_FAILED.detail, cellPx);
}

// A program cell's chip: its recording's status, or the failed mark when it has no recording.
function progRecBadge(prog, cellPx) {
  if (prog.has_recording) {
    return recStatusBadge(prog.recording_status, prog.recording_partial, prog.recording_stopped,
      recStarting(prog.recording_status, prog.recording_start_time), cellPx);
  }
  return prog.failed_recording_id ? recFailedBadge(cellPx) : '';
}

// The classes a program cell takes from its recording, with their leading space. A failed
// program takes none: nothing holds its slot, so the cell stays plain and the chip says it.
function progRecClass(prog) {
  return prog.has_recording
    ? ' has-recording ' + recCssClass(prog.recording_status, prog.recording_partial) : '';
}

// Tooltips travel through an HTML attribute, so newlines are encoded and the shared portal
// tooltip in util.js restores them. For markup only: a `dataset.tip =` takes the plain text.
function escTipAttr(text) {
  return escHtml(text).replace(/\n/g, '&#10;');
}

// ── Tags: highlight badges + include/exclude filter ───────────────────────────

// 12.5: tag dots always take their own line when shown. 12.7: a dot's meaning is carried
// only by colour, so each one gets a tooltip naming the tag and what it implies - and each
// sits in a padded hit wrapper, because a 7px dot is not reliably hoverable.
function tagBadgesHtml(matchedTags) {
  if (!matchedTags || !matchedTags.length) return '';
  const dots = matchedTags.map(t => {
    const tip = `Tag: ${t.name}\nThis program matched your "${t.name}" tag rule, which is why the dot is here.`;
    return `<span class="tag-badge-hit tip-plain" data-tip="${escTipAttr(tip)}">` +
      `<span class="tag-badge-dot" style="background:${escHtml(t.color)}"></span></span>`;
  }).join('');
  return '<div class="tag-badges">' + dots + '</div>';
}

// ── Filter (design/standard.md 4.12, mockup 105, dev/changelog/2116) ─────────
// The programs a grid shows, narrowed by the app's one filter bar (static/js/filter-bar.js):
// Tag, Recording, Marks, Length, Channel, Account, Provider and Rating on the TV Guide, the
// ones about a program alone on a channel's What's on. It replaced the guide's own Tags and
// Length panels. The bar holds the state and programPassesFilter() is the one predicate every
// consumer asks (the dimmer, Collapse gaps, the row height, the empty state, the tag key), so
// a filter added here is added everywhere at once. The grid never re-queries: it filters the
// window it already fetched. A row is {p: program, c: channel}.
let programFilter = null;

function programDurationMinutes(prog) {
  return (new Date(prog.stop_time + 'Z') - new Date(prog.start_time + 'Z')) / 60000;
}

// Five lengths to pick from (mockup 105, dev/changelog/2116): a pick, not a typed bound.
const FILTER_LENGTHS = [
  ['u30', 'Under 30 minutes', m => m < 30],
  ['h1', '30 minutes to an hour', m => m >= 30 && m < 60],
  ['h2', '1 to 2 hours', m => m >= 60 && m < 120],
  ['h3', '2 to 3 hours', m => m >= 120 && m < 180],
  ['o3', 'Over 3 hours', m => m >= 180],
];

// Which Recording value a cell's recording answers to. Every status is named: FAILED and
// ABORTED never reach a cell as ITS recording (REC_CHIP above), and a failed one is
// `failed_recording_id` instead. "Not recording" is not a value: "is not Recording now"
// already asks it (dev/changelog/2116).
const FILTER_REC_KIND = {
  SCHEDULED: 'scheduled',
  IN_PROGRESS: 'now', PAUSED: 'now', RETRYING: 'now',
  CONCATENATING: 'done', ANALYZING: 'done', CONVERTING: 'done', COMPLETED: 'done',
  FAILED: null, ABORTED: null,
};
function filterRecordingKind(prog) {
  if (!prog.has_recording) return prog.failed_recording_id ? 'failed' : null;
  if (!(prog.recording_status in FILTER_REC_KIND)) {
    console.error(`guide: Filter has no Recording value for status ${prog.recording_status}`);
    return null;
  }
  return FILTER_REC_KIND[prog.recording_status];
}

// The accounts a row is matched on, as ids, from the server (`filter_account_ids`): a
// channel row's are every account that carries its stream, a group row's every account of a
// channel the group can record from (routes/guide.py::_group_filter_accounts). A payload without them falls back to the row's own account.
function filterAccountIds(ch) {
  return (ch.filter_account_ids && ch.filter_account_ids.length)
    ? ch.filter_account_ids.map(String) : [String(ch.account_id)];
}
function filterAccounts() { return (EPG_META && EPG_META.accounts) || {}; }
// An account on no provider is its own: named so, never lumped with the others on none.
function filterProviderOf(accountId) {
  const a = filterAccounts()[accountId];
  if (!a) return null;
  return a.provider || `${a.name} (no provider)`;
}

function filterDistinct(xs) {
  return [...new Set(xs.filter(Boolean))].sort((a, b) => a.localeCompare(b));
}
function filterRows() {
  return channelData.flatMap(c => (c.programs || []).filter(p => !p.is_dummy).map(p => ({ p, c })));
}

function filterDimensions() {
  const tags = readBootJson('guide-tags', []);
  const dims = {
    tag: { k: 'tag', label: 'Tag', multi: true,
      values: tags.map(t => ({ v: String(t.id), label: t.name })),
      available: () => tags.length > 0,
      match: (r, v) => (r.p.matched_tags || []).some(t => String(t.id) === v) },
    rec: { k: 'rec', label: 'Recording',
      values: [{ v: 'now', label: 'Recording now' }, { v: 'scheduled', label: 'Scheduled' },
        { v: 'done', label: 'Recorded' }, { v: 'failed', label: 'Failed' }],
      match: (r, v) => filterRecordingKind(r.p) === v },
    mark: { k: 'mark', label: 'Marks', multi: true,
      values: () => filterDistinct(filterRows().flatMap(r => r.p.guide_marks || [])).map(m => ({ v: m, label: m })),
      match: (r, v) => (r.p.guide_marks || []).includes(v) },
    len: { k: 'len', label: 'Length', values: FILTER_LENGTHS.map(([v, label]) => ({ v, label })),
      match: (r, v) => FILTER_LENGTHS.find(l => l[0] === v)[2](programDurationMinutes(r.p)) },
    chan: { k: 'chan', label: 'Channel',
      values: () => channelData.map(c => ({ v: String(c.id), label: c.name })),
      match: (r, v) => String(r.c.id) === v },
    acct: { k: 'acct', label: 'Account',
      values: () => {
        const ids = [...new Set(channelData.flatMap(filterAccountIds))];
        return ids.map(id => ({ v: id, label: (filterAccounts()[id] || {}).name || id }))
          .sort((a, b) => a.label.localeCompare(b.label));
      },
      match: (r, v) => filterAccountIds(r.c).includes(v) },
    prov: { k: 'prov', label: 'Provider',
      values: () => filterDistinct(channelData.flatMap(c => filterAccountIds(c).map(filterProviderOf)))
        .map(x => ({ v: x, label: x })),
      match: (r, v) => filterAccountIds(r.c).some(id => filterProviderOf(id) === v) },
    rating: { k: 'rating', label: 'Rating',
      values: () => filterDistinct(filterRows().map(r => r.p.rating)).map(x => ({ v: x, label: x })),
      match: (r, v) => r.p.rating === v },
  };
  if (EMBED === 'schedules') return schedFilterDimensions();
  const keys = EMBED === 'channel'
    ? ['tag', 'rec', 'mark', 'len', 'rating']
    : ['tag', 'rec', 'mark', 'len', 'chan', 'acct', 'prov', 'rating'];
  return keys.map(k => dims[k]);
}

// Built once the page's markup is in, before the first render. A page with no Filter keeps
// programFilter null. A group's What's on filters its schedules, not programs: its bar's rows
// are the schedules, and guide-schedules.js reads the bar into the card's own two controls.
function buildProgramFilter() {
  const chips = document.getElementById('guide-fchips');
  const menu = document.getElementById('guide-fmenu');
  if (!chips || !menu || typeof createFilterBar !== 'function') return;
  const schedules = EMBED === 'schedules';
  programFilter = createFilterBar({
    chipsEl: chips, menuEl: menu, dims: filterDimensions(),
    rows: schedules ? () => schedPayload().rows : filterRows,
    multiWord: schedules ? 'Schedules' : 'Programs',
    note: schedules ? 'Different filters are an "and".'
      : 'Different filters are an "and". Tags and marks can ask for any or all of the ones picked.',
    onChange: () => { if (schedules) schedFromBar(programFilter); renderGuide(); },
  });
}

// The bar itself, for a page script or a test driver: `programFilter` is a script-level `let`.
function guideFilterBar() { return programFilter; }

// Whether the bar holds any filter at all; programFilterActive() is whether it filters
// programs, which a group's What's on (its bar picks schedules) never does.
function filterBarOn() {
  return !!programFilter && programFilter.count() > 0;
}
function programFilterActive() {
  return EMBED !== 'schedules' && filterBarOn();
}

function programPassesFilter(prog, ch) {
  return !programFilterActive() || programFilter.matches({ p: prog, c: ch });
}

// The line under the toolbar while a search or a filter is on: the search box narrows what
// the grid holds, and this goes to the Programs search over every channel, the box's words
// carried as `q`.
function syncSearchAll(terms) {
  const line = document.getElementById('guide-searchall');
  if (!line) return;
  const box = document.getElementById('guide-search');
  const words = box ? box.value.trim() : '';
  const on = !!words || filterBarOn();
  const was = line.hidden;
  line.hidden = !on;
  if (on) {
    const base = line.dataset.url || '';
    const href = words ? `${base}${base.includes('?') ? '&' : '?'}q=${encodeURIComponent(words)}` : base;
    const channel = line.dataset.scope === 'channel';
    const group = line.dataset.scope === 'group';
    const what = channel
      ? (words ? `Searching this row's ${WINDOW_DAYS} days for "${words}".` : `Filtering this row's ${WINDOW_DAYS} days.`)
      : group
        ? (words ? `Searching this merged channel's ${WINDOW_DAYS} days for "${words}".` : 'Filtering this merged channel\'s schedules.')
        : (words ? `Searching the ${channelData.length} rows of your guide for "${words}".`
          : `Filtering the ${channelData.length} rows of your guide.`);
    line.innerHTML = `${icon('search')}<span>${escHtml(what)}</span>` +
      `<a href="${escHtml(href)}">${channel ? 'Search this channel\'s whole guide' : 'Search whole guide'} ${icon('forward')}</a>`;
  }
  if (was !== line.hidden && typeof measureToolbarHeight === 'function') measureToolbarHeight();
  return terms;
}

// ── Program rows ─────────────────────────────────────────────────────────────

// Rows are addressed by channel id, never by index: the sort control reorders the row nodes,
// so DOM order and channelData order legitimately differ.
function channelRowFor(id) {
  return document.querySelector(`.guide-channel-row[data-channel-id="${id}"]`);
}

function programRowFor(id) {
  return document.querySelector(`.guide-row[data-channel-id="${id}"]`);
}

// ── The recordings under the pointer (mockup 105, dev/changelog/2117) ──────────
//
// A recording is drawn as a band behind the cells and an outline over them, one piece per
// stretch of the axis it covers (one, or one per segment with Collapse gaps on), each piece
// carrying its recording's id. What the pointer is over is read from those pieces, so it holds
// on both axes with no time arithmetic: the recordings whose piece spans the pointer's x.

function appendRecordingPiece(row, rec, leftPx, widthPx) {
  const status = ' ' + recCssClass(rec.status, rec.partial);
  ['guide-recording-band', 'guide-recording-outline'].forEach(cls => {
    const el = document.createElement('div');
    el.className = cls + status;
    el.dataset.recId = rec.id;
    el.style.left  = leftPx + 'px';
    el.style.width = widthPx + 'px';
    row.appendChild(el);
  });
}

function channelOfRow(row) {
  return row ? channelData.find(c => String(c.id) === row.dataset.channelId) || null : null;
}

// The recordings running at `px` (from the row's left edge), earliest first. Pieces are
// [left, right), so where one recording ends and the next starts the point is the next one's;
// where two overlap, both.
function recordingsAt(row, ch, px) {
  const ids = new Set();
  row.querySelectorAll('.guide-recording-band').forEach(el => {
    const left = parseFloat(el.style.left);
    const right = left + parseFloat(el.style.width);
    if (px >= left && px < right) ids.add(el.dataset.recId);
  });
  return (ch.recordings || []).filter(r => ids.has(String(r.id)))
    .sort((a, b) => utcIsoToDate(a.start_time) - utcIsoToDate(b.start_time));
}

const rowPx = (row, e) => e.clientX - row.getBoundingClientRect().left;

// Hovering lights what is under the pointer: each recording running there, its band and
// outline together on every piece of it, and the cell under the pointer keeps its resting look
// so it does not read as the one thing a click acts on. Off a recording, a cell's own hover is
// the only light. `litKey` keeps a move inside the same recordings from redrawing them; a
// render clears it, since the pieces it lit are gone.
let litKey = '';
function lightRecordings(row, ids, cell) {
  const key = row && ids.size ? `${row.dataset.channelId}:${[...ids].sort().join(',')}` : '';
  document.querySelectorAll('.guide-program.on-rec').forEach(el => {
    if (el !== cell || !key) el.classList.remove('on-rec');
  });
  if (key && cell) cell.classList.add('on-rec');
  if (key === litKey) return;
  litKey = key;
  document.querySelectorAll('.guide-recording-band.is-lit, .guide-recording-outline.is-lit')
    .forEach(el => el.classList.remove('is-lit'));
  if (!key) return;
  row.querySelectorAll('.guide-recording-band, .guide-recording-outline').forEach(el => {
    if (ids.has(el.dataset.recId)) el.classList.add('is-lit');
  });
}

function onGridPointer(e) {
  const row = e.target.closest ? e.target.closest('.guide-row') : null;
  const ch = channelOfRow(row);
  const cell = row ? e.target.closest('.guide-program') : null;
  const ids = ch ? new Set(recordingsAt(row, ch, rowPx(row, e)).map(r => String(r.id))) : new Set();
  lightRecordings(ch ? row : null, ids, cell);
}

// What each recording offers at the click, by its status. Every status is named: FAILED and
// ABORTED never reach a row's recordings (app/routes/guide.py), and would open their page.
function recordingChoice(rec) {
  const RS = statusVocab('REC_STATUS');
  switch (rec.status) {
    case RS.SCHEDULED:
      return { kind: 'edit', label: 'Edit recording', ic: 'edit-recording' };
    case RS.IN_PROGRESS:
    case RS.PAUSED:
    case RS.RETRYING:
      return { kind: 'edit', label: 'Recording controls', ic: 'rec-controls' };
    case RS.CONCATENATING:
    case RS.ANALYZING:
    case RS.CONVERTING:
    case RS.COMPLETED:
    case RS.FAILED:
    case RS.ABORTED:
      return { kind: 'page', label: 'Recording page', ic: 'recordings' };
    default:
      console.error('guide: recording status the click does not name:', rec.status);
      return { kind: 'page', label: 'Recording page', ic: 'recordings' };
  }
}

// A recording opens on the program it starts on, so the dialog's times and name are that
// recording's, not the program the click landed on.
function programOfRecording(rec, ch, fallback) {
  const t = utcIsoToDate(rec.start_time);
  const p = (ch.programs || []).find(q => !q.is_dummy
    && utcIsoToDate(q.start_time) <= t && t < utcIsoToDate(q.stop_time)) || fallback;
  if (p.has_recording && p.recording_id === rec.id) return p;
  return {
    ...p, has_recording: true, recording_id: rec.id, recording_status: rec.status,
    recording_start_time: rec.start_time, recording_stop_time: rec.stop_time,
    recording_partial: rec.partial || null, recording_profile_id: rec.profile_id,
    recording_move_when_full: rec.move_when_account_full, recording_name: rec.name,
  };
}

function recordingName(rec, ch) {
  if (rec.name) return rec.name;
  const t = utcIsoToDate(rec.start_time);
  const p = (ch.programs || []).find(q => !q.is_dummy && utcIsoToDate(q.stop_time) > t);
  return (p && p.title) || ch.name;
}

let recOrProgramMenu = null;
// A click on a program where a recording runs asks, every time, what to open: each recording
// there, then the program itself. On a phone the same list is a bottom sheet.
function openRecOrProgram(e, prog, ch, recs) {
  const clock = iso => fmtTimeTz(utcIsoToDate(iso));
  const items = recs.map((r, i) => {
    const c = recordingChoice(r);
    return {
      act: `rec${i}`, ic: c.ic, sub: `${clock(r.start_time)} to ${clock(r.stop_time)}`,
      label: `${c.label}: ${recordingName(r, ch)}`,
      href: c.kind === 'page' ? GUIDE_CONFIG.recDetailUrlBase + r.id : null,
    };
  });
  items.push({ sep: true }, {
    act: 'prog', ic: 'airings', label: `This program: ${prog.title || ch.name}`,
    sub: `${clock(prog.start_time)} to ${clock(prog.stop_time)}`,
  });
  const run = act => {
    if (act === 'prog') { openProgramChooser(prog, ch); return; }
    const rec = recs[Number(act.slice(3))];
    if (rec) openModal(programOfRecording(rec, ch, prog), ch);
  };
  const title = recs.length > 1 ? 'Two recordings meet here' : 'Open the recording or the program?';
  if (isPhone()) {
    openMenuSheet(items.map(it => (it.sep ? it
      : { act: it.act, href: it.href || undefined, label: `${it.label} (${it.sub})` })),
    { title, onAct: run });
    return;
  }
  closeMenus();
  if (!recOrProgramMenu) {
    recOrProgramMenu = document.createElement('div');
    recOrProgramMenu.className = 'menu pop-left guide-which';
    recOrProgramMenu.id = 'guide-which';
    const pin = document.createElement('div');
    pin.id = 'guide-which-at';
    document.body.append(pin, recOrProgramMenu);
    recOrProgramMenu.addEventListener('click', ev => {
      const b = ev.target.closest('button[data-which]');
      if (b) recOrProgramMenu._run(b.dataset.which);
    });
  }
  recOrProgramMenu._run = run;
  recOrProgramMenu.innerHTML = `<div class="pop-title">${escHtml(title)}</div>` + items.map(it => {
    if (it.sep) return '<div class="sep"></div>';
    const inner = `${icon(it.ic)}<span><b>${escHtml(it.label)}</b><small>${escHtml(it.sub)}</small></span>`;
    return it.href
      ? `<a class="menu-item" href="${escHtml(it.href)}">${inner}</a>`
      : `<button type="button" class="menu-item" data-which="${it.act}">${inner}</button>`;
  }).join('');
  const pin = document.getElementById('guide-which-at');
  pin.style.left = `${e.clientX}px`;
  pin.style.top = `${e.clientY}px`;
  recOrProgramMenu.classList.add('open');
  positionMenu(recOrProgramMenu, pin);
  syncScrollLock();
  // After the lock, never before: pinning the body puts window.scrollY at 0, and a baseline
  // taken first reads that as the page having moved and closes the menu as it opens.
  recOrProgramMenu._scrollAt = gridScrollAt();
}

// The menu is pinned to a point, which never moves, so util.js's scroll close (which watches
// the trigger) cannot see the grid scroll under it: this closes it when the grid or the page
// has actually moved since it opened, never on a scroll event alone.
function gridScrollAt() {
  const area = document.getElementById('guide-program-area');
  return `${window.scrollX},${window.scrollY},${area ? area.scrollLeft : 0},${area ? area.scrollTop : 0}`;
}
document.addEventListener('scroll', e => {
  const m = recOrProgramMenu;
  if (!m || !m.classList.contains('open')) return;
  if (e.target && e.target.closest && e.target.closest('#guide-which')) return;
  if (gridScrollAt() !== m._scrollAt) closeMenus();
}, { capture: true, passive: true });

// The one click of a program cell on both render paths, a group's What's on included
// (mockup 105, dev/changelog/2118), which first says so when nothing records from its group.
function programClicked(e, prog, ch) {
  if (EMBED === 'schedules' && !schedCanRecord()) return;
  const row = e.currentTarget.closest('.guide-row');
  const recs = row ? recordingsAt(row, ch, rowPx(row, e)) : [];
  if (!recs.length) { openProgramChooser(prog, ch); return; }
  // util.js closes an open menu on any click that bubbles to the document.
  e.stopPropagation();
  openRecOrProgram(e, prog, ch, recs);
}

// One builder for a program cell's inner markup, shared by the normal and collapsed render
// paths so the enabled field set can never differ between them. Field order is fixed by
// DESIGN.md 12.5: recording chip, title, subtitle, description, time line, tag dots.
function programCellHtml(prog, ch, cellPx) {
  return cellActiveFields(prog).map(f => cellFieldHtml(f, prog, ch, cellPx)).join('');
}

function cellFieldHtml(field, prog, ch, cellPx) {
  switch (field) {
    case 'rec_status': return progRecBadge(prog, cellPx);
    case 'title':      return `<div class="guide-program-title">${escHtml(prog.title || ch.name)}</div>`;
    case 'subtitle':   return `<div class="guide-program-subtitle">${escHtml(prog.sub_title)}</div>`;
    case 'description':return `<div class="guide-program-desc">${escHtml(prog.description)}</div>`;
    case 'time':       return `<div class="guide-program-time">${escHtml(programTimeLine(prog))}</div>`;
    case 'tag_dots':   return tagBadgesHtml(prog.matched_tags);
    // No trailing default that renders something: a field cellActiveFields() admitted but
    // this switch does not know about is a bug, and a silent '' would hide it while the row
    // height already reserved a line for it (CLAUDE.md: states are enumerated).
  }
  console.error(`guide: no renderer for cell field ${field}`);
  return '';
}

// Start / end / duration are three separate settings that share one line (12.3's Time group).
// Returns '' when all three are off, so the line reserves no space (12.5).
function programTimeLine(prog) {
  const fmt = iso => fmtTimeTz(utcIsoToDate(iso));
  const bits = [];
  if (LAYOUT.start_time && LAYOUT.end_time) {
    bits.push(`${fmt(prog.start_time)} - ${fmt(prog.stop_time)}`);
  } else if (LAYOUT.start_time) {
    bits.push(fmt(prog.start_time));
  } else if (LAYOUT.end_time) {
    bits.push(`until ${fmt(prog.stop_time)}`);
  }
  if (LAYOUT.duration) {
    const mins = Math.round((new Date(prog.stop_time + 'Z') - new Date(prog.start_time + 'Z')) / 60000);
    bits.push(fmtDur(mins * 60, false));   // the static DESIGN.md 9.1 form, not a live ticker
  }
  return bits.join('  ·  ');
}

function renderProgramRows() {
  const totalMin = (windowEnd - windowStart) / 60000;

  channelData.forEach(ch => {
    const row = programRowFor(ch.id);
    if (!row) return;
    row.innerHTML = '';
    row.style.width = (totalMin * PIXELS_PER_MINUTE) + 'px';

    // Recording band + outline: band fills gaps behind cells; outline provides a unified border on top
    // A channel can have multiple recordings scheduled in the visible window, so draw one band per recording.
    (ch.recordings || []).forEach(rec => {
      const recStart = new Date(rec.start_time + 'Z');
      const recStop  = new Date(rec.stop_time  + 'Z');
      const bandLeftMin  = Math.max(0, (recStart - windowStart) / 60000);
      const bandRightMin = Math.min(totalMin, (recStop - windowStart) / 60000);
      if (bandRightMin > bandLeftMin) {
        const leftPx  = bandLeftMin * PIXELS_PER_MINUTE;
        const widthPx = (bandRightMin - bandLeftMin) * PIXELS_PER_MINUTE;

        appendRecordingPiece(row, rec, leftPx, widthPx);
      }
    });

    (ch.programs || []).forEach((prog, progIdx) => {
      const pStart = new Date(prog.start_time + 'Z');
      const pStop  = new Date(prog.stop_time  + 'Z');

      // Clamp to window edges for positioning
      const visStartMin = Math.max(0, (pStart - windowStart) / 60000);
      const visStopMin  = Math.min(totalMin, (pStop - windowStart) / 60000);
      if (visStopMin <= visStartMin) return;

      const leftPx  = visStartMin * PIXELS_PER_MINUTE;
      const widthPx = Math.max(2, (visStopMin - visStartMin) * PIXELS_PER_MINUTE - 2);

      const el = document.createElement('div');
      el.className = 'guide-program' + progRecClass(prog) + (prog.is_dummy ? ' is-dummy' : '');
      if (widthPx < 60) el.classList.add('narrow');
      el.style.left  = leftPx + 'px';
      el.style.width = widthPx + 'px';
      el.dataset.progIdx = progIdx;

      // Precise partial highlight: clip gradient to actual recording bounds
      if (prog.has_recording && prog.recording_start_time) {
        const recStart = new Date(prog.recording_start_time + 'Z');
        const recStop  = new Date(prog.recording_stop_time  + 'Z');
        const overlapStart = Math.max(pStart.getTime(), recStart.getTime());
        const overlapEnd   = Math.min(pStop.getTime(),  recStop.getTime());
        // Gradient percentages must be relative to the element's visible span (clamped to
        // window edges), not the full program duration - otherwise left-clipped programs
        // (start before window) produce a fill that begins too far to the right.
        const elemStart    = Math.max(pStart.getTime(), windowStart.getTime());
        const elemEnd      = Math.min(pStop.getTime(),  windowEnd.getTime());
        const elemDuration = elemEnd - elemStart;
        const leftPct  = ((overlapStart - elemStart) / elemDuration * 100).toFixed(2);
        const rightPct = ((overlapEnd   - elemStart) / elemDuration * 100).toFixed(2);
        el.style.setProperty('--rec-left',  leftPct  + '%');
        el.style.setProperty('--rec-right', rightPct + '%');
      }

      el.innerHTML = programCellHtml(prog, ch, widthPx);

      // A schedule's cell records from the group's own row, never from the channel the card
      // happened to show (guide-schedules.js::schedCanRecord()).
      if (EMBED === 'schedules') schedDecorateCell(el, prog, ch);
      el.addEventListener('click', e => programClicked(e, prog, ch));
      row.appendChild(el);
    });
    if (EMBED === 'schedules') schedRowExtras(row, ch, totalMin);
  });
}

// ── Midnight lines ───────────────────────────────────────────────────────────

function renderMidnightLines() {
  document.querySelectorAll('.guide-midnight-line').forEach(el => el.remove());
  // Appended to guide-program-area (not guide-program-rows) and spans its full height via
  // top:0/bottom:0, so the line runs through the day bar and time header too, not just the rows.
  const area = document.getElementById('guide-program-area');
  if (!area || !windowStart) return;

  const boundaries = getDayBoundariesInWindow();
  // Every boundary's `end` (except the window's own clipped end, i.e. the last segment) is an
  // actual midnight crossing - the window itself doesn't start or end on one.
  for (let i = 0; i < boundaries.length - 1; i++) {
    const midnight = boundaries[i].end;
    const offsetMin = (midnight - windowStart) / 60000;
    const line = document.createElement('div');
    line.className = 'guide-midnight-line';
    line.style.left = (offsetMin * PIXELS_PER_MINUTE) + 'px';
    area.appendChild(line);
  }
}

// ── Now line ─────────────────────────────────────────────────────────────────

function updateNowLine() {
  document.querySelectorAll('.guide-now-line').forEach(el => el.remove());
  // A collapsed axis is not real time, so a real-time offset would land on the wrong block.
  if (isCollapseActive() && collapsedSegments.length) return;

  const now = new Date();
  if (now <= windowStart || now >= windowEnd) return;

  const offsetMin = (now - windowStart) / 60000;
  const leftPx = offsetMin * PIXELS_PER_MINUTE;

  const line = document.createElement('div');
  line.className = 'guide-now-line';
  line.style.left = leftPx + 'px';

  const rows = document.getElementById('guide-program-rows');
  if (rows) rows.appendChild(line);
}

// The scroll-position readouts live in the .timenav segmented control now (12.2);
// only its debounce timer survives from the standalone label pair that preceded it.
let labelDebounce = null;

// ── Segmented-control readout + day picker (DESIGN.md 12.2 as amended) ────────

// Live output: the day and time range currently on screen, read from scroll position. It is
// never replaced by an input - clicking it opens the day picker below instead.
let readoutView = null;   // the grid's scroll position and width when it was last on screen
function updateReadout() {
  const dayEl = document.getElementById('guide-readout-day');
  const timeEl = document.getElementById('guide-readout-time');
  if (!dayEl || !timeEl) return;

  if (isCollapseActive() && collapsedSegments.length) {
    const n = collapsedSegments.length;
    dayEl.textContent = `${n} matching block${n === 1 ? '' : 's'}`;
    timeEl.textContent = n === 1
      ? fmtDateTz(collapsedSegments[0].start, { weekday: 'short', month: 'short', day: 'numeric' })
      : 'multiple dates';
    return;
  }

  const area = document.getElementById('guide-program-area');
  // While a filter that matches nothing hides the grid (showEmptyState) the area measures
  // zero wide, which would read as one time twice. The span last seen stands until the grid
  // is back.
  if (area && area.clientWidth > 0) readoutView = { scrollLeft: area.scrollLeft, viewWidth: area.clientWidth };
  if (!readoutView) return;
  const { scrollLeft, viewWidth } = readoutView;
  const visStart = new Date(windowStart.getTime() + (scrollLeft / PIXELS_PER_MINUTE) * 60000);
  const visEnd = new Date(visStart.getTime() + (viewWidth / PIXELS_PER_MINUTE) * 60000);

  const fmtTime = dt => fmtTimeTz(dt);
  const fmtDay = dt => fmtDateTz(dt);

  const startDay = fmtDay(visStart);
  const endDay = fmtDay(visEnd);
  dayEl.textContent = startDay === endDay ? startDay : `${startDay} - ${endDay}`;
  timeEl.textContent = `${fmtTime(visStart)} - ${fmtTime(visEnd)}`;
}

// The day list is generated from the rendered window, so it is capped to it and carries no
// typed day count (12.1). Today jumps to now; every other day jumps to its start.
function renderDayPicker() {
  const pop = document.getElementById('guide-daypicker');
  if (!pop) return;
  const todayKey = dayKey(new Date());
  const rows = getDayBoundariesInWindow().map(({ start }) => {
    const isToday = dayKey(start) === todayKey;
    const label = fmtDateTz(start);
    return `<button type="button" class="guide-pop-row${isToday ? ' is-active' : ''}" ` +
      `data-jump="${start.toISOString()}"${isToday ? ' data-jump-now="1"' : ''}>` +
      `${escHtml(label)}${isToday ? '<span class="guide-pop-row-arrow">Today</span>' : ''}</button>`;
  }).join('');
  pop.innerHTML = '<h4>Jump to day</h4>' + rows;
}

function dayKey(date) {
  return tzDayKey(date);
}

function jumpToInstant(date) {
  const area = document.getElementById('guide-program-area');
  if (!area || !windowStart) return;
  const px = ((date - windowStart) / 60000) * PIXELS_PER_MINUTE;
  area.scrollLeft = Math.max(0, px);
}

// The channel column's ONE click handler. Desktop navigates to the channel's (or group's)
// detail page as it always has; at phone widths 13.1 makes the cell a tap target opening
// the channel sheet instead, because the mini-column has no room for the health score, the
// plain-language why, the tech readout or the owning account.
//
// Both behaviours live in this single listener on purpose. They started as two listeners on
// the same element and both fired on the same click - the sheet opened and the navigation
// immediately blew it away. That is the "one region, one updater" rule in CLAUDE.md, and a
// second listener gated to the other breakpoint would leave the trap set for the next
// person. Delegated on the column, because applySort() reorders the rows and
// renderChannelColumn() rewrites their contents on every render.
function wireChannelTaps() {
  const col = document.getElementById('guide-channel-col');
  if (!col) return;
  // The schedules card's column cells open the schedule's details on every width - they
  // are not channels, and the card is already on the group's page.
  if (EMBED === 'schedules') {
    col.addEventListener('click', e => {
      const row = e.target.closest('.guide-channel-row[data-sched]');
      if (row) schedOpenDetails(row.dataset.sched);
    });
    return;
  }
  col.addEventListener('click', e => {
    const row = e.target.closest('.guide-channel-row');
    if (!row || !isMobileGuide()) return;
    const ch = channelData.find(c => String(c.id) === row.dataset.channelId);
    if (ch) openChannelSheet(ch);
  });
  bindNavClicks(col, e => {
    const row = e.target.closest('.guide-channel-row');
    if (!row || isMobileGuide()) return null;
    // Group rows carry a synthetic 'g<id>' channel-id; they navigate to the group detail
    // page, not /channels/<id> (which would 404 on the 'g<id>' string).
    if (row.dataset.groupId) return GUIDE_CONFIG.groupDetailUrlBase + row.dataset.groupId;
    return row.dataset.channelId ? GUIDE_CONFIG.chDetailUrlBase + row.dataset.channelId : null;
  });
}

function wireDayPicker() {
  const readout = document.getElementById('guide-readout');
  const pop = document.getElementById('guide-daypicker');
  if (!readout || !pop) return;

  readout.addEventListener('click', e => {
    e.stopPropagation();
    // Same behaviour, two presentations: a popover anchored under the readout on desktop,
    // a bottom sheet at phone widths (13.3).
    if (isMobileGuide()) { openDaySheet(); return; }
    closePopovers(pop);
    renderDayPicker();
    pop.hidden = !pop.hidden;
    syncScrollLock();
  });
  document.addEventListener('click', e => {
    if (e.target !== readout && !readout.contains(e.target) && !pop.contains(e.target)) {
      pop.hidden = true;
      syncScrollLock();
    }
  });
  pop.addEventListener('click', e => {
    const row = e.target.closest('[data-jump]');
    if (!row) return;
    if (row.dataset.jumpNow) scrollToNow();
    else jumpToInstant(new Date(row.dataset.jump));
    pop.hidden = true;
    syncScrollLock();
    updateReadout();
  });
}

// ── Mobile bottom sheets (DESIGN.md 13.10) ───────────────────────────────────
//
// Touch has no hover, so every 12.7 tooltip surface on the grid becomes a tap target
// opening a sheet (13.1). The sheets - channel, day picker, Layout - go through
// util.js's buildModal(), which style.css already renders as a bottom sheet at ≤960px
// (9.6). That is deliberately NOT a second overlay component: a guide-local sheet would
// duplicate the backdrop, Esc handling and scroll behaviour the modal already has.
//
// A program cell is the exception, and always was the odd one out: its sheet only ever
// described the program and then handed off to the record modal, which now carries that
// description itself, so a tap goes straight there on every width (dev/changelog/1050).

let openSheetEl = null;

function openSheet(opts) {
  closeSheet();
  openSheetEl = buildModal(Object.assign({
    panelClass: 'guide-sheet',
    onClose: () => { openSheetEl = null; },
  }, opts));
  return openSheetEl;
}

function closeSheet() {
  if (openSheetEl && openSheetEl.closeModal) openSheetEl.closeModal();
  openSheetEl = null;
}

function sheetLine(label, value) {
  if (!value) return '';
  return `<div class="info-line"><span class="info-lbl">${escHtml(label)}</span>` +
    `<span class="info-val">${escHtml(value)}</span></div>`;
}

// 13.10's channel sheet: the health state in plain language with its number, the tech
// readout the mobile column does not have room for, the owning account, and the way out to
// the channel's own page.
function openChannelSheet(ch) {
  const state = healthState(ch);
  const score = effectiveHealthScore(ch);
  const n = ch.health_score_sample_count || 0;

  let why;
  if (state === 'untested') {
    why = 'This channel has no health score yet. Run a health check to measure it.';
  } else if (ch.last_test_status === statusVocab('TEST_STATUS').FAILED) {
    why = `The most recent health check FAILED.${ch.last_test_error_detail ? ' ' + ch.last_test_error_detail : ''}`;
  } else if (ch.last_test_error_detail) {
    why = ch.last_test_error_detail;
  } else {
    why = `Lifetime score over ${n} observation${n === 1 ? '' : 's'}.`;
  }

  const detailUrl = ch.is_group
    ? GUIDE_CONFIG.groupDetailUrlBase + ch.group_id
    : GUIDE_CONFIG.chDetailUrlBase + ch.id;

  const body =
    `<div class="guide-sheet-health hb-${state === 'untested' ? 'none' : state}">` +
    `${state === 'untested' ? '--' : score}<span>/100</span></div>` +
    `<p class="info-sub">${escHtml(healthBandName(score))} - ${escHtml(why)}</p>` +
    sheetLine('Stream', channelTechText(ch)) +
    sheetLine('Account', ch.account_name || '') +
    (ch.lifecycle === 'missing'
      ? sheetLine('Status', `Missing since ${ch.lifecycle_date} - no longer seen in ${ch.account_name || 'this account'}'s synced feed.${replacementHint(ch, true)}`)
      : ch.lifecycle_unlisted
        ? sheetLine('Status', `Not in the last sync - ${ch.account_name || 'this account'}'s last sync did not list it.${replacementHint(ch, true)}`)
        : '') +
    (ch.is_group ? sheetLine('Merged channel', `${counted(ch.member_count || 0, 'channel')}, recording from ${ch.active_channel_name || '-'}`) : '') +
    (ch.is_group ? sheetLine('Listings', groupListingsText(ch)) : '');

  openSheet({
    title: ch.name,
    body,
    footer: [{ label: ch.is_group ? 'Open merged channel' : 'Open channel', class: 'btn btn-primary',
      onClick: () => { window.location.href = detailUrl; return false; } }],  // nav-ok: modal button
  });
}

// Whether the last health check left stream details to show.
function hasStreamDetails(ch) {
  return ch.last_test_status === statusVocab('TEST_STATUS').COMPLETED &&
    !!(ch.last_test_resolution || ch.last_test_fps || ch.last_test_bitrate_kbps || ch.last_test_audio_codec);
}

// What row two says when there are no stream details, as [label, tooltip]. It names WHY, so
// the line explains itself without a hover - a bare "no stream data" beside the `--` badge
// left a first-time user unable to tell what either meant (12.4, dev/changelog/1276).
function noStreamDetailsText(ch) {
  const st = statusVocab('TEST_STATUS');
  switch (ch.last_test_status) {
    case st.FAILED:
      return ['last check failed',
        'No stream details\nThe most recent health check on this channel failed, so nothing was measured.'];
    case st.CANCELLED:
      return ['last check cancelled',
        'No stream details\nThe most recent health check on this channel was cancelled before it measured anything.'];
    case st.COMPLETED:
      return ['no stream details',
        'No stream details\nThe last health check passed but the stream reported no resolution, frame rate, bitrate or audio.'];
    case null:
    case undefined:
      return ['not tested yet',
        'No stream details\nResolution, frame rate, bitrate and audio are measured by a health check, and this channel has not had one yet.'];
    default:
      return ['no stream details', `No stream details\nThe last health check ended as ${ch.last_test_status}.`];
  }
}

// The tech readout as plain text for the sheet. Same wording as the desktop column's row two
// (12.4) so the two surfaces never describe the same channel differently.
function channelTechText(ch) {
  if (!hasStreamDetails(ch)) return noStreamDetailsText(ch)[0];
  const bits = [];
  if (ch.last_test_resolution) {
    const height = ch.last_test_resolution.split('x')[1];
    bits.push(height ? `${height}p` : ch.last_test_resolution);
  }
  if (ch.last_test_fps) bits.push(`${Math.round(ch.last_test_fps)}fps`);
  if (ch.last_test_bitrate_kbps) bits.push(fmtBitrate(ch.last_test_bitrate_kbps, 1));
  if (ch.last_test_audio_codec) {
    bits.push(ch.last_test_audio_channels
      ? `${ch.last_test_audio_codec} ${ch.last_test_audio_channels}ch`
      : ch.last_test_audio_codec);
  }
  return bits.join('  ·  ');
}

// The date picker as a sheet (13.3). Same generated day list as the desktop popover - it is
// capped to the rendered window and carries no typed day count (12.1).
function openDaySheet() {
  const todayKey = dayKey(new Date());
  const rows = getDayBoundariesInWindow().map(({ start }) => {
    const isToday = dayKey(start) === todayKey;
    const label = fmtDateTz(start);
    return `<button type="button" class="guide-sheet-row${isToday ? ' is-active' : ''}" ` +
      `data-jump="${start.toISOString()}"${isToday ? ' data-jump-now="1"' : ''}>` +
      `${escHtml(label)}${isToday ? '<span class="guide-sheet-row-note">Today</span>' : ''}</button>`;
  }).join('');

  const sheet = openSheet({ title: 'Jump to', body: rows });
  sheet.addEventListener('click', e => {
    const row = e.target.closest('[data-jump]');
    if (!row) return;
    if (row.dataset.jumpNow) scrollToNow();
    else jumpToInstant(new Date(row.dataset.jump));
    closeSheet();
    updateReadout();
  });
}

// 13.6's Layout sheet, in the order the section specifies: channel-column style, sort, grid
// behavior, then the program cell fields with their reorder arrows. Writes the same LAYOUT
// object and the same /api/user-prefs plumbing the desktop popover uses - only mobile's own
// pref key differs (12.3 as amended).
function openLayoutSheet() {
  const sheet = openSheet({ title: 'Layout', body: layoutSheetHtml() });

  const rerender = (full) => {
    saveLayout();
    if (full) sheet.querySelector('.modal-body').innerHTML = layoutSheetHtml();
    renderGuide();
  };

  // Delegated on the sheet, not bound per control: rebuilding the body for a reorder or a
  // sort change replaces every node inside it, and per-element listeners would survive
  // exactly one interaction (CLAUDE.md - the guide rebuilds its DOM, so bind by delegation).
  sheet.addEventListener('change', e => {
    const sel = e.target.closest('[data-sort-select]');
    if (sel) {
      if (sel.value !== sortKey) setSort(sel.value);
      rerender(true);
      return;
    }
    const cb = e.target.closest('input[data-layout]');
    if (!cb) return;
    LAYOUT[cb.dataset.layout] = cb.checked;
    if (cb.dataset.layout === 'show_failed') applyShowFailed();
    if (cb.dataset.layout === 'ch_logo_only') applyChannelColumnStyle();
    if (cb.dataset.layout === 'collapse_gaps') {
      const area = document.getElementById('guide-program-area');
      if (LAYOUT.collapse_gaps) { if (area) area.scrollLeft = 0; } else { scrollToNow(); }
    }
    rerender(false);
  });

  sheet.addEventListener('click', e => {
    const move = e.target.closest('[data-move]');
    if (move) {
      moveCellField(move.dataset.field, Number(move.dataset.move));
      rerender(true);
      return;
    }
    if (e.target.closest('[data-sort-dir]')) {
      setSort(sortKey);   // the active key flips direction (13.7, shared with desktop)
      rerender(true);
    }
  });
}

function layoutSheetHtml() {
  const spec = sortSpec();
  const cb = (key, label) =>
    `<label class="guide-sheet-cb"><input type="checkbox" data-layout="${key}"` +
    `${LAYOUT[key] ? ' checked' : ''}> ${escHtml(label)}</label>`;

  // The schedules card offers no recording chip or tag dots: its rows are schedules, and a
  // recording is the group's, drawn on its own row.
  const order = EMBED === 'schedules'
    ? cellFieldOrder().filter(f => f === 'title' || f === 'subtitle' || f === 'time')
    : cellFieldOrder();
  const fieldLabel = {
    rec_status: 'Recording status', title: 'Title', subtitle: 'Subtitle / episode',
    time: 'Time', tag_dots: 'Matched-tag dots',
  };
  const fieldRows = order.map((f, i) => {
    const fixed = f === 'title';
    const on = fixed || !!LAYOUT[f === 'time' ? 'start_time' : f];
    // `time` is the composite start/end/duration line, so its checkbox drives start_time -
    // the field the mobile default preset turns on (13.9).
    const key = f === 'time' ? 'start_time' : f;
    return `<div class="guide-sheet-fld">` +
      `<label class="guide-sheet-cb${fixed ? ' is-fixed' : ''}">` +
      `<input type="checkbox" ${fixed ? 'checked disabled' : `data-layout="${key}"${on ? ' checked' : ''}`}> ` +
      `${escHtml(fieldLabel[f])}${fixed ? ' <span class="guide-sheet-note">(always)</span>' : ''}</label>` +
      `<span class="guide-sheet-move">` +
      `<button type="button" data-move="-1" data-field="${f}"${i === 0 ? ' disabled' : ''} aria-label="Move up">${icon('move-up')}</button>` +
      `<button type="button" data-move="1" data-field="${f}"${i === order.length - 1 ? ' disabled' : ''} aria-label="Move down">${icon('move-down')}</button>` +
      `</span></div>`;
  }).join('');

  // The schedules embed's sheet is its own: the fold, then the cell fields it offers.
  if (EMBED === 'schedules') return schedLayoutSheetHtml(cb, fieldRows);

  // The single-channel embed's sheet is the desktop popover's subset, for the same reason:
  // the channel column, the sort and "Include failed channels" all act on a list of
  // channels this card does not have. The hint says so rather than leaving their absence to
  // be noticed, and it is the one place the two sheets' copy diverges.
  const single = EMBED === 'channel';
  const channelParts = single ? '' :
    '<h4>Channel column</h4>' +
    cb('ch_logo_only', 'Logo only (narrower column)') +
    '<h4>Sort channels</h4>' +
    '<div class="guide-sheet-sort">' +
    `<select data-sort-select>${SORT_KEYS.map(s =>
      `<option value="${s.key}"${s.key === sortKey ? ' selected' : ''}>${escHtml(s.label)}</option>`).join('')}</select>` +
    `<button type="button" class="btn btn-sm" data-sort-dir>${escHtml(sortReversed ? spec.reversed : spec.natural)}</button>` +
    '</div>';

  return channelParts +
    '<h4>Grid behavior</h4>' +
    cb('collapse_gaps', 'Collapse gaps') +
    (single ? '' : cb('show_failed', 'Include failed channels')) +
    '<h4>Program cell fields</h4>' + fieldRows +
    '<p class="guide-sheet-hint">Fields render in this order. Descriptions are not shown in ' +
    'grid cells at this width - tap a program to read one. Rows size to the tallest cell, ' +
    'so nothing clips.' +
    (single ? ' The guide\'s channel-column, sort and "Include failed channels" ' +
      'settings are not here: this card is one known channel and shows no channel column.' : '') +
    '</p>';
}

function moveCellField(field, delta) {
  const order = cellFieldOrder().slice();
  const i = order.indexOf(field);
  const j = i + delta;
  if (i < 0 || j < 0 || j >= order.length) return;
  order[i] = order[j];
  order[j] = field;
  LAYOUT.field_order = order;
}

// ── Modal ─────────────────────────────────────────────────────────────────────

// What a program's recording is to the Record dialog. Every status is named and none left
// to a default: an unknown one is said out loud and read as a recording still to edit.
//   'active'   capturing now: its own dialog (pause, resume, stop)
//   'finished' past capturing: nothing to edit, so its page
//   'editable' still to come: the Record dialog, editing it
function recDialogState(status) {
  const REC = statusVocab('REC_STATUS');
  // With no vocabulary every case below is undefined, and a missing status would match
  // the first of them.
  if (!REC.SCHEDULED) {
    console.error('no recording status vocabulary on this page; the Record dialog cannot tell a status');
    return 'editable';
  }
  switch (status) {
    case REC.IN_PROGRESS:
    case REC.PAUSED:
    case REC.RETRYING: return 'active';
    case REC.COMPLETED:
    case REC.FAILED:
    case REC.ABORTED:
    case REC.CONCATENATING:
    case REC.ANALYZING:
    case REC.CONVERTING: return 'finished';
    case REC.SCHEDULED: return 'editable';
    default:
      console.error('recording status the Record dialog does not name:', status);
      return 'editable';
  }
}

// Base (unpadded) start/stop the open modal pads from: a new recording's program, set by
// openModal(), or an edit's window from loadEditWindow() - used to recompute padded times from
// scratch each time the profile dropdown changes, rather than re-padding a padded value.
let _modalBaseStartIso = null;
let _modalBaseStopIso = null;
let _modalPaddingApplicable = false;

// Whether the user has hand-edited Start/Stop since the modal opened. A profile change
// must never overwrite a field the user already typed into (dev/docs/BUGS.md 2026-08-06).
let _modalStartEdited = false;
let _modalStopEdited = false;

// The showing a new-recording modal is open on, and whether its name has been typed over.
// A profile carries its own filename template and tag cleanup, so picking one renames the
// showing the way it re-pads the times - never over a name the user already typed, and
// only the newest request may write (dev/changelog/1161).
let _modalNameProg = null;
let _modalNameEdited = false;
let _modalNameSeq = 0;

// Whether the open modal schedules a new recording of a program, the only case where a
// program already on can lose its aired part (an edit is of a recording not yet started).
let _modalLateApplicable = false;
// The title and button a new recording opened with, and whether this open may say "Record
// now" instead while the program is already on. "Schedule recording" for a show that is on
// made a first-time user stop and wonder whether it would record now or later
// (dev/changelog/1290). A replace keeps its own words: it also deletes a recording.
let _modalBaseTitle = 'Schedule recording';
let _modalRecordNowOk = false;
const RECORD_NOW_LABEL = 'Record now';

// Mirrors app/url_utils.py::mask_creds (the canonical masker, also behind the mask_creds
// Jinja filter) so the same masking can be applied client-side to URLs populated purely
// from JSON. Keep the rules below in sync with that function.
function maskCreds(url) {
  if (!url) return url;
  // userinfo: scheme://user:pass@host
  url = url.replace(/^(https?:\/\/)[^/@\s]+@/i, '$1***:***@');
  // /live/, /movie/, /series/ <user>/<pass>/<id> path style (standard Xtream endpoints)
  url = url.replace(/(\/(?:live|movie|series)\/)([^/]+)\/([^/]+)(\/)/, '$1***/***$4');
  // username=/password= (or user=/pass=) query params
  url = url.replace(/((?:username|password|user|pass)=)[^&]+/gi, '$1***');
  // "Bare" <user>/<pass>/<id> path style with no /live/ prefix - common for
  // CDN-redirected Xtream stream URLs (scheme://host/<user>/<pass>/<id>[.ext]).
  url = url.replace(/^(https?:\/\/[^/]+\/)([^/]+)\/([^/]+)\/([^/]+?)(\?.*)?$/,
    (m, p1, p2, p3, p4, p5) => `${p1}***/***/${p4}${p5 || ''}`);
  return url;
}

function addSecondsToUtcIso(isoStr, seconds) {
  const d = new Date(isoStr + 'Z');
  d.setUTCSeconds(d.getUTCSeconds() + seconds);
  const pad = n => String(n).padStart(2, '0');
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
}

/* The modal's program header (#modal-prog-head): what the user is about to record, in full.
   Everything the guide knows about the showing - subtitle, airtime, length, channel, the
   WHOLE description, matched tags - rather than the 120-character slice of the description
   that used to sit under the Recording Name field and cut off mid-sentence.

   Returns '' for a target that is not a real EPG program: a dummy filler slot, or the
   {recording_id, title, stream_url} shape the dashboard and the recording detail page pass
   when editing an already-scheduled recording. Those have no program to describe, and an
   empty box is worse than no box. The caller hides the container on ''. `withTitle: false`
   is for a surface whose own heading already carries the title (the program chooser). */
function progHeadHtml(prog, { withTitle = true } = {}) {
  // A game only an event channel names has no listing, and its head is drawn from the times the
  // server picked for it (dev/changelog/1539).
  if ((!prog.id && !prog.sports_event_id) || prog.is_dummy || !prog.title) return '';
  const fmtT = iso => fmtTimeTz(utcIsoToDate(iso));
  const start = new Date(prog.start_time + 'Z');
  const mins = Math.round((new Date(prog.stop_time + 'Z') - start) / 60000);

  const tags = (prog.matched_tags || []).map(t =>
    // .color-dot, not the grid's own .tag-badge-dot: that one lives in guide.css and this
    // modal also renders on the channel search page, which loads no guide.css - an
    // undefined class would leave the swatch invisible with nothing to say so.
    `<span class="info-tag"><span class="color-dot" style="background:${escHtml(t.color)}"></span>` +
    `${escHtml(t.name)}</span>`).join('');

  return (withTitle ? `<h3 class="prog-head-title">${escHtml(prog.title)}</h3>` : '') +
    (prog.sub_title ? `<p class="info-sub">${escHtml(prog.sub_title)}</p>` : '') +
    sheetLine('When', `${fmtT(prog.start_time)} - ${fmtT(prog.stop_time)}  ·  ${fmtDur(mins * 60, false)}`) +
    sheetLine('Day', fmtDateTz(start)) +
    sheetLine('Channel', prog.channel_name) +
    // Which EPG source this showing came from (DESIGN-epg-sources.md §9.4).
    sheetLine('Guide data', prog.source_name) +
    // What the guide file itself marked this showing: Live, New (dev/changelog/1454).
    sheetLine('Guide marks', (prog.guide_marks || []).join(', ')) +
    // A group row fills time its recording member's listings miss from another member
    // (dev/changelog/1116); this says whose listing the showing is when it is not that one.
    sheetLine('Listings from', prog.listings_from) +
    (prog.description ?`<p class="info-desc">${escHtml(prog.description)}</p>` : '') +
    (tags ? `<div class="info-tags">${tags}</div>` : '');
}

/* Bumped on every openModal. A group note that arrives after the modal has been reopened
   on something else belongs to a target the user has already left, so it is dropped rather
   than painted - otherwise a slow fetch names the previous group over the current one. */
let _modalOpenToken = 0;
let _modalSubmitting = false;

/* The group disclosure (#modal-group-note). A group-backed recording captures from ONE
   member, picked by format lock + health score at record-start time and re-picked on
   failover; this modal is where that is decided and was the one surface that never said so.

   Fetched per open rather than read off the row that opened the modal, because the answer
   is only true for this instant: app/recorder.py::start_recording re-resolves the member
   when the recording actually begins, so a recording scheduled now can start from a
   different feed than the one named here - which is exactly what the copy promises. */
async function showGroupNote(groupId, token) {
  const note = document.getElementById('modal-group-note');
  if (!note) return;
  if (!groupId) { note.style.display = 'none'; note.textContent = ''; return; }
  note.style.display = 'none';
  let data;
  try {
    data = await jsonFetch(`/api/channel-groups/${groupId}/record-context`);
  } catch (e) {
    // The name is the nice-to-have; the warning is the point. Losing the lookup must not
    // cost the user the disclosure that a group records from a member that can change.
    if (token !== _modalOpenToken) return;
    note.textContent = 'This is a merged channel - it will record from its best-ranked '
      + 'available channel, picked just before the recording starts. That channel could not '
      + 'be looked up just now.';
    note.style.display = '';
    return;
  }
  if (token !== _modalOpenToken) return;
  const gname = escHtml(data.group ? data.group.name : '');
  const parts = [];
  if (!data.serving) {
    parts.push(`Merged channel "${gname}" has no recording-enabled channel, so nothing `
      + "would record. Turn Recording on for a channel on the merged channel's page.");
  } else {
    // One sentence, not two, and no owning account: this sits above every other field in
    // the modal and the longer version ran to six lines at 375px (dev/changelog/1050). The
    // member is still NAMED - which feed you would actually get is the whole reason this
    // notice exists (dev/changelog/904) - and "picked just before the recording starts" is
    // what carries the fact that the answer can still move.
    parts.push(`Merged channel "${gname}" - it will record from its best-ranked available `
      + `channel ("${escHtml(data.serving.name)}"), picked just before the recording starts.`);
    if (data.format_override) {
      // The lock's zero-survivors override (DESIGN-channel-groups-model.md 15.2). Its
      // other three disclosures all land at or after record start; this is the only one
      // the user sees while not scheduling it is still an option.
      parts.push(`No channel matches the locked ${escHtml(data.locked_format)}, so it will `
        + 'record off-format.');
    }
  }
  note.innerHTML = parts.join(' ');
  note.style.display = '';
}

/* The "Block account use during this recording" picker, in both modals
   (app/account_blocks.py, dev/changelog/1151). Fetched per open - which accounts exist and
   what this recording already blocks both live on the server. `block_accounts_loaded` is
   set only once the list has drawn, so a failed lookup leaves the recording's blocks alone
   rather than saving "block nothing" over them; the picker stays hidden in that case. */
let _blockPickerToken = 0;

async function loadBlockPicker(prefix, recordingId) {
  const wrap = document.getElementById(`${prefix}-blocks`);
  if (!wrap) return;
  const list = document.getElementById(`${prefix}-blocks-list`);
  const loaded = document.getElementById(`${prefix}-blocks-loaded`);
  const count = document.getElementById(`${prefix}-blocks-count`);
  const token = ++_blockPickerToken;
  loaded.value = '';
  list.innerHTML = '';
  count.textContent = '';
  wrap.style.display = 'none';
  wrap.open = false;
  let data;
  try {
    data = await jsonFetch('/api/account-blocks/options'
      + (recordingId ? `?recording_id=${encodeURIComponent(recordingId)}` : ''));
  } catch (e) {
    return;
  }
  if (token !== _blockPickerToken) return;
  const accounts = data.accounts || [];
  if (!accounts.length) return;
  list.innerHTML = accounts.map((a) => {
    // Only an account with more than one connection has a choice to make - block all of
    // them, or leave ChannelBin some - and it reads as a sentence beside the name, so the
    // select cannot look like it belongs to the row below it (dev/changelog/1254).
    let slots = '';
    if (a.limit > 1) {
      const opts = [`<option value="">all ${a.limit} connections</option>`];
      for (let n = 1; n < a.limit; n++) {
        opts.push(`<option value="${n}"${a.slots === n ? ' selected' : ''}>${n} of its ${a.limit} connections</option>`);
      }
      slots = `<span class="acct-block-slots">block <select name="block_slots_${a.id}" class="form-control" `
        + `aria-label="Connections to block on ${escHtml(a.name)}">${opts.join('')}</select></span>`;
    }
    return `<label class="check-row"><input type="checkbox" name="block_account_ids" `
      + `value="${a.id}"${a.blocked ? ' checked' : ''}>`
      + `<span class="color-dot" style="background:${escHtml(a.color || '')}"></span>`
      + `${escHtml(a.name)}${slots}</label>`;
  }).join('');
  const update = () => {
    const n = list.querySelectorAll('input[type=checkbox]:checked').length;
    count.textContent = n ? ` (${n})` : '';
  };
  list.onchange = update;
  update();
  loaded.value = '1';
  wrap.style.display = '';
  wrap.open = accounts.some((a) => a.blocked);
}

// The picker's choice as the JSON the in-progress modal posts, or null when it never loaded.
function blockPickerPayload(prefix) {
  const loaded = document.getElementById(`${prefix}-blocks-loaded`);
  if (!loaded || loaded.value !== '1') return null;
  const list = document.getElementById(`${prefix}-blocks-list`);
  return [...list.querySelectorAll('input[name=block_account_ids]:checked')].map((cb) => {
    const sel = list.querySelector(`select[name="block_slots_${cb.value}"]`);
    return { account_id: Number(cb.value), slots: sel && sel.value ? Number(sel.value) : null };
  });
}

// The profile the open dialog meant to show - an edit's stored profile, a new recording's
// channel default - kept even when the page's list lacks it, and whether the user has picked
// one since the dialog opened.
let _modalWantedProfileId = '';
let _modalProfilePicked = false;

// An edit re-pads like a new recording only while its times are still the ones ChannelBin gave
// it, from the unpadded window the server names (app/edit_window.py, dev/changelog/1652).
// Otherwise a profile change leaves the times and the padding note says why.
let _modalIsEdit = false;
let _modalEditRecId = null;
let _modalPadFromGame = false;
let _modalEditPadWhy = '';

async function loadEditWindow(recId, token) {
  _modalPaddingApplicable = false;
  _modalEditPadWhy = '';
  let data;
  try {
    data = await jsonFetch(`${GUIDE_CONFIG.editWindowUrlBase}${recId}/edit-window`);
  } catch (e) {
    if (token !== _modalOpenToken) return;
    _modalEditPadWhy = `Its times could not be checked just now (${e.message}), so a profile's padding does not change them.`;
    if (_modalProfilePicked) applyProfilePadding();
    return;
  }
  if (token !== _modalOpenToken || !data) return;
  if (data.owned) {
    _modalBaseStartIso = data.start_time;
    _modalBaseStopIso = data.stop_time;
    _modalPadFromGame = Boolean(data.from_game);
    _modalPaddingApplicable = true;
  } else {
    _modalEditPadWhy = data.why || '';
  }
  // A profile picked before the answer is padded now, as it would have been on the pick.
  if (_modalProfilePicked) {
    applyProfilePadding();
    applyLateNote();
  }
}

/* The dialog's profile list, read from the server on every open. The select and
   GUIDE_CONFIG.profiles are rendered once with the page, so a profile made in another tab was
   missing from Record until a reload (dev/changelog/1651). Both are rebuilt from the one
   answer so they cannot disagree; a failed read keeps what the page rendered. */
async function refreshRecordProfiles(token) {
  const url = GUIDE_CONFIG.profileChoicesUrl;
  const sel = document.getElementById('modal-profile');
  if (!url || !sel) return;
  let data;
  try {
    data = await jsonFetch(url);
  } catch (e) {
    console.warn(`Could not re-read the recording profiles, showing the page's list: ${e.message}`);
    return;
  }
  if (token !== _modalOpenToken || !data || !Array.isArray(data.profiles)) return;
  const before = sel.value;
  const map = {};
  [...sel.options].forEach((o) => { if (o.value) o.remove(); });
  data.profiles.forEach((p) => {
    const id = String(p.id);
    map[id] = { prePaddingMinutes: p.pre_padding_minutes, postPaddingMinutes: p.post_padding_minutes };
    const opt = document.createElement('option');
    opt.value = id;
    opt.textContent = p.name;
    opt.dataset.moveFull = p.move_when_account_full == null ? '' : (p.move_when_account_full ? '1' : '0');
    sel.appendChild(opt);
  });
  GUIDE_CONFIG.profiles = map;
  const want = _modalProfilePicked ? before : _modalWantedProfileId;
  const next = want && map[want] ? want : '';
  sel.value = next;
  if (_modalProfilePicked && want && !map[want]) {
    showToast('The profile you picked was deleted, so this recording now uses no profile.',
      { type: 'error' });
  }
  // An edit catching its select up to the stored profile is not a profile change.
  if (next !== before && (!_modalIsEdit || _modalProfilePicked)) {
    applyProfilePadding();
    applyLateNote();
  }
  applyMoveChoice();
}

function applyProfilePadding() {
  const note = document.getElementById('modal-padding-note');
  if (!_modalPaddingApplicable || !_modalBaseStartIso || !_modalBaseStopIso) {
    if (note) {
      // An edit whose times a profile change leaves says why, once a profile has been picked.
      const why = _modalIsEdit && _modalProfilePicked ? _modalEditPadWhy : '';
      note.textContent = why;
      note.style.display = why ? '' : 'none';
    }
    return;
  }
  const sel = document.getElementById('modal-profile');
  if (!sel) return;
  const prof = GUIDE_CONFIG.profiles[sel.value];
  const preMin  = prof ? prof.prePaddingMinutes  : 0;
  const postMin = prof ? prof.postPaddingMinutes : 0;

  // Never clobber a field the user has already typed into by hand - only the
  // untouched field gets recomputed from the program's own unpadded start/stop.
  if (!_modalStartEdited) {
    modalTimes().start.set(new Date(addSecondsToUtcIso(_modalBaseStartIso, -preMin * 60) + 'Z'));
  }
  if (!_modalStopEdited) {
    modalTimes().stop.set(new Date(addSecondsToUtcIso(_modalBaseStopIso, postMin * 60) + 'Z'));
  }

  if (note) {
    const span = (m) => [Math.floor(m / 60) ? counted(Math.floor(m / 60), 'hour') : '', m % 60 ? counted(m % 60, 'minute') : '']
      .filter(Boolean).join(' ');
    const paddingParts = [];
    if (!_modalStartEdited && preMin > 0) paddingParts.push(`starts this recording ${span(preMin)} earlier`);
    if (!_modalStopEdited && postMin > 0) {
      paddingParts.push(`${paddingParts.length ? 'ends it' : 'ends this recording'} ${span(postMin)} later`);
    }
    const keptParts = [];
    if (_modalStartEdited) keptParts.push('start time');
    if (_modalStopEdited) keptParts.push('stop time');

    const sentences = [];
    const profName = sel.options[sel.selectedIndex].text;
    if (paddingParts.length) {
      sentences.push(`Your recording profile, "${profName}", ${paddingParts.join(' and ')}. The times above include it.`);
    } else if (_modalIsEdit && !(_modalStartEdited && _modalStopEdited)) {
      // An edit's times moved back to the window itself: said, so the move is never silent.
      const whose = _modalPadFromGame ? "the game's own time" : "the program's own times";
      sentences.push(sel.value
        ? `Your recording profile, "${profName}", adds no padding, so the times above are ${whose}.`
        : `With no profile there is no padding, so the times above are ${whose}.`);
    }
    if (keptParts.length) {
      const verb = keptParts.length > 1 ? 'were' : 'was';
      sentences.push(`Your ${keptParts.join(' and ')} ${verb} left as entered - you already edited it.`);
    }
    if (sentences.length) {
      note.textContent = sentences.join(' ');
      note.style.display = '';
    } else {
      note.style.display = 'none';
    }
  }
}

// The server moves a start time already past to "now", so the field's past time is not
// when recording begins and the aired part will not be in the file - said before the
// user confirms rather than left to the RECORDING_CREATED_AFTER_EVENT_START event
// (dev/changelog/1275). Read from the field, so a start typed into the future clears it.
function applyLateNote() {
  const note = document.getElementById('modal-late-note');
  if (!note) return;
  const start = modalTimes().start.instant();
  const now = Date.now();
  const progStart = _modalBaseStartIso ? new Date(`${_modalBaseStartIso}Z`).getTime() : NaN;
  const progStop = _modalBaseStopIso ? new Date(`${_modalBaseStopIso}Z`).getTime() : NaN;
  const startsPast = Boolean(start) && start.getTime() <= now;
  const late = _modalLateApplicable && startsPast && progStart < now && progStop > now;
  applyRecordNowLabels(late);
  if (!late) {
    note.style.display = 'none';
    return;
  }
  const aired = fmtDur((now - progStart) / 1000, false);
  note.textContent = `This program started ${aired} ago. The recording starts the moment you `
    + `press ${document.getElementById('modal-submit').textContent}, so the first ${aired} `
    + 'will not be in the file.';
  note.style.display = '';
}

function applyRecordNowLabels(late) {
  if (!_modalRecordNowOk) return;
  const now = late === true;
  document.getElementById('modal-title').textContent = now ? RECORD_NOW_LABEL : _modalBaseTitle;
  document.getElementById('modal-submit').textContent = now ? RECORD_NOW_LABEL : 'Schedule recording';
}

function applyProfileName() {
  const prog = _modalNameProg;
  const sel = document.getElementById('modal-profile');
  if (!prog || !sel || _modalNameEdited) return Promise.resolve();
  const seq = ++_modalNameSeq;
  return jsonFetch('/api/guide/suggested-name', {
    method: 'POST',
    body: JSON.stringify({
      profile_id: sel.value || null,
      title: prog.title, sub_title: prog.sub_title, description: prog.description,
      category: prog.category, channel_name: prog.channel_name,
      start_time: prog.start_time, stop_time: prog.stop_time,
    }),
  }).then((d) => {
    if (seq !== _modalNameSeq || _modalNameEdited || _modalNameProg !== prog) return;
    if (!d || typeof d.name !== 'string') return;
    document.getElementById('modal-name').value = d.name;
    document.getElementById('modal-name-template').value = d.name_template || '';
  }).catch((e) => showToast(`Could not rename the recording for that profile: ${e.message}`,
    { type: 'error' }));
}

// The record dialog's two time fields and the active recording's stop field, built on first
// use: every caller of openModal reaches it from a click, after the markup exists.
let _modalTimes = null;
function modalTimes() {
  if (!_modalTimes) {
    const field = (id, onPick = null) => wallTimeField(document.getElementById(id), {
      hidden: document.getElementById(`${id}-utc`), note: document.getElementById(`${id}-dst`),
      onPick,
    });
    // A picked pass is the user's, like a typed time: padding and a 409 refill leave it.
    _modalTimes = {
      start: field('modal-start', () => { _modalStartEdited = true; applyLateNote(); }),
      stop: field('modal-stop', () => { _modalStopEdited = true; }),
      activeStop: field('active-rec-stop'),
    };
  }
  return _modalTimes;
}

// The window an edit was opened on, sent back with the save so the server can refuse one
// made after retrack or another tab moved the recording (dev/docs/BUGS.md 2026-10-31
// @ 11:27:32 PM ET). Empty for a new recording.
function setOpenedWindow(startIso, stopIso) {
  document.getElementById('modal-opened-start').value = startIso ? `${startIso}Z` : '';
  document.getElementById('modal-opened-stop').value = stopIso ? `${stopIso}Z` : '';
}

// The two dialogs in _record_modal.html, on the shared modal anatomy: util.js::wireModal owns
// show/hide, Escape, the backdrop, the head's close button and the scroll lock
// (dev/changelog/1608). Wired on first use, from the element the server rendered.
let _recordModalEl = null;
let _activeRecModalEl = null;

function recordModalEl() {
  if (!_recordModalEl) {
    _recordModalEl = document.getElementById('record-modal');
    wireModal(_recordModalEl, {
      persistent: true,
      onClose: () => { document.getElementById('modal-error').style.display = 'none'; },
    });
  }
  return _recordModalEl;
}

function activeRecModalEl() {
  if (!_activeRecModalEl) {
    _activeRecModalEl = document.getElementById('active-rec-modal');
    wireModal(_activeRecModalEl, { persistent: true, onClose: () => { _activeRecId = null; } });
  }
  return _activeRecModalEl;
}

function openModal(prog, ch, opts = {}) {
  const recState = (prog.has_recording && prog.recording_id)
    ? recDialogState(prog.recording_status) : null;
  const isActive = recState === 'active';

  if (isActive) {
    openActiveRecModal(prog);
    return;
  }

  // Replace mode ("Find Another Airing"): behaves like scheduling a new recording, but the
  // submit also deletes the SCHEDULED recording it replaces (replace_recording_id, handled
  // server-side in new_recording_json). Cleared on every open so it never leaks into a
  // normal schedule/edit.
  const replaceRecId = opts.replaceRecId || null;
  document.getElementById('modal-replace-id').value = replaceRecId || '';
  // A league page's Record (dev/changelog/1539): the notice saying which listing it picked and
  // why, and for a game only an event channel names, the event the server re-reads. Both
  // cleared on every other open, like replace mode.
  const sportsEvent = document.getElementById('modal-sports-event');
  if (sportsEvent) sportsEvent.value = opts.sportsEventId || '';
  const pickNote = document.getElementById('modal-pick-note');
  if (pickNote) {
    const n = opts.notice;
    pickNote.className = `notice ${n && n.tone === 'warn' ? 'notice-warn' : 'notice-info'}`;
    pickNote.innerHTML = n
      ? `<div><strong>${escHtml(n.strong)}</strong> ${escHtml(n.text)}${n.searchUrl
        ? ` <a href="${escHtml(n.searchUrl)}">Pick another listing in Programs ${icon('forward')}</a>` : ''}</div>`
      : '';
    pickNote.style.display = n ? '' : 'none';
  }

  const isTerminal = recState === 'finished';

  const isEdit = prog.has_recording && prog.recording_id && !isTerminal;

  // A fresh open means neither field has been hand-edited yet.
  _modalStartEdited = false;
  _modalStopEdited = false;
  _modalNameEdited = false;
  _modalNameProg = null;

  // opts.times: a league page's Record gives the listing the times its league's answer to which
  // time a game goes by moves it to (sports_view.listing_times(), dev/changelog/1630). The program
  // keeps its own, which the dialog's heading and the suggested name read.
  const times = (!isEdit && opts.times) || null;
  const startSrc = isEdit ? prog.recording_start_time : (times ? times.start_time : prog.start_time);
  const stopSrc  = isEdit ? prog.recording_stop_time  : (times ? times.stop_time : prog.stop_time);

  // An edit names the recording as it is: the suggested name is what a new one would be called
  // (dev/docs/BUGS.md 2026-12-19 04:23 PM).
  document.getElementById('modal-name').value       = (isEdit && prog.recording_name)
    || prog.suggested_name || prog.title;
  document.getElementById('modal-name-template').value = isEdit ? '' : (prog.suggested_name_template || '');
  document.getElementById('modal-url').value        = prog.stream_url;
  const urlDisplay = document.getElementById('modal-url-display');
  urlDisplay.value = maskCreds(prog.stream_url);
  urlDisplay.dataset.revealed = 'false';
  document.getElementById('modal-url-toggle').textContent = 'Show';
  // Closed on every open, like the rest of the form's state: a disclosure opened on one
  // program would otherwise stay open for the next.
  const urlPick = document.getElementById('modal-url-pick');
  if (urlPick) urlPick.open = false;
  modalTimes().start.set(new Date(startSrc + 'Z'));
  modalTimes().stop.set(new Date(stopSrc + 'Z'));
  if (isEdit && !replaceRecId) setOpenedWindow(startSrc, stopSrc);
  else setOpenedWindow(null, null);
  document.getElementById('modal-epg-id').value     = prog.id || '';
  // Prefer the program's own channel_id: a group row's ch.id is the synthetic
  // 'g<id>' DOM key, while prog.channel_id is the group's real active member.
  document.getElementById('modal-channel-id').value = prog.channel_id || ((ch && ch.id) ? ch.id : '');
  document.getElementById('modal-group-id').value   = prog.group_id || '';

  // Every surface that opens this modal passes group_id through, so the one call here is
  // the whole disclosure - the guide, the EPG search page, the dashboard's edit action and
  // the recording detail page all get it without knowing it exists (dev/changelog/904).
  _modalOpenToken += 1;
  // An answer that landed after the last dialog closed must not show on this one.
  document.getElementById('modal-error').style.display = 'none';
  showGroupNote(prog.group_id, _modalOpenToken);
  loadBlockPicker('modal', isEdit && !replaceRecId ? prog.recording_id : null);

  const profileSel = document.getElementById('modal-profile');
  _modalProfilePicked = false;
  _modalIsEdit = Boolean(isEdit && !replaceRecId);
  _modalEditRecId = _modalIsEdit ? prog.recording_id : null;
  _modalPadFromGame = false;
  _modalEditPadWhy = '';
  if (profileSel) {
    if (isEdit) {
      _modalPaddingApplicable = false;
      _modalBaseStartIso = null;
      _modalBaseStopIso = null;
      if (_modalIsEdit) loadEditWindow(prog.recording_id, _modalOpenToken);
      _modalWantedProfileId = (prog.recording_profile_id != null) ? String(prog.recording_profile_id) : '';
      profileSel.value = GUIDE_CONFIG.profiles[_modalWantedProfileId] ? _modalWantedProfileId : '';
      const note = document.getElementById('modal-padding-note');
      if (note) note.style.display = 'none';
    } else {
      _modalBaseStartIso = times ? times.start_time : prog.start_time;
      _modalBaseStopIso  = times ? times.stop_time : prog.stop_time;
      _modalPaddingApplicable = true;
      _modalWantedProfileId = (ch && ch.default_profile_id != null) ? String(ch.default_profile_id) : '';
      profileSel.value = GUIDE_CONFIG.profiles[_modalWantedProfileId] ? _modalWantedProfileId : '';
      applyProfilePadding();
      // Set after the pre-selection, so only a profile the user picks renames the showing:
      // the server already named it with the pre-selected one.
      _modalNameProg = prog;
    }
    refreshRecordProfiles(_modalOpenToken);
  }

  setMoveChoice(prog, isEdit && !replaceRecId);

  const head = document.getElementById('modal-prog-head');
  if (head) {
    const html = progHeadHtml(prog);
    head.innerHTML = html;
    head.style.display = html ? '' : 'none';
  }

  const title          = document.getElementById('modal-title');
  const submit         = document.getElementById('modal-submit');
  const form           = document.getElementById('modal-form');
  const deleteBtn      = document.getElementById('modal-delete');
  const detailLinkDiv  = document.getElementById('modal-detail-link');
  const detailAnchor   = document.getElementById('modal-detail-anchor');

  if (replaceRecId) {
    title.textContent        = 'Replace recording';
    submit.textContent       = 'Replace recording';
    form.action              = GUIDE_CONFIG.newRecordingUrl + '-json';
    deleteBtn.style.display  = 'none';
    detailLinkDiv.style.display = 'none';
  } else if (isEdit) {
    title.textContent        = 'Edit recording';
    submit.textContent       = 'Save';
    form.action              = GUIDE_CONFIG.editRecordingUrlBase + prog.recording_id + '/edit-json';
    deleteBtn.style.display  = 'inline-block';
    deleteBtn.dataset.recId  = prog.recording_id;
    detailLinkDiv.style.display = 'none';
  } else if (isTerminal) {
    title.textContent        = 'Schedule new recording';
    submit.textContent       = 'Schedule recording';
    form.action              = GUIDE_CONFIG.newRecordingUrl + '-json';
    deleteBtn.style.display  = 'none';
    detailLinkDiv.style.display = 'block';
    detailAnchor.href        = GUIDE_CONFIG.recDetailUrlBase + prog.recording_id;
  } else {
    title.textContent        = 'Schedule recording';
    submit.textContent       = 'Schedule recording';
    form.action              = GUIDE_CONFIG.newRecordingUrl + '-json';
    deleteBtn.style.display  = 'none';
    detailLinkDiv.style.display = 'none';
  }
  // After the labels above, which applyLateNote() may replace with "Record now".
  _modalBaseTitle = title.textContent;
  _modalRecordNowOk = !isEdit && !replaceRecId;
  _modalLateApplicable = !isEdit;
  applyLateNote();

  recordModalEl().openModal();
}

// The record dialog's "if the account is full when it starts" row (app/seat_moves.py,
// dev/changelog/1611). A new recording starts on "use the profile's setting"; an edit shows
// the recording's stored answer when the opening page handed it over
// (`recording_move_when_full`, null = inherit) and otherwise posts nothing, so the server
// leaves the stored answer alone. A group target hides the row: the group picks its channel.
function setMoveChoice(prog, isEdit) {
  const pick = document.getElementById('modal-move-pick');
  const sel = document.getElementById('modal-move');
  const loaded = document.getElementById('modal-move-loaded');
  if (!pick || !sel || !loaded) return;
  pick.open = false;
  const group = Boolean(prog.group_id);
  pick.style.display = group ? 'none' : '';
  const known = !isEdit || Object.prototype.hasOwnProperty.call(prog, 'recording_move_when_full');
  const stored = isEdit ? prog.recording_move_when_full : null;
  sel.value = stored === true ? '1' : stored === false ? '0' : '';
  loaded.value = known && !group ? '1' : '';
  applyMoveChoice();
}

// What "use the profile's setting" resolves to now - the picked profile's own answer, else the
// global one - named on the inherit option, and the answer that applies named in the summary.
function moveChoiceText() {
  const pick = document.getElementById('modal-move-pick');
  const sel = document.getElementById('modal-move');
  const profileSel = document.getElementById('modal-profile');
  const opt = profileSel && profileSel.selectedIndex >= 0
    ? profileSel.options[profileSel.selectedIndex] : null;
  const own = opt && opt.value ? (opt.dataset.moveFull || '') : '';
  const inherited = own !== '' ? own === '1' : pick.dataset.global === '1';
  const from = own !== '' ? "the profile's setting" : 'the global setting';
  const effective = sel.value === '' ? inherited : sel.value === '1';
  return { inherited, from, effective };
}

function applyMoveChoice() {
  const sel = document.getElementById('modal-move');
  const summary = document.getElementById('modal-move-summary');
  const inherit = document.getElementById('modal-move-inherit');
  if (!sel || !summary || !inherit) return;
  const t = moveChoiceText();
  inherit.textContent = `Use ${t.from} (${t.inherited ? 'move' : 'wait'})`;
  summary.textContent = t.effective
    ? 'If the account is full when it starts: moves to another channel with this program'
    : 'If the account is full when it starts: waits for a connection on this channel';
}

function showModalError(msg, conflicts) {
  showConflictError('modal-error', msg, conflicts, GUIDE_CONFIG.recDetailUrlBase);
}

// Shared by the initial submit and by "Proceed anyway" - a schedule that overlaps another
// recording answers {success: false, overlap_warning, connection_limit_warning} rather than
// failing outright (dev/changelog/858); this is what turns that into a warning-with-a-way-past
// rather than the caller silently treating an unconfirmed response as success.
// When to ask /api/nav-status again after a recording that starts now is saved. The grid
// redrew the moment the save answered, before the recorder had started, and nothing asked
// again until the next nav poll - so the cell said SCHEDULED for 8 to 10 s and the red
// recording pill came late (dev/changelog/1290). Each answer that moves the recording
// signature re-reads the grid through __applyRecordingSignature, so three tries cover a slow
// start without polling for good.
const START_FOLLOWUP_MS = [1500, 4000, 8000];

function followStartingRecording() {
  if (typeof window.fetchNavStatus !== 'function') return;
  START_FOLLOWUP_MS.forEach((ms) => setTimeout(() => window.fetchNavStatus(), ms));
}

async function submitModalForm(form, data) {
  const isReplace = document.getElementById('modal-replace-id').value !== '';
  const start = modalTimes().start.instant();
  const startsNow = Boolean(start) && start.getTime() <= Date.now();
  const token = _modalOpenToken;
  try {
    const resp = await jsonFetch(form.action, { method: 'POST', body: data });
    if (token !== _modalOpenToken) { fetchAndRender(); return; }   // answered for a dialog since reopened
    if (resp && resp.success === false) {
      showModalWarnings(resp, data);
      return;
    }
    if (isReplace && resp && resp.id) {
      window.location.href = GUIDE_CONFIG.recDetailUrlBase + resp.id;  // nav-ok: redirect after scheduling
      return;
    }
    closeModal();
    fetchAndRender();
    // Pages with no guide grid (fetchAndRender is a no-op there) set this to refresh
    // their own display after a schedule/edit save - see index.html, recording_detail.html.
    if (typeof window.onScheduleSaved === 'function') window.onScheduleSaved();
    if (startsNow) followStartingRecording();
  } catch (e) {
    if (token !== _modalOpenToken) return;
    // An edit refused because the recording moved since the dialog opened: every time the
    // user did not type takes the window it is on now, so a second Save is a decision made
    // against the real times; a typed one is theirs and stays.
    if (e.status === 409 && e.data && e.data.start_time && e.data.stop_time) {
      if (!_modalStartEdited) modalTimes().start.set(new Date(`${e.data.start_time}Z`));
      if (!_modalStopEdited) modalTimes().stop.set(new Date(`${e.data.stop_time}Z`));
      setOpenedWindow(e.data.start_time, e.data.stop_time);
      // The window the profile pads from may have moved with it.
      if (_modalEditRecId) loadEditWindow(_modalEditRecId, _modalOpenToken);
    }
    showModalError(e.message || 'Request failed. Check your connection.', e.data && e.data.conflicts);
  }
}

function showModalWarnings(data, formData) {
  const el = document.getElementById('modal-error');
  el.innerHTML = recordingWarningsHtml(data, GUIDE_CONFIG.recDetailUrlBase) +
    '<div style="margin-top:0.5rem;"><button type="button" class="btn btn-sm btn-danger-outline" ' +
    'id="modal-warn-force">Proceed anyway</button></div>';
  el.style.display = 'block';
  document.getElementById('modal-warn-force').addEventListener('click', () => {
    const forced = new URLSearchParams(formData);
    forced.set('force', '1');
    submitModalForm(document.getElementById('modal-form'), forced);
  });
}

function closeModal() {
  recordModalEl().closeModal();
}

// ── Active Recording Modal ────────────────────────────────────────────────────

let _activeRecId = null;

function openActiveRecModal(prog) {
  _activeRecId = prog.recording_id;
  const isPaused = prog.recording_status === statusVocab('REC_STATUS').PAUSED;
  const isRetrying = prog.recording_status === statusVocab('REC_STATUS').RETRYING;

  document.getElementById('active-rec-title').textContent =
    isPaused ? 'Recording paused' : isRetrying ? 'Waiting to retry' : 'Recording in progress';
  document.getElementById('active-rec-name').textContent = prog.title +
    (prog.channel_name ? '  -  ' + prog.channel_name : '');

  modalTimes().activeStop.set(new Date(prog.recording_stop_time + 'Z'));

  document.getElementById('active-rec-detail-anchor').href =
    GUIDE_CONFIG.recDetailUrlBase + prog.recording_id;

  // Pause/Resume is a manual action with no meaning while RETRYING - there is no active
  // capture to pause, and resuming happens automatically on its own backoff schedule (or via
  // Stop/Cancel below to end the wait early). Hide it rather than wiring a third button state.
  const pauseBtn = document.getElementById('active-rec-pause-btn');
  pauseBtn.style.display = isRetrying ? 'none' : '';
  pauseBtn.textContent = isPaused ? 'Resume' : 'Pause';
  pauseBtn.dataset.paused = isPaused ? '1' : '0';

  document.getElementById('active-rec-error').style.display = 'none';
  loadBlockPicker('active-rec', prog.recording_id);
  activeRecModalEl().openModal();
}

function closeActiveRecModal() {
  activeRecModalEl().closeModal();
}

function showActiveRecError(msg) {
  const el = document.getElementById('active-rec-error');
  el.textContent = msg;
  el.style.display = 'block';
}

// `confirmSpec` is a util.js::confirmModal() spec, or null for an action that asks nothing.
async function activeRecAction(path, confirmSpec) {
  if (confirmSpec && !(await confirmModal(confirmSpec))) return;
  const recId = _activeRecId;
  if (!recId) return;
  try {
    await jsonFetch('/recordings/' + recId + path, { method: 'POST' });
    closeActiveRecModal();
    fetchAndRender();
  } catch (e) {
    showActiveRecError(e.message || 'Request failed. Check your connection.');
  }
}

// ── Search / instant filter ───────────────────────────────────────────────────

// Split a query into {positives, negatives} (lowercased). A '-x' token (len>1)
// excludes 'x'; bare '-' and empties are ignored. Mirrors the backend
// _parse_search_terms in app/routes/guide.py - keep the two in sync.
function parseSearchTerms(q) {
  const positives = [], negatives = [];
  q.toLowerCase().split(/\s+/).filter(Boolean).forEach(tok => {
    if (tok.startsWith('-') && tok.length > 1) negatives.push(tok.slice(1));
    else if (tok !== '-') positives.push(tok);
  });
  return { positives, negatives };
}

function wordsMatch(terms, ...fields) {
  const combined = fields.join(' ').toLowerCase();
  return terms.positives.every(w => combined.includes(w)) &&
         terms.negatives.every(w => !combined.includes(w));
}

// THE match predicate for a single program: text terms AND Filter must both pass. Every
// consumer goes through this one function - the cell dimmer, the collapse-gaps segment union
// and the row-height calculation - because a filter dimension added to only some consumers is
// a defect this page has shipped twice (the health filter, then the tag filter, were each
// missed by computeVisibleSegments in turn). A new filter is a Filter dimension, added once.
function programMatches(prog, terms, ch) {
  const hasTerms = !!terms && (terms.positives.length > 0 || terms.negatives.length > 0);
  if (hasTerms && !wordsMatch(terms, prog.title, prog.sub_title || '', prog.description || '')) {
    return false;
  }
  return programPassesFilter(prog, ch);
}

// Whether a channel's ROW is shown at all: its name matches, or any of its programs matches
// the text terms. Deliberately text-only, matching the behavior this page has always had -
// Filter dims non-matching cells and collapses gaps, it does not hide channel rows.
function channelMatches(ch, terms) {
  const hasTerms = !!terms && (terms.positives.length > 0 || terms.negatives.length > 0);
  if (!hasTerms) return true;
  return wordsMatch(terms, ch.name) ||
    (ch.programs || []).some(p => wordsMatch(terms, p.title, p.sub_title || '', p.description || ''));
}

function applySearch(q) {
  const terms = parseSearchTerms(q);
  const hasTerms = terms.positives.length > 0 || terms.negatives.length > 0;
  const filtering = programFilterActive();

  channelData.forEach(ch => {
    const row = channelRowFor(ch.id);
    const pr = programRowFor(ch.id);
    const visible = channelMatches(ch, terms);
    if (row) row.style.display = visible ? '' : 'none';
    if (!pr) return;

    pr.classList.toggle('hidden-row', !visible);
    if ((hasTerms || filtering) && visible) {
      // Cells carry their program's index, so the dimmer resolves the program object
      // directly instead of matching on rendered title text (which broke for two programs
      // sharing a title, and for any cell whose title field was truncated).
      pr.querySelectorAll('.guide-program').forEach(el => {
        const prog = (ch.programs || [])[Number(el.dataset.progIdx)];
        if (prog) el.style.opacity = programMatches(prog, terms, ch) ? '1' : '0.06';
      });
    } else {
      pr.querySelectorAll('.guide-program').forEach(el => { el.style.opacity = ''; });
    }
  });

  updateNowLine();
}

// ── Collapse gaps (parallel render path, active only when the setting is on && a query is set) ────

function hasActiveQuery() {
  const el = document.getElementById('guide-search');
  return !!el && el.value.trim().length > 0;
}

function isCollapseActive() {
  return LAYOUT.collapse_gaps && (hasActiveQuery() || programFilterActive());
}

// Mirrors applyHealthFilter()'s own hide/warn/normal logic exactly, so the two can never diverge:
// a channel is truly hidden (channel-health-failed + hide-failed-channels) only when it's FAILED,
// has no active/scheduled recording (that combination gets channel-health-warn instead, which is
// never hidden), and "Include failed channels" is currently off.
function isChannelHealthHidden(ch) {
  // On a card hiding a row is never the answer (see applyShowFailed).
  if (!healthFilterApplies()) return false;
  if (ch.last_test_status !== statusVocab('TEST_STATUS').FAILED) return false;
  const RS = statusVocab('REC_STATUS');
  const hasActiveRec = (ch.recordings || []).some(r =>
    r.status === RS.SCHEDULED || r.status === RS.IN_PROGRESS || r.status === RS.RETRYING);
  if (hasActiveRec) return false;
  return !LAYOUT.show_failed;
}

// Union of every matching program's time span across all channels, merged into contiguous
// segments. A program counts as "matching" here under the same combined rule the uncollapsed
// render uses (applySearch): text words (if any) AND Filter (if any) must both pass - so a
// filter with no search text collapses gaps just like a text-only search does.
// Returns null (meaning "fall back to the normal uncollapsed render") when nothing matches by
// program - e.g. only channel-name matches exist, which have no associated time span.
// Channels currently hidden by the "Show Failed" health filter are excluded from the union so a
// hidden channel's match can't force the shared timeline open around empty space.
function computeVisibleSegments(terms) {
  const intervals = [];
  channelData.forEach(ch => {
    if (isChannelHealthHidden(ch)) return;
    (ch.programs || []).forEach(p => {
      if (!programMatches(p, terms, ch)) return;
      const s = new Date(p.start_time + 'Z');
      const e = new Date(p.stop_time  + 'Z');
      const cs = s < windowStart ? windowStart : s;
      const ce = e > windowEnd   ? windowEnd   : e;
      if (ce > cs) intervals.push([cs, ce]);
    });
  });

  if (!intervals.length) return null;

  intervals.sort((a, b) => a[0] - b[0]);
  const segments = [];
  let curStart = intervals[0][0];
  let curEnd   = intervals[0][1];
  for (let i = 1; i < intervals.length; i++) {
    const [s, e] = intervals[i];
    if (s <= curEnd) {
      if (e > curEnd) curEnd = e;
    } else {
      segments.push({ start: curStart, end: curEnd });
      curStart = s;
      curEnd = e;
    }
  }
  segments.push({ start: curStart, end: curEnd });
  return segments;
}

// Assigns each segment a leftPx/widthPx on the compressed axis (segment width = real duration,
// same PIXELS_PER_MINUTE scale; a fixed CUT_WIDTH_PX gap between consecutive segments).
function buildCollapsedLayout(segments) {
  // A skipped LEADING gap is a gap and gets the same marker: when the first match starts
  // after the window does, the grid opens with a sawtooth rather than silently pretending
  // the window began there (DESIGN.md 12.6).
  leadingCut = segments.length > 0 && segments[0].start > windowStart;
  let cursor = leadingCut ? CUT_WIDTH_PX : 0;
  collapsedSegments = segments.map((seg, i) => {
    if (i > 0) cursor += CUT_WIDTH_PX;
    const widthPx = ((seg.end - seg.start) / 60000) * PIXELS_PER_MINUTE;
    const out = { start: seg.start, end: seg.end, leftPx: cursor, widthPx };
    cursor += widthPx;
    return out;
  });
  return cursor;
}

function collapsedTotalWidth() {
  if (!collapsedSegments.length) return 0;
  const last = collapsedSegments[collapsedSegments.length - 1];
  return last.leftPx + last.widthPx;
}

// Empty spacer matching a .guide-collapse-cut divider's width, so the day/time header flex
// flow stays aligned with the absolutely-positioned program rows in collapse mode.
function cutSpacer() {
  const spacer = document.createElement('div');
  spacer.className = 'guide-collapse-cut-spacer';
  spacer.style.width = CUT_WIDTH_PX + 'px';
  return spacer;
}

// Clamps [start, stop) to a single collapsed segment's real-time range; null if no overlap.
function segmentOverlap(start, stop, seg) {
  const s = Math.max(start.getTime(), seg.start.getTime());
  const e = Math.min(stop.getTime(), seg.end.getTime());
  if (e <= s) return null;
  return { clStart: new Date(s), clEnd: new Date(e) };
}

function renderDayHeaderCollapsed() {
  const bar = document.getElementById('guide-day-header');
  if (!bar) return;
  bar.innerHTML = '';
  bar.style.width = collapsedTotalWidth() + 'px';

  if (leadingCut) bar.appendChild(cutSpacer());
  collapsedSegments.forEach((seg, i) => {
    if (i > 0) bar.appendChild(cutSpacer());
    getDayBoundariesInRange(seg.start, seg.end).forEach(({ start, end }) => {
      const widthPx = ((end - start) / 60000) * PIXELS_PER_MINUTE;
      const dseg = document.createElement('div');
      dseg.style.width = widthPx + 'px';

      const full = fmtDateTz(start);
      const isNarrow = widthPx < 150;
      dseg.className = 'guide-day-segment' + (isNarrow ? ' narrow' : '');
      dseg.title = full;

      const label = document.createElement('span');
      label.className = 'guide-day-segment-label';
      label.textContent = isNarrow
        ? fmtDateTz(start, { weekday: 'short', month: 'short', day: 'numeric' })
        : full;
      dseg.appendChild(label);

      bar.appendChild(dseg);
    });
  });
}

function renderTimeHeaderCollapsed() {
  const header = document.getElementById('guide-time-header');
  if (!header) return;
  header.innerHTML = '';
  header.style.width = collapsedTotalWidth() + 'px';

  if (leadingCut) header.appendChild(cutSpacer());
  collapsedSegments.forEach((seg, i) => {
    if (i > 0) header.appendChild(cutSpacer());
    const segMinutes = (seg.end - seg.start) / 60000;
    for (let m = 0; m < segMinutes; m += SLOT_MINUTES) {
      const slotMinutes = Math.min(SLOT_MINUTES, segMinutes - m);
      const slotDate = new Date(seg.start.getTime() + m * 60000);
      const slot = document.createElement('div');
      slot.style.width = (slotMinutes * PIXELS_PER_MINUTE) + 'px';
      slot.className = 'guide-time-slot';
      slot.textContent = fmtTimeTz(slotDate);
      header.appendChild(slot);
    }
  });
}

function renderProgramRowsCollapsed(terms) {
  const totalPx = collapsedTotalWidth();

  channelData.forEach(ch => {
    const row = programRowFor(ch.id);
    if (!row) return;
    row.innerHTML = '';
    row.style.width = totalPx + 'px';

    const sidebarRow = channelRowFor(ch.id);
    const visible = channelMatches(ch, terms);
    if (sidebarRow) sidebarRow.style.display = visible ? '' : 'none';
    row.classList.toggle('hidden-row', !visible);
    if (!visible) return;

    (ch.recordings || []).forEach(rec => {
      const recStart = new Date(rec.start_time + 'Z');
      const recStop  = new Date(rec.stop_time  + 'Z');
      collapsedSegments.forEach(seg => {
        const ov = segmentOverlap(recStart, recStop, seg);
        if (!ov) return;
        const leftPx  = seg.leftPx + ((ov.clStart - seg.start) / 60000) * PIXELS_PER_MINUTE;
        const widthPx = ((ov.clEnd - ov.clStart) / 60000) * PIXELS_PER_MINUTE;
        if (widthPx <= 0) return;

        appendRecordingPiece(row, rec, leftPx, widthPx);
      });
    });

    (ch.programs || []).forEach((prog, progIdx) => {
      const pStart = new Date(prog.start_time + 'Z');
      const pStop  = new Date(prog.stop_time  + 'Z');
      const matches = programMatches(prog, terms, ch);

      collapsedSegments.forEach(seg => {
        const ov = segmentOverlap(pStart, pStop, seg);
        if (!ov) return;

        const leftPx  = seg.leftPx + ((ov.clStart - seg.start) / 60000) * PIXELS_PER_MINUTE;
        const widthPx = Math.max(2, ((ov.clEnd - ov.clStart) / 60000) * PIXELS_PER_MINUTE - 2);

        const el = document.createElement('div');
        el.className = 'guide-program' + progRecClass(prog) + (prog.is_dummy ? ' is-dummy' : '');
        if (widthPx < 60) el.classList.add('narrow');
        el.style.left  = leftPx + 'px';
        el.style.width = widthPx + 'px';
        el.dataset.progIdx = progIdx;
        el.style.opacity = matches ? '1' : '0.06';

        if (prog.has_recording && prog.recording_start_time) {
          const recStart = new Date(prog.recording_start_time + 'Z');
          const recStop  = new Date(prog.recording_stop_time  + 'Z');
          const overlapStart = Math.max(pStart.getTime(), recStart.getTime());
          const overlapEnd   = Math.min(pStop.getTime(),  recStop.getTime());
          const elemStart    = ov.clStart.getTime();
          const elemEnd      = ov.clEnd.getTime();
          const elemDuration = elemEnd - elemStart;
          if (elemDuration > 0) {
            const leftPct  = ((Math.max(overlapStart, elemStart) - elemStart) / elemDuration * 100).toFixed(2);
            const rightPct = ((Math.min(overlapEnd,   elemEnd)   - elemStart) / elemDuration * 100).toFixed(2);
            el.style.setProperty('--rec-left',  leftPct  + '%');
            el.style.setProperty('--rec-right', rightPct + '%');
          }
        }

        el.innerHTML = programCellHtml(prog, ch, widthPx);

        el.addEventListener('click', e => programClicked(e, prog, ch));
        row.appendChild(el);
      });
    });
  });
}

function renderMidnightLinesCollapsed() {
  document.querySelectorAll('.guide-midnight-line').forEach(el => el.remove());
  const area = document.getElementById('guide-program-area');
  if (!area) return;

  collapsedSegments.forEach(seg => {
    const boundaries = getDayBoundariesInRange(seg.start, seg.end);
    for (let i = 0; i < boundaries.length - 1; i++) {
      const midnight = boundaries[i].end;
      const offsetMin = (midnight - seg.start) / 60000;
      const line = document.createElement('div');
      line.className = 'guide-midnight-line';
      line.style.left = (seg.leftPx + offsetMin * PIXELS_PER_MINUTE) + 'px';
      area.appendChild(line);
    }
  });
}

function renderCollapseCuts() {
  document.querySelectorAll('.guide-collapse-cut').forEach(el => el.remove());
  const area = document.getElementById('guide-program-area');
  if (!area) return;
  const addCut = leftPx => {
    const cut = document.createElement('div');
    cut.className = 'guide-collapse-cut';
    cut.style.left = leftPx + 'px';
    area.appendChild(cut);
  };
  if (leadingCut) addCut(0);
  for (let i = 1; i < collapsedSegments.length; i++) {
    addCut(collapsedSegments[i].leftPx - CUT_WIDTH_PX);
  }
}

function updateNavAvailability() {
  // Scrolling through real time is meaningless while the timeline is a compressed set of
  // matching blocks, so the whole segmented control goes disabled.
  const disable = isCollapseActive();
  document.querySelectorAll('#guide-timenav button').forEach(btn => { btn.disabled = disable; });
}

// 12.6: filtering NEVER destroys grid DOM. The empty state is a sibling that is shown while
// the grid is hidden, so clearing the filter always restores the guide - rebuilding the grid's
// innerHTML to render it would permanently destroy the nodes the renderer holds references to.
function showEmptyState(isEmpty) {
  const head = document.getElementById('guide-head');
  const body = document.getElementById('guide-wrap');
  const empty = document.getElementById('guide-empty');
  if (head) head.hidden = isEmpty;
  if (body) body.hidden = isEmpty;
  if (empty) empty.hidden = !isEmpty;
}

// What the active filter is, in words. The counts alone cannot distinguish "this channel
// only has four programs tonight" from "a filter is hiding the rest", which is the whole
// reason the line exists.
function filterModeText(terms, whenNone = 'no filter') {
  const bits = [];
  if (terms.positives.length) bits.push(`text "${terms.positives.join(' ')}"`);
  if (terms.negatives.length) bits.push(`excluding "${terms.negatives.join(' ')}"`);
  if (programFilterActive()) bits.push(counted(programFilter.count(), 'filter'));
  if (isCollapseActive()) bits.push('gaps collapsed');
  return bits.length ? bits.join(' · ') : whenNone;
}

// The colour key for the matched-tag dots on program cells. Only the tags actually on a
// visible program are listed, and only while the dots are switched on - a key for a color
// that is not on screen is noise. The guide and a channel's What's on both draw it.
function renderTagKey(terms) {
  const host = document.getElementById('guide-sb-tagkey');
  if (!host) return;
  if (!LAYOUT.tag_dots) { host.innerHTML = ''; return; }
  const seen = new Map();
  channelData.forEach(ch => {
    if (isChannelHealthHidden(ch)) return;
    (ch.programs || []).forEach(p => {
      if (!programMatches(p, terms, ch)) return;
      (p.matched_tags || []).forEach(t => { if (!seen.has(t.name)) seen.set(t.name, t.color); });
    });
  });
  host.innerHTML = Array.from(seen.entries()).map(([name, color]) =>
    `<span class="guide-legend-item"><span class="guide-legend-dot" style="background: ${escHtml(color)}"></span>` +
    `${escHtml(name)}</span>`).join('');
}

// The colour key for the channel column's health dots (13.5), which carry a band's colour
// and nothing else: at phone width a tester saw orange, grey and green dots beside channel
// names with nothing saying what they meant (dev/changelog/1290). Only the bands on a
// channel actually listed are named, in the declared order, and the host is shown at phone
// width only (guide.css) - above it the numeric badge says its own band.
function renderHealthKey(channels) {
  const host = document.getElementById('guide-sb-healthkey');
  if (!host) return;
  const seen = new Set();
  channels.forEach(ch => { if (!isChannelHealthHidden(ch)) seen.add(healthState(ch)); });
  const vocab = healthBands();
  const bands = vocab.bands.concat([vocab.untested]).filter(b => seen.has(b.key));
  host.innerHTML = bands.length
    ? '<span class="guide-legend-item">Health</span>' + bands.map(b =>
      `<span class="guide-legend-item" data-band="${escHtml(b.key)}">` +
      `<span class="guide-legend-dot ${escHtml(b.css)}"></span>${escHtml(b.name)}</span>`).join('')
    : '';
}

// Status bar counts (12.6 as amended). `matching` is the cells the filters
// let through, placeholders included; only listings a provider sent are counted as programs,
// because a slot the route made up for a channel with no listings is not one
// (dev/changelog/1436).
function updateStatusBar(shownChannels, matching, terms) {
  // The schedules card counts schedules and channels in its own words, in its own bar.
  if (EMBED === 'schedules') { schedStatusBar(); return; }
  const el = document.getElementById('guide-sb-counts');
  renderTagKey(terms);
  renderHealthKey(channelData);
  if (!el) return;
  const onPlaceholders = ch => (ch.programs || []).some(p => p.is_dummy);
  const shownListings = matching.filter(p => !p.is_dummy).length;
  // A single-channel card counts programs, not channels: "1 of 1 channels" says nothing.
  if (EMBED === 'channel') {
    const total = channelData.reduce((n, ch) => n + (ch.programs || []).filter(p => !p.is_dummy).length, 0);
    if (!total && channelData.some(onPlaceholders)) {
      // A filter can hide every slot, and then the line must not claim they are on screen.
      const what = matching.length ? 'No listings for this time, showing placeholder slots' : 'No listings for this time';
      const mode = filterModeText(terms, '');
      el.textContent = mode ? `${what}  ·  ${mode}` : what;
      return;
    }
    el.textContent = `${shownListings} of ${total} program${total === 1 ? '' : 's'}  ·  ${filterModeText(terms)}`;
    return;
  }
  const total = channelData.length;
  const chanPart = shownChannels.length === total
    ? `${total} channel${total === 1 ? '' : 's'}`
    : `${shownChannels.length} of ${total} channels`;
  const placeholderRows = shownChannels.filter(onPlaceholders).length;
  // Over the whole span the grid holds, not the part in view: "61 programs shown" with one
  // block on screen read as a count of what was visible (dev/changelog/1292).
  el.textContent = `${chanPart}  ·  ${shownListings} program${shownListings === 1 ? '' : 's'} `
    + `over ${WINDOW_DAYS} day${WINDOW_DAYS === 1 ? '' : 's'}`
    + (placeholderRows ? `  ·  ${placeholderRows} with no listings` : '');
}

// Single dispatcher for the whole render pipeline.
function renderGuide() {
  litKey = '';
  // The schedules card's rows are built from data, not served as markup, so they are laid
  // down before anything reads or fills them.
  if (EMBED === 'schedules') schedBuildRows();
  // While the recording chip comes first in a cell, a cell with none keeps its line open so
  // titles line up across a row (guide.css .rec-room). Only while some cell has a chip: the
  // row height is the tallest cell's, so without one the held line would clip the rest.
  const progRows = document.getElementById('guide-program-rows');
  if (progRows) {
    progRows.classList.toggle('rec-room', channelData.some(ch =>
      (ch.programs || []).some(p => cellActiveFields(p)[0] === 'rec_status')));
  }
  const searchInput = document.getElementById('guide-search');
  const q = searchInput ? searchInput.value.trim() : '';
  const terms = parseSearchTerms(q);
  const hasTerms = terms.positives.length > 0 || terms.negatives.length > 0;
  const segments = (LAYOUT.collapse_gaps && (hasTerms || programFilterActive())) ? computeVisibleSegments(terms) : null;

  // Rows size to the tallest cell either side produces, so this has to be settled before
  // anything is positioned inside a row (12.5).
  document.documentElement.style.setProperty('--guide-rowh', `${computeRowHeight(terms)}px`);

  if (segments) {
    buildCollapsedLayout(segments);
    renderDayHeaderCollapsed();
    renderTimeHeaderCollapsed();
    renderProgramRowsCollapsed(terms);
    renderMidnightLinesCollapsed();
    renderCollapseCuts();
    document.querySelectorAll('.guide-now-line').forEach(el => el.remove());
  } else {
    document.querySelectorAll('.guide-collapse-cut').forEach(el => el.remove());
    leadingCut = false;
    renderDayHeader();
    renderTimeHeader();
    renderProgramRows();
    renderMidnightLines();
    applySearch(q);
    updateNowLine();
  }

  renderChannelColumn();
  applyHealthFilter();
  applySort();
  updateNavAvailability();

  const shown = channelData.filter(ch => channelMatches(ch, terms) && !isChannelHealthHidden(ch));
  const matching = shown.flatMap(ch =>
    (ch.programs || []).filter(p => programMatches(p, terms, ch)));
  // A channel whose NAME matched still has a row worth showing even if none of its programs
  // matched, so that case is not the empty state.
  const nameOnlyMatch = hasTerms && shown.some(ch => wordsMatch(terms, ch.name));
  showEmptyState((hasTerms || programFilterActive()) && matching.length === 0 && !nameOnlyMatch);
  syncSearchAll();
  updateStatusBar(shown, matching, terms);
  updateReadout();
  syncHeadTrack();
  stripGridTooltips();
}

// 13.1: nothing on the mobile guide may carry information reachable only by hover, and a
// tap fires an emulated mouseover that would pop util.js's delegated tooltip anyway. Every
// one of these facts is in the program or channel sheet instead.
//
// Done as one sweep at the end of the render rather than gated at each of the eight
// emission sites (recStatusBadge, tagBadgesHtml, the four channel-column renderers, the
// health-fail badge, and the two server-rendered tips the template writes): a gate is one
// more thing a future renderer can forget, and this cannot be forgotten.
function stripGridTooltips() {
  if (!isMobileGuide()) return;
  document.querySelectorAll(
    '#guide-channel-col [data-tip], #guide-program-rows [data-tip]').forEach(el => {
    el.removeAttribute('data-tip');
    el.classList.remove('tip-plain');
  });
}

// ── Quality dots & badges ─────────────────────────────────────────────────────

// ── Channel column (DESIGN.md 12.4) ─────────────────────────────────────────

// Everything the channel column shows that comes from the EPG payload rather than the
// server-rendered markup: the numeric health badge, the tech readout on line two, the DUP
// badge and the group badge's member list.
function renderChannelColumn() {
  channelData.forEach(ch => {
    if (ch.is_group) renderGroupBadge(ch);
    renderLifecycleBadge(ch);
    renderDupBadge(ch);
    renderHealthBadge(ch);
    renderTechReadout(ch);
  });
}

// Provider-removed channels (dev/changelog/626, 627): the guide previously showed a channel the
// provider stopped sending exactly like a healthy one. Mirrors the 'missing' marker both
// grains of the channel search on /channels already carry
// (app/accounts.py::channel_lifecycle_state) - same derived state, rendered here since the
// guide's channel column is a separate surface from the channel-search engine.
function renderLifecycleBadge(ch) {
  const badge = document.querySelector(`.guide-lifecycle-badge[data-channel-id="${ch.id}"]`);
  if (!badge) return;
  const isMissing = ch.lifecycle === 'missing';
  const acct = ch.account_name || 'this account';
  if (isMissing) {
    badge.innerHTML = `<span class="qbadge qbadge-warn tip-plain" data-tip="${escTipAttr(
      `No longer seen in ${acct}'s synced feed since ${ch.lifecycle_date}.\n` +
      'Still shown here because it is in your TV Guide.' + replacementHint(ch, false))}">Missing</span>`;
  } else if (ch.lifecycle_unlisted) {
    // Before the seven days "missing" takes: the account's last sync did not list it, which
    // is what the group page and Replacements call "not in the last sync"
    // (DESIGN-channel-successors.md section 9). It may still play, so the row is not dimmed.
    badge.innerHTML = `<span class="qbadge qbadge-warn tip-plain" data-tip="${escTipAttr(
      `${acct}'s last sync did not list this channel.\n` +
      'It may still play, but nothing updates it.' + replacementHint(ch, false))}">Not in last sync</span>`;
  } else {
    badge.innerHTML = '';
  }
  // Dims the row's other content AND the program cells alongside it (.guide-row) - the pill
  // itself is excluded from the dimming in CSS (.guide-lifecycle-badge is the one thing that
  // must stay full-strength, or the alert it's carrying gets lost in the dimming meant to
  // surface it).
  const row     = document.querySelector(`.guide-channel-row[data-channel-id="${ch.id}"]`);
  const progRow = document.querySelector(`.guide-row[data-channel-id="${ch.id}"]`);
  [row, progRow].forEach(el => { if (el) el.classList.toggle('is-removed', isMissing); });
}

// Shared by the pill's tooltip and the mobile channel sheet's Status line (openChannelSheet)
// so the two surfaces never disagree about whether a replacement exists - both read the
// server's replacement_count, the proposals the channel page's Replace offers
// (channel_successors.guide_rows_view), never re-derived here. Worded per surface: the
// sheet already has its own "Open channel" button, desktop has to name the click target.
function replacementHint(ch, sheet) {
  const n = ch.replacement_count || 0;
  if (!n) return '';
  const who = n === 1 ? 'Another channel carries' : `${n} channels carry`;
  return sheet
    ? ` ${who} the same stream - tap Open channel below to replace it.`
    : `\n${who} the same stream - click the channel name to open its page and replace it.`;
}

// Where a group row's listings come from when that is anything other than the member it
// records from - a pin, or members filling time the first one's listings do not cover. Empty
// when the row shows only its recording member's own listings, which needs no saying.
function groupListingsText(ch) {
  const from = ch.listings_from || [];
  const parts = [];
  if (ch.listings_pinned_name) parts.push(`pinned to ${ch.listings_pinned_name}`);
  const others = from.filter(n => n !== ch.listings_pinned_name);
  if (others.length) parts.push(`${ch.listings_pinned_name ? 'gaps' : 'some times'} filled from ${others.join(', ')}`);
  return parts.join('; ');
}

function renderGroupBadge(ch) {
  const badge = document.querySelector(`.guide-group-badge[data-channel-id="${ch.id}"]`);
  if (!badge) return;
  const memberLines = (ch.members || []).map((m, i) =>
    `${i + 1}. ${m.name} (${m.account_name}) - score ${m.effective_score}${m.scored ? '' : ' (untested)'}`);
  badge.dataset.tip = (
    `Merged channel - records from the best of ${counted(ch.member_count || 0, 'channel')}` +
    // Each line below is one account's copy, and a channel can be on several.
    `${memberLines.length > (ch.member_count || 0) ? `, through ${counted(memberLines.length, 'account copy', 'account copies')}` : ''}\n` +
    `Active: ${ch.active_channel_name || '-'}` +
    (groupListingsText(ch) ? `\nListings: ${groupListingsText(ch)}` : '') +
    (memberLines.length ? `\n${memberLines.join('\n')}` : ''));
}

function renderDupBadge(ch) {
  const row = document.querySelector(`.guide-dup-badges[data-channel-id="${ch.id}"]`);
  if (!row) return;
  row.innerHTML = ch.duplicate_title
    ? `<span class="qbadge qbadge-warn tip-plain" data-tip="${escTipAttr(ch.duplicate_title)}">DUP</span>`
    : '';
}

// The number and the colour both come from effectiveHealthScore(), so they cannot disagree.
// A channel that has never been tested shows `--` in the distinct unknown treatment - never a
// fabricated score, and never styled as a bad one (12.4).
function renderHealthBadge(ch) {
  const state = healthState(ch);

  // 13.5's mobile carrier for the same state. Coloured from the same healthState() call as
  // the badge, so the dot and the number can no more disagree than the badge's colour and
  // its own number can. Hidden by CSS on desktop.
  const dot = document.querySelector(`.guide-health-dot[data-channel-id="${ch.id}"]`);
  if (dot) {
    dot.className = `guide-health-dot hb-${state === 'untested' ? 'none' : state}`;
    dot.setAttribute('role', 'img');
    dot.setAttribute('aria-label', `Health: ${healthBandName(effectiveHealthScore(ch))}`);
  }

  // The row's left edge is its health band, the one color a row carries; it was the
  // account's, which says little now that a row is a provider channel any account of it can
  // play (dev/changelog/2116).
  const crow = channelRowFor(ch.id);
  if (crow) crow.style.borderLeftColor = state === 'untested' ? '' : `var(--band-${state})`;

  const badge = document.querySelector(`.guide-health-badge[data-channel-id="${ch.id}"]`);
  if (!badge) return;
  const score = effectiveHealthScore(ch);
  badge.className = `guide-health-badge hb-${state === 'untested' ? 'none' : state} tip-plain`;

  if (state === 'untested') {
    badge.textContent = '--';
    badge.dataset.tip = (
      'Never tested\nThis channel has no health score yet. Run a health check to measure it.');
    return;
  }
  badge.textContent = String(score);
  const n = ch.health_score_sample_count || 0;
  const lines = [
    `${healthBandName(score)} - score ${score} / 100`,
    `Lifetime health score over ${n} observation${n === 1 ? '' : 's'}.`,
  ];
  if (ch.last_test_status === statusVocab('TEST_STATUS').FAILED) lines.push('The most recent health check FAILED.');
  else if (ch.last_test_error_detail) lines.push(ch.last_test_error_detail);
  badge.dataset.tip = lines.join('\n');
}


// Resolution / frame rate / bitrate / audio, each user-toggleable (12.3), separated by a
// middot at --text-muted - the separator is punctuation between two readable values, and
// --border is a hairline colour too faint to use for a glyph (12.4). A channel with no
// stream details says why rather than showing blanks.
function renderTechReadout(ch) {
  const box = document.querySelector(`.guide-channel-tech[data-channel-id="${ch.id}"]`);
  if (!box) return;
  if (!techFieldsEnabled()) { box.innerHTML = ''; return; }

  if (!hasStreamDetails(ch)) {
    const [label, tip] = noStreamDetailsText(ch);
    box.innerHTML = `<span class="guide-tech tip-plain" data-tip="${escTipAttr(tip)}">${escHtml(label)}</span>`;
    return;
  }

  const bits = [];
  if (LAYOUT.ch_resolution && ch.last_test_resolution) {
    const height = ch.last_test_resolution.split('x')[1];
    bits.push([height ? `${height}p` : ch.last_test_resolution,
      `Video resolution\n${ch.last_test_resolution}, measured on the last successful health check.`]);
  }
  if (LAYOUT.ch_fps && ch.last_test_fps) {
    bits.push([`${Math.round(ch.last_test_fps)}fps`,
      `Frame rate\n${ch.last_test_fps.toFixed(2)} frames per second as reported by the stream.`]);
  }
  if (LAYOUT.ch_bitrate && ch.last_test_bitrate_kbps) {
    const rate = fmtBitrate(ch.last_test_bitrate_kbps, 1);
    bits.push([rate,
      `Video bitrate\nAverage ${rate}, so roughly ${fmtBytes(ch.last_test_bitrate_kbps * 1000 / 8 * 3600)} per hour recorded.`]);
  }
  if (LAYOUT.ch_audio && ch.last_test_audio_codec) {
    const chans = ch.last_test_audio_channels;
    const label = chans ? `${ch.last_test_audio_codec} ${chans}ch` : ch.last_test_audio_codec;
    bits.push([label,
      `Audio track\n${label} - codec and channel count of the stream's primary audio track.`]);
  }
  if (!bits.length) { box.innerHTML = ''; return; }

  box.innerHTML = bits.map(([text, tip], i) =>
    (i ? '<span class="guide-tech-sep">·</span>' : '') +
    `<span class="guide-tech tip-plain" data-tip="${escTipAttr(tip)}">${escHtml(text)}</span>`
  ).join('');
}


// ── Health filter ─────────────────────────────────────────────────────────────

function applyHealthFilter() {
  channelData.forEach(ch => {
    const sidebarRow = document.querySelector(`.guide-channel-row[data-channel-id="${ch.id}"]`);
    const progRow    = document.querySelector(`.guide-row[data-channel-id="${ch.id}"]`);

    [sidebarRow, progRow].forEach(el => {
      if (el) el.classList.remove('channel-health-failed', 'channel-health-warn');
    });
    if (sidebarRow) {
      const old = sidebarRow.querySelector('.health-fail-badge');
      if (old) old.remove();
    }

    if (ch.last_test_status === statusVocab('TEST_STATUS').FAILED) {
      const RS = statusVocab('REC_STATUS');
      const hasActiveRec = (ch.recordings || []).some(r =>
        r.status === RS.SCHEDULED || r.status === RS.IN_PROGRESS || r.status === RS.RETRYING);
      const cls = hasActiveRec ? 'channel-health-warn' : 'channel-health-failed';
      [sidebarRow, progRow].forEach(el => {
        if (el) el.classList.add(cls);
      });
      if (hasActiveRec && sidebarRow) {
        const badge = document.createElement('span');
        badge.className = 'health-fail-badge tip-plain';
        badge.dataset.tip = 'Health check FAILED - but this channel has a scheduled recording';
        badge.innerHTML = `${icon('warning')} Health FAIL`;
        const info = sidebarRow.querySelector('.guide-channel-info');
        if (info) info.appendChild(badge);
      }
    }
  });
}

// ── Saved searches ──────────────────────────────────────────────────────────
// Shared list backing both the instant filter bar and the extended search modal -
// see /api/guide/saved-searches in app/routes/guide.py.

let savedSearches = [];

function fetchSavedSearches() {
  fetch(GUIDE_CONFIG.savedSearchesUrl)
    .then(r => r.json())
    .then(data => { savedSearches = data.results || []; })
    .catch(() => {});
}

function isQuerySaved(q) {
  const lower = q.trim().toLowerCase();
  return savedSearches.some(s => s.query.toLowerCase() === lower);
}

function saveSearch(query, saveBtn, onSaved) {
  jsonFetch(GUIDE_CONFIG.savedSearchesUrl, {
    method: 'POST',
    body: JSON.stringify({ query }),
  })
    .then(data => {
      if (!savedSearches.some(s => s.id === data.id)) {
        savedSearches.push({ id: data.id, query: data.query });
      }
      if (saveBtn) {
        const input = saveBtn.parentElement && saveBtn.parentElement.querySelector('input');
        if (input) updateSaveButtonVisibility(input, saveBtn);
      }
      if (onSaved) onSaved();
    })
    .catch((err) => {
      showToast(`That search was not saved: ${(err && err.message) || 'try again'}.`, { type: 'error' });
    });
}

function deleteSavedSearch(id, onDeleted) {
  jsonFetch(GUIDE_CONFIG.deleteSavedSearchUrlBase + id + '/delete', { method: 'POST' })
    .then(() => {
      savedSearches = savedSearches.filter(s => s.id !== id);
      if (onDeleted) onDeleted();
    })
    .catch((err) => {
      showToast(`That saved search was not deleted: ${(err && err.message) || 'try again'}.`, { type: 'error' });
    });
}

function updateSaveButtonVisibility(inputEl, saveBtn) {
  const val = inputEl.value.trim();
  const saved = isQuerySaved(val);
  // The star is FILLED when the current text is already saved rather than vanishing, so the
  // control's state is legible instead of the affordance simply disappearing (DESIGN.md 13.4,
  // the same on desktop). Visibility itself is CSS's job on a guide toolbar - it keys off
  // .has-value per 3.11 - so no inline display is set there. Both of today's call sites are
  // in one; the fallback is what a search box mounted anywhere else would need.
  saveBtn.classList.toggle('is-saved', saved && val.length >= 2);
  if (!saveBtn.closest('.guide-toolbar')) {
    saveBtn.style.display = (val.length >= 2 && !saved) ? '' : 'none';
  }
}

function renderSavedSearchDropdown(dropdownEl, inputEl, saveBtn, onSelect) {
  updateSaveButtonVisibility(inputEl, saveBtn);

  const filterVal = inputEl.value.trim().toLowerCase();
  const matches = filterVal
    ? savedSearches.filter(s => s.query.toLowerCase().includes(filterVal))
    : savedSearches;

  if (matches.length === 0) {
    dropdownEl.innerHTML = '<div class="saved-search-empty">No saved searches yet</div>';
    return;
  }

  dropdownEl.innerHTML = matches.map(s => `
    <div class="saved-search-row" data-id="${s.id}">
      <span class="saved-search-text">${escHtml(s.query)}</span>
      <button type="button" class="saved-search-delete" data-id="${s.id}"
              title="Delete saved search" aria-label="Delete saved search">${icon('close')}</button>
    </div>
  `).join('');

  dropdownEl.querySelectorAll('.saved-search-row').forEach(row => {
    row.addEventListener('click', function (e) {
      if (e.target.closest('.saved-search-delete')) return;
      const match = savedSearches.find(s => s.id === Number(row.dataset.id));
      if (match) onSelect(match.query);
      dropdownEl.style.display = 'none';
    });
  });

  dropdownEl.querySelectorAll('.saved-search-delete').forEach(btn => {
    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      deleteSavedSearch(Number(btn.dataset.id), () => {
        renderSavedSearchDropdown(dropdownEl, inputEl, saveBtn, onSelect);
      });
    });
  });
}

function wireSavedSearchUI(inputId, saveBtnId, dropdownId, wrapId, onSelect) {
  const inputEl = document.getElementById(inputId);
  const saveBtn = document.getElementById(saveBtnId);
  const dropdownEl = document.getElementById(dropdownId);
  const wrapEl = document.getElementById(wrapId);
  if (!inputEl || !saveBtn || !dropdownEl || !wrapEl) return;

  inputEl.addEventListener('focus', function () {
    renderSavedSearchDropdown(dropdownEl, inputEl, saveBtn, onSelect);
    dropdownEl.style.display = '';
  });

  inputEl.addEventListener('input', function () {
    updateSaveButtonVisibility(inputEl, saveBtn);
    if (dropdownEl.style.display !== 'none') {
      renderSavedSearchDropdown(dropdownEl, inputEl, saveBtn, onSelect);
    }
  });

  saveBtn.addEventListener('click', function () {
    const q = inputEl.value.trim();
    if (q.length >= 2) {
      saveSearch(q, saveBtn, () => renderSavedSearchDropdown(dropdownEl, inputEl, saveBtn, onSelect));
    }
  });

  document.addEventListener('click', function (e) {
    if (!wrapEl.contains(e.target)) dropdownEl.style.display = 'none';
  });
}

// ── Helpers ───────────────────────────────────────────────────────────────────

// ── Init ──────────────────────────────────────────────────────────────────────

document.addEventListener('DOMContentLoaded', function () {
  // Grid-only wiring - absent on pages that embed only the search/record modals
  // (recording detail), which have no guide grid, nav bar, or instant-search box.
  const hasGrid = !!document.getElementById('guide-program-area');
  let searchTimer = null;
  if (hasGrid) {
    // Navigation - scroll instead of refetch. The .timenav segmented control carries its jump
    // size in data-nav, so one delegated listener covers all four jumps and adding a jump size
    // is markup-only. Every id below belongs to the channel detail page's own control bar,
    // which has no .timenav - all null-guarded, since neither page has both.
    const timenav = document.getElementById('guide-timenav');
    if (timenav) {
      timenav.addEventListener('click', e => {
        const btn = e.target.closest('button[data-nav]');
        if (btn) scrollGuide(Number(btn.dataset.nav));
      });
    }
    const btnNow = document.getElementById('btn-now');
    if (btnNow) btnNow.addEventListener('click', scrollToNow);

    wireDayPicker();
    wireChannelTaps();

    // Crossing the breakpoint changes the time scale, which Layout applies and the whole
    // sticky stack, so the grid is rebuilt rather than left half in the other mode.
    MOBILE_MQ.addEventListener('change', () => {
      closeSheet();
      applyBreakpoint();
      renderGuide();
      scrollToNow();
      const area = document.getElementById('guide-program-area');
      if (area && !area.clientWidth) _drawnHidden = true;
    });
    window.addEventListener('resize', () => {
      measureTopBarHeight();
      measureToolbarHeight();
    });

    // The header track lives outside the scroller on the guide, so it is repositioned on
    // every scroll frame - not debounced, or it visibly lags the grid. Only the readout is.
    document.getElementById('guide-program-area').addEventListener('scroll', () => {
      syncHeadTrack();
      if (labelDebounce) clearTimeout(labelDebounce);
      labelDebounce = setTimeout(() => { updateReadout(); }, 60);
    });

    // Instant search (debounced)
    // The schedules card has no Find cluster: the search box is absent there.
    const guideSearchWrap = document.querySelector('.guide-search-wrap');
    const guideSearch = document.getElementById('guide-search');
    if (guideSearch) {
      guideSearch.addEventListener('input', function () {
        if (guideSearchWrap) guideSearchWrap.classList.toggle('has-value', this.value.length > 0);
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => renderGuide(), 200);
      });
    }

    const guideSearchClear = document.getElementById('guide-search-clear');
    if (guideSearchClear) {
      guideSearchClear.addEventListener('click', () => {
        const input = document.getElementById('guide-search');
        input.value = '';
        if (guideSearchWrap) guideSearchWrap.classList.remove('has-value');
        clearTimeout(searchTimer);
        renderGuide();
        input.focus();
      });
    }
  }

  fetchSavedSearches();
  if (hasGrid) {
    wireSavedSearchUI('guide-search', 'guide-search-save', 'guide-search-dropdown', 'guide-search-wrap', function (query) {
      const input = document.getElementById('guide-search');
      input.value = query;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  }

  // Filter: built before the first render, so it starts in the nothing-active state.
  buildProgramFilter();
  document.addEventListener('mousemove', onGridPointer);
  document.addEventListener('mouseout', e => { if (!e.relatedTarget) lightRecordings(null, new Set(), null); });

  // The head's close button, the backdrop and Escape are wireModal's (recordModalEl).
  document.getElementById('modal-cancel').addEventListener('click', closeModal);

  // Recompute padded start/stop when the profile selection changes (a new recording, or an
  // edit still at ChannelBin's window) - but never for a field the user has since hand-edited
  // (dev/docs/BUGS.md 2026-08-06).
  const modalStartInput = document.getElementById('modal-start');
  const modalStopInput  = document.getElementById('modal-stop');
  if (modalStartInput) {
    modalStartInput.addEventListener('input', () => { _modalStartEdited = true; applyLateNote(); });
  }
  if (modalStopInput)  modalStopInput.addEventListener('input',  () => { _modalStopEdited = true; });
  const modalProfileSel = document.getElementById('modal-profile');
  if (modalProfileSel) {
    modalProfileSel.addEventListener('change', () => {
      _modalProfilePicked = true;
      applyProfilePadding(); applyProfileName(); applyLateNote(); applyMoveChoice();
    });
  }
  const modalMoveSel = document.getElementById('modal-move');
  if (modalMoveSel) {
    modalMoveSel.addEventListener('change', () => {
      // A choice made here is an answer whether or not the stored one was handed over.
      document.getElementById('modal-move-loaded').value = '1';
      applyMoveChoice();
    });
  }
  const modalNameInput = document.getElementById('modal-name');
  if (modalNameInput) modalNameInput.addEventListener('input', () => { _modalNameEdited = true; });

  // Active recording modal: its head's close button, the backdrop and Escape are wireModal's.
  document.getElementById('active-rec-close').addEventListener('click', closeActiveRecModal);

  document.getElementById('active-rec-save-stop').addEventListener('click', async function () {
    const recId = _activeRecId;
    if (!recId) return;
    const stopVal = document.getElementById('active-rec-stop').value;
    if (!stopVal) { showActiveRecError('Please enter a stop time.'); return; }
    document.getElementById('active-rec-error').style.display = 'none';
    try {
      await jsonFetch('/recordings/' + recId + '/adjust-stop', {
        method: 'POST',
        body: JSON.stringify({
          stop_time: stopVal, stop_time_utc: modalTimes().activeStop.utc(),
        }),
      });
      // A running recording on an account this now blocks moves off it within its
      // watchdog's next check (app/watchdog.py::_check_account_block).
      const blocks = blockPickerPayload('active-rec');
      if (blocks) {
        await jsonFetch(`/api/recordings/${recId}/account-blocks`, {
          method: 'POST',
          body: JSON.stringify({ blocks }),
        });
      }
      closeActiveRecModal();
      fetchAndRender();
    } catch (e) {
      showActiveRecError(e.message || 'Could not update stop time.');
    }
  });

  document.getElementById('active-rec-stop-btn').addEventListener('click', function () {
    activeRecAction('/stop-json', {
      title: 'Stop recording',
      message: 'The recording stops now and what was captured is joined into one file.',
      confirmLabel: 'Stop',
    });
  });

  document.getElementById('active-rec-pause-btn').addEventListener('click', function () {
    const isPaused = this.dataset.paused === '1';
    if (isPaused) {
      activeRecAction('/resume-json', null);
    } else {
      activeRecAction('/pause-json', null);
    }
  });

  document.getElementById('active-rec-cancel-btn').addEventListener('click', function () {
    activeRecAction('/cancel-json', {
      title: 'Abort recording',
      message: 'Capture stops now.',
      consequence: 'Every recorded segment will be permanently deleted from disk. This cannot be undone.',
      confirmLabel: 'Abort',
      danger: true,
    });
  });

  // Stream URL mask/reveal + copy
  document.getElementById('modal-url-toggle').addEventListener('click', function () {
    const display = document.getElementById('modal-url-display');
    const raw = document.getElementById('modal-url').value;
    const revealed = display.dataset.revealed === 'true';
    display.value = revealed ? maskCreds(raw) : raw;
    display.dataset.revealed = revealed ? 'false' : 'true';
    this.textContent = revealed ? 'Show' : 'Hide';
  });

  document.getElementById('modal-url-copy').addEventListener('click', function () {
    const raw = document.getElementById('modal-url').value;
    const btn = this;
    copyText(raw)
      .then(() => { btn.textContent = 'Copied!'; setTimeout(() => { btn.textContent = 'Copy'; }, 2000); })
      .catch((e) => showToast(e.message, { type: 'error' }));
  });

  // Modal form - intercept submit and stay on guide. Replace mode instead navigates to the
  // new recording's detail page (the page's own recording was just deleted server-side).
  document.getElementById('modal-form').addEventListener('submit', async function(e) {
    e.preventDefault();
    // One request per click: a second submit while the first is out would schedule twice.
    // Said in the dialog, which may be one opened on another program since: a Save that did
    // nothing and said nothing reads as saved.
    if (_modalSubmitting) {
      showModalError('An earlier save has not finished yet. Try again in a moment.');
      return;
    }
    document.getElementById('modal-error').style.display = 'none';
    const data = new URLSearchParams(new FormData(this));
    // Which page the dialog was opened on, for the new recording's creation event. The
    // server reads it against its own list and never trusts it for anything else.
    data.set('source', GUIDE_CONFIG.recordSource || '');
    _modalSubmitting = true;
    try {
      await submitModalForm(this, data);
    } finally {
      _modalSubmitting = false;
    }
  });

  // Cancel (scheduled-recording) button
  document.getElementById('modal-delete').addEventListener('click', async function () {
    const recId = this.dataset.recId;
    if (!recId) return;
    if (!(await confirmModal({
      title: 'Cancel recording',
      message: 'This scheduled recording is removed before it starts.',
      confirmLabel: 'Cancel recording',
    }))) return;
    document.getElementById('modal-error').style.display = 'none';
    try {
      await jsonFetch(GUIDE_CONFIG.editRecordingUrlBase + recId + '/cancel-json', {
        method: 'POST',
        body: JSON.stringify({ expect: statusVocab('REC_STATUS').SCHEDULED }),
      });
      closeModal();
      fetchAndRender();
      if (typeof window.onScheduleSaved === 'function') window.onScheduleSaved();
    } catch (e) {
      showModalError(e.message || 'Cancel failed.');
    }
  });
  // The channel column's click handling lives in wireChannelTaps() - one listener covering
  // both the desktop navigation and the mobile channel sheet.

  // "Include failed channels" now lives in the Layout popover (12.3) and persists with the
  // rest of it. This applies the server-rendered initial state to the grid so the markup the
  // server sent already equals the state the user last chose - JS upgrades it, it is never
  // required to calm the page down afterwards.
  applyShowFailed();
  wireLayoutPopover();
  wireSortControl();

  // Initial load + periodic refresh - grid pages only
  if (hasGrid) {
    // Before initWindow(), because the time scale it establishes is breakpoint-dependent.
    applyBreakpoint();
    initWindow();
    fetchAndRender();

    // Refresh now-line every minute
    setInterval(updateNowLine, 60000);

    // Auto-refresh EPG every 5 minutes (preserves scroll position via fetchAndRender)
    setInterval(fetchAndRender, 5 * 60 * 1000);

    // A recording starting, ending or being scheduled elsewhere re-reads the grid on the
    // next nav poll rather than at the 5-minute tick, which left a running recording's
    // cell saying SCHEDULED (dev/docs/BUGS.md 2026-10-23 06:36:01 AM). The first poll only records:
    // the grid was fetched moments before it. Waits while an overlay is open, since a
    // re-render closes the popover or modal it was opened from; the next poll asks again.
    let recSig;
    window.__applyRecordingSignature = (sig) => {
      if (typeof sig !== 'string') return;
      if (recSig === undefined) { recSig = sig; return; }
      if (sig === recSig || overlayOpen()) return;
      recSig = sig;
      fetchAndRender();
    };
  }

  // Re-render program cells on viewport width change (rotation, browser resize).
  // Intentionally ignores height-only changes so that showing/hiding the mobile
  // keyboard (which only changes viewport height) does not wipe the active filter.
  let resizeTimer = null;
  let lastViewportWidth = window.innerWidth;
  window.addEventListener('resize', function () {
    const newWidth = window.innerWidth;
    if (newWidth === lastViewportWidth) return;
    lastViewportWidth = newWidth;
    if (resizeTimer) clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      // The toolbar wraps at narrow widths, which moves the grid header's sticky offset -
      // re-measure before re-rendering rather than letting the stack desync.
      measureToolbarHeight();
      if (channelData.length) renderGuide();
    }, 150);
  });
});
