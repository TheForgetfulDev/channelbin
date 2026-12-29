// Shared frontend helpers - canonical home per CLAUDE.md's coding-standards table.
// Loaded from base.html <head> so every page (including inline content-block scripts)
// can rely on these. Plain function declarations only: a leftover page-local duplicate
// `function` re-declaration is tolerated by the engine, a `const` collision would throw.

// The length of a label's longest word, which is what its size on a tab or a tile has to fit.
// A word ends at a space or a hyphen, the places a line may break.
// duplicated from app/nav.py::longest_word - the server sizes the bar it draws, a script
// the labels it draws.
function longestWord(name) {
  return Math.max(...String(name).replace(/-/g, ' ').trim().split(/\s+/).map((w) => w.length));
}

function escHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

// Glob-style wildcards (`*` = any run, `?` = one character) for client-side filtering -
// the JS counterpart to app/search_index.py's has_wildcards()/glob_to_like(), which do the
// same job server-side for SQL LIKE. Deliberately not regex: only * and ? are special,
// everything else in the term is escaped literally. A term with no wildcard character
// still matches (unanchored substring, same as always) via globRegExpBody's plain-escape
// branch - this is the switch between the two, not a mode the user selects.
function hasWildcard(term) {
  return /[*?]/.test(term);
}

// The regex source (no flags) for a glob term, unanchored so it behaves as a substring
// match. Exposed separately from globMatch so callers building several terms into one
// highlight pass (channel-search.js's highlight()) can compose them.
function globRegExpBody(term) {
  return hasWildcard(term)
    ? term.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.')
    : term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function globMatch(text, term) {
  if (!term) return true;
  return new RegExp(globRegExpBody(term), 'i').test(String(text ?? ''));
}

// null/undefined -> '-' (unknown), 0 -> '0 B'; scales to TB with one decimal.
function fmtBytes(n) {
  if (n === null || n === undefined) return '-';
  if (n < 1024) return `${Math.round(n)} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let v = n / 1024, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(1)} ${units[i]}`;
}

function nf(n) {
  return Number(n || 0).toLocaleString();
}

// A bitrate given in kilobits per second, as the app writes it everywhere: megabits a second,
// 'Mb/s' - never 'MB/s', which is bytes and eight times the number (dev/changelog/1341). The
// caller decides what an unknown rate reads as; this formats a number only.
function fmtBitrate(kbps, digits = 2) {
  return `${(Number(kbps) / 1000).toFixed(digits)} Mb/s`;
}

// THE mobile breakpoint, as JS sees it. It must stay equal to the `@media (max-width: 960px)`
// query in style.css and guide.css - CSS decides what a surface LOOKS like and this decides
// what it is BUILT from, and the two disagreeing at two widths is where landscape phones fell
// through before dev/changelog/1094. One matchMedia object, so a page that listens for the
// breakpoint changing (`MOBILE_MQ.addEventListener('change', ...)`) listens on the same one
// every other page reads; tests/test_static_invariants.py::SingleMobileBreakpointTests holds
// the number. `var`, deliberately: a page script reads this by name, and only a global-object
// binding survives every way a script can be loaded - a `const` evaluated through
// window.eval (how the jsdom harnesses load this file) stays inside that eval. A document
// with no matchMedia at all (jsdom's default) gets a query that never matches rather than a
// TypeError that stops every page script after this line.
var MOBILE_MQ = window.matchMedia  // eslint-disable-line no-var
  ? window.matchMedia('(max-width: 960px)')
  : { media: '(max-width: 960px)', matches: false, addEventListener() {}, removeEventListener() {} };
function isPhone() {
  return MOBILE_MQ.matches;
}

// Whether the device is set to light: what the System theme follows (app/themes.py writes
// ChannelBin Light inside the same media query, so the page itself never needs this). Words
// only - the theme dialog's "your device is set to light now" - never a color.
var LIGHT_SCHEME_MQ = window.matchMedia  // eslint-disable-line no-var
  ? window.matchMedia('(prefers-color-scheme: light)')
  : { media: '(prefers-color-scheme: light)', matches: false, addEventListener() {}, removeEventListener() {} };
function deviceIsLight() {
  return LIGHT_SCHEME_MQ.matches;
}

// A page's boot block: `<script type="application/json" id="...">` rendered by the server,
// read once. `fallback` is what a missing or unparseable block answers with (null, or `{}`
// for a page that spreads it); a block that is present but will not parse is said out loud,
// because a page silently running on defaults is the state that reads as "nothing happened".
// `root` is another document to read it from, such as a page re-fetched to swap regions.
function readBootJson(id, fallback = null, root = document) {
  const el = root.getElementById(id);
  if (!el) return fallback;
  try {
    return JSON.parse(el.textContent);
  } catch (err) {
    console.warn(`The #${id} boot block did not parse; using the fallback.`, err);
    return fallback;
  }
}

// withSeconds=true (default) is for live tickers (elapsed/remaining/downtime) - every
// current call site is one of those, so seconds show at every scale, not just under 1h.
// withSeconds=false is the bare DESIGN.md 9.1 form ('3h 1m' / '2h' / '42m') for
// static/summary durations, which are otherwise server-rendered via the `duration`
// Jinja filter (app/routes/recordings.py::_fmt_duration) - keep the two in sync.
// The word alone: plural(1, 'folder') -> 'folder', plural(2, 'folder') -> 'folders',
// plural(2, 'is', 'are') -> 'are'. The JS half of app/fmt_utils.py::plural(); counted() is
// the form that carries the number. The one pluralizer for page scripts - six of them each
// wrote their own before these existed (dev/changelog/1343).
function plural(n, one, many) {
  return Number(n) === 1 ? one : (many || `${one}s`);
}

// '1 program' / '3 programs' - a number with its noun. The JS half of
// app/fmt_utils.py::counted(), same arguments.
function counted(n, one, many) {
  return `${nf(n)} ${plural(n, one, many)}`;
}

// 'a', 'a and b', 'a, b and c' - the JS half of app/fmt_utils.py::join_labels(): repeats dropped,
// order kept, empty in and empty string out.
function joinLabels(labels) {
  const list = [...new Set(labels)];
  if (list.length < 2) return list.join('');
  return `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
}

function fmtDur(s, withSeconds = true) {
  s = Math.floor(Math.max(0, s || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (withSeconds) {
    if (h) return `${h}h ${m}m ${sec}s`;
    if (m) return `${m}m ${sec}s`;
    return `${sec}s`;
  }
  if (h && m) return `${h}h ${m}m`;
  if (h) return `${h}h`;
  if (!m && sec) return `${sec}s`;
  return `${m}m`;
}

// ── The time-axis scale (DESIGN.md 13.1, 16.3) ───────────────────────────────
// Desktop is 4px/min (240px/hr); mobile is 3px/min (30 min = 90px). These are MEASURED
// densities, not guesses - 13.1 records how they were arrived at.
//
// They live here rather than in guide.js because there are now two surfaces drawing a
// horizontal time axis at the same scale: the TV Guide grid and the Live Dashboard's
// timeline. DESIGN.md 16.3 is explicit that the dashboard READS the scale rather than
// copying it - "a second hand-typed copy diverges the first time either is tuned, and the
// divergence is invisible on either page alone." One definition, two readers.
//
// Every reader takes the value at call time: the scale is a property of the breakpoint, and
// the breakpoint can change under a live page (rotation, a resized window).
const PX_PER_MIN_DESKTOP = 4;
const PX_PER_MIN_MOBILE = 3;

// Where a time axis parks NOW on first paint: a third of the way across the viewport, so
// enough of the recent past is visible to see what just finished while most of the width is
// spent on what has not happened yet. Shared for the same reason as the scale above - the
// two axes must open the same way.
const NOW_SCROLL_DIVISOR = 3;

// Date instant -> `datetime-local` input value ('YYYY-MM-DDTHH:MM') showing the wall-clock
// time in `tz`, never the browser's timezone.
//
// guide.js used to carry its own utcToLocalInput/tzMidnightUTC doing the identical
// offset-correction trick behind a one-line `new Date(iso + 'Z')` adapter (and a
// zero-padded 'T00:00' string adapter for tzInputValueToDate). Those were removed and its
// six call sites now call these two functions directly - see dev/changelog/622.
function dateToTzInputValue(date, tz) {
  const p = {};
  new Intl.DateTimeFormat('en-US', {
    timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  }).formatToParts(date).forEach(({ type, value }) => { p[type] = value; });
  const h = p.hour === '24' ? '00' : p.hour;
  return `${p.year}-${p.month}-${p.day}T${h}:${p.minute}`;
}

// `tz`'s offset from UTC at instant `ms`, in ms (EDT is -4h).
function tzOffsetMs(ms, tz) {
  const p = {};
  new Intl.DateTimeFormat('en-US', {
    timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  }).formatToParts(new Date(ms)).forEach(({ type, value }) => { p[type] = value; });
  const hh = p.hour === '24' ? 0 : parseInt(p.hour, 10);
  const whole = Math.floor(ms / 1000) * 1000;
  return Date.UTC(+p.year, +p.month - 1, +p.day, hh, +p.minute, +p.second) - whole;
}

// Every instant a `datetime-local` value ('YYYY-MM-DDTHH:MM') can mean as a wall-clock time
// in `tz`. `first` is the reading app/tz_utils.py::parse_local_to_utc gives (Python's fold=0:
// the offset in force before a change), so the browser and the server always agree on bare
// wall text. `second` is the later pass of an hour a fall-back repeats, else null; `skipped`
// is a time a spring-forward never shows, which `first` reads with the old offset (2:30 AM
// lands at 3:30 AM). The offset is read either side of the wall time, never at the wall time
// taken as UTC: that point is hours from the real instant, so on a change day it picked up
// the wrong offset (dev/docs/BUGS.md 2026-10-31 @ 11:27:30 PM ET).
function tzWallInstants(value, tz) {
  const [datePart, timePart] = value.split('T');
  const [y, mo, d] = datePart.split('-').map(Number);
  const [h, mi] = timePart.split(':').map(Number);
  const wall = Date.UTC(y, mo - 1, d, h, mi, 0);
  const DAY = 86400000;
  const before = tzOffsetMs(wall - DAY, tz);
  const after = tzOffsetMs(wall + DAY, tz);
  const fits = (off) => tzOffsetMs(wall - off, tz) === off;
  const readings = [...new Set([before, after])].filter(fits).map((off) => wall - off)
    .sort((a, b) => a - b);
  if (!readings.length) return { first: new Date(wall - before), second: null, skipped: true };
  return {
    first: new Date(readings[0]),
    second: readings.length > 1 ? new Date(readings[1]) : null,
    skipped: false,
  };
}

// Reverse of dateToTzInputValue: a `datetime-local` value meant as a wall-clock time in `tz`
// -> the real Date instant it refers to (the first, for a repeated time).
function tzInputValueToDate(value, tz) {
  return tzWallInstants(value, tz).first;
}

// A `datetime-local` field that keeps the instant it holds, in the display timezone. Wall
// text cannot say which pass of an hour a DST fall-back repeats it means, so a field filled
// from a known instant (a program's start, a recording's stop) keeps that instant and mirrors
// it into `hidden` as ISO UTC, which app/tz_utils.py::parse_form_time prefers over the text.
// Typing into the field forgets it. A time a change repeats or skips gets a line in `note`
// naming the instant it stands for, with a switch to the other pass of a repeated one, so the
// choice is never made in silence (dev/docs/BUGS.md 2026-10-31 @ 11:27:31 PM ET). `onPick`
// runs when the user switches pass, which is an edit of the field like typing is.
function wallTimeField(input, { hidden = null, note = null, onPick = null } = {}) {
  const tz = displayTz();
  let held = null;
  const zoneName = (d) => {
    const part = tzFormatter({ hour: 'numeric', timeZoneName: 'short' }).formatToParts(d)
      .find((p) => p.type === 'timeZoneName');
    return part ? part.value : tz;
  };
  const instant = () => {
    if (!input.value) return null;
    if (held && dateToTzInputValue(held, tz) === input.value) return held;
    return tzInputValueToDate(input.value, tz);
  };
  const choose = (d) => {
    held = d;
    if (hidden) hidden.value = d ? d.toISOString() : '';
    render();
  };
  function render() {
    if (!note) return;
    const r = input.value ? tzWallInstants(input.value, tz) : null;
    note.textContent = '';
    if (!r || (!r.second && !r.skipped)) {
      note.style.display = 'none';
      return;
    }
    const day = fmtDateTz(r.first, { weekday: 'short', month: 'short', day: 'numeric' });
    if (r.skipped) {
      note.textContent = `${fmtHhmm(input.value.split('T')[1])} does not happen on ${day}: `
        + `the clocks go forward an hour. This is read as ${fmtTimeTz(r.first)} `
        + `(${zoneName(r.first)}).`;
    } else {
      const at = instant();
      const isSecond = at.getTime() === r.second.getTime();
      const other = isSecond ? r.first : r.second;
      note.append(`${fmtTimeTz(r.first)} happens twice on ${day}: the clocks go back an hour. `
        + `This is the ${isSecond ? 'second' : 'first'} one (${zoneName(at)}). `);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-sm';
      btn.textContent = `Use the ${isSecond ? 'first' : 'second'} one (${zoneName(other)})`;
      btn.addEventListener('click', () => {
        choose(other);
        if (onPick) onPick();
      });
      note.append(btn);
    }
    note.style.display = '';
  }
  input.addEventListener('input', () => choose(null));
  return {
    // Fill the field from an instant (a Date), which it then keeps.
    set(date) {
      input.value = dateToTzInputValue(date, tz);
      choose(date);
    },
    // The instant the field stands for: the kept one while the text still shows it, else
    // the first reading of the text; null when empty.
    instant,
    // That instant as ISO UTC for a JSON or form body, '' when empty.
    utc() {
      const at = instant();
      return at ? at.toISOString() : '';
    },
  };
}

// ── Display timezone and clock format ────────────────────────────────────────
// The client half of time rendering. Server-rendered content formats through
// app/tz_utils.py and never touches any of this; these cover what JavaScript draws
// itself - SSE timestamps, live clocks, the guide's time ruler, client-built tooltips.
//
// Both settings come from the <meta> tags base.html puts on every page, so a page needs
// no config plumbing of its own to render a time correctly. Eleven templates used to
// inject the same two values into their own JS globals in four different spellings
// (`tz:` vs `timezone:`, two opposite Jinja conditionals for the boolean, one inverted
// `format24`), and the page that never got the plumbing at all - the dashboard timeline -
// silently rendered the BROWSER's timezone instead of the configured one for as long as
// it existed. dev/changelog/654, dev/docs/BUGS.md 2026-08-14.
//
// Memoized on first read: the tags are static for the life of the document.
let _displayTz = null;
function displayTz() {
  if (_displayTz === null) {
    const meta = document.querySelector('meta[name="display-tz"]');
    _displayTz = (meta && meta.content) || 'UTC';
  }
  return _displayTz;
}

let _displayHour12 = null;
function displayHour12() {
  if (_displayHour12 === null) {
    const meta = document.querySelector('meta[name="display-hour12"]');
    _displayHour12 = !meta || meta.content !== 'false';
  }
  return _displayHour12;
}

// ---------------------------------------------------------------------------
// Health-score bands
// ---------------------------------------------------------------------------
// The browser's half of app/health_bands.py. base.html serves the resolved bands in a meta
// tag, so the numbers live in exactly one place across Python, Jinja and JS - before
// dev/changelog/771 the `< 50 / < 80` ternary was re-typed at eleven sites and could not be
// changed together. Memoized like displayTz(): the tag is static for the life of the page.
let _healthBands = null;
function healthBands() {
  if (_healthBands === null) {
    const meta = document.querySelector('meta[name="health-bands"]');
    let parsed = null;
    try {
      parsed = meta && meta.content ? JSON.parse(meta.content) : null;
    } catch (e) {
      // A malformed tag must not take the whole page's JS down with it - band everything as
      // untested and say so, which is the honest reading of "we do not know the cut points".
      console.error('health-bands meta is not valid JSON', e);
    }
    _healthBands = (parsed && Array.isArray(parsed.bands)) ? parsed : { bands: [], untested: { key: 'untested', label: 'Never tested', css: 'hb-none' } };
  }
  return _healthBands;
}

// The band key for a score - 'great' | 'good' | 'fair' | 'poor' | 'untested'.
function healthBand(score) {
  if (score === null || score === undefined) return 'untested';
  const bands = healthBands().bands;
  for (const b of bands) {
    if (score >= b.floor) return b.key;
  }
  // Below every floor: only reachable for a negative score (manual adjustment is applied
  // unclamped), which the bottom band is the nearest answer for.
  return bands.length ? bands[bands.length - 1].key : 'untested';
}

// The `.hb-*` CSS modifier for a score.
function healthBandCss(score) {
  return `hb-${healthBand(score)}`;
}

// The band's bare name ("Fair"), for prose that already shows the number beside it.
function healthBandName(score) {
  return _bandField(score, 'name');
}

function _bandField(score, field) {
  const key = healthBand(score);
  if (key === 'untested') return healthBands().untested[field] || '';
  const band = healthBands().bands.find(b => b.key === key);
  return band ? band[field] : '';
}

// Recording-status vocabulary
// ---------------------------------------------------------------------------
// The browser's half of app/fmt_utils.py's REC_STATUS_DISPLAY, served in a meta tag by
// base.html exactly as the health bands are. A recording's status is stored under one name
// and shown under another - CONCATENATING is shown as JOINING, ABORTED as CANCELLED - so
// any script that labels a status from a raw enum either reads this table or writes a
// second one. Two scripts wrote one: the Dashboard's has been folded in here, and the TV
// Guide's called both CONCATENATING and ANALYZING "Recorded" while naming the phase after
// them correctly (dev/changelog/1083). Memoized like healthBands(): the tag is static for
// the life of the page.
let _recStatusVocab = null;
function recStatusVocab() {
  if (_recStatusVocab === null) {
    const meta = document.querySelector('meta[name="rec-status-labels"]');
    let parsed = null;
    try {
      parsed = meta && meta.content ? JSON.parse(meta.content) : null;
    } catch (e) {
      // A malformed tag must not take the page's JS down with it. Every caller below
      // treats an absent word as "this status has no name here" and shows the raw status
      // rather than a borrowed one, which is the honest reading.
      console.error('rec-status-labels meta is not valid JSON', e);
    }
    _recStatusVocab = (parsed && parsed.labels) ? parsed : { labels: {}, badges: {}, waiting: '' };
    if (!_recStatusVocab.badges) _recStatusVocab.badges = {};
  }
  return _recStatusVocab;
}

// What a human calls this Recording.status - CONCATENATING is shown as a join, and so on.
// null for a status the server named no word for, so a caller can tell "not in the table"
// from "named the empty string" and say something loud about it.
function recStatusLabel(status) {
  const labels = recStatusVocab().labels;
  return Object.prototype.hasOwnProperty.call(labels, status) ? labels[status] : null;
}

// The `.b-*` badge class for a Recording.status, from the same server table as the label.
// null for a status the table does not name, exactly as recStatusLabel() (dev/changelog/1212).
// The active-tint class for a severity-keyed .chip (style.css .chip.active.tone-*). One map
// for both vocabularies in use - log levels (WARNING, CRITICAL) and alert severities (WARN,
// CRIT) - so the Logs and Notifications pages share one rule instead of each tinting its own
// chips. INFO is .chip.active's own accent look and gets no class. Returns '' or ' tone-x',
// ready to append to a class list.
function severityToneClass(level) {
  const tone = {
    DEBUG: 'tone-muted',
    WARN: 'tone-warn', WARNING: 'tone-warn',
    ERROR: 'tone-bad', CRIT: 'tone-bad', CRITICAL: 'tone-bad',
  }[String(level || '').toUpperCase()];
  return tone ? ` ${tone}` : '';
}

function recStatusClass(status) {
  const badges = recStatusVocab().badges;
  return Object.prototype.hasOwnProperty.call(badges, status) ? badges[status] : null;
}

// The status vocabularies app/database.py declares (REC_STATUS_*, ACCOUNT_STATUS_*,
// SYNC_LOG_*, ...), from base.html's status-vocab meta tag, keyed by family:
// `statusVocab('ACCOUNT_STATUS').SYNCING`, `statusVocab('SYNC_LOG').PARTIAL`. A script
// compares against these rather than typing the word, so a renamed status cannot leave a
// comparison that matches nothing. Memoized like recStatusVocab(); a missing or malformed
// tag, or an unknown family, yields an empty table, and a comparison against an undefined
// member is simply false.
let _statusVocab = null;
function statusVocab(family) {
  if (_statusVocab === null) {
    const meta = document.querySelector('meta[name="status-vocab"]');
    let parsed = null;
    try {
      parsed = meta && meta.content ? JSON.parse(meta.content) : null;
    } catch (e) {
      console.error('status-vocab meta is not valid JSON', e);
    }
    _statusVocab = (parsed && typeof parsed === 'object') ? parsed : {};
  }
  return _statusVocab[family] || {};
}

// The one way a script draws an icon: a meaning from the registry (app/icons.py), drawn
// from the generated MDI sprite. Writes exactly the markup the Jinja icon() global does
// (tests/test_icon_registry.py holds the two equal). An unknown name draws nothing and says
// so in the console - a typo is a missing icon, never a broken page. The names come from
// base.html's <meta name="icon-sprite">; a document without it (a jsdom harness that
// evaluates one script, not a page) has nothing to check against, so it draws every name
// from the sprite's own path and the static scan in test_icon_registry.py does the checking.
let _iconMeta = null;
function icon(name, cls = '') {
  if (_iconMeta === null) {
    const meta = document.querySelector('meta[name="icon-sprite"]');
    _iconMeta = {
      url: meta ? meta.content : '/static/icons/mdi-sprite.svg',
      names: meta ? new Set((meta.dataset.names || '').split(' ').filter(Boolean)) : null,
    };
  }
  if (_iconMeta.names !== null && !_iconMeta.names.has(name)) {
    console.error(`no icon named "${name}" in app/icons.py`);
    return '';
  }
  const classes = cls ? `icon ${cls}` : 'icon';
  return `<svg class="${escHtml(classes)}" data-icon="${name}" aria-hidden="true">`  // icon-ok: the registry's own markup
    + `<use href="${escHtml(_iconMeta.url)}#i-${name}"></use></svg>`;
}

// duplicated from templates/_macros.html::icon_tile - a part drawn in JS has no Jinja. An icon
// on a colored tile (design/standard.md 2.4); `tone` says what kind of thing it is about.
const ICON_TILE_TONES = new Set(['blue', 'green', 'violet', 'amber', 'teal', 'rose', 'red']);
function iconTile(name, tone) {
  if (!ICON_TILE_TONES.has(tone)) console.error(`no icon tile tone "${tone}"`);
  return `<span class="icon-tile it-${escHtml(tone)}" aria-hidden="true">${icon(name)}</span>`;
}

// duplicated from templates/_macros.html::logo_tile - a row drawn in JS has no Jinja.
// A channel's logo on a light tile, or its initials on a dark one (design/standard.md 4.22);
// `size` is '' (34px) or 'xs' (inside a line of text). A logo that fails to load falls back
// to the initials.
function logoTile(logoUrl, initials, size = '') {
  const cls = `logo-tile${size ? ` ${size}` : ''}`;
  if (!logoUrl) return `<span class="${cls} none" aria-hidden="true">${escHtml(initials || '')}</span>`;
  return `<span class="${cls}" data-ini="${escHtml(initials || '')}" aria-hidden="true">`
    + `<img src="${escHtml(logoUrl)}" alt="" loading="lazy"`
    + ` onerror="const t = this.parentElement; t.classList.add('none'); t.textContent = t.dataset.ini;"></span>`;
}

// duplicated from templates/_macros.html::account_pill - a dialog drawn in JS has no Jinja.
// `a` is {name, color, url}: a link to the account page when `url` is given, and a plain pill
// when it is not (a pill inside a radio label, where a link would steal the click).
function accountPill(a) {
  const inner = `<span class="acct-dot" style="background: ${escHtml(a.color || 'var(--text-faint)')}"></span>` +
    `<span class="acct-pill-name">${escHtml(a.name)}</span>`;
  return a.url ? `<a class="ch-pill acct-pill" href="${escHtml(a.url)}">${inner}</a>`
    : `<span class="ch-pill acct-pill">${inner}</span>`;
}

// The label a post-processing chain badges as while it is parked waiting for another
// recording to give up the machine (app/fmt_utils.py::REC_WAITING_LABEL).
function recWaitingLabel() {
  return recStatusVocab().waiting;
}

// Cached Intl.DateTimeFormat for `opts` in the display timezone.
//
// The cache is load-bearing, not an optimization: channel-search.js formats a time and a
// day label for EVERY row of a result page, and a formatter constructed per call would put
// Intl construction inside a per-row loop - the JS side of CLAUDE.md's no-hidden-I/O rule,
// on a page that searches 136,130 channels. Every hand-rolled site this replaced hoisted
// its own formatter to module scope for that reason; the shared helper has to keep that
// property or converting them would be a regression.
//
// hour12 is filled in from the setting whenever the caller asks for an hour and did not
// pin it explicitly, so a combined date+time format cannot silently ignore the clock
// setting the way an ad-hoc option object could.
//
// Locale is en-US everywhere. The app's own strings are English by construction (the
// literal 'Today'/'Tomorrow' below, check-modal.js's CC_WEEKDAYS/CC_MONTHS), so a
// browser-locale month name renders half-translated output next to them - which is what
// channel-search.js alone used to do.
const _tzFormatters = new Map();
function tzFormatter(opts, locale = 'en-US') {
  const full = Object.assign({ timeZone: displayTz() }, opts);
  if (full.hour !== undefined && full.hour12 === undefined) full.hour12 = displayHour12();
  const key = `${locale}|${JSON.stringify(full)}`;
  let f = _tzFormatters.get(key);
  if (!f) {
    f = new Intl.DateTimeFormat(locale, full);
    _tzFormatters.set(key, f);
  }
  return f;
}

// Clock time in the display timezone: '9:05 PM', or '21:05:33' with seconds under a 24h
// setting. `seconds` is for live tickers and event logs, where the second is the point.
function fmtTimeTz(date, { seconds = false } = {}) {
  const opts = { hour: 'numeric', minute: '2-digit' };
  if (seconds) opts.second = '2-digit';
  return tzFormatter(opts).format(date);
}

// A bare 'HH:MM' time of day - a clock reading, not an instant, so there is no timezone to
// convert through - in the display clock format: '6:00 PM', or '18:00' under a 24h setting.
// The browser half of app/tz_utils.py::format_clock, accepting exactly what its parse_hhmm
// accepts. Anything else comes back as it arrived: '24:00' printed as '12:00 PM' would name a
// time the search is not running. `hour12` is for a caller that already holds the setting.
function fmtHhmm(hhmm, hour12 = displayHour12()) {
  const s = String(hhmm == null ? '' : hhmm);
  const m = /^([01]?\d|2[0-3]):([0-5]\d)$/.exec(s);
  if (!m) return s;
  const h = Number(m[1]);
  if (!hour12) return `${String(h).padStart(2, '0')}:${m[2]}`;
  return `${h % 12 || 12}:${m[2]} ${h < 12 ? 'AM' : 'PM'}`;
}

// How long ago an instant was, for a line like a channel's latest check: 'just now', '12 min
// ago', '3 h ago', 'yesterday', then the day in the display timezone ('on Oct 25').
function fmtAgo(date, now = new Date()) {
  const d = now - date;
  if (d < 2 * 60000) return 'just now';
  if (d < 3600000) return `${Math.round(d / 60000)} min ago`;
  if (d < 20 * 3600000) return `${Math.round(d / 3600000)} h ago`;
  if (d < 40 * 3600000) return 'yesterday';
  return `on ${fmtDateTz(date, { month: 'short', day: 'numeric' })}`;
}

// Date parts in the display timezone. Defaults to the long day form the guide's readout
// and day picker use; pass Intl options for any other shape.
function fmtDateTz(date, opts) {
  return tzFormatter(opts || { weekday: 'long', month: 'short', day: 'numeric' }).format(date);
}

// 'YYYY-MM-DD' for the instant's calendar day in the display timezone. en-CA is
// ISO-ordered, which makes the key sortable and comparable as a plain string - which is
// the whole reason day bucketing uses a formatted key rather than date arithmetic.
function tzDayKey(date) {
  return tzFormatter({ year: 'numeric', month: '2-digit', day: '2-digit' }, 'en-CA').format(date);
}

// 'Today' / 'Tomorrow' / 'Yesterday', else the date. Naming the day in words is what stops
// a column of times reading as one run of numbers.
//
// The comparison clock is read fresh on every call, never captured: these pages are
// long-lived, and a row that said 'Today' at 11pm must not still say it at 1am. The
// neighboring days are today's date stepped by one, never now +/- 24 hours: on a day a DST
// change makes 25 hours long, now + 24h is still today, and tomorrow went unnamed
// (dev/docs/BUGS.md 2026-11-01 @ 12:18:05 AM ET).
function tzDayLabel(date, opts) {
  if (!date) return '';
  return tzNamedDay(tzDayKey(date)) || fmtDateTz(date, opts || { weekday: 'short', month: 'short', day: 'numeric' });
}

// The same label for a calendar day already in the display timezone ('YYYY-MM-DD', as a day
// chip or a bucket key holds it), named from its own fields. Building a Date from the key and
// formatting it through tzDayLabel reads it as an instant, which lands a day off in a zone
// twelve or more hours from the one the Date was built in. Here the day is built as noon in the
// browser's own zone and formatted in that same zone, so no zone is converted through at all
// (noon survives any daylight-saving shift) and the fields read back are the key's.
const _dayKeyFormatters = new Map();
function tzDayKeyLabel(key, opts) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(key || '');
  if (!m) return '';
  const named = tzNamedDay(key);
  if (named) return named;
  const shape = opts || { weekday: 'short', month: 'short', day: 'numeric' };
  const id = JSON.stringify(shape);
  let f = _dayKeyFormatters.get(id);
  if (!f) {
    f = new Intl.DateTimeFormat('en-US', shape);
    _dayKeyFormatters.set(id, f);
  }
  return f.format(new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), 12));
}

// 'Today' / 'Tomorrow' / 'Yesterday' for a day key in the display timezone, else null.
function tzNamedDay(key) {
  const today = tzDayKey(new Date());
  const step = (days) => {
    const [y, m, d] = today.split('-').map(Number);
    return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
  };
  if (key === today) return 'Today';
  if (key === step(1)) return 'Tomorrow';
  if (key === step(-1)) return 'Yesterday';
  return null;
}

// The day words for something that runs from `start` to `stop`: 'Today', or 'Yesterday to
// Today' when it crosses midnight in the display timezone. The start's day alone beside a time
// range reads as ending that day, so a showing on now could read as over. Stepped back one
// millisecond because something ending exactly at midnight ended on the day it started. A stop
// at or before the start names the start's day: stepping back from a zero-length listing at
// midnight would otherwise read 'Today to Yesterday'.
function tzDaySpanLabel(start, stop, opts) {
  const first = tzDayLabel(start, opts);
  if (!start || !stop || stop <= start) return first;
  const last = new Date(stop.getTime() - 1);
  return tzDayKey(last) === tzDayKey(start) ? first : `${first} to ${tzDayLabel(last, opts)}`;
}

// A naive-UTC timestamp from the API -> the real instant. The app stores naive UTC
// everywhere and JavaScript reads an unsuffixed string as browser-LOCAL, so the `Z` has to
// go back on - the single most-repeated line in the code this replaced. Tolerates a string
// that already carries an offset, and returns null rather than an Invalid Date.
function utcIsoToDate(iso) {
  if (!iso) return null;
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  return isNaN(d.getTime()) ? null : d;
}

// True when a live, non-empty text selection intersects `el`. Live-updating log views call
// this to suppress auto-scroll and row trimming: appending nodes leaves a selection intact,
// but scrolling the container yanks the highlighted line off screen and trimming a node the
// selection covers collapses it outright. Scoped to `el` so a selection elsewhere on the page
// can never freeze the tail.
function hasSelectionIn(el) {
  const sel = window.getSelection();
  if (!el || !sel || !sel.rangeCount || sel.isCollapsed) return false;
  for (let i = 0; i < sel.rangeCount; i++) {
    if (el.contains(sel.getRangeAt(i).commonAncestorContainer)) return true;
  }
  return false;
}

/* ── Ticking rows (dev/changelog/2198) ───────────────────────────────────
   A list whose rows start with a checkbox and then a channel's logo marks the checkbox's cell
   `.pick-cell`. Then, on every such list at once:
   - a click anywhere in the cell ticks the row, not only on the small box;
   - a shift-click ticks (or unticks) every row between the last one ticked and this one, to
     this one's state. Each box in the range is clicked in turn, so the page's own handler sees
     every one as if a person had ticked it, and a page that redraws its rows on a tick keeps
     working: the boxes are found again by their place in the list each time.
   The list is the cell's closest `[data-pick-list]`, else its table or row container.
   A tick box drawn by a script carries autocomplete="off": on Back the browser otherwise puts
   back the ticks it saw by their place in the form, which is another row once the list is drawn
   again, while pickMemory restores them by channel. */
let _pickAnchor = null;    // { list, index } of the last box ticked by hand
let _pickRanging = false;
function _pickListOf(cell) {
  return cell.closest('[data-pick-list]') || cell.closest('tbody') || cell.closest('table')
    || (cell.parentElement && cell.parentElement.parentElement);
}
function _pickBoxes(list) {
  return Array.from(list.querySelectorAll('.pick-cell input[type="checkbox"]'));
}
document.addEventListener('click', (e) => {
  const cell = e.target.closest && e.target.closest('.pick-cell');
  if (!cell || _pickRanging) return;
  const box = cell.querySelector('input[type="checkbox"]');
  if (!box || box.disabled) return;
  if (e.target !== box) {
    // A label already ticks its own box; anything else in the cell passes the click on.
    if (e.target.closest('label, a, button')) return;
    e.preventDefault();
    box.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, shiftKey: e.shiftKey }));
    return;
  }
  const list = _pickListOf(cell);
  const index = _pickBoxes(list).indexOf(box);
  if (e.shiftKey && _pickAnchor && _pickAnchor.list === list && _pickAnchor.index !== index) {
    const want = box.checked;
    const [lo, hi] = _pickAnchor.index < index ? [_pickAnchor.index, index] : [index, _pickAnchor.index];
    // After this click's own change event: a page that redraws its rows on that change would
    // otherwise be handed a box the range had already replaced, and lose this row's tick.
    setTimeout(() => {
      _pickRanging = true;
      try {
        for (let i = lo; i <= hi; i++) {
          if (i === index) continue;
          const b = _pickBoxes(list)[i];
          if (b && !b.disabled && b.checked !== want) b.click();
        }
      } finally {
        _pickRanging = false;
      }
    }, 0);
  }
  _pickAnchor = { list, index };
});

/* What a person ticked on a list, kept for this tab while they go to a channel and come Back:
   the page is built again from the server, so the ticks would otherwise be lost. It is read
   only on a Back or Forward to the page; any other arrival starts with nothing ticked and
   forgets what was kept. `name` tells two lists on one page apart. Values must be JSON. */
function pickMemory(name) {
  const key = `picks:${location.pathname}:${name}`;
  const nav = performance.getEntriesByType ? performance.getEntriesByType('navigation')[0] : null;
  const back = !!nav && nav.type === 'back_forward';
  return {
    restore() {
      try {
        if (!back) { sessionStorage.removeItem(key); return null; }
        return JSON.parse(sessionStorage.getItem(key) || 'null');
      } catch (err) {
        // Storage turned off or the value unreadable: nothing is restored.
        console.warn('pickMemory: could not read the kept selection', err);
        return null;
      }
    },
    save(value) {
      try {
        sessionStorage.setItem(key, JSON.stringify(value));
      } catch (err) {
        // Storage full or turned off: the selection just is not kept across Back.
        console.warn('pickMemory: could not keep the selection', err);
      }
    },
  };
}

// A row, tile or label that navigates on click is not a link, so the browser gives it none of
// a link's modifiers: without this, Ctrl/Cmd/Shift-click and middle-click all replaced the
// current page (dev/changelog/996). `followHref` is the one place a click-driven navigation
// decides between this tab and a new one; `bindNavClicks` wires a surface for both the click
// and the middle button, which arrives as `auxclick` and never as `click`. `resolve(e)` returns
// the URL the click means, or a falsy value when this click is not a navigation - it runs for
// both events, so it must not do anything but decide.
function wantsNewTab(e) {
  return !!e && (e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1);
}

function followHref(e, url) {
  if (!url) return;
  if (!wantsNewTab(e)) { window.location.href = url; return; }
  // No features string: any string at all - 'noopener' included - makes the HTML spec's
  // popup check answer "popup", and a popup window is not the tab Ctrl-click promises.
  const tab = window.open(url, '_blank');
  if (tab) tab.opener = null;
}

function bindNavClicks(root, resolve) {
  if (!root) return;
  root.addEventListener('click', (e) => {
    if (e.button !== 0) return;
    const url = resolve(e);
    if (url) followHref(e, url);
  });
  root.addEventListener('auxclick', (e) => {
    if (e.button !== 1) return;
    const url = resolve(e);
    if (!url) return;
    e.preventDefault();
    followHref(e, url);
  });
}

// A toast for an action that ends in a navigation or a reload: the action's own sentence is
// carried to the page that loads next and shown there. Per-tab sessionStorage, read once;
// storage that is blocked loses the sentence, never the action.
const _PENDING_TOAST_KEY = 'app-pending-toast';
function showToastAfterLoad(message, opts = {}) {
  try {
    sessionStorage.setItem(_PENDING_TOAST_KEY, JSON.stringify({ message, opts }));
  } catch (e) { /* storage blocked: the page still loads, just without the sentence */ }
}
(() => {
  let pending = null;
  try {
    pending = JSON.parse(sessionStorage.getItem(_PENDING_TOAST_KEY) || 'null');
    sessionStorage.removeItem(_PENDING_TOAST_KEY);
  } catch (e) { /* storage blocked or the value unreadable: nothing to show */ }
  if (!pending || !pending.message) return;
  const show = () => showToast(pending.message, pending.opts || {});
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', show);
  else show();
})();

let _toastTimer = null;
// Each kind of toast leads with its icon (design/standard.md 4.27); busy draws a spinner instead.
const _TOAST_ICONS = { success: 'ok', error: 'failed', warning: 'warning', info: 'about' };
function showToast(message, { type = 'success', html = false, durationMs = 5000 } = {}) {
  let t = document.getElementById('app-toast');
  if (!t) {
    t = document.createElement('div');
    t.id = 'app-toast';
    document.body.appendChild(t);
  }
  t.innerHTML = _TOAST_ICONS[type] ? icon(_TOAST_ICONS[type], 'toast-i') : '';
  const body = document.createElement('span');
  body.className = 'toast-body';
  if (html) body.innerHTML = message; else body.textContent = message;
  t.appendChild(body);
  t.className = `toast toast-${type} toast-show`;
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => { t.className = 'toast'; }, durationMs);
}

// Take down a toast shown for work whose end is not a time, such as "working out what this
// changes" ahead of the dialog that answers it.
function hideToast() {
  clearTimeout(_toastTimer);
  const t = document.getElementById('app-toast');
  if (t) t.className = 'toast';
}

// Ask the server what a change would do before the user confirms it (an EPG order change,
// DESIGN-epg-sources.md §15.3): resolves to its answer ({lines, own_order, noop}). A preview
// that fails never blocks the change it describes - it resolves to `failed` with a line
// saying so, and the caller's dialog still offers the action. About 20 s on an account with
// a few thousand guided channels (dev/changelog/1723), so the toast stays up until then.
function previewChange(url) {
  showToast('Working out what this changes...', { durationMs: 120000 });
  return jsonFetch(url).then((p) => { hideToast(); return p; }).catch((e) => {
    hideToast();
    return {
      failed: true, noop: false, own_order: null,
      lines: [`Could not work out what this changes (${(e && e.message) || 'request failed'}).`],
    };
  });
}

// Render a message + clickable conflict-recording list into a modal error element.
function showConflictError(elId, msg, conflicts, recDetailUrlBase) {
  const el = document.getElementById(elId);
  el.textContent = '';
  el.appendChild(document.createTextNode(msg));
  if (conflicts && conflicts.length) {
    const ul = document.createElement('ul');
    ul.style.margin = '0.4rem 0 0 1.1rem';
    ul.style.padding = '0';
    conflicts.forEach(c => {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.href = recDetailUrlBase + c.recording_id;
      a.target = '_blank';
      a.rel = 'noopener';
      a.style.color = 'inherit';
      a.textContent = `${c.title} (${c.channel_name}) - ${c.start_time} to ${c.stop_time}`;
      li.appendChild(a);
      ul.appendChild(li);
    });
    el.appendChild(ul);
  }
  el.style.display = 'block';
}

// The soft, proceedable warnings POST /recordings/new-json and .../edit-json answer with
// when a schedule overlaps another recording ({success: false, overlap_warning,
// connection_limit_warning, account_block_warning}) - dev/changelog/858, the recording-scheduling counterpart to
// group-modal.js's groupWarningsHtml(). Reuses the same
// {recording_id, channel_name, title, start_time, stop_time} conflict shape showConflictError
// already knows how to draw, so both blocks render as prose plus a clickable list.
//
// Returns the warning markup only, no button - the caller owns the "Proceed anyway" click
// (what "proceed" resubmits is the caller's own request), same division of labor as
// groupWarningsHtml's forceId.
function recordingWarningsHtml(data, recDetailUrlBase) {
  const block = (heading, w) => {
    if (!w) return '';
    const items = (w.conflicts || []).map((c) =>
      `<li><a href="${recDetailUrlBase}${c.recording_id}" target="_blank" rel="noopener" style="color:inherit;">`
      + `${escHtml(c.title)} (${escHtml(c.channel_name)}) - ${escHtml(c.start_time)} to ${escHtml(c.stop_time)}</a></li>`
    ).join('');
    return `<div style="margin-bottom:0.5rem;">
      <strong style="color:var(--warn);">${icon('warning')} ${escHtml(heading)}</strong><br>
      <span class="text-muted small">${escHtml(w.message)}</span>
      ${items ? `<ul class="small" style="margin:0.35rem 0 0; padding-left:1.25rem;">${items}</ul>` : ''}
    </div>`;
  };
  return block('Overlapping recording', data.overlap_warning)
    + block('Connection limit', data.connection_limit_warning)
    + block('Blocked account', data.account_block_warning);
}

// EventSource with auto-reconnect. Returns { close() }; close() stops reconnection.
function connectSSE(url, { onMessage, onOpen = null, onError = null, reconnectMs = 5000 } = {}) {
  let src = null;
  let closed = false;
  function open() {
    src = new EventSource(url);
    if (onOpen) src.onopen = onOpen;
    src.onmessage = onMessage;
    src.onerror = () => {
      if (onError) onError();
      src.close();
      if (!closed && reconnectMs > 0) {
        setTimeout(() => { if (!closed) open(); }, reconnectMs);
      }
    };
  }
  open();
  return {
    close() {
      closed = true;
      if (src) src.close();
    },
  };
}

function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : '';
}

// fetch wrapper: JSON Content-Type when a JSON body is sent (FormData/URLSearchParams
// bodies keep their browser-set Content-Type), X-CSRFToken on state-changing methods,
// parses the JSON response, throws Error(data.error || statusText) on a non-2xx status.
// `opts` reaches fetch() untouched apart from those headers, so `signal` works here and
// an abortable call has no reason to drop to a raw fetch() (dev/changelog/417). An
// aborted call rejects with a DOMException named 'AbortError', never an Error carrying
// data.error - callers that toast failures must let that one through.
//
// A request the server runs as a job (app/long_jobs.py) answers 202 with the job, and this
// follows it to the end and resolves to the answer the request would have given, or throws its
// error, so no caller needs a second path. While it runs a toast says what it is doing and how
// far it has got; `opts.onJob(job)` hears each poll, for a caller showing progress of its own.
//
// A change that would make an account a curated list is not made until the person says the
// account may become a lineup: the server answers 409 with `becomes_lineup`
// (app/lineup_conversion.py::ask_first()), this asks, and sends the request again with the
// account's id in `become_lineup`. Cancel throws an Error with `cancelled` set, so a caller
// puts its control back as it does for any refusal: nothing was changed.
async function jsonFetch(url, opts = {}) {
  const { onJob } = opts;
  opts = { ...opts };
  delete opts.onJob;
  const isFormBody = opts.body instanceof FormData || opts.body instanceof URLSearchParams;
  if (opts.body !== undefined && opts.body !== null && !isFormBody) {
    opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
  }
  const method = (opts.method || 'GET').toUpperCase();
  if (method !== 'GET' && method !== 'HEAD') {
    opts.headers = Object.assign({ 'X-CSRFToken': csrfToken() }, opts.headers || {});
  }
  const res = await fetch(url, opts);
  let data = null;
  try { data = await res.json(); } catch (e) { /* non-JSON body */ }
  if (!res.ok) {
    const err = new Error((data && data.error) || res.statusText);
    err.status = res.status;   // callers needing the raw body (e.g. conflict lists) read err.data
    err.data = data;
    const asked = res.status === 409 && data && data.becomes_lineup;
    if (asked) {
      const ok = await confirmModal({
        title: asked.title, message: asked.text, consequence: asked.detail,
        confirmLabel: 'Turn into a lineup',
      });
      if (ok) {
        const body = JSON.parse(opts.body || '{}');
        body.become_lineup = [...(body.become_lineup || []), asked.account_id];
        return jsonFetch(url, { ...opts, onJob, body: JSON.stringify(body) });
      }
      err.cancelled = true;
    }
    throw err;
  }
  if (res.status === 202 && data && data.running && data.job) return _followLongJob(data.job, onJob);
  return data;
}

// What a running job is doing, in one line: "Deleting missing channels: 4,500 of 30,002", or
// with the step it is on, "Deleting the EPG source - deleting its listings... 12s".
function longJobLine(job) {
  const what = job.text ? `${job.label} - ${job.text}` : job.label;
  if (job.total) return `${what}: ${nf(job.done || 0)} of ${nf(job.total)}`;
  return `${what}... ${fmtDur(job.seconds || 0)}`;
}

const LONG_JOB_POLL_MS = 1000;
async function _followLongJob(job, onJob) {
  let misses = 0;
  try {
    for (;;) {
      showToast(longJobLine(job), { type: 'busy', durationMs: 3600000 });
      if (onJob) onJob(job);
      await new Promise((resolve) => setTimeout(resolve, LONG_JOB_POLL_MS));
      let now;
      try {
        now = await jsonFetch(`/api/long-jobs/${encodeURIComponent(job.id)}`);
        misses = 0;
      } catch (e) {
        // A dropped poll is not the job failing: it goes on running on the server, so the
        // page asks again a few times before it says it lost track of it.
        if (e.status || ++misses >= 5) throw e;
        continue;
      }
      job = now.job;
      if (!now.running) break;
    }
  } finally {
    hideToast();
  }
  const r = job.result;
  if (r.status >= 400) {
    const err = new Error((r.body && r.body.error) || 'The request failed.');
    err.status = r.status;
    err.data = r.body;
    throw err;
  }
  return r.body;
}

// Global fetch wrap: every same-origin state-changing request gets the CSRF header,
// so raw fetch() call sites (and any future ones) are protected without each one
// remembering the token. Header injection only - bodies (JSON/FormData/URLSearchParams)
// pass through untouched. The token is never sent cross-origin.
(() => {
  const rawFetch = window.fetch;
  window.fetch = (input, init = {}) => {
    const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      if (new URL(url, location.href).origin === location.origin) {
        const headers = new Headers((init && init.headers) || (typeof input !== 'string' && input && input.headers) || undefined);
        if (!headers.has('X-CSRFToken')) headers.set('X-CSRFToken', csrfToken());
        init = Object.assign({}, init, { headers });
      }
    }
    return rawFetch(input, init).then((res) => {
      // The session-expired/gate-denied redirect, in the one place every request
      // passes through - jsonFetch, base.html's raw nav-status poll, and any future
      // call site alike, so a new fetch call never has to remember to handle this
      // itself. Keyed on the header, never the bare status, so it can never fire on
      // a 401 an endpoint returns for its own unrelated reasons.
      if (res.status === 401 && res.headers.get('X-Auth-Required') === '1') {
        window.location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);  // nav-ok: session expired, redirect to login
      }
      return res;
    });
  };
})();

// Re-fetch a page and replace each selected region with its fresh server-rendered copy, so
// a page that keeps itself current has one renderer - the template - rather than a second
// one in JS that can drift from it. A region missing from either side is left alone.
// Listeners bound to anything inside a swapped region go with it (bind by delegation), and
// inline state held on those nodes has to be re-applied once this resolves. Rejects on a
// network error or a non-2xx answer, leaving the page as it was. Resolves to the parsed
// fresh document, so a caller can tell a region that is now GONE from the server's render
// (left alone here) from one that was swapped. A box someone is typing in keeps what they
// typed, their caret and the focus when its region is swapped (a list's search, dev/changelog/2095).
async function swapFromServer(selectors, url = location.href) {
  const res = await fetch(url, { cache: 'no-store' });
  if (!res.ok) throw new Error(`${url} answered ${res.status}`);
  const doc = new DOMParser().parseFromString(await res.text(), 'text/html');
  const active = document.activeElement;
  const typing = active && active.id
    && active.matches('textarea, input:not([type]), input[type="text"], input[type="search"]')
    ? { id: active.id, value: active.value, from: active.selectionStart, to: active.selectionEnd } : null;
  selectors.forEach((sel) => {
    const current = document.querySelector(sel);
    const fresh = doc.querySelector(sel);
    if (current && fresh) current.outerHTML = fresh.outerHTML;
  });
  // The tab's title is the page's too: a rename swapped the heading and left the old name on
  // the tab until a reload. Only when the page re-read is this one, and never a page the
  // request was sent on to (an expired sign-in answers with the sign-in page).
  if (url === location.href && !res.redirected && doc.title && doc.title !== document.title) document.title = doc.title;
  const box = typing && document.getElementById(typing.id);
  if (box && box !== active) {
    box.value = typing.value;
    box.focus({ preventScroll: true });
    // A search box's type refuses a caret it cannot hold in some browsers; the focus is kept.
    try { box.setSelectionRange(typing.from, typing.to); } catch (_) { /* no caret on this type */ }
  }
  return doc;
}

// The filter chips over a history or event-log card (app/history_filter.py, the
// `history_chips` macro). The chips and "Show more" are links to the page with ?hist= (and
// ?shown=), so they work with a plain or a new-tab click; a plain click swaps only the card
// named by `selector` for the server's render of that URL and puts the URL in the address
// bar, so a reload keeps the filter - and so does any live refresh the page runs from
// location.href, which is what keeps the card on ONE updater. `after` re-applies whatever
// client-held state the swap blew away (an order toggle, open disclosures). Delegated on
// document, so the swapped-in chips need no rebinding. A heading that sorts on the server
// (`data-hist-sort`) is the same kind of link.
//
// A page with several such cards names the parameters each one owns in its `data-owns`
// ("hist,shown"): a link then changes only those in the address it is at now, so a link drawn
// before another card moved never puts that card back where it was (dev/changelog/2103).
function historyHref(card, href) {
  const owns = card && card.dataset.owns ? card.dataset.owns.split(',') : null;
  if (!owns) return href;
  const to = new URL(href, window.location.href);
  const here = new URL(window.location.href);
  owns.forEach((k) => {
    if (to.searchParams.has(k)) here.searchParams.set(k, to.searchParams.get(k));
    else here.searchParams.delete(k);
  });
  if (to.searchParams.has('tab')) here.searchParams.set('tab', to.searchParams.get('tab'));
  return here.href;
}

// Swaps the card for the server's render of `href` (its owned parameters merged as above) and
// puts that address in the bar: what a chip, a Show more or a Sort button does.
async function swapHistoryCard(selector, href, after = null) {
  const target = historyHref(document.querySelector(selector), href);
  try {
    await swapFromServer([selector], target);
  } catch (err) {
    followHref(null, target);
    return;
  }
  window.history.replaceState(null, '', target);
  if (after) after();
}

function bindHistoryChips(selector, { after = null } = {}) {
  document.addEventListener('click', (e) => {
    const link = e.target.closest('[data-hist], [data-hist-more], [data-hist-sort]');
    if (!link || !link.closest(selector) || wantsNewTab(e)) return;
    e.preventDefault();
    swapHistoryCard(selector, link.href, after);
  });
}

/* ── App design-system behaviors (DESIGN.md sections 3.6/3.7/3.9/3.12) ──
   One delegated handler set per behavior, initialized once at load; pages only
   need the markup conventions (.tip[data-tip], [data-menu] + .menu, .thumb). */

// Portal/position-aware tooltip: one floating .tip-pop element, positioned in
// fixed coordinates so it can never be clipped by scroll containers; prefers
// opening above the trigger and flips below near the top of the viewport.
(() => {
  let pop = null;
  let anchor = null;
  let pointer = null;     // last pointer position, to re-find an anchor the page rebuilt
  let observer = null;
  // Authored tips write their line break as "&#10;". Markup from a template or a page
  // script is parsed as HTML, so that entity is already a real newline by the time it is
  // read back here - but a tip passed as a Jinja MACRO ARGUMENT is autoescaped to
  // "&amp;#10;", so the attribute genuinely holds those six characters, and textContent
  // renders exactly what it is handed (dev/docs/BUGS.md 2026-09-11). Decoded in this one
  // renderer rather than at 126 call sites; both spellings mean the same newline.
  // A table drawn as cards (.tbl-cards) hides its header row, and with it every column's
  // explanation: a card's label is the cell's ::before, which can carry no tip. So while the
  // header is hidden a cell answers for its column - a tap on it opens its header's tip,
  // unless the tap is on a tip of the cell's own or on a control inside it
  // (dev/changelog/1589). Read from the header each time, never copied into the cells.
  const CELL_CONTROLS = 'a, button, input, select, textarea, label, summary, [data-menu]';
  const columnHead = (td) => {
    const table = td.closest('table');
    const head = table && table.tHead;
    if (!head || !head.rows.length || getComputedStyle(head).display !== 'none') return null;
    const th = head.rows[0].cells[td.cellIndex];
    return th && th.hasAttribute('data-tip') ? th : null;
  };
  const tipHolder = (node) => {
    if (!node || !node.closest) return null;
    const own = node.closest('[data-tip]');
    if (own) return own;
    const td = node.closest('.tbl-cards td[data-label]');
    if (!td) return null;
    const control = node.closest(CELL_CONTROLS);
    if (control && td.contains(control)) return null;
    return columnHead(td) ? td : null;
  };
  const tipText = (el) => {
    const source = el.hasAttribute('data-tip') ? el : columnHead(el);
    return source ? (source.getAttribute('data-tip') || '').replace(/&#10;/g, '\n') : '';
  };
  const place = (el) => {
    const r = el.getBoundingClientRect();
    const pw = pop.offsetWidth, ph = pop.offsetHeight;
    // data-tip-side="right": beside the trigger rather than over the row above it - the
    // folded sidebar's icons, which sit in a column (dev/changelog/1964).
    if (el.dataset.tipSide === 'right') {
      pop.style.left = `${Math.min(r.right + 8, window.innerWidth - pw - 8)}px`;
      pop.style.top = `${Math.min(Math.max(8, r.top + r.height / 2 - ph / 2), window.innerHeight - ph - 8)}px`;
      return;
    }
    const minTop = minVisibleTop();
    let left = Math.min(Math.max(8, r.left + r.width / 2 - pw / 2), window.innerWidth - pw - 8);
    let top = r.top - ph - 8;
    if (top < minTop) top = r.bottom + 8;                   // flip below the trigger (or the sticky top bar)
    if (top + ph > window.innerHeight - 8) top = Math.max(minTop, r.top - ph - 8);
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  };
  // The coordinates are computed once at hover time, so a page that rebuilds the DOM
  // under an open tooltip (the dashboard timeline's 60s tick) would otherwise leave it
  // floating where its anchor used to be, drifting further on every rebuild until the
  // mouse moves. Hiding before each rebuild is the wrong fix - the tooltip would vanish
  // once a minute out from under someone reading it - so the open tooltip follows its
  // anchor instead: a mutation re-measures a surviving anchor, and when the anchor was
  // replaced, the node now under the pointer carrying the SAME tip takes over
  // silently. A different tip (or nothing) under the pointer means the thing being
  // described is gone, and only then does the tooltip close. Observed only while a
  // tooltip is open, so an idle page pays nothing.
  const resync = () => {
    if (!anchor) return;
    if (anchor.isConnected) { place(anchor); return; }
    const under = pointer && typeof document.elementFromPoint === 'function'
      ? document.elementFromPoint(pointer.x, pointer.y) : null;
    const el = tipHolder(under);
    if (el && tipText(el) === pop.textContent) { anchor = el; place(el); return; }
    hide();
  };
  const show = (el) => {
    const text = tipText(el);
    if (!text) return;
    if (!pop) {
      pop = document.createElement('div');
      pop.className = 'tip-pop';
      document.body.appendChild(pop);
    }
    pop.textContent = text;
    pop.style.display = 'block';
    anchor = el;
    place(el);
    if (!observer) observer = new MutationObserver(resync);
    observer.observe(document.documentElement, { childList: true, subtree: true });
  };
  const hide = () => {
    if (pop) pop.style.display = 'none';
    anchor = null;
    if (observer) observer.disconnect();
  };
  document.addEventListener('mouseover', (e) => {
    pointer = { x: e.clientX, y: e.clientY };
    const el = tipHolder(e.target);
    if (el && el !== anchor) show(el);
    else if (!el && anchor) hide();
  });
  // mouseover only fires on an element change, so a pointer resting inside a wide anchor
  // is known only by where it entered; the rebuilt anchor may not cover that point.
  document.addEventListener('mousemove', (e) => { pointer = { x: e.clientX, y: e.clientY }; }, { passive: true });
  document.addEventListener('scroll', hide, true);
  // A dialog opening closes the open tip (wireModal): on a phone a tap is what opens a tip, so
  // the tap on the button that opened the dialog left its tip standing over the dialog
  // (dev/docs/BUGS.md 2026-12-05 @ 12:58:37 AM, dev/changelog/1889).
  window.hideTip = hide;
  // A mouse press on the anchor closes its tip, the way a native title does: the Readiness
  // card's "Run 4 more checks" kept its long tip open over the rows the run was rewriting
  // (dev/changelog/1292). Mouse only - a tap is how a phone opens a tip in the first place.
  document.addEventListener('pointerdown', (e) => {
    if (anchor && e.pointerType === 'mouse' && anchor.contains(e.target)) hide();
  }, true);
})();

// The bottom edge of the shell's sticky top bar on screen at this width (the desktop's
// .topbar or the phone's .topnav, design/standard.md §5), 0 when neither shows. Measured,
// never a constant, so a bar that changes height (a phone held sideways) is followed.
function stickyBarBottom() {
  for (const bar of document.querySelectorAll('.topbar, .topnav')) {
    if (getComputedStyle(bar).display !== 'none') return Math.max(0, bar.getBoundingClientRect().bottom);
  }
  return 0;
}

// The top edge of the phone's tab bar on screen (design/standard.md §5.3), or the window's
// bottom where no tab bar shows: the lowest point a menu may reach, since the tab bar covers
// what is under it. Measured like stickyBarBottom(), so a bar that changes height (held
// sideways, the safe-area inset) is followed; CSS says the same thing as var(--shell-bottom).
// The window's bottom while a dialog is open, since a dialog sits over the tab bar.
function shellBottomEdge() {
  // An open dialog draws over the tab bar, so a menu inside it may use the whole window.
  if (Array.from(document.querySelectorAll('.modal')).some(el => el.getClientRects().length > 0)) {
    return window.innerHeight;
  }
  const bar = document.querySelector('.tabbar');
  if (bar && getComputedStyle(bar).display !== 'none') {
    const top = bar.getBoundingClientRect().top;
    if (top > 0) return Math.min(window.innerHeight, top);
  }
  return window.innerHeight;
}

// Back to the top (design/standard.md §5.3): on a phone, once the page has scrolled about a
// screen down, one round button above the tab bar takes it back up, and goes at the top. Every
// page gets it from this file's DOMContentLoaded call and none draws its own; `.to-top` in style.css places it and
// keeps it out from under a modal, a toast and a detail page's button bar. A page whose list
// scrolls inside a box of its own leaves the window still, so the button never shows there.
function initBackToTop() {
  if (!document.body || document.querySelector('.to-top')) return;
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'to-top';
  b.hidden = true;
  b.setAttribute('aria-label', 'Back to the top');
  b.title = 'Back to the top';
  b.innerHTML = icon('to-top');
  b.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
  document.body.appendChild(b);
  let raf = 0;
  const update = () => {
    raf = 0;
    // A scroll lock pins the body and puts scrollY at 0; the CSS hides the button under one.
    if (document.body.classList.contains('scroll-locked')) return;
    b.hidden = !isPhone() || window.scrollY < window.innerHeight * 0.8;
  };
  window.addEventListener('scroll', () => { if (!raf) raf = requestAnimationFrame(update); }, { passive: true });
  if (MOBILE_MQ.addEventListener) MOBILE_MQ.addEventListener('change', update);
  update();
}

// Sticky-header-aware top clamp (DESIGN.md 9.6/10.4): a tooltip must never render
// under the sticky top bar. Shared by the tooltip and menu positioners below.
function minVisibleTop() {
  return stickyBarBottom() + 8;
}

// Kebab / popover menus: a [data-menu] button toggles the .menu inside its
// nearest positioned wrapper (.menu-wrap or .c-actions). One open at a time;
// Esc or an outside click closes; clicks on non-action content inside a menu
// (e.g. the Columns checkboxes) don't dismiss it.
//
// Positioning (DESIGN.md 9.6/10.4 - "menus clamp horizontally and open upward
// when the bottom of the window would clip them"): once open, the menu is
// repositioned to `fixed` viewport coordinates computed from the trigger's own
// rect, same portal principle as the tooltip above - the CSS class rules
// (right:0 / .pop-left / .pop-up) still supply the *preferred* side/direction,
// this only clamps the computed result back into the viewport.
function closeMenus() {
  document.querySelectorAll('.menu.open').forEach(m => {
    m.classList.remove('open');
    m.style.position = m.style.left = m.style.top = m.style.right = m.style.bottom = '';
  });
  // Every close path for a menu - Escape, outside click, the scroll listener below - goes
  // through here, so one sync covers all of them.
  syncScrollLock();
}
function positionMenu(menu, trigger) {
  const margin = 8;
  const r = trigger.getBoundingClientRect();
  const preferLeft = menu.classList.contains('pop-left');
  const preferUp = menu.classList.contains('pop-up');
  menu.style.position = 'fixed';
  // defeat the CSS class's right:0 / .pop-up's bottom:calc(...) - inline 'auto'
  // beats a stylesheet value regardless of value, empty string would not.
  menu.style.right = menu.style.bottom = 'auto';
  const mw = menu.offsetWidth, mh = menu.offsetHeight;
  let left = preferLeft ? r.left : r.right - mw;
  left = Math.max(margin, Math.min(left, window.innerWidth - mw - margin));
  const minTop = minVisibleTop();
  // The phone's tab bar covers the bottom of the window, so its top edge is the floor.
  const floor = shellBottomEdge();
  let top = preferUp ? r.top - mh - 5 : r.bottom + 5;
  if (!preferUp && top + mh > floor - margin) top = r.top - mh - 5;   // flip up
  else if (preferUp && top < minTop) top = r.bottom + 5;              // flip down
  top = Math.max(minTop, Math.min(top, floor - mh - margin));
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
  // Baseline for the scroll listener below: a fixed-positioned menu doesn't travel
  // with its trigger, so it has to close on a real scroll - but only a real one.
  // Re-baselined on every call, including a reposition of an already-open menu.
  menu._menuTrigger = trigger;
  menu._menuTriggerTop = r.top;
}
(() => {
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-menu]');
    if (btn) {
      e.stopPropagation();
      e.preventDefault();
      const wrap = btn.closest('.menu-wrap, .c-actions') || btn.parentElement;
      const menu = wrap && wrap.querySelector('.menu');
      if (!menu) return;
      const wasOpen = menu.classList.contains('open');
      closeMenus();
      if (!wasOpen) {
        menu.classList.add('open');
        positionMenu(menu, btn);
        syncScrollLock();
      }
      return;
    }
    const insideMenu = e.target.closest('.menu.open');
    if (insideMenu) {
      // a real action (link / .menu-item button) closes; other content stays open
      if (e.target.closest('a, button.menu-item')) closeMenus();
      else e.stopPropagation();
      return;
    }
    closeMenus();
  });
  // Escape closes the innermost thing, and an open menu IS the innermost thing. Without the
  // stopImmediatePropagation below, a menu opened from inside a modal took the modal down
  // with it: buildModal's Escape handler is on `document` too, so stopPropagation cannot
  // separate them - only stopping the remaining listeners on this same node can. This
  // listener is registered when util.js loads, before any modal can add its own, which is
  // what makes it the one that runs first.
  // Found by the browser pass on the filename designer, the first surface to open a menu
  // from inside a modal (dev/docs/BUGS.md 2026-08-03; dev/changelog/441).
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!document.querySelector('.menu.open')) return;
    closeMenus();
    e.stopImmediatePropagation();
  });
  // An open menu is positioned in viewport coordinates from the trigger's rect, so it
  // does not travel with the trigger - scrolling would leave it floating over unrelated
  // content. Close it instead of trying to re-follow. Capture, because the scroll may
  // happen in any container (a .table-scroll, a modal body), and scrolling INSIDE the
  // menu itself is exempt - a long menu is allowed to scroll.
  document.addEventListener('scroll', (e) => {
    if (e.target && e.target.closest && e.target.closest('.menu.open')) return;
    const open = document.querySelector('.menu.open');
    if (!open) return;
    // Close on the trigger having actually MOVED, not on a scroll event merely
    // existing. Opening a menu fires a net-zero scroll pair on `document` about 8ms
    // later (likely one frame of `.menu.open` painted absolute before positionMenu()
    // switches it to fixed), which this must not mistake for the user scrolling away
    // - that misread closed every kebab on a scrollable page the instant it opened
    // (dev/docs/BUGS.md 2026-08-04).
    const trigger = open._menuTrigger;
    if (trigger && Math.abs(trigger.getBoundingClientRect().top - open._menuTriggerTop) < 1) return;
    closeMenus();
  }, { capture: true, passive: true });
})();

/* ── Scroll lock ──────────────────────────────────────────────────────
   An open overlay must block scrolling of the page behind it. Four properties, all
   load-bearing (pattern designed and verified in dev/changelog/347; rolled out here in
   dev/changelog/352):

   1. `position: fixed`, not `overflow: hidden` - iOS Safari ignores `overflow: hidden`
      on the body for touch scrolling, which is the platform that needs this most.
   2. Pinning the body throws away the scroll position, so save it and restore it, or the
      page jumps to the top on open and stays there on close.
   3. Pinning removes the scrollbar, so reserve its width as paddingRight or every
      fixed-width element on the page shifts sideways the instant an overlay opens.
      (Phones use overlay scrollbars and compute 0, so the same line is right at both ends.)
   4. DERIVE the lock from the DOM - never reference-count it. A counter desyncs the first
      time two overlays close at once (Escape closes every one) or a new close path forgets
      its unlock, and the symptom of that desync is a permanently frozen page, which is
      worse than the bug being fixed.

   Visibility, not just the selector, decides. `_record_modal.html`'s two server-rendered
   modals sit in the DOM permanently as `.modal` hidden by inline display (wireModal's
   `persistent` mode), so a bare `.modal` match would lock the page on nearly every page
   load and never let go.
   Matching on the inline style instead is not a fix: JS hiding serializes as
   `display: none` WITH a space, so a `[style*="display:none"]` test silently stops working.

   The same visibility gate is why the guide popovers need no `:not([hidden])` clause -
   `hidden` computes to `display: none`.

   The phone's More sheet is a `.modal` (a server-drawn one, like the record dialogs), so the
   first class covers it.

   Deliberate exemption: a dropdown attached to a text input (#guide-search-dropdown) opens
   on focus rather than on a deliberate "open this" click, and freezing the page while
   someone types in a filter box would be surprising. The sidebar's
   Setup flyout (base.html) opens on hover; hover surfaces are not overlays. */
const OVERLAY_SEL = '.modal, .menu.open, .lightbox.show, ' +
                    '.guide-pop';
let scrollLockY = 0;

function syncScrollLock() {
  const wantLock = Array.from(document.querySelectorAll(OVERLAY_SEL))
    .some(el => el.getClientRects().length > 0);
  const isLocked = document.body.classList.contains('scroll-locked');
  if (wantLock === isLocked) return;
  if (wantLock) {
    scrollLockY = window.scrollY;
    const sbw = window.innerWidth - document.documentElement.clientWidth;
    document.body.style.top = `-${scrollLockY}px`;
    if (sbw > 0) document.body.style.paddingRight = `${sbw}px`;
    document.body.classList.add('scroll-locked');
  } else {
    document.body.classList.remove('scroll-locked');
    document.body.style.top = '';
    document.body.style.paddingRight = '';
    window.scrollTo(0, scrollLockY);
  }
}

// True when any overlay is visibly open - the question a page asks before swapping in a
// fresh render, since a swap under an open menu or dialog yanks it away mid-choice. Never
// a bare `querySelector('.modal')`: the record dialog sits hidden on every page with a
// guide grid, so that match is always true and the page never refreshes at all
// (dev/docs/BUGS.md 2026-10-23 06:36 AM).
function overlayOpen() {
  return Array.from(document.querySelectorAll(OVERLAY_SEL))
    .some(el => el.getClientRects().length > 0);
}

// The modal anatomy's one implementation (DESIGN.md 3.12): Escape, the backdrop, the head's
// close button and the scroll lock. buildModal() builds an overlay and hands it here; the
// record and active-recording dialogs (_record_modal.html) are rendered by the server, so
// they hand theirs here with `persistent`, which hides the overlay on close instead of
// removing it - their form keeps its Jinja-rendered options, CSRF field and element ids
// (dev/changelog/1608). Sets overlay.openModal() and overlay.closeModal(), and returns
// close. Both are safe to call twice: a DOM listener added twice is added once. A removed
// (non-persistent) overlay is never reopened, and a persistent one drops its escapeHandler
// and backdropHandler on close, since a step belongs to the opening that set it.
// The wired overlays now open, in the order they opened: Escape closes only the last, so a
// dialog opened from a dialog closes alone (each overlay has its own listener, and every
// one of them hears the key).
const _openModals = [];
const _topModal = () => _openModals.filter((o) => o.isConnected && o.style.display !== 'none').pop();
function wireModal(overlay, { dismissable = true, onClose = null, persistent = false } = {}) {
  // `overlay.escapeHandler`, when a host sets one, takes Escape instead of closing: a panel
  // showing a STEP (the filename designer inside a profile, its guide picker) steps back
  // one level. Still one listener per overlay, so there is never a second Escape handler
  // to argue with this one (dev/changelog/1161).
  const onKey = (e) => {
    if (e.key !== 'Escape' || !dismissable || _topModal() !== overlay) return;
    if (overlay.escapeHandler) { overlay.escapeHandler(); return; }
    close();
  };
  const close = () => {
    document.removeEventListener('keydown', onKey);
    if (_openModals.includes(overlay)) _openModals.splice(_openModals.indexOf(overlay), 1);
    if (persistent) {
      overlay.style.display = 'none';
      overlay.escapeHandler = null;
      overlay.backdropHandler = null;
    } else {
      overlay.remove();
    }
    syncScrollLock();
    if (onClose) onClose();
  };
  const open = () => {
    if (!persistent && !overlay.isConnected) return;
    if (window.hideTip) window.hideTip();
    if (persistent) overlay.style.display = 'flex';
    if (_openModals.includes(overlay)) _openModals.splice(_openModals.indexOf(overlay), 1);
    _openModals.push(overlay);
    if (dismissable) document.addEventListener('keydown', onKey);
    syncScrollLock();
  };
  if (dismissable) {
    const child = (el, cls) => el && Array.from(el.children).find((c) => c.classList.contains(cls));
    const backdrop = child(overlay, 'modal-backdrop');
    const x = child(child(child(overlay, 'modal-panel'), 'modal-head'), 'modal-close');
    // `overlay.backdropHandler`, like escapeHandler, takes a backdrop click instead of
    // closing: a panel showing a step steps back (dev/docs/DESIGN-pip-channels.md 12).
    if (backdrop) backdrop.addEventListener('click', () => (overlay.backdropHandler ? overlay.backdropHandler() : close()));
    if (x) x.addEventListener('click', close);
  }
  overlay.openModal = open;
  overlay.closeModal = close;
  return close;
}

// Modal builder (DESIGN.md 3.12 anatomy). Returns the overlay element; call its
// closeModal() to dismiss it programmatically.
//   buildModal({ title, body, footer: [{label, class, onClick, icon, iconAfter}], dismissable })
// body: Node or HTML string. footer onClick(closeFn); returning false keeps
// the modal open (e.g. validation failure). dismissable=false disables the
// Esc/backdrop/close-button paths for destructive-confirm flows.
// tile: optional [iconName, tone] drawn before the title (design/standard.md 4.2, About).
function buildModal({ title = '', body = '', footer = [], dismissable = true, onClose = null,
                      panelClass = '', footNote = '', tile = null } = {}) {
  const overlay = document.createElement('div');
  overlay.className = 'modal';
  const backdrop = document.createElement('div');
  backdrop.className = 'modal-backdrop';
  const panel = document.createElement('div');
  panel.className = `modal-panel${panelClass ? ' ' + panelClass : ''}`;

  const head = document.createElement('div');
  head.className = 'modal-head';
  if (tile) head.insertAdjacentHTML('beforeend', iconTile(tile[0], tile[1]));
  const h = document.createElement('h2');
  h.textContent = title;
  head.appendChild(h);

  const bodyEl = document.createElement('div');
  bodyEl.className = 'modal-body';
  if (body instanceof Node) bodyEl.appendChild(body);
  else bodyEl.innerHTML = body;

  if (dismissable) {
    const x = document.createElement('button');
    x.type = 'button';
    x.className = 'modal-close';
    x.setAttribute('aria-label', 'Close');
    x.innerHTML = icon('close');
    head.appendChild(x);
  }

  panel.appendChild(head);
  panel.appendChild(bodyEl);
  overlay.appendChild(backdrop);
  overlay.appendChild(panel);
  const close = wireModal(overlay, { dismissable, onClose });
  if (footer.length) {
    const foot = document.createElement('div');
    foot.className = 'modal-foot';
    if (footNote) {
      // Left-aligned note carrying the blocking reason, so "why is Create disabled" is
      // answered beside the disabled button rather than only up in the body.
      const note = document.createElement('span');
      note.className = 'modal-foot-note';
      foot.appendChild(note);
      overlay.footNote = note;
    }
    footer.forEach(({ label, class: cls = 'btn', onClick = null, icon: before = null, iconAfter = null }) => {
      const b = document.createElement('button');
      b.className = cls;
      b.innerHTML = `${before ? icon(before) : ''}${escHtml(label)}${iconAfter ? icon(iconAfter) : ''}`;
      b.addEventListener('click', () => {
        if (onClick && onClick(close, b) === false) return;
        if (!onClick) close();
      });
      foot.appendChild(b);
    });
    panel.appendChild(foot);
  }
  document.body.appendChild(overlay);
  overlay.openModal();
  return overlay;
}

/* The request behind a dialog's button when it can run for a while (a `@long_job` route): the
   button goes off at the press and counts what the job has got through, so a second press can
   not start it again and a minutes-long run never looks frozen. `btn` is what buildModal()
   hands a footer's onClick second, `doing` what it says meanwhile ("Deleting"), and
   `send(onJob)` starts the request, passing `onJob` to jsonFetch. Cancel reads Close
   meanwhile, since it does not call the work off. A refusal puts both back, says why inside
   the dialog when it is still open (`shown` on the error tells the caller so), and still
   rejects. `data-running` is on the button meanwhile, for a page that sets `disabled` itself. */
function runFromDialog(btn, doing, send) {
  const idle = btn.innerHTML;
  const panel = btn.closest('.modal-panel');
  const cancel = Array.from(btn.parentNode.querySelectorAll('.btn')).find((b) => b.textContent === 'Cancel');
  const old = panel.querySelector('.modal-refusal');
  if (old) old.remove();
  btn.disabled = true;
  btn.dataset.running = '1';
  btn.textContent = `${doing}…`;
  if (cancel) cancel.textContent = 'Close';
  const onJob = (job) => {
    if (job.total) btn.textContent = `${doing}… ${nf(job.done || 0)} of ${nf(job.total)}`;
    if (!btn.isConnected) return;
    // Said in the dialog and not in the toast, which would sit over Close on a phone. Once the
    // dialog is closed the toast is all there is.
    hideToast();
    let line = panel.querySelector('.modal-working');
    if (!line) {
      panel.querySelector('.modal-body').insertAdjacentHTML('beforeend', '<p class="text-muted small modal-working" role="status"></p>');
      line = panel.querySelector('.modal-working');
    }
    line.textContent = longJobLine(job);
  };
  return send(onJob).catch((e) => {
    btn.disabled = false;
    delete btn.dataset.running;
    btn.innerHTML = idle;
    if (cancel) cancel.textContent = 'Cancel';
    const line = panel.querySelector('.modal-working');
    if (line) line.remove();
    if (btn.isConnected && e.message && !e.cancelled) {
      panel.querySelector('.modal-body').insertAdjacentHTML('beforeend',
        `<p class="notice notice-bad modal-refusal" role="alert">${escHtml(e.message)}</p>`);
      const said = panel.querySelector('.modal-refusal');
      if (said.scrollIntoView) said.scrollIntoView({ block: 'nearest' });
      e.shown = true;
    }
    throw e;
  });
}

// The phone's bottom sheet (DESIGN.md 17.5 item 2): the same actions a row's kebab menu
// offers, as full-width `.sheet-act` rows in a modal, because a control pinned to the bottom
// of the viewport would otherwise open its menu upward over itself. `source` is either the
// `.menu` element whose children are copied - data attributes, `disabled`, `href` and the
// `danger` class included, so the two surfaces cannot offer different actions - or a list of
// `{act, label, disabled, danger, href}` / `{sep: true}` items. The markup is built fresh
// each time and dropped on close, so a closed sheet never leaves a second, invisible copy of
// an action in the document (17.6). A tap closes the sheet FIRST and then calls
// `onAct(act, copy, original)` - the action then runs against a document holding exactly
// one copy of everything; `original` is the menu item the row was copied from (null for a
// list item), for a handler that needs the element still inside its card. The tap does not
// bubble, so a page's delegated `[data-act]` handler never sees it and runs nothing twice.
// With `tiles: true` a list's items render as actionTilesHtml() icon tiles instead of rows,
// under an optional `head` (HTML: what the actions are about) and over a plain-text `note`
// (why a greyed tile is greyed - a tile has no room to say so itself).
function openMenuSheet(source, { title = '', onAct, tiles = false, head = '', note = '' } = {}) {
  const body = document.createElement('div');
  body.className = 'acct-sheet';
  const originals = new Map();
  const addSep = () => body.insertAdjacentHTML('beforeend', '<div class="sheet-sep"></div>');
  if (tiles) {
    body.innerHTML = head + actionTilesHtml(source || [])
      + (note ? `<p class="act-tiles-note">${escHtml(note)}</p>` : '');
  } else if (source instanceof Element) {
    Array.from(source.children).forEach((item) => {
      if (item.classList.contains('sep')) { addSep(); return; }
      const copy = item.cloneNode(true);
      copy.className = `sheet-act${item.classList.contains('danger') ? ' danger' : ''}`;
      copy.removeAttribute('data-menu');
      body.appendChild(copy);
      originals.set(copy, item);
    });
  } else {
    (source || []).forEach((i) => {
      if (i.sep) { addSep(); return; }
      if (i.href) {
        const a = document.createElement('a');
        a.className = 'sheet-act';
        a.href = i.href;
        a.textContent = i.label;
        body.appendChild(a);
        return;
      }
      const b = document.createElement('button');
      b.type = 'button';
      b.className = `sheet-act${i.danger ? ' danger' : ''}`;
      b.dataset.act = i.act;
      if (i.disabled) b.disabled = true;
      b.textContent = i.label;
      body.appendChild(b);
    });
  }
  const sheet = buildModal({ title, body });
  body.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-act]');
    if (!btn || btn.disabled) return;
    e.stopPropagation();
    sheet.closeModal();
    if (onAct) onAct(btn.dataset.act, btn, originals.get(btn) || null);
  });
  return sheet;
}

// Actions as icon tiles (DESIGN.md 3.20): an icon over a short label, in a grid. Items are
// openMenuSheet's list shape plus `icon` (a registry name) and `tip`; a `{sep}` has no tile
// form and is skipped. An item with `href` stays a real link, so a middle-click opens a tab.
function actionTilesHtml(items) {
  return `<div class="act-tiles">${items.filter((i) => !i.sep).map((i) => {
    const inner = `${icon(i.icon)}<span class="act-tile-label">${escHtml(i.label)}</span>`;
    const tip = i.tip ? ` data-tip="${escHtml(i.tip)}"` : '';
    if (i.href) return `<a class="act-tile" href="${escHtml(i.href)}"${tip}>${inner}</a>`;
    return `<button type="button" class="act-tile" data-act="${escHtml(i.act)}"`
      + `${i.disabled ? ' disabled' : ''}${tip}>${inner}</button>`;
  }).join('')}</div>`;
}

// The desktop side panel (DESIGN.md 3.19): docked to the right edge with no scrim, so the
// page beside it stays live and a second open refills it rather than stacking another. One
// panel at a time - opening it again runs the previous caller's onClose first. Deliberately
// not in OVERLAY_SEL: it locks no scroll and holds no page refresh, so a caller whose page
// re-renders under it keeps its contents current itself. `outsideCloses` makes a click
// anywhere outside the panel close it, as a dialog's backdrop does (the program chooser);
// the default leaves the page beside it as live as ever (Search's rail panel).
let _sidePanel = null;
function openSidePanel({ title = '', body = '', onClose = null, outsideCloses = false } = {}) {
  if (_sidePanel) {
    const prev = _sidePanel.onClose;
    _sidePanel = null;
    if (prev) prev();
  }
  let panel = document.getElementById('side-panel');
  if (!panel) {
    panel = document.createElement('aside');
    panel.id = 'side-panel';
    panel.className = 'side-panel';
    panel.tabIndex = -1;
    panel.innerHTML = '<div class="side-panel-head"><h2></h2>'
      + `<button type="button" class="modal-close" aria-label="Close">${icon('close')}</button></div>`
      + '<div class="side-panel-body"></div>';
    panel.querySelector('.modal-close').addEventListener('click', () => closeSidePanel());
    document.body.appendChild(panel);
  }
  panel.querySelector('h2').textContent = title;
  panel.setAttribute('aria-label', title);
  const bodyEl = panel.querySelector('.side-panel-body');
  bodyEl.innerHTML = '';
  if (body instanceof Node) bodyEl.appendChild(body);
  else bodyEl.innerHTML = body;
  bodyEl.scrollTop = 0;
  panel.hidden = false;
  _sidePanel = { onClose, outsideCloses };
  panel.focus({ preventScroll: true });
  return panel;
}

function closeSidePanel() {
  if (!_sidePanel) return;
  const { onClose } = _sidePanel;
  _sidePanel = null;
  const panel = document.getElementById('side-panel');
  if (panel) {
    panel.hidden = true;
    panel.querySelector('.side-panel-body').innerHTML = '';
  }
  if (onClose) onClose();
}

// A click outside a panel that asked for it closes it. Capture phase, so it runs before the
// click's own handler: a click on another program closes the panel and that handler then
// opens it again for the new program, rather than the close landing after the refill. A click
// inside a dialog open above the panel, or on the toast, is not outside it, and neither is the
// end of a drag that began inside the panel.
// Where the last press began: a drag that selects text inside the panel and ends past its edge
// has the browser aim its click at the two ends' common ancestor, which is outside the panel.
let _pressInPanel = false;
document.addEventListener('mousedown', (e) => {
  const panel = document.getElementById('side-panel');
  _pressInPanel = Boolean(panel && panel.contains(e.target));
}, true);
document.addEventListener('click', (e) => {
  const pressedInside = _pressInPanel;
  _pressInPanel = false;
  if (!_sidePanel || !_sidePanel.outsideCloses) return;
  const panel = document.getElementById('side-panel');
  if (!panel || panel.contains(e.target) || pressedInside) return;
  if (overlayOpen() || e.target.closest('#app-toast')) return;
  closeSidePanel();
}, true);

// Escape closes the panel only when nothing is open above it. Capture phase, so the question
// is asked before any other Escape handler has closed whatever was on top.
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape' || !_sidePanel || overlayOpen()) return;
  closeSidePanel();
}, true);

// The app's one confirm dialog - never the browser's native confirm() (DESIGN.md 3.12,
// dev/changelog/1162). Resolves true on the action button, false on Cancel, the close button, the backdrop
// and Escape. Copy follows DESIGN.md 4: `message` says what will happen, `consequence` is
// the destructive consequence (only when there is one), `confirmLabel` is the action verb.
// Every text field is plain text; `list` renders names as a list rather than a joined line.
//   if (!(await confirmModal({ title, message, confirmLabel }))) return;
// Escape is taken in the capture phase and stopped there, because a confirm usually sits
// over another overlay (the guide's record modal) whose own Escape handler would otherwise
// close that one too. A danger confirm starts focused on Cancel so Enter cannot destroy.
function confirmModal({ title, message, consequence = '', list = null, confirmLabel,
                        danger = false } = {}) {
  return new Promise((resolve) => {
    let settled = false;
    const settle = (v) => { if (!settled) { settled = true; resolve(v); } };
    const body = `<p>${escHtml(message)}</p>` +
      (list && list.length
        ? `<ul class="confirm-list">${list.map((s) => `<li>${escHtml(s)}</li>`).join('')}</ul>` : '') +
      (consequence ? `<p>${escHtml(consequence)}</p>` : '');
    const onKey = (e) => {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      e.stopImmediatePropagation();
      overlay.closeModal();
    };
    const overlay = buildModal({
      title,
      body,
      panelClass: 'modal-narrow',
      footer: [
        { label: 'Cancel', class: 'btn' },
        {
          label: confirmLabel,
          class: danger ? 'btn btn-danger' : 'btn btn-primary',
          onClick: (close) => { settle(true); close(); },
        },
      ],
      onClose: () => { window.removeEventListener('keydown', onKey, true); settle(false); },
    });
    window.addEventListener('keydown', onKey, true);
    const buttons = overlay.querySelectorAll('.modal-foot .btn');
    const focusBtn = danger ? buttons[0] : buttons[buttons.length - 1];
    if (focusBtn) focusBtn.focus();
  });
}

/* A health check refused because the tester is busy (a 409 carrying `can_wait`, from
   routes/channel_tests.py::busy_refusal()): say what holds the tester and offer to wait in line
   (app/check_line.py, dev/changelog/1900). `resend()` sends the same request again with
   `wait: true` and returns its promise; `done(res)` runs once it is answered, with the server's
   answer (`res.waiting` when the run went into line, else it started). Returns false, doing
   nothing, for any other error, so a caller writes `if (offerCheckWait(...)) return;` ahead of
   its own error handling. */
function offerCheckWait(err, resend, done) {
  if (!(err && err.status === 409 && err.data && err.data.can_wait)) return false;
  buildModal({
    title: 'A health check is running',
    body: `<p>${escHtml(err.data.error || err.message)}</p>` +
      '<p>Yours can wait in line and start by itself as soon as the tester is free. Until then it ' +
      'shows on this check\'s page and on the Jobs page, where you can cancel it.</p>',
    footer: [
      { label: 'Cancel', class: 'btn' },
      {
        label: 'Wait and run it after',
        class: 'btn btn-primary',
        onClick: (close) => {
          close();
          resend()
            .then((res) => done(res || {}))
            .catch((e) => showToast(`Could not put it in line: ${e.message}`, { type: 'error' }));
        },
      },
    ],
  });
  return true;
}

/* Test now on a list's row: starts the health check `jobId`, called `name` in what it says. With
   the tester busy it offers to wait in line (offerCheckWait()), and a check scheduled once, for
   `onceAt`, asks first whether to keep that schedule (runCheckNowPrompt()). `done()` runs once it
   started or went into line. */
function startCheckNow({ jobId, name, onceAt, done }) {
  const send = (body) => jsonFetch(`/api/channel-tests/on-demand/${jobId}/start`, { method: 'POST', body: JSON.stringify(body) });
  const started = (res) => {
    showToast(res && res.waiting ? res.message : `The health check of ${name} has started.`);
    if (done) done();
  };
  const run = (body) => send(body).then(started).catch((err) => {
    if (offerCheckWait(err, () => send({ ...body, wait: true }), started)) return;
    showToast(err.message || 'The health check did not start.', { type: 'error' });
  });
  if (onceAt) runCheckNowPrompt({ name: `the health check of ${name}`, nextRun: onceAt, onRun: (keep) => run({ keep_schedule: keep }) });
  else run({});
}

/* Cancel on a health check that waits for the tester (the check_waiting macro's button, a Jobs
   page row): asks first, then POSTs `url` and runs `done()`. */
function cancelCheckWait(url, done) {
  buildModal({
    title: 'Cancel the waiting run',
    body: '<p>It leaves the line and does not run. The health check itself is kept as it is.</p>',
    footer: [
      { label: 'Keep it waiting', class: 'btn' },
      {
        label: 'Cancel the run',
        class: 'btn btn-danger',
        onClick: (close) => {
          close();
          jsonFetch(url, { method: 'POST' })
            .then(() => done())
            .catch((e) => showToast(`Could not cancel it: ${e.message}`, { type: 'error' }));
        },
      },
    ],
  });
}

/* The one "run it now, and what about its schedule" question, asked before a health check
   scheduled once for a later time is started by hand: running it early uses that schedule
   up unless the person keeps it. `onRun(keep)` gets true for Run and keep it; Cancel runs
   nothing. A check with any other schedule, or none, starts without this question. */
function runCheckNowPrompt({ name, nextRun, onRun }) {
  return buildModal({
    title: `Run ${name || 'this health check'} now`,
    body: `<p>This check is scheduled to run at <strong>${escHtml(nextRun || 'a time that is not known')}</strong>. ` +
          'Running it now does not change that unless you say so.</p>',
    footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Run and drop the schedule', class: 'btn', onClick: (c) => { c(); onRun(false); } },
      { label: 'Run and keep it', class: 'btn btn-primary', onClick: (c) => { c(); onRun(true); } },
    ],
  });
}

/* The one "this stream is already a guide row" question, asked before Add to Guide gives a
   channel its own row when a different channel playing the same address is already in the
   guide. The same channel on another account is not a clash: a guide row is the channel's
   on every account that carries it. Two rows of one address stay allowed: the answer is
   the person's (dev/docs/DESIGN-provider-streams.md section 10). `names` are
   the guide rows it clashes with (guideRowNames()); resolves true on Add anyway. */
function confirmDuplicateStream(channelName, names) {
  return confirmModal({
    title: 'Add a duplicate stream',
    message: `"${channelName}" is the same stream as a channel already in your guide:`,
    list: names,
    confirmLabel: 'Add anyway',
  });
}

/* A clashing guide row as the question names it: the copies of one stream usually share a
   name, so the account is what tells them apart. Takes [{name, account}]. */
function guideRowNames(rows) {
  return (rows || []).map((r) => (r.account ? `${r.name} (${r.account})` : r.name));
}

// ── Settings chips (a detail page's Settings card) ───────────────────────────────────
// A bar of chips, each opening the page's settings dialog focused on its own field: the
// chip carries the value, the tooltip the explanation. Shared by the group page and an
// auto-record rule's page (dev/changelog/1189). The desktop's wrapping row of pills does not
// survive 375px - it wraps into an uneven block, and a pill carrying a second line comes out
// double height beside its neighbors - so at phone width the same items, with the same click
// target, are the app's key/value list (.statlist, DESIGN.md 3.3), each row a button whose
// chevron says it opens something.
//   renderSettingChips(host, items, { phone, act })
// items: [{ focus, label, value, sub?, tip }]. act: the data-act the page's delegated click
// handler listens for; each button carries data-focus naming its field. host is rewritten
// whole, so a page calls this again whenever the breakpoint is crossed.
function renderSettingChips(host, items, { phone = false, act = 'settings' } = {}) {
  if (!host) return;
  const attrs = (it, verb) => `data-act="${act}" data-focus="${escHtml(it.focus)}"`
    + ` data-tip="${escHtml(it.label)}.&#10;${escHtml(it.tip)} ${verb} to change it."`;
  if (phone) {
    host.className = '';
    host.innerHTML = '<div class="statlist">' + items.map((it) => {
      const value = `<span>${escHtml(it.value)}`
        + (it.sub ? `<span class="srow-sub">${escHtml(it.sub)}</span>` : '') + '</span>';
      return `<button type="button" class="srow srow-act tip-plain" ${attrs(it, 'Tap')}>`
        + `<span class="sk">${escHtml(it.label)}</span><span class="sv">${value}`
        + '<span class="srow-go" aria-hidden="true">&rsaquo;</span></span></button>';
    }).join('') + '</div>';
    return;
  }
  host.className = 'gd-setbar';
  host.innerHTML = items.map((it) => `<button type="button" class="gd-chip tip-plain" ${attrs(it, 'Click')}>`
    + `<span class="gd-chip-lbl">${escHtml(it.label)}</span>`
    + `<span class="gd-chip-val">${escHtml(it.value)}</span>`
    + (it.sub ? `<span class="gd-sub">${escHtml(it.sub)}</span>` : '')
    + '</button>').join('');
}

// ── Section layout ("Customize this page") ──────────────────────────────────────────
// Persisted show/hide + move-up/move-down over a page's sections, shared by the channel,
// account, rule, league and group pages (three near-identical ~78-line copies before this). A
// generated [data-section] stylesheet reorders/hides sections, so no page DOM is ever
// rebuilt and every other script's references to those nodes stay valid.
//   initSectionLayout({ config, saveUrl, names, note, perDevice, barBefore })
// config: the page's boot object - reads config.sections (every valid key, in the
// server-side default order) and config.sectionPref ({order, hidden} or null/undefined).
// saveUrl: the page's own POST endpoint for the pref (pages build this differently - a
// static path, a server-supplied url, or one keyed on page state - so it stays the
// caller's concern).
// names: { key: label }. A section absent from the map falls back to its own key rather
// than rendering "undefined".
// note: extra HTML appended after the modal's fixed intro sentence, for whatever a page
// needs to say beyond "this is saved server-side" (e.g. which sections always show).
// perDevice: the rebuilt form (design/standard.md 4.4, dev/changelog/1969). A desktop and a
// phone each keep their own layout - the phone's in config.sectionPrefPhone, saved to
// `${saveUrl}_phone` - each applied under its own media query, and open() arranges the
// cards in place: a bar before `barBefore` (Reset to default, Done) and a strip of tools on
// each card. Without it, one layout and the "Customize sections" modal, as before.
// config.sectionCols ({key: 'top' | 'main' | 'side'}, perDevice only): a page with a main and
// a side column (design/standard.md 3.4, dev/changelog/1971). A desktop layout also keeps
// `cols`, the column each main or side card sits in, and a card moves across by moving its node
// into the `[data-layout-col]` element of that column; a 'top' card stays above both. A phone
// is one column: its two column elements are `display: contents` there, so `order` places
// every card. A swap that replaces a card in place keeps its column.
// Returns { open, close, redraw }.
function initSectionLayout({ config, saveUrl, names, note = '', perDevice = false, barBefore = null }) {
  const homeCols = config.sectionCols || null;
  const movable = (s) => !!homeCols && (homeCols[s] === 'main' || homeCols[s] === 'side');
  const settle = (pref) => {
    const st = (pref && Array.isArray(pref.order))
      ? { order: pref.order.slice(), hidden: (pref.hidden || []).slice() }
      : { order: config.sections.slice(), hidden: [] };
    // A column saved for a card that cannot move, or a column that is not one, is dropped.
    const saved = (pref && pref.cols && typeof pref.cols === 'object') ? pref.cols : {};
    st.cols = {};
    Object.keys(saved).forEach((s) => {
      if (movable(s) && (saved[s] === 'main' || saved[s] === 'side') && saved[s] !== homeCols[s]) st.cols[s] = saved[s];
    });
    // A layout saved before a section existed puts that section at its server-side default
    // index, not at the end - appending would bury every new section below the last one for
    // anyone who had ever saved a layout.
    config.sections.forEach((s, i) => { if (!st.order.includes(s)) st.order.splice(i, 0, s); });
    st.order = st.order.filter((s) => config.sections.includes(s));
    return st;
  };
  const states = { desk: settle(config.sectionPref) };
  if (perDevice) states.phone = settle(config.sectionPrefPhone);
  const urls = { desk: saveUrl, phone: `${saveUrl}_phone` };
  const styles = {};
  Object.keys(states).forEach((d) => { styles[d] = document.createElement('style'); document.head.appendChild(styles[d]); });
  const name = (s) => escHtml(names[s] || s);

  function applySections() {
    const rules = (st) => st.order.map((s, i) =>
      `[data-section="${s}"] { order: ${i + 1}; ${st.hidden.includes(s) ? 'display: none;' : ''} }`).join('\n');
    if (!perDevice) { styles.desk.textContent = rules(states.desk); return; }
    styles.desk.textContent = `@media (min-width: 961px) {\n${rules(states.desk)}\n}`;
    styles.phone.textContent = `@media (max-width: 960px) {\n${rules(states.phone)}\n}`;
    placeColumns();
  }

  // The column a card sits in on a desktop: its own when the person moved it, else its home.
  const colOf = (s) => (movable(s) ? (states.desk.cols[s] || homeCols[s]) : (homeCols && homeCols[s]) || null);
  function placeColumns() {
    if (!homeCols) return;
    cards().forEach((el) => {
      const s = el.dataset.section;
      if (!movable(s)) return;
      const host = document.querySelector(`[data-layout-col="${colOf(s)}"]`);
      if (host && el.parentElement !== host) host.appendChild(el);
    });
  }

  function saveSections(d = 'desk') {
    jsonFetch(urls[d], {
      method: 'POST', body: JSON.stringify({ value: states[d] }),
    }).catch(() => showToast('Could not save the section layout.', { type: 'error' }));
  }

  function openModal() {
    const secState = states.desk;
    const body = document.createElement('div');
    const draw = () => {
      body.innerHTML =
        '<p class="text-muted small">Which sections this page shows, and in what order. Saved to the ' +
        `server, so it follows you across browsers. ${note}</p>` +
        secState.order.map((s, i) =>
          `<div class="seclayout-row"><label><input type="checkbox" data-sec="${s}"` +
          `${secState.hidden.includes(s) ? '' : ' checked'}> ${name(s)}</label>` +
          `<span class="seclayout-mv"><button data-secup="${s}"${i === 0 ? ' disabled' : ''} aria-label="Move up">${icon('move-up')}</button>` +
          `<button data-secdn="${s}"${i === secState.order.length - 1 ? ' disabled' : ''} aria-label="Move down">${icon('move-down')}</button></span></div>`
        ).join('');
    };
    draw();
    body.addEventListener('change', (e) => {
      const s = e.target.getAttribute('data-sec');
      if (!s) return;
      secState.hidden = e.target.checked ? secState.hidden.filter((x) => x !== s) : secState.hidden.concat([s]);
      applySections(); saveSections(); draw();
    });
    body.addEventListener('click', (e) => {
      const b = e.target.closest('button');
      if (!b || b.disabled) return;
      const s = b.getAttribute('data-secup') || b.getAttribute('data-secdn');
      if (!s) return;
      const i = secState.order.indexOf(s);
      const j = b.hasAttribute('data-secup') ? i - 1 : i + 1;
      if (j < 0 || j >= secState.order.length) return;
      [secState.order[i], secState.order[j]] = [secState.order[j], secState.order[i]];
      applySections(); saveSections(); draw();
    });
    buildModal({
      title: 'Customize sections',
      body,
      footer: [
        { label: 'Reset', class: 'btn', onClick: () => {
          secState.order = config.sections.slice();
          secState.hidden = [];
          applySections(); saveSections(); draw();
          return false;
        } },
        { label: 'Done', class: 'btn btn-primary' },
      ],
    });
  }

  // ── Arranging in place (perDevice) ──
  // `editing` is the device being arranged, decided by the width on screen, so a phone never
  // moves the desktop's cards and the other way round.
  let editing = null;
  let bar = null;
  const device = () => (isPhone() ? 'phone' : 'desk');
  const cards = () => Array.from(document.querySelectorAll('[data-section]'))
    .filter((el) => config.sections.includes(el.dataset.section));

  // The cards a card moves up or down among: on a phone every card shown, on a desktop the ones
  // shown in its own column (a 'top' card has nothing to move past).
  const peers = (st, s, phone) => st.order.filter((x) => !st.hidden.includes(x)
    && (phone || !homeCols || colOf(x) === colOf(s)));

  function drawArranging() {
    const st = states[editing];
    const phone = editing === 'phone';
    const across = !phone && !!homeCols;
    const hiddenList = st.hidden.length
      ? `<span class="cb-hidden">Hidden: ${st.order.filter((s) => st.hidden.includes(s)).map((s) =>
        `<button type="button" class="btn btn-sm" data-secshow="${s}">${icon('reveal')}${name(s)}</button>`).join('')}</span>`
      : '';
    if (!bar) {
      bar = document.createElement('div');
      bar.className = 'customize-bar';
      bar.setAttribute('role', 'region');
      bar.setAttribute('aria-label', 'Customize this page');
      barBefore.parentNode.insertBefore(bar, barBefore);
    }
    bar.innerHTML = iconTile('layout', 'blue') +
      `<div class="cb-t"><b>${phone ? 'This arranges your mobile view. Your desktop view keeps its own layout.'
        : 'This arranges your desktop view. Your mobile view keeps its own layout.'}</b>` +
      `<span>${across ? 'Move a card up or down, to the other column, or hide it.' : 'Move a card up or down, or hide it.'}</span>${hiddenList}</div>` +
      '<div class="cb-acts"><button type="button" class="btn btn-sm" data-custreset>' +
      `${icon('refresh')}Reset to default</button>` +
      '<button type="button" class="btn btn-sm btn-primary" data-custdone>Done</button></div>';
    cards().forEach((el) => {
      const s = el.dataset.section;
      let tools = el.querySelector(':scope > .sec-tools');
      if (!tools) {
        tools = document.createElement('div');
        tools.className = 'sec-tools';
        el.insertBefore(tools, el.firstChild);
      }
      const shown = peers(st, s, phone);
      const i = shown.indexOf(s);
      const other = colOf(s) === 'main' ? 'side' : 'main';
      tools.innerHTML = `<b>${name(s)}</b>` +
        `<button type="button" class="btn btn-sm btn-icon" data-secmove="${s}|-1" aria-label="Move ${name(s)} up"${i <= 0 ? ' disabled' : ''}>${icon('move-up')}</button>` +
        `<button type="button" class="btn btn-sm btn-icon" data-secmove="${s}|1" aria-label="Move ${name(s)} down"${i < 0 || i === shown.length - 1 ? ' disabled' : ''}>${icon('move-down')}</button>` +
        (across && movable(s) ? `<button type="button" class="btn btn-sm btn-icon" data-secacross="${s}" aria-label="Move ${name(s)} to the ${other} column" data-tip="To the ${other} column">${icon('move-across')}</button>` : '') +
        `<button type="button" class="btn btn-sm btn-icon" data-sechide="${s}" aria-label="Hide ${name(s)}" data-tip="Hide it">${icon('conceal')}</button>`;
    });
  }

  function stopArranging() {
    editing = null;
    document.body.classList.remove('customizing');
    if (bar) { bar.remove(); bar = null; }
    document.querySelectorAll('[data-section] > .sec-tools').forEach((el) => el.remove());
  }

  function startArranging() {
    if (editing) { stopArranging(); return; }
    editing = device();
    document.body.classList.add('customizing');
    drawArranging();
    if (bar.scrollIntoView) bar.scrollIntoView({ block: 'nearest' });
  }

  function changed() { applySections(); saveSections(editing); drawArranging(); }

  if (perDevice) {
    document.addEventListener('click', (e) => {
      if (!editing) return;
      const b = e.target.closest('[data-secmove],[data-secacross],[data-sechide],[data-secshow],[data-custreset],[data-custdone]');
      if (!b || b.disabled) return;
      const st = states[editing];
      if (b.hasAttribute('data-custdone')) { stopArranging(); return; }
      if (b.hasAttribute('data-custreset')) { states[editing] = { order: config.sections.slice(), hidden: [], cols: {} }; changed(); return; }
      if (b.dataset.secacross) {
        const s = b.dataset.secacross;
        const to = colOf(s) === 'main' ? 'side' : 'main';
        if (to === homeCols[s]) delete st.cols[s]; else st.cols[s] = to;
        changed();
        return;
      }
      if (b.dataset.sechide) { st.hidden = st.hidden.concat([b.dataset.sechide]); changed(); return; }
      if (b.dataset.secshow) { st.hidden = st.hidden.filter((x) => x !== b.dataset.secshow); changed(); return; }
      // Up or down past the next card on screen: a hidden card between them is no place to stop.
      const [s, step] = b.dataset.secmove.split('|');
      const shown = peers(st, s, editing === 'phone');
      const other = shown[shown.indexOf(s) + Number(step)];
      if (!other) return;
      const i = st.order.indexOf(s);
      const j = st.order.indexOf(other);
      [st.order[i], st.order[j]] = [st.order[j], st.order[i]];
      changed();
    });
    // Crossing the breakpoint while arranging arranges the device now on screen.
    const onDevice = () => { if (editing && editing !== device()) { editing = device(); drawArranging(); } };
    if (MOBILE_MQ.addEventListener) MOBILE_MQ.addEventListener('change', onDevice);
    else if (MOBILE_MQ.addListener) MOBILE_MQ.addListener(onDevice);
  }

  applySections();
  // redraw(): a page that rewrites a card's insides whole (the group page's big numbers) puts
  // the card's tool strip back with it.
  return { open: perDevice ? startArranging : openModal, close: stopArranging,
    redraw: () => { if (editing) drawArranging(); } };
}

// ── Delete-recording confirm body ────────────────────────────────────────────────────
// Shared by every surface that deletes a recording (the detail page's kebab, the
// recordings list's kebab) so the toggle and its consequence sentence cannot drift apart
// between them. Confirm anatomy per DESIGN.md section 4: sentence 1 says what will happen,
// sentence 2 states the destructive consequence - and here sentence 2 is a function of the
// toggle, since flipping it off makes the action non-destructive to the files.
//
// The switch ships CHECKED, so a caller that ignores it, and a user who just hits Delete,
// both get today's behavior (dev/changelog/587).
const DELETE_FILES_ON = 'Its recorded files will be permanently deleted from disk. This cannot be undone.';
const DELETE_FILES_OFF = 'Its recorded files will be left on disk. Only the recording and its history are removed from ChannelBin.';

function deleteRecordingBody(lead) {
  return `<p style="font-size:.9rem">${lead}</p>` +
    '<label style="display:flex;align-items:center;justify-content:space-between;gap:1rem;' +
      'margin:.9rem 0;font-size:.9rem;cursor:pointer">' +
      '<span>Delete the files from disk</span>' +
      '<span class="switch"><input type="checkbox" id="del-files" checked><span class="knob"></span></span>' +
    '</label>' +
    `<p id="del-files-note" style="font-size:.85rem;color:var(--text-muted)">${DELETE_FILES_ON}</p>`;
}

// True unless the user turned the switch off. Absent switch (a caller that did not use
// deleteRecordingBody) reads as true - deleting the files stays the default everywhere.
function deleteRecordingWantsFiles() {
  const cb = document.getElementById('del-files');
  return cb ? cb.checked : true;
}

// One delegated listener for the whole app - the switch only ever exists inside a modal
// that was built moments ago, so there is nothing to bind at load time.
document.addEventListener('change', (e) => {
  if (e.target.id !== 'del-files') return;
  const note = document.getElementById('del-files-note');
  if (note) note.textContent = e.target.checked ? DELETE_FILES_ON : DELETE_FILES_OFF;
});

// ── Hide alerts like this (dev/changelog/2135) ────────────────────────────────────────
// Shared by an alert's menu on the Alerts page (alerts.js) and a row's menu in the bell
// (nav-alerts.js). Two scopes, a choice the person makes in the dialog: alerts like this one
// (same words, a number aside - an ignore pattern, and this alert is dismissed) or every alert
// of its kind (the kind is hidden whole and not pushed; where it pushed is kept). `a` is
// { id, title, kind } with `kind` the kind's label.
function openHideAlerts(a, onDone) {
  const kind = a.kind || 'this kind of';
  const overlay = buildModal({
    title: 'Hide alerts like this',
    panelClass: 'modal-narrow',
    body: `<p class="sd-quote">"${escHtml(a.title)}"</p>`
      + '<label class="sd-opt"><input type="radio" name="sd-scope" value="like" checked>'
      + '<span><b>Alerts like this one</b><span>Same words, even if a number changes. This one is dismissed too.</span></span></label>'
      + `<label class="sd-opt"><input type="radio" name="sd-scope" value="kind"><span><b>Every "${escHtml(kind)}" alert</b>`
      + '<span>None show on the Alerts page or in the bell, and none are pushed.</span></span></label>'
      + '<p class="card-note">They are still in the log. Show them again from Hidden.</p>',
    footer: [
      { label: 'Cancel', class: 'btn' },
      {
        label: 'Hide',
        class: 'btn btn-primary',
        onClick: (close) => {
          const picked = overlay.querySelector('input[name="sd-scope"]:checked');
          const scope = picked ? picked.value : 'like';
          close();
          jsonFetch(`/api/alerts/${a.id}/ignore`, { method: 'POST', body: JSON.stringify({ scope }) })
            .then(() => {
              showToast(scope === 'kind' ? `"${kind}" alerts are hidden. Show them again from Hidden.`
                : 'Alerts like this one are hidden. Show them again from Hidden.');
              if (onDone) onDone();
            })
            .catch((e) => showToast(`Could not hide those alerts: ${e.message}`, { type: 'error' }));
        },
      },
    ],
  });
}

// One row of the .gd-fset settings anatomy (DESIGN.md 3.12): label + explanatory meta
// on the left, the control on the right. Shared by every settings-style modal - promoted
// here from group-detail.js when the Create channel group modal needed the same rows.
//   o: { label, meta, control, sub?, full?, id?, hide? }
// `full` = a row with no control at all (its meta runs the full width). `stack` = a row
// that HAS a control but one too wide for the fixed right-hand column - a repeating input
// list, a swatch picker - so it sits under the label instead of beside it. They are not
// interchangeable: passing `full` with a control leaves that control in a 220px column
// pinned to the right edge.
function fieldRow(o) {
  const cls = `gd-field${o.sub ? ' sub' : ''}${o.full ? ' full' : ''}${o.stack ? ' stack' : ''}`;
  return `<div class="${cls}"${o.id ? ` data-frow="${o.id}"` : ''}${o.hide ? ' style="display:none"' : ''}>` +
    // Both halves default to empty rather than being interpolated raw: a row that omits
    // one is a legitimate shape (a control with no explanation, a note with no label),
    // and template interpolation renders a missing key as the literal text `undefined`
    // on the page - which shipped once (dev/docs/BUGS.md 2026-09-21).
    `<div class="gd-field-left"><div class="gd-field-lbl">${o.label || ''}</div>` +
    `<div class="gd-field-meta">${o.meta || ''}</div></div>` +
    (o.control ? `<div class="gd-field-ctl${o.wide ? ' wide' : ''}">${o.control}</div>` : '') + '</div>';
}

// "Skip channels already checked": which channels a check leaves out, one choice with three
// answers (app/check_skip.py is the server's half). A value is null (none), a number of hours
// (each channel whose latest finished check ended within them) or 'ever' (each one with a
// finished check at all). checkSkipHtml() draws the select and its hours, checkSkipWire() shows
// the hours only while they count, checkSkipRead() answers the value, NaN for hours that are not
// a whole number of 1 or more, and checkSkipSet() moves the control to another value.
function checkSkipHtml(id, skip, hours = 24) {
  const n = typeof skip === 'number' ? skip : hours;
  const on = skip === 'ever' ? 'ever' : (typeof skip === 'number' ? 'hours' : '');
  const opt = (v, label) => `<option value="${v}"${v === on ? ' selected' : ''}>${label}</option>`;
  return `<div class="skip-ctl"><select id="${id}" aria-label="Skip channels already checked">` +
    `${opt('', 'No')}${opt('hours', 'Checked lately')}${opt('ever', 'Ever checked')}</select>` +
    `<span class="skip-hours"${on === 'hours' ? '' : ' hidden'}>in the last <input type="number" id="${id}-hours" min="1" step="1" ` +
    `inputmode="numeric" value="${n}" aria-label="Checked in the last this many hours"> hours</span></div>`;
}
function checkSkipShowHours(root, id) {
  root.querySelector(`#${id}-hours`).closest('.skip-hours').hidden = root.querySelector(`#${id}`).value !== 'hours';
}
function checkSkipWire(root, id) {
  root.querySelector(`#${id}`).addEventListener('change', () => checkSkipShowHours(root, id));
}
function checkSkipSet(root, id, skip) {
  root.querySelector(`#${id}`).value = skip === 'ever' ? 'ever' : (typeof skip === 'number' ? 'hours' : '');
  if (typeof skip === 'number') root.querySelector(`#${id}-hours`).value = String(skip);
  checkSkipShowHours(root, id);
}
function checkSkipRead(root, id) {
  const on = root.querySelector(`#${id}`).value;
  if (on !== 'hours') return on === 'ever' ? 'ever' : null;
  const raw = root.querySelector(`#${id}-hours`).value.trim();
  return /^\d+$/.test(raw) && Number(raw) >= 1 ? Number(raw) : NaN;
}
// Why a value cannot be used, or ''.
function checkSkipProblem(skip) {
  return Number.isNaN(skip) ? 'The hours must be a whole number of 1 or more.' : '';
}
// Whether `skip` leaves out a channel whose latest finished check ended `ago` seconds ago (null: never).
function checkSkips(skip, ago) {
  if (skip === null || skip === undefined || ago === null || ago === undefined) return false;
  return skip === 'ever' || ago < skip * 3600;
}
// What is true of a channel it leaves out, to follow "was" or "were".
function checkSkipWas(skip) {
  return skip === 'ever' ? 'checked before' : `checked in the last ${counted(skip, 'hour')}`;
}

// One row of a Settings list (design/standard.md 4.14): the field_shell macro's markup
// (`.frow`) drawn in JS, for a list a script builds. Its name, what it does, its default, its
// Advanced tag, and the control on the right with "Changed from default" under it while
// `changed`. `desc` is HTML the caller has escaped; `label` and `def` are text.
//   o: { id?, label, desc?, def?, tier: 'basic' | 'advanced', changed?, control?, full?, sub?, hide? }
function settingRow(o) {
  const cls = `frow${o.full ? ' full' : ''}${o.sub ? ' sub' : ''}`;
  return `<div class="${cls}" data-tier="${o.tier === 'advanced' ? 'advanced' : 'basic'}"` +
    `${o.id ? ` data-frow="${escHtml(o.id)}"` : ''}${o.changed ? ' data-changed="true"' : ''}${o.hide ? ' hidden' : ''}>` +
    `<div class="fl"><div class="fl-label"><span class="fl-name">${escHtml(o.label || '')}</span>` +
    `${o.tier === 'advanced' ? ' <span class="tier-badge">Advanced</span>' : ''}</div>` +
    (o.desc ? `<div class="fl-desc">${o.desc}</div>` : '') +
    (o.def != null ? `<div class="fl-default">Default: <code>${escHtml(o.def)}</code></div>` : '') + '</div>' +
    (o.full ? '' : `<div class="fr-side"><div class="fr-ctl">${o.control || ''}</div>` +
      (o.def != null ? '<div class="fr-changed">Changed from default</div>' : '') + '</div>') +
    '</div>';
}

// The top of a Settings list: Basic settings and Advanced settings, then what the view shows
// (design/standard.md 6.2). `nAdv` is how many rows only Advanced shows. Each button carries
// data-tier-set; the page keeps which one is open, for that page only.
function settingsTierBar(view, nAdv) {
  const adv = view === 'advanced';
  const opt = (v, label) => `<button type="button" class="tierseg-opt${(v === 'advanced') === adv ? ' on' : ''}"` +
    ` data-tier-set="${v}" role="radio" aria-checked="${(v === 'advanced') === adv}">${label}</button>`;
  const note = adv ? 'All related settings.'
    : `The most common settings people change.${nAdv ? ` ${nAdv} more ${nAdv === 1 ? 'is' : 'are'} in Advanced.` : ''}`;
  return '<div class="set-note"><div class="tierseg" role="radiogroup" aria-label="Which settings to show">' +
    `${opt('basic', 'Basic settings')}${opt('advanced', 'Advanced settings')}</div><span>${note}</span></div>`;
}

// The same for a Settings list a script draws in bands (`.set-block`): the line under the
// switch, and each band's count, "3 settings" or "2 of 3" while Basic hides some. `rowsOf(el)`
// is the page's answer to which rows under `el` are settings, since the pages differ (a
// sub-row, a full-width row, a row hidden for the account's type). `eachBand(band, nBasic)` is
// for a page that marks a band with nothing Basic in it.
function syncSettingsBands(root, view, rowsOf, eachBand) {
  const basicOf = (el) => rowsOf(el).filter((r) => r.dataset.tier !== 'advanced');
  const note = root.querySelector('.set-note');
  if (note) note.outerHTML = settingsTierBar(view, rowsOf(root).length - basicOf(root).length);
  root.querySelectorAll('.set-block').forEach((b) => {
    const all = rowsOf(b).length;
    const basic = basicOf(b).length;
    if (eachBand) eachBand(b, basic);
    const n = b.querySelector('.band-n');
    if (n) n.textContent = view === 'advanced' || basic === all ? counted(all, 'setting') : `${basic} of ${all}`;
  });
}

// The switch of a Settings card the server drew whole (its rows carry data-tier, the card
// data-view and data-tier-pref, the user pref the view is kept in). Returns the function that
// draws the bar again, for a page that swaps the card or shows and hides rows. The card and
// the bar are looked up on every call, so a card swapped in from the server keeps working.
function wireSettingsTier(cardId, barId) {
  const card = () => document.getElementById(cardId);
  function draw() {
    const bar = document.getElementById(barId);
    if (!card() || !bar) return;
    const nAdv = card().querySelectorAll('.frow[data-tier="advanced"]').length;
    bar.outerHTML = settingsTierBar(card().dataset.view, nAdv).replace('class="set-note"', `class="set-note" id="${barId}"`);
  }
  document.addEventListener('click', (e) => {
    const tier = e.target.closest(`#${cardId} [data-tier-set]`);
    if (!tier) return;
    card().dataset.view = tier.dataset.tierSet === 'advanced' ? 'advanced' : 'basic';
    draw();
    jsonFetch(`/api/user-prefs/${card().dataset.tierPref}`, { method: 'POST', body: JSON.stringify({ value: card().dataset.view }) })
      .catch(() => showToast('Could not keep that view for next time.', { type: 'error' }));
  });
  return draw;
}

// Swatches-plus-custom-hex color picker, shared by the account and tag modals
// (account-modal.js, tag-modal.js) - the two were near-identical ~45-line copies landed the
// same day. `idPrefix` ('acct-'/'tag-') namespaces the radio group name and the custom/preview
// ids so a page can never host two of these at once with colliding ids. `presets` is a list of
// {hex, label} objects - callers whose own preset data comes in a different shape (tag's
// [hex, label] tuples) normalize it before calling, rather than this helper knowing both.
function colorPickerHtml(idPrefix, color, defaultColor, presets) {
  const current = String(color || defaultColor);
  const hexes = (presets || []).map((p) => p.hex);
  const swatches = (presets || []).map((p) =>
    '<label class="color-swatch-label" title="' + escHtml(p.label) + '">' +
    `<input type="radio" name="${idPrefix}color" class="color-radio" value="${escHtml(p.hex)}"` +
    `${p.hex === current ? ' checked' : ''}>` +
    `<span class="color-swatch" style="background: ${escHtml(p.hex)}"></span>` +
    '</label>').join('');
  // Only a colour that is NOT one of the presets belongs in the custom box - otherwise
  // picking a preset would populate custom too, and both would claim the answer.
  const custom = hexes.includes(current) ? '' : current;
  return '<div class="color-picker">' + swatches +
    `<div class="color-custom"><label for="${idPrefix}color-custom">Custom:</label>` +
    `<input type="text" id="${idPrefix}color-custom" value="${escHtml(custom)}" placeholder="#rrggbb">` +
    `<span class="color-dot color-dot-lg" id="${idPrefix}color-preview"` +
    (isHexColor(custom) ? ` style="background: ${escHtml(custom)}"` : ' hidden') + '></span>' +
    '</div></div>';
}

// duplicated from static/js/tag-modal.js::tagValidate - that file is evaluated without util.js
// in tests/test_tag_modal_js.py. Both mirror app/routes/tags.py::_HEX_RE.
function isHexColor(s) {
  return /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(String(s || '').trim());
}

// Wires the read/preview/mutual-clear behavior for a colorPickerHtml() control already
// rendered under `body`. Returns readColor(), the current-value getter callers use at submit
// time. The custom box and the swatches are one control with two faces, so each clears the
// other - leaving both populated makes "which did I pick" unanswerable by looking. The dot
// beside the custom box previews the custom box only: a swatch already shows its own color,
// and a dot that followed the swatch read as the custom entry being ignored.
function wireColorPicker(body, idPrefix, defaultColor) {
  const customInput = body.querySelector(`#${idPrefix}color-custom`);
  const preview = body.querySelector(`#${idPrefix}color-preview`);
  const readColor = () => {
    const typed = customInput.value.trim();
    if (typed) return typed;
    const picked = body.querySelector('.color-radio:checked');
    return picked ? picked.value : defaultColor;
  };
  const syncPreview = () => {
    const typed = customInput.value.trim();
    preview.hidden = !isHexColor(typed);
    preview.style.background = preview.hidden ? '' : typed;
  };
  customInput.addEventListener('input', () => {
    if (customInput.value.trim()) {
      body.querySelectorAll('.color-radio').forEach((r) => { r.checked = false; });
    }
    syncPreview();
  });
  body.addEventListener('change', (e) => {
    if (!e.target.classList.contains('color-radio')) return;
    customInput.value = '';
    syncPreview();
  });
  return readColor;
}

// Client-side sort helper: reorders `parent`'s children matching `selector`
// by keyFn(el) (string or number), dir 'asc'|'desc'. Stable for equal keys.
function sortChildren(parent, selector, keyFn, dir = 'asc') {
  const items = Array.from(parent.querySelectorAll(`:scope > ${selector}`));
  const mul = dir === 'desc' ? -1 : 1;
  items
    .map((el, i) => ({ el, i, k: keyFn(el) }))
    .sort((a, b) => {
      if (a.k < b.k) return -1 * mul;
      if (a.k > b.k) return 1 * mul;
      return a.i - b.i;
    })
    .forEach(({ el }) => parent.appendChild(el));
}

// Screenshot lightbox (DESIGN.md 3.9): dimmed overlay, click anywhere closes.
// A screenshot's thumbnail in a table row. The page's own click handler opens `data-shot` with
// openLightbox(). `tip` is optional.
function shotThumb(src, tip = '') {
  return `<img src="${escHtml(src)}" class="gd-shot${tip ? ' tip-plain' : ''}" loading="lazy" alt="Screenshot"${tip ? ` data-tip="${escHtml(tip)}"` : ''}
              data-shot="${escHtml(src)}" onerror="this.outerHTML='<span class=&quot;gd-shot-none&quot;>Missing</span>'">`;
}

function openLightbox(src, alt = 'Screenshot') {
  let lb = document.getElementById('app-lightbox');
  if (!lb) {
    lb = document.createElement('div');
    lb.id = 'app-lightbox';
    lb.className = 'lightbox';
    const img = document.createElement('img');
    img.alt = alt;
    lb.appendChild(img);
    lb.addEventListener('click', () => { lb.classList.remove('show'); syncScrollLock(); });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { lb.classList.remove('show'); syncScrollLock(); }
    });
    document.body.appendChild(lb);
  }
  lb.querySelector('img').src = src;
  lb.classList.add('show');
  syncScrollLock();
}

// Copy text to the clipboard. Resolves once copied, rejects when the browser refused both ways.
// navigator.clipboard exists only in a secure context - https or localhost - so on plain http
// to a LAN IP or hostname it is undefined, and calling it throws before any .catch() can run:
// the copy silently did nothing (dev/docs/BUGS.md 2026-08-09). The textarea + execCommand path
// works on any origin. The one copy helper; nothing else touches navigator.clipboard.
function copyText(text) {
  const legacy = () => new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;opacity:0';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
    ta.remove();
    if (ok) resolve(); else reject(new Error('Copy failed - the browser blocked clipboard access.'));
  });
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(legacy);
  }
  return legacy();
}

// The one video player (DESIGN.md 3.18): a 16:9 stage on the darkest ground, a Play button that
// appears only when the browser will not start sound by itself, and a status line that names
// what is happening. The channel preview (static/js/channel-detail.js) and the recording page's
// player (static/js/recording-player.js) both build theirs here; each owns its source.
function buildPlayerStage() {
  const el = document.createElement('div');
  el.innerHTML = `
    <div class="player-stage">
      <video class="player-video" playsinline controls></video>
      <button type="button" class="btn btn-primary player-play" hidden>Play</button>
    </div>
    <div class="player-status" role="status"></div>`;
  const video = el.querySelector('video');
  const playBtn = el.querySelector('.player-play');
  const statusEl = el.querySelector('.player-status');
  const setStatus = (text, kind = '') => {
    statusEl.textContent = text;
    statusEl.dataset.kind = kind;
  };
  const tryPlay = () => {
    const p = video.play();
    if (!p || !p.catch) return;
    p.then(() => { playBtn.hidden = true; })
      .catch((err) => {
        if (err && err.name === 'NotAllowedError') {
          playBtn.hidden = false;
          setStatus('Ready - press Play. The browser would not start sound on its own.');
        }
      });
  };
  playBtn.addEventListener('click', tryPlay);
  const detach = () => {
    video.pause();
    video.removeAttribute('src');
    video.load();
  };
  // Offer the GPU re-encode below the status, or say why there is none: asked of the server
  // each time, since a GPU that failed its trial or a conversion that started changes the
  // answer. `onReencode` runs on the button; the offer clears itself when it is pressed.
  let offerGen = 0;
  const clearOffer = () => {
    offerGen += 1;
    const old = el.querySelector('.player-offer');
    if (old) old.remove();
  };
  const offerReencode = (onReencode) => {
    clearOffer();
    const gen = offerGen;
    const box = document.createElement('div');
    box.className = 'player-offer';
    statusEl.after(box);
    jsonFetch('/api/preview/reencode')
      .then((r) => {
        if (gen !== offerGen) return;
        if (!r.available) {
          box.textContent = r.reason;
          return;
        }
        box.innerHTML = `<button type="button" class="btn btn-sm btn-primary">Try re-encoded</button>
          <span>ChannelBin can re-encode the video on the GPU so this browser can play it.</span>`;
        box.querySelector('button').addEventListener('click', () => { clearOffer(); onReencode(); });
      })
      .catch((e) => {
        if (gen === offerGen) box.textContent = `Could not ask whether a re-encode is possible: ${e.message || e}`;
      });
  };
  return { el, video, setStatus, tryPlay, detach, offerReencode, clearOffer };
}

// What the browser said when it could not play: the <video> element's own error first - it
// carries the decoder's complaint, "PIPELINE_ERROR_DECODE: ..." - then hls.js's, never a guess
// at which codec was to blame (dev/changelog/1461). `hlsData` is an hls.js error event's data,
// or nothing on the browser's own player.
function playbackFailureText(video, hlsData) {
  const parts = [];
  const err = video && video.error;
  if (err && err.message) parts.push(err.message);
  const h = hlsData || {};
  const hlsMsg = h.error && h.error.message;
  if (hlsMsg && !parts.includes(hlsMsg)) parts.push(hlsMsg);
  if (h.details && !parts.some((p) => p.includes(h.details))) parts.push(h.details);
  if (!parts.length && err) parts.push(`media error ${err.code}`);
  return parts.join(' - ') || 'it gave no reason';
}

// hls.js is loaded on the first Play rather than with the page: it is the one third-party
// script in the app (static/vendor/hls.js/NOTICE.md) and 620 KB nobody should pay for on every
// page load. `src` is the vendored file's URL, which the page hands its player script.
let _hlsLoading = null;
function loadHlsJs(src) {
  if (window.Hls) return Promise.resolve(window.Hls);
  if (!_hlsLoading) {
    _hlsLoading = new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = src;
      s.onload = () => resolve(window.Hls);
      s.onerror = () => { _hlsLoading = null; reject(new Error('Could not load the video player script.')); };
      document.head.appendChild(s);
    });
  }
  return _hlsLoading;
}

// Play an HLS playlist the server is writing (app/preview.py) in `video`. hls.js wherever
// Media Source Extensions exist (desktop Chrome/Firefox/Edge, Android Chrome), the browser's
// own HLS where it is the only option (iOS Safari). Resolves to the Hls instance, or null on
// the browser's own path; rejects with a user-facing Error when the browser has neither.
// `onReady` runs when there is something to play; `onError` gets hls.js's error events.
// What a player does when the browser cannot decode what it was given: one recovery, then
// `undecodable(hlsData)` once. The decoder refusing a packet puts the element in error at once,
// and hls.js may never say so: on channel 44107's segments in Chrome 155 the element errored at
// 0.5 s and hls.js raised nothing at all in 15 s (dev/changelog/1461). So the element's own
// error is acted on too, as hls.js's is; the browser's own HLS (Safari) reports only there.
// `hls()` is the player's hls.js instance or null, `listening()` whether the element's error is
// this player's to act on. The player's hls.js error handler passes a fatal media error to
// `recoverOrFail(data)`; `newDecoder()` allows one more recovery (a new round of the same
// session), `reset()` starts over for a new session.
function watchDecodeFailure(video, { hls, listening, undecodable }) {
  let recovered = false;
  let failed = false;
  const recoverOrFail = (hlsData) => {
    const h = hls();
    if (h && !recovered) {
      recovered = true;
      h.recoverMediaError();
      return;
    }
    if (failed) return;
    failed = true;
    undecodable(hlsData);
  };
  video.addEventListener('error', () => {
    if (!listening() || !video.error) return;
    if (video.error.code === MediaError.MEDIA_ERR_NETWORK) return;   // the poll names a stop
    recoverOrFail(null);
  });
  return {
    recoverOrFail,
    newDecoder() { recovered = false; },
    reset() { recovered = false; failed = false; },
  };
}

function attachHls(video, url, { src, config = {}, onReady, onError, onInitPts } = {}) {
  const nativeHls = video.canPlayType('application/vnd.apple.mpegurl');
  const useNative = () => {
    video.src = url;
    if (onReady) video.addEventListener('loadedmetadata', onReady, { once: true });
    return null;
  };
  return loadHlsJs(src)
    .catch((e) => { if (nativeHls) return null; throw e; })
    .then((Hls) => {
      if (Hls && Hls.isSupported()) {
        const hls = new Hls(config);
        if (onReady) hls.on(Hls.Events.MANIFEST_PARSED, onReady);
        if (onError) hls.on(Hls.Events.ERROR, onError);
        if (onInitPts) hls.on(Hls.Events.INIT_PTS_FOUND, onInitPts);
        hls.loadSource(url);
        hls.attachMedia(video);
        return hls;
      }
      if (nativeHls) return useNative();
      throw new Error('This browser cannot play HLS video, so it cannot play here.');
    });
}

// In-field secret reveal (eyeball). A masked secret input renders SECRET_MASK; clicking the
// button fetches the real value from /api/settings/reveal (gated server-side to sensitive
// leaves) and toggles it back. State is read off the input's value, so no per-button flag can
// drift: value === SECRET_MASK means "currently masked" (the round-trip makes the sentinel
// unusable as a real value, so this can never false-positive on a genuine secret).
const SECRET_MASK = '********';  // duplicated from app/config.py MASK_SENTINEL - keep in sync
function _setRevealState(btn, revealed) {
  btn.classList.toggle('revealed', revealed);
  btn.setAttribute('aria-label', revealed ? 'Hide value' : 'Reveal value');
  btn.title = revealed ? 'Hide' : 'Reveal';
}
function initSecretReveal(root = document) {
  root.querySelectorAll('.secret-reveal-btn').forEach((btn) => {
    if (btn.dataset.wired) return;
    // No path means this eyeball does not serve a STORED secret back - it is a local
    // show-what-I-am-typing toggle wired by its own page (the account settings modal's
    // password, DESIGN.md §17.4). Wiring it here would fire a reveal request for a value
    // no endpoint will ever return.
    if (!btn.dataset.secretPath) return;
    btn.dataset.wired = '1';
    const field = btn.closest('.secret-field');
    const input = field && field.querySelector('input');
    if (!input) return;
    btn.addEventListener('click', async () => {
      if (input.value === SECRET_MASK) {
        btn.disabled = true;
        try {
          const data = await jsonFetch('/api/settings/reveal?path=' +
            encodeURIComponent(btn.dataset.secretPath));
          input.value = data.value || '';
          _setRevealState(btn, true);
        } catch (e) {
          showToast(e.message || 'Could not reveal value', { type: 'error' });
        } finally {
          btn.disabled = false;
        }
      } else {
        input.value = SECRET_MASK;
        _setRevealState(btn, false);
      }
    });
  });
}
// The OTHER eyeball: a local show-what-I-am-typing toggle, for a secret this app will
// never hand back out (an account's provider password - DESIGN.md §17.4). It is the same
// `.secret-field` + `.secret-reveal-btn` look with NO data-secret-path, and all it does is
// swap the input's `type`. There is no request and no endpoint behind it, which is the
// entire point: initSecretReveal above deliberately skips these, so without this they were
// each wired by hand at the two call sites (the Add-account form and the settings modal).
function initLocalReveal(root = document) {
  root.querySelectorAll('.secret-field > .secret-reveal-btn:not([data-secret-path])')
    .forEach((btn) => {
      if (btn.dataset.wired) return;
      const input = btn.closest('.secret-field').querySelector('input');
      if (!input) return;
      btn.dataset.wired = '1';
      btn.addEventListener('click', () => {
        const revealed = input.type === 'text';
        input.type = revealed ? 'password' : 'text';
        btn.classList.toggle('revealed', !revealed);
        btn.setAttribute('aria-label', revealed ? 'Show what I am typing' : 'Hide');
        btn.title = revealed ? 'Show what I am typing' : 'Hide';
        input.focus();
      });
    });
}
document.addEventListener('DOMContentLoaded', () => { initSecretReveal(); initLocalReveal(); initBackToTop(); });

// A strip of tabs (design/standard.md 4.5). Always: the strip keeps its place - choosing a tab
// never jumps it back to its start, the chosen tab is scrolled into view when the page opens
// and when it is chosen, and the side with more tabs off it fades (.fade-l / .fade-r). Every
// `.tabs` on a page gets that from the DOMContentLoaded call below; a strip a script draws
// later calls initTabs() itself.
// With `onSelect(id, { fromHistory })`, initTabs also does the choosing: a click on a tab
// carrying data-tab marks it active and calls onSelect. With `param` as well, each tab has its
// own address (`?<param>=<id>`), so a link and a reload land on it and the browser's back
// button goes to the previous tab. With `goLinks` as well, an element anywhere on the page
// carrying data-tab-go="<id>" (a big number, a chip, a banner's link) chooses that tab: a plain
// click switches in place, Ctrl/Cmd and the middle button open its address in a new tab, and
// Enter or Space works on one with role="button". data-tab-scroll names a card to bring into
// view on that tab; without it the page goes back to its top. Safe to call twice on one strip.
function initTabs(strip, { param = null, onSelect = null, goLinks = false } = {}) {
  if (!strip) return;
  if (!strip.tabsWired) {
    strip.tabsWired = true;
    const fade = () => {
      const max = strip.scrollWidth - strip.clientWidth;
      strip.classList.toggle('fade-l', strip.scrollLeft > 1);
      strip.classList.toggle('fade-r', max - strip.scrollLeft > 1);
    };
    strip.revealTab = (tab) => {
      if (tab) {
        const s = strip.getBoundingClientRect();
        const t = tab.getBoundingClientRect();
        if (t.left < s.left) strip.scrollLeft -= s.left - t.left + 24;
        else if (t.right > s.right) strip.scrollLeft += t.right - s.right + 24;
      }
      fade();
    };
    strip.addEventListener('scroll', fade, { passive: true });
    window.addEventListener('resize', fade);
    strip.addEventListener('click', (e) => {
      const tab = e.target.closest('.tab');
      if (!tab || !strip.contains(tab)) return;
      if (strip.tabsSelect && tab.dataset.tab) strip.tabsSelect(tab.dataset.tab, false);
      requestAnimationFrame(() => strip.revealTab(strip.querySelector('.tab.active') || tab));
    });
  }
  if (onSelect) {
    const mark = (id) => strip.querySelectorAll('.tab[data-tab]').forEach((t) => {
      const on = t.dataset.tab === id;
      t.classList.toggle('active', on);
      t.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    const fromAddress = () => (param ? new URLSearchParams(location.search).get(param) : null);
    strip.tabsSelect = (id, fromHistory) => {
      if (!Array.from(strip.querySelectorAll('.tab[data-tab]')).some((t) => t.dataset.tab === id)) return;
      mark(id);
      if (param && !fromHistory && fromAddress() !== id) {
        const url = new URL(location.href);
        url.searchParams.set(param, id);
        history.pushState({ tab: id }, '', url);
      }
      onSelect(id, { fromHistory });
    };
    if (param && !strip.tabsPopWired) {
      strip.tabsPopWired = true;
      // An address with no tab is the one the page opened on, so it goes back to the tab
      // the server chose for it (a history link opens History), not to the first.
      const landed = strip.querySelector('.tab.active[data-tab]') || strip.querySelector('.tab[data-tab]');
      window.addEventListener('popstate', () => {
        const id = fromAddress() || (landed && landed.dataset.tab);
        if (id) strip.tabsSelect(id, true);
      });
    }
  }
  if (goLinks && onSelect && !strip.tabsGoWired) {
    strip.tabsGoWired = true;
    const go = (el, e) => {
      if (wantsNewTab(e)) {
        // A link opens its own address; a big number has none, so it is given its tab's.
        if (!el.closest('a[href]') && param) {
          e.preventDefault();
          const url = new URL(location.href);
          url.searchParams.set(param, el.dataset.tabGo);
          followHref(e, url.toString());
        }
        return;
      }
      e.preventDefault();
      closeMenus();
      strip.tabsSelect(el.dataset.tabGo, false);
      const card = el.dataset.tabScroll ? document.querySelector(el.dataset.tabScroll) : null;
      if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
      else window.scrollTo(0, 0);
    };
    document.addEventListener('click', (e) => {
      const el = e.target.closest && e.target.closest('[data-tab-go]');
      if (el) go(el, e);
    });
    document.addEventListener('keydown', (e) => {
      const el = e.target.closest && e.target.closest('[data-tab-go][role="button"]');
      if (el && (e.key === 'Enter' || e.key === ' ')) go(el, e);
    });
  }
  strip.revealTab(strip.querySelector('.tab.active'));
}
document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('.tabs').forEach((strip) => initTabs(strip));
});

// The About button (design/standard.md 4.2, templates/_macros.html::page_about): its text
// waits in the <template> beside it and opens in a dialog that stays until closed. Delegated,
// so a page that swaps its header for a fresh render (rules.js, sports.js) keeps it working.
document.addEventListener('click', (e) => {
  const btn = e.target.closest && e.target.closest('[data-about-open]');
  if (!btn) return;
  const tpl = btn.nextElementSibling;
  if (!tpl || !tpl.matches('template[data-about-text]')) return;
  buildModal({
    title: tpl.dataset.title, body: tpl.content.cloneNode(true), panelClass: 'modal-about',
    tile: ['about', 'violet'], footer: [{ label: 'Close', class: 'btn btn-primary' }],
  });
});

// PASS/WARN/FAIL/CANCELLED/WAITING for a ChannelTest-shaped object ({status, error_detail}),
// or WAITING for null. Mirrors app/routes/channel_tests.py::_test_status_label - the two must
// stay in step, since the same rows are rendered server-side on first paint and re-rendered
// here on refresh. Callers layer their own context-only states (DISABLED, TESTING) on top.
function testStatusLabel(t) {
  if (!t) return 'WAITING';
  if (t.status === statusVocab('TEST_STATUS').COMPLETED) return t.error_detail ? 'WARN' : 'PASS';
  if (t.status === statusVocab('TEST_STATUS').CANCELLED) return 'CANCELLED';
  return 'FAIL';
}

// An account's line of a running check (app/tester_view.py), in its first row's words: the
// server's own, except a rest, which counts down here between polls. `short` is Home's form.
function checkLineTitle(line, short = false) {
  if (!line.rest_ends_at) return short ? line.short : line.title;
  const left = Math.ceil((new Date(`${line.rest_ends_at}Z`).getTime() - Date.now()) / 1000);
  return left > 0 ? `Resting, ${left} s left` : 'Resting';
}

// duplicated from app/fmt_utils.py::TEST_RESULT_WORDS - a row drawn in JS has no Jinja.
// testStatusLabel()'s key in the words a person reads, sentence case (dev/changelog/1968).
const TEST_RESULT_WORDS = { PASS: 'Pass', WARN: 'Warn', FAIL: 'Fail', CANCELLED: 'Cancelled', WAITING: 'Waiting' };
function testStatusWord(t) {
  const k = testStatusLabel(t);
  return TEST_RESULT_WORDS[k] || k;
}

// The provider-removed badge for a row carrying the server's `lifecycle`/`lifecycle_date`
// pair (app/accounts.py::lifecycle_states_for_channels). '' for any other state, so a caller
// can concatenate it unconditionally.
function missingBadge(r) {
  if (r.lifecycle !== 'missing') return '';
  return `<span class="badge b-warn tip-plain" data-tip="Missing.&#10;No longer seen in ${escHtml(r.account_name || 'this account')}'s synced feed since ${escHtml(r.lifecycle_date)}.">Missing ${escHtml(r.lifecycle_date)}</span>`;
}

// Scroll-lock backstop, registered LAST on purpose: every other listener in this file has
// already run by the time these fire, so the DOM they read reflects the close that just
// happened. A surface whose own open/close path forgets to call syncScrollLock therefore
// self-heals on the next click or keypress instead of leaving the page frozen - the failure
// mode that matters, since a stuck lock is worse than the leak it was fixing. Escape gets its
// own listener because it is the most common close path and closes every overlay at once.
document.addEventListener('click', syncScrollLock);
document.addEventListener('keydown', syncScrollLock);
