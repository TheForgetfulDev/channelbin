// Unified group / health-check detail page (templates/channels/group_detail.html).
// Design: dev/changelog/272 (mockups 14 desktop + 15 mobile); rollout: dev/changelog/273.
//
// One page, two states: a channel group and the TV Guide's own health check. Every group
// carries exactly one health check (dev/changelog/1077), so `G.hasChannel` alone gates
// the facet-specific columns, actions and sections.
//
// This file is the SOLE renderer of the Channels table: the server ships the first
// batch of rows in `G.rows` and the live-refresh endpoint returns the same shape, so
// there is no second (Jinja) copy of a row to drift out of step with this one.
//
// A game's health check page (templates/sports_game_check.html, dev/changelog/1888) is a
// third state, `G.isGame`: the channels carrying one game in the order a recording takes
// them, its check run by game_check rather than a job, no participation switches, no group
// to edit. What branches on it is named at each place; everything else is shared.
(() => {
  'use strict';

  const G = window.GROUP_DETAIL;
  const isGame = !!G.isGame;
  const ONE = G.one || 'game';     // a game's page: the sport's word for one (sports_view.event_noun)
  const api = (path) => `/api/channel-groups/${G.groupId}/${path}`;
  const jobApi = (path) => `/api/channel-tests/on-demand/${G.jobId}${path ? '/' + path : ''}`;
  // Whether a tester run is this page's own check: the group's job, or on a game's page a
  // check of the game.
  // duplicated from app/game_check.py::runs_this_game() - the page asks it of every poll of the
  // tester's status without a round trip; the server's Stop asks the Python one.
  const isMineRun = (s) => {
    if (!s.is_running) return false;
    if (!isGame) return s.current_job_id === G.jobId;
    if (s.run_kind === 'game_check') return s.game_check_event_id === G.eventId;
    if (s.run_kind === 'pre_check') return (G.recordingIds || []).includes(s.pre_check_recording_id);
    return false;
  };

  let ROWS = G.rows.slice();
  let DUP_GROUPS = G.dupGroups.slice();
  let MISSING_CHANNELS = G.missingChannels.slice();
  let UNCARRIED = G.uncarriedCount || 0;
  let UNCARRIED_LIST = G.uncarried || [];
  // {channel id: its account, last sync, last listing and replacements} for each member its
  // account's last sync did not list (channel_successors.group_stranded_view).
  let STRANDED = G.stranded || {};
  let COUNTS = G.counts;
  let ROW_TOTAL = G.total;
  // One row of the list is a provider stream, not a member row (dev/changelog/1893): the
  // copies of one stream that are members sit behind one row. `OTHERS` is, per stream key,
  // its copies on the accounts that hold no row of it here, which the group falls back to
  // while it records the stream; `BRINGS` is whether this page folds them that way
  // (a stored group does). A game's page folds them too: one row per stream, the copy a
  // recording starts on leading, each other account's copy in its opened row (dev/changelog/2189).
  const FOLD = true;
  let OTHERS = G.others || {};
  let BRINGS = !!G.bringsCopies;
  // Everything section 16's banners are gated and counted on, decided server-side in
  // routes/channel_groups.py::_banner_facts and re-read on every refresh. Null on the
  // TV Guide's check, which has no memberships and therefore nothing to warn about.
  let WARN = G.warnings;

  const strategyValue = () => (WARN && WARN.strategy) || 'highest_score';

  // The status options a row can be filtered by. Order = display order. TESTING is
  // deliberately absent: it is transient, and a row under test is filtered by the status
  // it is being re-measured FROM (see filterStatus()).
  // `DISABLED` only exists on the TV Guide's check, whose membership is computed and whose
  // rows carry Channel.test_enabled instead of the two participation switches. On a
  // stored group nothing is "disabled" any more (DECIDED 3), so offering the option
  // would be a filter that can never match a row.
  const STATUS_FILTER = [
    ['PASS', 'Pass'], ['WARN', 'Warn'], ['FAIL', 'Fail'],
    ['WAITING', 'Untested'], ['CANCELLED', 'Cancelled'],
  ].concat(G.hasChannel ? [] : [['DISABLED', 'Disabled']]);

  let searchTerm = '';
  // The list draws one page of the channels that match. The size is one answer for every group
  // (a stored pref, so it follows the person across browsers); the page goes back to the first
  // whenever the filters, the search or the sort change what the list is.
  const PAGE_SIZES = G.pageSizes || [50, 100, 250, 500, 'all'];
  let pageSize = PAGE_SIZES.includes(G.pageSize) ? G.pageSize : 100;
  let page = 1;
  let pagedView = null;
  // A game's channels start in the order a recording takes them (#).
  // A group's list opens sorted by channel name: nothing a switch does may move a row, and a
  // score sort moved one every time Recording changed which copy a recording starts on.
  let sortKey = isGame ? 'order' : 'name';
  let sortDir = 1;
  const expanded = new Set();
  const selected = new Set();
  // The ticks come back after a Back from a channel's page (util.js::pickMemory,
  // dev/changelog/2198).
  const picks = pickMemory(`group:${isGame ? 'game' : 'group'}`);
  (picks.restore() || []).forEach(id => selected.add(Number(id)));

  let testerStatus = {};
  let pollTimer = null;
  let wasRunning = false;
  let otherTestSig = null;        // the test another run was on at the last poll
  let mineTestSig = null;         // a game's page: where its own run was at the last poll
  let reloading = false;
  let lastLogSeq = 0;             // highest server log `seq` already rendered

  const LOG_COLORS = { INFO: 'var(--text-muted)', SUCCESS: 'var(--ok)', WARN: 'var(--warn)', ERROR: 'var(--bad)' };

  // ── Small helpers ─────────────────────────────────────────────────────────

  const byId = (id) => document.getElementById(id);

  function rowScore(r) {
    if (r.health_score === null || r.health_score === undefined) return null;
    return Math.max(0, Math.min(100, Math.round(r.health_score + (r.manual_health_adjustment || 0))));
  }

  // The tester's tests in flight, one per account (channel_tester.get_status()'s `tests`).
  // A check on one account shows the first; every one of them marks its row as being tested.
  const firstTest = (s) => ((s && s.tests) || [])[0] || null;
  // Built once per status read, not once per row: a list can hold thousands of rows.
  // `streams` are the tests running on an account's row this page does not list: a check tests
  // a channel on any account that carries it (dev/changelog/2438), and the row listed here is
  // the same stream.
  let testingFor = [];
  let testingNow = { ids: new Set(), streams: new Set() };
  const testing = () => {
    const tests = testerStatus.tests || null;
    if (testingFor[0] !== tests || testingFor[1] !== ROWS) {
      testingFor = [tests, ROWS];
      testingNow = { ids: new Set((tests || []).map(t => t.channel_id)), streams: new Set() };
      if (tests && tests.length) {
        const here = new Set(ROWS.map(r => r.channel_id));
        tests.forEach(t => { if (t.stream != null && !here.has(t.channel_id)) testingNow.streams.add(t.stream); });
      }
    }
    return testingNow;
  };
  const isTesting = (r) => testing().ids.has(r.channel_id) || (r.stream != null && testing().streams.has(r.stream));
  // Changes whenever a test starts or ends: each test's channel and its start time.
  const testsSig = (s) => (s.tests || []).map(t => `${t.channel_id}@${t.started_at}`).join(',');

  // A row under test right now outranks its stored result: showing the previous
  // outcome while it is being re-measured is a lie about the current state. Whatever run
  // is testing it - this check, another one or a game's check - since the row shows the
  // channel's latest result from any of them (dev/changelog/1887).
  function rowStatus(r) {
    if (testerStatus.is_running && isTesting(r)) return 'TESTING';
    return filterStatus(r);
  }

  // What the Status filter matches on: the same thing minus the transient TESTING
  // overlay, so a filtered list does not blink a row out for the few seconds a test sits
  // on it - and so the per-value counts in the filter popover stay honest, which they
  // could not be if a row under test matched every status at once.
  function filterStatus(r) {
    if (r.disabled) return 'DISABLED';
    if (!r.last_test) return 'WAITING';
    return testStatusLabel(r.last_test);
  }

  // Anything the drawer can actually show opens it. `audio_codec` is in this list because
  // a test that probed audio but no video profile still has five audio facts to show, and
  // leaving it out sealed them behind a caret that never rendered - recorded, serialized to
  // this page, and unreachable (dev/changelog/769). Whatever is added to the drawer belongs
  // here in the same edit, or it ships invisible.
  function canExpand(r) {
    const t = r.last_test;
    return !!(t && (t.video_codec || t.audio_codec || t.screenshot_filename || t.error_detail));
  }

  function showActionError(msg) {
    const el = byId('gd-action-error');
    if (!el) return;
    el.textContent = msg;
    el.style.display = msg ? '' : 'none';
  }

  function postAndReload(url, method = 'POST', body = null) {
    showActionError('');
    return jsonFetch(url, body ? { method, body: JSON.stringify(body) } : { method })
      .then(() => { reloading = true; location.reload(); })
      .catch(e => showActionError(e.message || 'Request failed.'));
  }

  // A run request (Test now, Resume, Test selected, a game's Test selected): `onStarted(res)`
  // once it started (a reload when not given), or, with the tester busy, the offer to wait in
  // line (util.js offerCheckWait, dev/changelog/1900), after which the page reloads to show the
  // waiting run. Rejects with any other error for the caller to show.
  function runOrWait(url, body = null, onStarted = null) {
    const send = (b) => jsonFetch(url, b ? { method: 'POST', body: JSON.stringify(b) } : { method: 'POST' });
    const reload = (msg) => { if (msg) showToastAfterLoad(msg); reloading = true; location.reload(); };
    const started = (res) => (onStarted ? onStarted(res) : reload());
    return send(body).then(started).catch((e) => {
      if (offerCheckWait(e, () => send({ ...(body || {}), wait: true }),
        (res) => (res.waiting ? reload(res.message) : started(res)))) return;
      throw e;
    });
  }

  function runAndReload(url, body = null) {
    showActionError('');
    return runOrWait(url, body).catch(e => showActionError(e.message || 'Request failed.'));
  }

  // Inline modal (not window.prompt()) so a rejected rename - duplicate name, empty,
  // too long - shows its error next to the still-typed name instead of losing the
  // input the instant the user clicks OK. Matches the "New group" create modal's
  // safety net (static/js/groups.js): the button never auto-closes on the async
  // request path, only on success.
  function openRenameModal() {
    const body = document.createElement('div');
    body.innerHTML = `
      <div id="gd-rename-error" style="display:none; color:var(--bad); margin-bottom:0.75rem; font-size:0.875rem;"></div>
      <div class="form-group">
        <label style="font-size:12px; margin-bottom:2px; display:block;">Merged channel name</label>
        <input type="text" id="gd-rename-input" class="form-control" value="${escHtml(G.groupName)}" maxlength="255">
      </div>`;
    const errEl = body.querySelector('#gd-rename-error');
    const input = body.querySelector('#gd-rename-input');
    const showErr = (msg) => { errEl.textContent = msg; errEl.style.display = ''; };

    const submit = (close) => {
      const name = input.value.trim();
      if (!name) { showErr('Merged channel name is required.'); return false; }
      if (name.length > 255) { showErr('Merged channel name must be 255 characters or fewer.'); return false; }
      if (name === G.groupName) { close(); return false; }
      errEl.style.display = 'none';
      jsonFetch(api('rename'), { method: 'POST', body: JSON.stringify({ name }) })
        .then(() => { reloading = true; location.reload(); })
        .catch(e => showErr(e.message || 'Rename failed.'));
      return false;
    };

    const modal = buildModal({
      title: 'Rename merged channel',
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (close) => close() },
        { label: 'Rename', class: 'btn btn-primary', onClick: submit },
      ],
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); submit(modal.closeModal); }
    });
    input.focus();
    input.select();
  }

  // ── Section layout (order + hidden), persisted server-side ────────────────
  // Stored separately per page state: the TV Guide's own check has no settings of its own to
  // order, so a shared layout would advertise sections that cannot appear. A key saved
  // before a section was removed is dropped by initSectionLayout, never rendered.

  // The cards of the Channels tab (a game's page: its last check and its channels).
  const SEC_NAMES = { stats: 'Big numbers', channels: 'Channels', check: 'Health check',
                      format: 'Format', summary: 'Last check' };
  // Arranged in place, a desktop and a phone each keeping their own (design/standard.md 4.4).
  const sectionLayout = initSectionLayout({
    config: G,
    saveUrl: `/api/user-prefs/group_detail_sections_${G.secKey}`,
    names: SEC_NAMES,
    perDevice: true,
    barBefore: byId('gd-sections'),
  });

  // ── Column layout, persisted server-side (DESIGN.md 3.11) ─────────────────

  // `tested` (when the row's latest finished test was taken) is a game's page's column
  // (dev/changelog/1888); G.columns says which a page offers.
  const COL_LABEL = { rec: 'Recording', test: 'Health check', status: 'Status', score: 'Score', res: 'Format', fps: 'FPS', audio: 'Audio', framePct: 'Frames', bitrate: 'Bitrate', drops: 'Drops', shot: 'Screenshot', epg: 'EPG id', account: 'Account', tested: 'Last checked' };
  const COL_SORTABLE = { rec: true, test: true, status: true, score: true, res: true, fps: true, audio: true, framePct: true, bitrate: true, drops: true, shot: false, epg: true, account: true, tested: true };
  // Account is a column like any other here (dev/changelog/1064). It used to be the one
  // entry that drew inside the Channel cell as a bare dot, which made it the one entry with
  // no column position to drag - a grip that would not move. The phone card still draws it
  // on its line under the name, a field Fields offers like the others.
  // The two participation headers carry the tooltip that says what the switch under them
  // means - the labels are one word each and neither is self-explanatory.
  const COL_TIP = {
    rec: 'Recording.&#10;Eligible to be picked for a scheduled recording. ChannelBin chooses among ' +
      'the enabled channels by health score. Nothing automatic moves this switch in either ' +
      'direction - it is yours.',
    test: "Health check.&#10;Included when this merged channel's health check runs.",
    epg: 'EPG id.&#10;The XMLTV channel id this channel&#39;s listings are matched on. A merged channel fills ' +
      'one guide row per program from whichever channel wins, so channels carrying different ids ' +
      'paint that row from unrelated schedules.',
    account: 'Account.&#10;The provider account this feed comes from. Channels on different ' +
      'accounts fail over independently; channels on one account share its connection limit.',
    tested: 'Last checked.&#10;When the channel\'s latest finished test was taken, by this check or any other.',
  };
  const PART_COLS = { rec: 'recording_enabled', test: 'test_enabled' };

  // The Columns popover is the shared one (static/js/column-picker.js, design/standard.md 4.11),
  // kept per person under the page's own key. A column added after a person saved a layout
  // takes the page's default, never "on" (dev/docs/BUGS.md 2026-09-09).
  const colPicker = createColumnPicker({
    menuEl: byId('gd-col-menu'), columns: G.columns, labels: COL_LABEL, off: G.columnsOff,
    stored: G.columnPref, prefKey: `group_detail_columns_${G.colKey}`, onChange: () => renderList(),
  });
  // The one reader of the shared visibility set, asked by the table and by the phone's Fields
  // menu, so a field cannot be on in one and off in the other.
  const fieldOn = (k) => colPicker.isOn(k);
  const colOrder = () => colPicker.order();
  const toggleField = (k, on) => colPicker.set(k, on);

  // Structural columns are never in the picker - Channel is required the same way the
  // section picker never lists the page header.
  function columns() {
    const cols = [];
    // Selection exists for the bulk verbs: every group's check gives it Test selected, and
    // a stored group adds the two participation switches.
    cols.push({ k: 'select', label: '', sort: false });
    // A game's place in the order a recording takes its channels is structural, like the name.
    if (isGame) {
      cols.push({ k: 'order', label: '#', sort: true,
        tip: `Order.&#10;The order a recording of this ${ONE} starts on its channels and moves along them: ` +
          'by health score, an untested channel in the middle. A check walks them in this order.' });
    }
    cols.push({ k: 'lead', label: '', sort: false });
    cols.push({ k: 'name', label: 'Channel', sort: true });
    colOrder().filter(k => fieldOn(k))
      .forEach(k => cols.push({ k, label: COL_LABEL[k], sort: COL_SORTABLE[k], tip: COL_TIP[k] }));
    cols.push({ k: 'acts', label: '', sort: false });
    return cols;
  }

  // ── One row per provider stream (dev/changelog/1893) ──────────────────────
  // Every stream on the page, in the ranked order the server sends its rows. `lead` is the
  // row a recording of the stream starts on: its first row with Recording on, or its
  // first; it supplies the cells that may change in place (status, score, format, the
  // star, the Account pill). `named` is the row the channel takes its name from: the copy
  // that joined the group first. The default sort reads the name, so it must be one no
  // switch moves, and the lead is not: turning Recording off on one account makes
  // another the lead, and the copies of one stream are often named differently.
  const streamKeyOf = (r) => (FOLD && r.stream != null ? `s:${r.stream}` : `row:${r.channel_id}`);

  // Built once per set of rows: every reader asks through here, some of them per row.
  // ROWS and OTHERS are replaced whole on a refresh and never edited in place.
  let streamsFor = [];
  let streamsMemo = [];
  let streamByCid = new Map();
  function allStreams() {
    if (streamsFor[0] === ROWS && streamsFor[1] === OTHERS) return streamsMemo;
    const by = new Map();
    ROWS.forEach(r => {
      const k = streamKeyOf(r);
      if (!by.has(k)) by.set(k, []);
      by.get(k).push(r);
    });
    streamsMemo = Array.from(by.entries()).map(([key, rows]) => {
      // Never a row switched off here while another is not (the TV Guide check's
      // "Disable here"): the lead's facts are the row's.
      const lead = rows.find(r => r.recording_enabled) || rows.find(r => !r.disabled) || rows[0];
      // A game's page lists each stream's rows on other accounts too: the copies a recording
      // moves to when the account it starts on cannot carry it (dev/changelog/2189).
      const others = (FOLD && (G.hasChannel || isGame) && lead.stream != null && OTHERS[String(lead.stream)]) || [];
      const named = rows.reduce((a, b) => ((b.position ?? Infinity) < (a.position ?? Infinity) ? b : a));
      return { key, rows, lead, others, named };
    });
    streamByCid = new Map();
    streamsMemo.forEach(st => st.rows.forEach(r => streamByCid.set(r.channel_id, st)));
    streamsFor = [ROWS, OTHERS];
    return streamsMemo;
  }

  const streamOfRow = (cid) => { allStreams(); return streamByCid.get(cid); };
  // The rows of a channel a selection can hold: never one switched off here.
  const pickable = (st) => st.rows.filter(r => !r.disabled);
  // Is a check on any copy of the channel right now. A check tests one row of a stream,
  // picked at its turn, and it is not always the row the channel's facts are drawn from.
  const streamTesting = (st) => !!testerStatus.is_running &&
    st.rows.some(isTesting);
  // Every account's copy of the stream: the rows this group holds, then its auto backups.
  const linesOf = (st) => st.rows.concat(st.others);
  // An opened row lists them by account name, the group's own rows and its auto backups
  // together: an order no switch moves, where the order of use would reshuffle on a click.
  const linesSorted = (st) => linesOf(st).slice().sort((a, b) =>
    (a.account_name || '').toLowerCase().localeCompare((b.account_name || '').toLowerCase()) ||
    a.channel_name.toLowerCase().localeCompare(b.channel_name.toLowerCase()) || a.channel_id - b.channel_id);
  // How many of a channel's lines a switch is in effect on, and out of how many. Recording
  // is the channel's own switch, and while it is on each account that carries the channel
  // has a switch of its own: off keeps this group off that account for the channel.
  const partTotal = (st, which) => (which === 'rec' ? linesOf(st).length : st.rows.length);
  const partCount = (st, which) => {
    const on = st.rows.filter(r => r[PART_COLS[which]]).length;
    if (which !== 'rec' || on === 0) return on;
    return st.rows.filter(r => !r.account_off).length + st.others.filter(c => !c.off).length;
  };
  const accountsOf = (st) => {
    const by = new Map();
    st.rows.forEach(r => {
      if (!by.has(r.account_id)) by.set(r.account_id, []);
      by.get(r.account_id).push(r);
    });
    return Array.from(by.values());
  };
  // The accounts past the one the row names, and whether this group records through each.
  const otherAccounts = (st) => accountsOf(st)
    .filter(rows => rows[0].account_id !== st.lead.account_id)
    .map(rows => ({ name: rows[0].account_name, off: !rows.some(r => r.recording_enabled) }))
    .concat(st.others.map(c => ({ name: c.account_name, off: !!c.off, backup: !c.off })));
  // Rows of a stream past the first on one account: the same stream through the same
  // connection, which is the one kind of copy that is still only a duplicate.
  const repeatRows = (st) => accountsOf(st).reduce((out, rows) => out.concat(rows.slice(1)), []);
  // How many channels a set of member rows is.
  const channelsIn = (rows) => new Set(rows.map(streamKeyOf)).size;

  // ── Filters (DESIGN.md 3.11) ──────────────────────────────────────────────
  // One registry, three consumers: the + Filter popover and its chips (drawn by the
  // shared static/js/filter-bar.js), the phone's Filters sheet, and matches() itself.
  // Another dimension is an entry here and nothing else - never a second control on the
  // bar, and never a second predicate, which is how the guide's health and tag filters
  // each came to be missed by one of their two consumers in turn. Format, FPS and Tag
  // were added exactly that way and cost no edit outside this array (dev/changelog/768).
  //
  // Recording and Health check are two dimensions rather than one "Participation" so
  // they keep ANDing: "recording on AND not tested" is the setup 16.1 warns about, so it
  // has to be a question the list can answer directly.

  // The other accounts a row's channel is on (its auto backups and the accounts turned
  // off for it): a channel is on an account whichever of its rows the page draws.
  const otherLinesOf = (r) => (r.stream != null && (G.hasChannel || isGame) && OTHERS[String(r.stream)]) || [];
  const accountValues = () => {
    const seen = new Map();
    const note = (id, name) => {
      if (id != null && !seen.has(String(id))) seen.set(String(id), name || `Account ${id}`);
    };
    ROWS.forEach(r => {
      note(r.account_id, r.account_name);
      otherLinesOf(r).forEach(c => note(c.account_id, c.account_name));
    });
    return Array.from(seen.entries())
      .sort((a, b) => a[1].toLowerCase().localeCompare(b[1].toLowerCase()))
      .map(([v, label]) => ({ v, label }));
  };

  // The (resolution, rounded-fps) bucket one member's own last test measured, spelled the
  // way app/channel_groups.py::format_label spells it so a chip, the Format column and the
  // group's reference label all read as the same string. The rounding is not cosmetic and
  // is never skipped: on the raw float 59.94 and 60 are two buckets, so a group locked to
  // "1920x1080 @ 60" would have a filter value matching none of its own members.
  const rowFormatKey = (r) => {
    const t = r.last_test;
    if (!t || !t.resolution || !t.fps) return null;
    return `${t.resolution} @ ${Math.round(t.fps)}`;
  };
  const rowFps = (r) => (r.last_test && r.last_test.fps ? Math.round(r.last_test.fps) : null);
  // A member whose format is UNKNOWN is its own bucket rather than a row no value can
  // reach: on a page whose banners are about which formats these members span, "which of
  // these has never been measured" is one of the questions being asked. 'none' can never
  // collide with a real key - every one of those is "WxH @ N".
  const FMT_NONE = 'none';

  const formatValues = () => {
    const seen = new Set();
    let unmeasured = false;
    ROWS.forEach(r => {
      const k = rowFormatKey(r);
      if (k) seen.add(k); else unmeasured = true;
    });
    const height = (k) => parseInt(k.split('x')[1], 10) || 0;
    const fps = (k) => parseInt(k.split('@')[1], 10) || 0;
    const out = Array.from(seen)
      .sort((a, b) => (height(b) - height(a)) || (fps(b) - fps(a)) || a.localeCompare(b))
      .map(k => ({ v: k, label: k }));
    if (unmeasured) out.push({ v: FMT_NONE, label: 'Unmeasured' });
    return out;
  };

  const fpsValues = () => {
    const seen = new Set();
    ROWS.forEach(r => { const n = rowFps(r); if (n) seen.add(n); });
    return Array.from(seen).sort((a, b) => b - a).map(n => ({ v: String(n), label: `${n} fps` }));
  };

  // Tag names are user text, so the key is lowercased at BOTH ends - build here, lookup in
  // match() - rather than compared as typed with a fallback, which permanently shadows every
  // case-variant (CLAUDE.md, keyed lookups). The label keeps the tag's own spelling.
  const tagValues = () => {
    const seen = new Map();
    ROWS.forEach(r => (r.tags || []).forEach(t => {
      if (t && t.name && !seen.has(t.name.toLowerCase())) seen.set(t.name.toLowerCase(), t.name);
    }));
    return Array.from(seen.entries())
      .sort((a, b) => a[0].localeCompare(b[0]))
      .map(([v, label]) => ({ v, label }));
  };

  // The three audio dimensions read the SEPARATE fields, never `audio_summary`. That string
  // is codec, channel count and sample rate glued together for display, so filtering on it
  // produces one bucket per unique combination and answers no question anybody has.
  //
  // ffprobe's codec and language strings vary in case and spelling across providers, so the
  // key is lowercased at BOTH ends - build here, lookup in match() - never compared as typed
  // with a fallback, which permanently shadows every case-variant (CLAUDE.md, keyed lookups).
  // The label keeps a codec's conventional upper-case spelling.
  const audioCodecValues = () => {
    const seen = new Set();
    ROWS.forEach(r => { const c = r.last_test && r.last_test.audio_codec; if (c) seen.add(c.toLowerCase()); });
    return Array.from(seen).sort().map(v => ({ v, label: v.toUpperCase() }));
  };

  const audioLangValues = () => {
    const seen = new Set();
    ROWS.forEach(r => { const l = r.last_test && r.last_test.audio_language; if (l) seen.add(l.toLowerCase()); });
    return Array.from(seen).sort().map(v => ({ v, label: v }));
  };

  // Mono/Stereo/5.1 rather than the raw integer: nobody picks a feed by "6", and the layout
  // names are what a provider's own listing uses. An unnamed count still gets a row rather
  // than being dropped - "7ch" is rare, not impossible, and a value that exists must be
  // reachable.
  const CH_LAYOUT = { 1: 'Mono', 2: 'Stereo', 6: '5.1', 8: '7.1' };
  const audioChValues = () => {
    const seen = new Set();
    ROWS.forEach(r => { const n = r.last_test && r.last_test.audio_channels; if (n) seen.add(n); });
    return Array.from(seen).sort((a, b) => a - b)
      .map(n => ({ v: String(n), label: CH_LAYOUT[n] || `${n}ch` }));
  };

  // A dimension is worth a menu row when choosing one of its values would EXCLUDE at least
  // one member. "More than one value" is not that test for anything a health check measures:
  // a member that was never tested carries no value at all, so on a group whose 17 measured
  // members are all AAC and whose other 7 have never run, picking AAC still narrows 24 rows
  // to 17. Format escapes this only because it carries an explicit "Unmeasured" bucket that
  // counts toward its own length - the test-derived dimensions below have none by design
  // (an untested member matching no audio value is correct), so they ask this instead.
  // Account is not routed through it: every row has one whether or not it was ever tested,
  // so nothing is missing and > 1 already says the same thing (dev/changelog/770).
  // The EPG dimension's values. Unlike a format key, an EPG id is provider-supplied text
  // that could be anything - `none` included - so a bare sentinel for the missing bucket
  // would be a key collision waiting on one badly-named channel. Real ids therefore carry
  // an `id:` prefix and the sentinel stands alone, which also survives the round trip
  // through the `data-fval` attribute the filter bar reads values back from.
  const EPG_NONE = 'none';
  const epgKey = (id) => `id:${id}`;
  const epgValues = () => {
    const seen = new Map();
    let missing = false;
    ROWS.forEach(r => {
      if (r.epg_channel_id) seen.set(r.epg_channel_id, true);
      else missing = true;
    });
    const out = Array.from(seen.keys())
      .sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()))
      .map(id => ({ v: epgKey(id), label: id }));
    // Its own bucket rather than nothing, for the same reason Format carries "Unmeasured":
    // a member with no id would otherwise be a row no value can select, on the one page
    // whose banner is about which ids these members carry. And it is not a mismatch -
    // unknown is not proven-different (DESIGN-channel-groups-model.md 8).
    if (missing) out.push({ v: EPG_NONE, label: 'No EPG id' });
    return out;
  };

  const partitions = (values, has) => {
    const n = values().length;
    return n > 1 || (n === 1 && ROWS.some(r => !has(r)));
  };

  // Every value label follows the chip's "<Field> is" / "is not" as a sentence
  // (dev/changelog/1207); the stored `v` never changes, only the words do.
  const FILTER_DIMS = [
    { k: 'rec',
      label: 'Recording',
      values: [{ v: 'on', label: 'Eligible' }, { v: 'off', label: 'Ineligible' }],
      match: (r, v) => !!r.recording_enabled === (v === 'on'),
      available: () => G.hasChannel },
    { k: 'test',
      label: 'Health check',
      values: [{ v: 'on', label: 'Monitored' }, { v: 'off', label: 'Unmonitored' }],
      match: (r, v) => !!r.test_enabled === (v === 'on'),
      available: () => G.hasChannel },
    { k: 'status',
      label: 'Status',
      values: STATUS_FILTER.map(([v, label]) => ({ v, label })),
      // The channel's own status, the one its line and the Work and Failed numbers read,
      // never that of a copy on another account (dev/changelog/2281).
      match: (r, v) => filterStatus(streamOfRow(r.channel_id).lead) === v,
      available: () => true },
    // Format and FPS are two dimensions for the same reason Recording and Health check
    // are: one combined bucket cannot answer "every 60fps member, whatever its
    // resolution", which is a real question on a group that spans three formats.
    { k: 'fmt',
      label: 'Format',
      values: formatValues,
      match: (r, v) => (rowFormatKey(r) || FMT_NONE) === v,
      // A single bucket means every member already shares it, so the filter could only
      // ever select all of them - the same "not a question worth a menu row" gate the
      // account dimension uses. Tag is not gated that way below because tags do not
      // partition the list: one tag still splits it into carriers and non-carriers.
      available: () => formatValues().length > 1 },
    { k: 'fps',
      label: 'FPS',
      values: fpsValues,
      match: (r, v) => { const n = rowFps(r); return n !== null && String(n) === v; },
      available: () => partitions(fpsValues, r => rowFps(r) !== null) },
    // A member with no test carries no audio and therefore matches no audio value. That is
    // right and needs no "Unmeasured" bucket the way Format has one: this is a filter the
    // user drives, not the format lock, so the "an untested member is never filtered out"
    // rule does not reach it (DESIGN-channel-groups-model.md 5).
    { k: 'audio',
      label: 'Audio codec',
      values: audioCodecValues,
      match: (r, v) => {
        const c = r.last_test && r.last_test.audio_codec;
        return !!c && c.toLowerCase() === v;
      },
      available: () => partitions(audioCodecValues, r => !!(r.last_test && r.last_test.audio_codec)) },
    { k: 'alang',
      label: 'Language',
      values: audioLangValues,
      match: (r, v) => {
        const l = r.last_test && r.last_test.audio_language;
        return !!l && l.toLowerCase() === v;
      },
      available: () => partitions(audioLangValues, r => !!(r.last_test && r.last_test.audio_language)) },
    { k: 'ach',
      label: 'Audio channels',
      values: audioChValues,
      match: (r, v) => {
        const n = r.last_test && r.last_test.audio_channels;
        return !!n && String(n) === v;
      },
      available: () => partitions(audioChValues, r => !!(r.last_test && r.last_test.audio_channels)) },
    { k: 'account',
      label: 'Account',
      values: accountValues,
      match: (r, v) => String(r.account_id) === v ||
        otherLinesOf(r).some(c => String(c.account_id) === v),
      // One account across every member is not a question worth a menu row.
      available: () => accountValues().length > 1 },
    // The dimension the EPG mismatch banner points at. Gated the same way Format is - one
    // bucket means every member already shares an id (or the lack of one), so the filter
    // could only ever select all of them, and the banner that would send you here does not
    // fire in that state either.
    { k: 'epg',
      label: 'EPG id',
      values: epgValues,
      match: (r, v) => (v === EPG_NONE ? !r.epg_channel_id : epgKey(r.epg_channel_id) === v),
      available: () => epgValues().length > 1 },
    { k: 'tag',
      label: 'Tag',
      values: tagValues,
      match: (r, v) => (r.tags || []).some(t => t && t.name && t.name.toLowerCase() === v),
      available: () => tagValues().length > 0 },
    // A question about the row's stream: on more than one account, or held twice on one,
    // which is what the duplicates banner's Show points at.
    { k: 'dup',
      label: 'Copies',
      values: [{ v: 'accounts', label: 'On several accounts' }, { v: 'repeat', label: 'Twice on one account (DUP)' }],
      match: (r, v) => {
        const st = streamOfRow(r.channel_id);
        if (!st) return false;
        return v === 'repeat' ? repeatRows(st).length > 0 : accountsOf(st).length + st.others.length > 1;
      },
      available: () => allStreams().some(st => linesOf(st).length > 1) },
    { k: 'age',
      label: 'Test age',
      values: [{ v: 'stale24', label: 'Over 24h' }, { v: 'never', label: 'Untested' }],
      // Never-tested is stale by any reading, so it matches both - a member with no test
      // at all is exactly what "not tested in 24h" is being asked about.
      match: (r, v) => {
        const at = r.last_test && r.last_test.tested_at;
        if (v === 'never') return !at;
        return !at || (Date.now() - new Date(at + 'Z').getTime()) > 86400000;
      },
      available: () => true },
  ];

  const filterBar = createFilterBar({
    chipsEl: byId('gd-filter-chips'),
    menuEl: byId('gd-filter-menu'),
    dims: FILTER_DIMS,
    rows: () => ROWS,
    // A value is on a channel when any of the channel's rows carries it.
    tally: (pred) => allStreams().filter(st => st.rows.some(pred)).length,
    note: 'Choices inside one filter are an "or"; different filters are an "and".',
    onChange: () => renderList(),
    // Saved filters, as on Recordings (dev/changelog/2199); a game's page has none.
    saved: byId('gd-saved-chip') ? {
      chipEl: byId('gd-saved-chip'),
      menuEl: byId('gd-saved-menu'),
      list: (readBootJson('gd-saved-filters') || {}).list,
      prefUrl: `/api/user-prefs/${(readBootJson('gd-saved-filters') || {}).key}`,
    } : null,
  });

  // ── Table ─────────────────────────────────────────────────────────────────

  function sortValue(r, k) {
    switch (k) {
      case 'name': return r.channel_name.toLowerCase();
      case 'order': return r.order || 0;
      case 'tested': return r.last_test && r.last_test.tested_at ? new Date(r.last_test.tested_at + 'Z').getTime() : -1;
      case 'rec': return r.recording_enabled ? 1 : 0;
      case 'test': return r.test_enabled ? 1 : 0;
      case 'status': return ({ FAIL: 6, WARN: 5, PASS: 4, TESTING: 3, WAITING: 2, CANCELLED: 1, DISABLED: 0 })[rowStatus(r)] || 0;
      case 'score': { const s = rowScore(r); return s === null ? -1 : s; }
      case 'res': return r.last_test && r.last_test.resolution
        ? (parseInt(r.last_test.resolution.split('x')[1], 10) || -1) : -1;
      case 'fps': return r.last_test && r.last_test.fps ? r.last_test.fps : -1;
      // Codec first, then channel count, so the stereo and 5.1 feeds of one codec land
      // together instead of interleaving with another codec's. The empty string is the
      // untested sentinel: a column's first click sorts descending, which puts it at the
      // bottom exactly as the numeric columns' -1 does.
      case 'audio': {
        const t2 = r.last_test;
        if (!t2 || !t2.audio_codec) return '';
        return `${t2.audio_codec.toLowerCase()} ${String(t2.audio_channels || 0).padStart(2, '0')}`;
      }
      case 'framePct': return r.last_test && r.last_test.frame_pct !== null && r.last_test.frame_pct !== undefined
        ? r.last_test.frame_pct : -1;
      case 'bitrate': return r.last_test && r.last_test.bitrate_kbps ? r.last_test.bitrate_kbps : -1;
      case 'drops': return r.last_test && r.last_test.drop_count !== null && r.last_test.drop_count !== undefined
        ? r.last_test.drop_count : -1;
      // Lowercased so case-variant ids sort together - the same normalization
      // `sync.epg_case_sensitive_matching` off makes when it decides two ids are one
      // channel. The empty string is the no-id sentinel, matching the untested columns'
      // -1: a first click sorts descending and puts it at the bottom.
      case 'epg': return (r.epg_channel_id || '').toLowerCase();
      // Sorted on the name rather than the id, because the name is what the cell shows and
      // the id's order is an import artifact nobody can see.
      case 'account': return (r.account_name || '').toLowerCase();
      default: return -1;
    }
  }

  // Every filter dimension reaches this one predicate, through the one registry above.
  // Adding another means an entry in FILTER_DIMS, not a second consumer here that can
  // shadow rows the first one showed.
  function matches(r) {
    const term = searchTerm.trim();
    if (term && !globMatch(r.channel_name, term)) return false;
    return filterBar.matches(r);
  }

  // A stream is on the list when any of its rows matches: "Account is Family" has to find
  // the channel whose Family copy sits behind another account's row.
  // "Account is not Family" is the other way round: it drops a channel that is on Family
  // at all, where a row-by-row reading would keep it for its copy on another account.
  function visibleStreams() {
    const negated = filterBar.entries().filter(e => e[2] === 'not')
      .map(([k, v]) => ({ dim: FILTER_DIMS.find(d => d.k === k), v })).filter(n => n.dim);
    const list = allStreams().filter(st => st.rows.some(matches) &&
      !negated.some(n => st.rows.some(r => n.dim.match(r, n.v))));
    const val = (st) => {
      if (FOLD && sortKey === 'name') return st.named.channel_name.toLowerCase();
      if (FOLD && PART_COLS[sortKey]) return partCount(st, sortKey) / partTotal(st, sortKey);
      return sortValue(st.lead, sortKey);
    };
    list.sort((a, b) => {
      const av = val(a), bv = val(b);
      let r = typeof av === 'string' ? av.localeCompare(bv) : av - bv;
      r *= sortDir;
      if (r === 0) r = a.named.channel_name.toLowerCase().localeCompare(b.named.channel_name.toLowerCase());
      // Two channels can share a name; the tie is broken on something as fixed as the name.
      if (r === 0) r = a.named.channel_id - b.named.channel_id;
      return r;
    });
    return list;
  }

  // Every member row of the streams on the list: what the bulk verbs and Select all act on.
  function visibleRows() {
    return visibleStreams().reduce((out, st) => out.concat(st.rows), []);
  }

  // The drawer is opened per stream, and a stream is found by any of its rows, so a switch
  // that changes which row leads does not close it.
  function settleExpanded(list) {
    list.forEach(st => {
      if (!st.rows.some(r => expanded.has(r.channel_id))) return;
      st.rows.forEach(r => expanded.delete(r.channel_id));
      expanded.add(st.lead.channel_id);
    });
  }

  // The line under a row's status when its answer is another account's copy of the same
  // stream (a check tests each provider stream once), or when the copy that was tested
  // failed for a reason that is not this row's. The reason is in the tooltip.
  // `card`: the phone card draws it among its notes, as a wrapping line of its own - beside
  // the status badge it took the name's width and wrapped the name a letter a line.
  function coveredNote(r, card) {
    const c = r.covered;
    if (!c) return '';
    const open = card ? '<span class="gd-note tip-plain"' : '<div class="gd-sub tip-plain"';
    const close = card ? '</span>' : '</div>';
    // In the table the pill takes a line of its own, so the Status column grows by the
    // account's name and not by the words in front of it as well.
    const sep = card ? ' ' : '<br>';
    const where = `"${c.channel_name}"${c.account_name ? ` on account "${c.account_name}"` : ''}`;
    const pill = c.account_name ? accountPill({ name: c.account_name, color: c.account_color }) : '';
    if (c.kind === 'covered') {
      return `${open} data-tip="Same stream, tested once.&#10;${escHtml(
        `This is the same provider stream as ${where}, which is the copy the health check tested. ` +
        'What a test learns about the stream is the same on every account that carries it, so this row shows that result.')}">Tested on${sep}${pill}${close}`;
    }
    if (c.kind === 'not_shared') {
      return `${open} data-tip="Tested on another account, not counted here.&#10;${escHtml(
        `The health check tested this stream on ${where} and it failed for a reason about that account, ` +
        'or one not yet known to be the stream\'s. Nothing since has answered for the stream itself, so that result stays on that copy.')}">Only tried on${sep}${pill}${close}`;
    }
    return '';
  }

  // Where the row's test came from, when it is not this check's: a row showing another
  // check's result must never read the same as one showing this check's
  // (dev/changelog/1887). `test_source` is app/test_sources.py's, in words.
  function testSourceNote(r, card) {
    const s = r.test_source;
    if (!s) return '';
    const when = s.tested_at ? ` on ${s.tested_at}` : '';
    const tip = `Not this check's result.&#10;${escHtml(
      `This channel's latest finished test came from ${s.who}${when}. This check has no finished test of it ` +
      'newer than that one, so the row shows that result. A test result belongs to the channel, whichever check ran it.')}`;
    // Linked to the page the rest of that check is on.
    const label = s.url ? `<a href="${escHtml(s.url)}">${escHtml(s.label)}</a>` : escHtml(s.label);
    return card
      ? `<span class="gd-note tip-plain" data-tip="${tip}">${label}</span>`
      : `<div class="gd-sub tip-plain" data-tip="${tip}">${label}</div>`;
  }

  function statusBadge(r) {
    return statusBadgeOwn(r) + (rowStatus(r) === 'TESTING' ? '' : testSourceNote(r) + coveredNote(r));
  }

  function statusBadgeOwn(r) {
    const st = rowStatus(r);
    const t = r.last_test;
    if (st === 'DISABLED') {
      return `<span class="badge b-abort tip-plain" data-tip="Disabled.&#10;${escHtml(r.disabled_tip || 'Excluded here. Still usable everywhere else.')}">${icon('failed')} Disabled</span>` +
        (t ? `<div class="gd-sub">Last: ${testStatusWord(t)}</div>` : '');
    }
    // b-running: a channel simply being tested is not an alarm (dev/changelog/816).
    if (st === 'TESTING') return '<span class="badge b-running"><span class="pulse"></span>Testing</span>';
    if (st === 'WAITING') return '<span class="badge b-abort tip-plain" data-tip="Untested.&#10;No health check has reached this channel yet, so nothing is known about it. It is not assumed good.">Untested</span>';
    if (st === 'PASS') return '<span class="badge b-done tip-plain" data-tip="Pass.&#10;The last health check connected and it played cleanly for the whole test.">Pass</span>' +
      (t && t.connect_attempts > 1 ? `<div class="gd-sub">${t.connect_attempts} tries</div>` : '');
    if (st === 'WARN') return `<span class="badge b-warn tip-plain" data-tip="Warn.&#10;${escHtml((t && t.error_detail) || 'It played, but not cleanly - a slow connect, a stall, or a low bitrate. The first thing failover should skip.')}">Warn</span>`;
    if (st === 'CANCELLED') return `<span class="badge b-abort tip-plain" data-tip="Cancelled.&#10;${escHtml((t && t.error_detail) || 'The test was aborted before it finished, so it says nothing about this feed.')}">Cancelled</span>`;
    return `<span class="badge b-fail tip-plain" data-tip="Fail.&#10;${escHtml((t && t.error_detail) || 'The last health check could not play this feed at all.')}">Fail</span>`;
  }

  function scoreCell(r) {
    const s = rowScore(r);
    if (s === null) return '<span class="text-muted tip-plain" data-tip="No score.&#10;A score needs at least one completed test or recording on this feed.">&mdash;</span>';
    const n = r.health_score_sample_count || 0;
    const cls = healthBandCss(s);
    return `<span class="num hb-text ${cls} tip-plain" data-tip="Health score ${s}.&#10;Lifetime 0-100 from this feed's own history: connect time, stalls, and whether it held its declared format. Built from ${counted(n, 'observation')}.">${icon('health-score')}${s}</span>`;
  }

  function bitrateCell(t) {
    if (!t || t.bitrate_kbps === null || t.bitrate_kbps === undefined) return '<span class="text-muted">&mdash;</span>';
    const str = fmtBitrate(t.bitrate_kbps);
    const w = parseInt(((t.resolution || '').split('x')[0]) || '0', 10);
    const threshold = w >= 1920 ? 1000 : (w >= 1280 ? 600 : 300);
    if (t.bitrate_kbps >= threshold) return str;
    return `<span class="val-warn tip-plain" data-tip="Low bitrate.&#10;Low for ${escHtml(t.resolution || 'this resolution')} - the picture may look soft or blocky in motion.">${str}</span>`;
  }

  function shotCell(t) {
    if (!t || !t.screenshot_filename) {
      return '<span class="gd-shot-none tip-plain" data-tip="No screenshot.&#10;None was captured for this test.">No shot</span>';
    }
    if (t.screenshot_pruned) {
      return '<span class="gd-shot-none tip-plain" data-tip="Pruned.&#10;The screenshot was deleted by the retention policy. Change how many are kept in Settings &rsaquo; Health checks.">Pruned</span>';
    }
    const src = `/channel-tests/screenshots/${encodeURIComponent(t.screenshot_filename)}`;
    return `<img src="${escHtml(src)}" class="gd-shot" loading="lazy" alt="Screenshot"
              data-shot="${escHtml(src)}" onerror="this.outerHTML='<span class=&quot;gd-shot-none&quot;>Missing</span>'">`;
  }

  // A channel's logo on its light tile (design/standard.md 4.22), its initials when it has none.
  function logoHtml(r) {
    const init = (r.channel_name.replace(/[^A-Za-z0-9 ]/g, '').split(/\s+/).filter(Boolean)
      .slice(0, 2).map(w => w[0]).join('') || '?').toUpperCase();
    return logoTile(r.logo_url, init);
  }

  // The format of one member's own last test, for the mismatch pill's copy.
  //
  // `format_source` is set only when the check this table is scoped to and the member's
  // newest check disagree about the format. The verdict was decided on the newer one, so
  // that is the format the pill must name - reading the rendered test instead produced
  // "this member is 1920x1080 @ 60 and the group is pinned by hand to 1920x1080 @ 60"
  // (dev/docs/BUGS.md 2026-09-14).
  function memberFormatLabel(r) {
    const src = r.format_source;
    if (src) return src.label || src.measured || 'an unmeasured format';
    const t = r.last_test;
    if (!t || !t.resolution) return 'an unmeasured format';
    return t.fps ? `${t.resolution} @ ${Math.round(t.fps)}` : t.resolution;
  }

  // Where that other measurement came from, as one sentence to append to a row's format
  // copy. Names the check and the date, because "a different check said otherwise" that
  // does not say which check is not something anyone can go and look at.
  function formatSourceNote(r) {
    const src = r.format_source;
    if (!src) return '';
    const when = src.tested_at ? ` on ${src.tested_at}` : '';
    return ` This channel's newest test is from ${src.who}${when}, which measured`
      + ` ${src.measured} (${src.status}) but did not finish; the table is showing its latest finished test instead.`;
  }

  // A member proven to differ from the format a recording would open at if one started
  // right now, in a group whose format is FLOATING - no lock, so nothing is filtered and
  // 16.1's amber pill would be a lie ("It will not be used until it matches" promises an
  // enforcement that is not happening). What is true instead is 5.1's pin: a run starts on
  // the highest-ranked member and keeps that format, so a member reporting another one
  // cannot be failed over to for the rest of that run. The dimming is the same because the
  // meaning is the same - this member would not be used - and only the loudness differs.
  //
  // Three conditions carry the honesty:
  // - `best_format_known`: with no measured format for the member a run would START on,
  //   there is nothing for the pin to be, so nothing is proven about anybody.
  // - `!r.format_blocked` and `!format_override`: a lock in force owns this row's pill,
  //   and a lock that filtered everyone (15.2) is bypassed, so it excludes nobody.
  // - `r.mismatch` is never true for an untested member: unknown is not proven-different
  //   (5.1), and such a member stays eligible for failover, so it is never dimmed.
  function floatingMismatch(r) {
    return !!(WARN && WARN.is_source && WARN.best_format_known && G.hasChannel &&
      r.recording_enabled && r.mismatch && !r.format_blocked && !WARN.format_override);
  }

  // Everything questionable about ONE member's setup, as pills (16.1).
  //
  // Nothing here disables a control. Both switches are the user's and nothing automatic
  // moves either one, so these pills carry the entire explanation of why a member that is
  // switched on is not being used - an enabled control that currently does nothing is a
  // hair from a dead knob, and the pill plus its tooltip is what keeps it honest.
  //
  // A member with Recording OFF carries no pill at all: the switch one column over says
  // exactly that, and no format warning applies to a member that is not going to record.
  function rowWarnings(r) {
    const out = [];
    // What a provider's lineups say of the channel. Said whatever the switches are: a
    // channel no subscription lists is kept in the group and cannot be used by anything.
    if (r.not_carried) {
      out.push({ cls: 'b-warn', pill: 'Not on your accounts',
        title: 'Not on your accounts.',
        detail: 'None of your accounts lists this channel right now, so nothing opens ' +
          'it: this merged channel does not record from it, check it or play it. It stays in the merged channel ' +
          'and is used again by itself as soon as one of your accounts lists it.' });
    }
    if (r.not_in_lineup) {
      out.push({ note: true, pill: 'not in a lineup', title: 'Not in a lineup.',
        detail: 'None of its provider\'s lineups lists this stream. It plays and records like ' +
          'any other. It is left out of searches and pickers unless they show channels outside ' +
          'the lineups, and stays here because the merged channel uses it.' });
    }
    if (!G.hasChannel || !r.recording_enabled) return out;
    if (r.format_blocked && WARN && WARN.format_warns) {
      out.push({ cls: 'b-warn', pill: 'Format mismatch', title: 'Format mismatch.',
        detail: `Recording is on, but this channel is ${memberFormatLabel(r)} and the merged channel is ` +
          `pinned by hand to ${G.lockLabel || 'another format'}. It will not be used until it ` +
          'matches, or until you change the format strategy.' + formatSourceNote(r) });
    } else if (r.format_blocked) {
      // An automatic strategy's lock filters exactly as a pin does, so this member really is
      // skipped and the row still has to say why - but as a note, not a warning: the
      // strategy moving the group between formats is what it is for (dev/changelog/925).
      out.push({ note: true, pill: 'different format', title: 'Different format.',
        detail: `This channel is ${memberFormatLabel(r)} and the merged channel format is ` +
          `${G.lockLabel || 'another format'}, chosen by the format strategy. It is skipped ` +
          'when a recording picks a channel until it matches, or until the strategy moves the ' +
          'merged channel to its format.' + formatSourceNote(r) });
    } else if (floatingMismatch(r)) {
      // Quiet on purpose: nothing is wrong with this member being here, and it can become
      // the highest-ranked member itself - at which point the group format moves to ITS
      // format and the dimming inverts. A red pill would be crying wolf at a setup the
      // sweep case (7) calls the default shape of a new group.
      out.push({ note: true, pill: 'different format', title: 'Different format.',
        detail: `This channel is ${memberFormatLabel(r)} and the merged channel would record as ` +
          `${G.referenceLabel || 'another format'}, taken from its highest-ranked channel. ` +
          'Nothing is filtered - this channel can become the highest-ranked one itself - but a ' +
          'recording keeps the format it starts on, so a run beginning now would not fail ' +
          'over to it.' + formatSourceNote(r) });
    }
    // 4.3's two conditions, as two pills: they fail differently, and the second is the
    // more dangerous of the two because stale data is confidently wrong where missing
    // data is merely absent.
    if (!r.test_enabled) {
      const at = r.last_test && r.last_test.tested_at;
      if (!at) {
        out.push({ cls: 'b-warn', pill: 'Not monitored',
          title: 'Recording on, health check off - never tested.',
          detail: 'No health data. ChannelBin may select this channel for a scheduled recording ' +
            'without knowing its format, its quality, or whether it works at all. Strongly ' +
            'recommended: run a health check on it first.' });
      } else {
        const days = Math.max(0, Math.floor((Date.now() - new Date(at + 'Z').getTime()) / 86400000));
        out.push({ cls: 'b-warn', pill: 'Not monitored',
          title: 'Recording on, health check off - data is going stale.',
          detail: `Last checked ${days === 0 ? 'today' : counted(days, 'day') + ' ago'}. ChannelBin ` +
            'will rank this on data that may no longer be true - it may be selected for a ' +
            'scheduled recording when we no longer know its current format, its current quality, ' +
            'or whether it still works. Turn its health check back on and give this merged channel a ' +
            'health check schedule so it stays monitored.' });
      }
    }
    return out;
  }

  // One reader for "would a recording starting right now leave this member out", so the
  // desktop row and the phone card cannot dim different members. Both halves mean the same
  // thing and differ only in durability, which is what their pills say: the lock excludes a
  // member until the lock changes, the floating reference until the ranking moves.
  const rowDims = (r) => G.hasChannel && r.recording_enabled &&
    (r.format_blocked || floatingMismatch(r));

  // Every flag on one member, in one order, so the desktop name cell and the phone card
  // render the same set. A `note` entry is the quiet treatment (16.1's no-lock case) and a
  // badge is the loud one; nothing else separates them.
  function rowFlags(r) {
    return rowWarnings(r).map(w => w.note
      ? `<span class="gd-note tip-plain" data-tip="${escHtml(w.title)}&#10;${escHtml(w.detail)}">${escHtml(w.pill)}</span>`
      : `<span class="badge ${w.cls} gd-offpill tip-plain" data-tip="${escHtml(w.title)}&#10;${escHtml(w.detail)}">${escHtml(w.pill)}</span>`);
  }

  // "Not in last sync" and, when another channel carries the same stream, "Replacement
  // available" linking to the review filtered to this group (DESIGN-channel-successors.md
  // section 9). One builder for the desktop name cell and the phone card.
  const atIso = (iso) => new Date(iso + 'Z');
  // Mid-sentence, so "today", not "Today".
  const whenIso = (iso) => (iso
    ? `${tzDayLabel(atIso(iso)).replace(/^(Today|Tomorrow|Yesterday)$/, (w) => w.toLowerCase())} ` +
      `${fmtDateTz(atIso(iso), { hour: 'numeric', minute: '2-digit' })}`
    : 'at an unknown time');
  const dayIso = (iso) => (iso ? fmtDateTz(atIso(iso), { month: 'short', day: 'numeric' }) : 'never');

  function strandedBadges(r) {
    const s = STRANDED[String(r.channel_id)];
    if (!s) return [];
    const out = [`<span class="badge b-warn gd-offpill tip-plain" data-tip="Not in the last sync.&#10;` +
      `${escHtml(s.account)}'s last sync, ${escHtml(whenIso(s.account_synced))}, did not list this channel. ` +
      `It was last listed ${escHtml(dayIso(s.last_seen))}. It may still play, but nothing updates it.">Not in last sync</span>`];
    const ms = s.matches;
    if (ms.length) {
      const tip = ms.length === 1
        ? `${ms[0].name} on ${ms[0].account} carries the same stream. Replacements moves this channel onto it, in this place, with its switches.`
        : `${ms.length} channels carry the same stream. Replacements lets you pick one.`;
      out.push(`<a class="badge b-auto tip-plain" href="${escHtml(G.replacementsUrl)}" ` +
        `data-tip="Replacement available.&#10;${escHtml(tip)}">Replacement available</a>`);
    }
    return out;
  }

  // `stream` is the row's stream: the name and its link are the copy's that joined the
  // group first (`named`), everything else is the lead's, `r`.
  const bestStar = (r) => (G.hasChannel && r.is_best && r.recording_enabled
    ? ` <span class="gd-best tip-plain" data-tip="Best eligible channel.&#10;Highest health score among the channels switched on for recording, so a recording starts here and fails over downward.">${icon('best')}</span>` : '');
  const disabledBadge = (r) => (r.disabled && rowStatus(r) !== 'DISABLED'
    ? `<span class="badge b-fail tip-plain" data-tip="Disabled.&#10;${escHtml(r.disabled_tip || '')}">${icon('failed')} disabled</span>` : '');

  // What a channel's row is flagged for. A warning on ANY copy shows on the row: the row
  // draws its lead, and a copy behind it that the format lock skips, that its account's
  // last sync did not list or that is missing would otherwise be on no surface at all.
  // The opened row's line says which copy. A member can hold more than one - "recording
  // on, mismatched and unmonitored" is a setup the app deliberately allows - so they
  // render as pills side by side rather than one winning.
  function warningFlags(r, stream) {
    const rows = stream ? [r].concat(stream.rows.filter(x => x !== r)) : [r];
    const seen = new Set();
    const out = [];
    rows.forEach(x => rowFlags(x).concat(strandedBadges(x), [missingBadge(x)]).forEach(h => {
      if (!h || seen.has(h)) return;
      seen.add(h);
      out.push(h);
    }));
    return out;
  }

  function quietNotes(r) {
    const out = [];
    // "No schedule reaches this feed" is a different fact from "this group's Health check
    // switch is off", but they read as the same words - so the note is suppressed when a
    // 16.1 pill is already saying it louder and with the reason attached.
    const pillSaysUnmonitored = G.hasChannel && r.recording_enabled && !r.test_enabled;
    // Only on a row the "N channels not monitored" banner counts (`participating`): a row
    // this group neither records from nor checks loses nothing to format drift.
    if (G.hasChannel && r.participating && !r.monitored && !pillSaysUnmonitored) out.push(`<span class="gd-note tip-plain" data-tip="Not monitored.&#10;No recurring health check covers this feed, so format drift will not be caught automatically.">not monitored</span>`);
    // The honest third state (DECIDED 5): joining a group no longer hides a channel, so a
    // member may carry its own guide row alongside the group's and this says which do.
    if (r.in_guide) out.push(`<span class="gd-note tip-plain" data-tip="Its own guide row.&#10;This channel appears in the TV Guide on its own as well as through this merged channel. Joining one does not hide it.">also its own guide row</span>`);
    return out;
  }

  // The name opens the row (mockup 88): its Channel page button is the way to the channel's
  // own page, and the link keeps that address for a middle-click or a new tab.
  const nameLink = (r, named, dim) => `<a href="/channels/${named.channel_id}" class="gd-name-link row-name${dim ? ' dim' : ''}"` +
    ` data-expand="${r.channel_id}">${escHtml(named.channel_name)}</a>`;

  function nameCell(r, stream) {
    const dim = rowDims(r);
    if (isGame) return gameNameCell(r, stream);
    const named = stream ? stream.named : r;
    let h = `<div class="gd-namecell"><div class="gd-namewrap">${nameLink(r, named, dim)}`;
    h += bestStar(r);
    h += ` <span class="gd-flags">${[disabledBadge(r)].concat(warningFlags(r, stream), quietNotes(r)).join('')}</span>` +
      `${stream ? nameSubLine(stream) : ''}</div></div>`;
    return h;
  }

  // A channel this group holds twice on ONE account: the mark the channel search uses, as
  // plain warning text under the name.
  function dupNote(st) {
    const twice = accountsOf(st).filter(rows => rows.length > 1);
    if (!twice.length) return '';
    const n = Math.max(...twice.map(rows => rows.length));
    const where = G.hasChannel ? 'this merged channel' : 'this health check';
    const said = twice.map(rows => `${rows[0].account_name} has ${counted(rows.length, 'row')} of this channel in ${where}: ` +
      `${rows.map(r => `"${r.channel_name}"`).join(' and ')}.`).join(' ');
    return `<span class="gd-dup tip-plain" data-tip="Duplicate.&#10;${escHtml(
      `${said} A second row on the same account is the same stream through the same connection, so it adds no backup. Open the row to remove one.`)}">` +
      `DUP &times;${n}</span>`;  // icon-ok: a multiplication sign, not an icon
  }

  // One stream is often listed under different names on different accounts. The row carries
  // one of them, so the others are said under it: it is how a person recognizes the channel
  // they added.
  function otherNamesNote(st) {
    const seen = new Set([st.named.channel_name.toLowerCase()]);
    const others = [];
    st.rows.forEach(r => {
      const k = r.channel_name.toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      others.push(r);
    });
    if (!others.length) return '';
    const tip = others.map(r => `"${r.channel_name}" on ${r.account_name}`).join(', ');
    return `<span class="tip-plain" data-also data-tip="Other names.&#10;${escHtml(`This is one stream, whatever each account calls it. It is listed as ${tip}.`)}">` +
      `also listed as ${others.map(r => `&quot;${escHtml(r.channel_name)}&quot;`).join(', ')}</span>`;
  }

  // The line under a channel's name: DUP, and the other names its stream is listed under.
  function nameSubLine(st) {
    const bits = [dupNote(st), otherNamesNote(st)].filter(Boolean);
    return bits.length ? `<div class="gd-name-sub">${bits.join('<span class="gd-name-sep">&middot;</span>')}</div>` : '';
  }

  // A game's page: the star on the channel a recording would start on and the one its sports
  // channel would play if it started now (`best`, sports_view.channel_now()), and the category
  // (and a group it is in) on a line of its own under the name (mockup 77).
  function gameStar(r) {
    if (!r.best) return '';
    const what = { record: `a recording of it would start on this channel`,
      play: 'its sports channel on your IPTV output would play this channel',
      both: 'a recording of it would start on this channel, and its sports channel on your IPTV output would play it from here' }[r.best];
    if (!what) return '';
    return ` <span class="gd-best tip-plain" data-tip="${escHtml(`Would ${r.best === 'play' ? 'play' : 'record'} from here.`)}&#10;` +
      `${escHtml(`If this ${ONE} started now, ${what}. If this channel fails, it moves down the list from here.`)}">${icon('best')}</span>`;
  }

  function gameSubLine(r) {
    return [r.category_name, r.group ? `of the merged channel ${r.group.name}` : ''].filter(Boolean).join(' · ');
  }

  // A folded row stars the stream when any of its copies is where a recording starts or the play
  // plays (dev/changelog/2189); the drawer names the copy.
  function streamBest(st) {
    const marks = new Set(st.rows.map(x => x.best).filter(Boolean));
    if (marks.has('both') || (marks.has('record') && marks.has('play'))) return 'both';
    return marks.has('record') ? 'record' : (marks.has('play') ? 'play' : null);
  }

  function gameNameCell(r, st) {
    const sub = gameSubLine(r);
    const best = st ? streamBest(st) : r.best;
    const note = st ? (st.rows.find(x => x.best_note) || {}).best_note : r.best_note;
    return `<div class="gd-namecell"><div class="gd-namewrap">${nameLink(r, st ? st.named : r, false)}` +
      `${gameStar({ ...r, best })}` +
      `${sub ? `<div class="gd-sub">${escHtml(sub)}</div>` : ''}` +
      // Why the IPTV output plays this row and not the recording's, in words (dev/changelog/2186).
      `${note ? `<div class="gd-sub">${escHtml(note)}</div>` : ''}` +
      // How it got on the list and why in this place (dev/changelog/2187).
      `${r.why ? `<div class="gd-sub">${escHtml(r.why)}</div>` : ''}` +
      `<span class="gd-flags">${missingBadge(r)}</span></div>${st ? nameSubLine(st) : ''}</div>`;
  }

  // When the row's latest finished test was taken, whichever check took it.
  function testedCell(t) {
    if (!t || !t.tested_at) {
      return '<span class="text-muted tip-plain" data-tip="Never checked.&#10;No health check has finished a test of this channel.">Never</span>';
    }
    const d = new Date(t.tested_at + 'Z');
    return `<span class="tip-plain" data-tip="Last checked ${escHtml(t.started_et || '')}.">` +
      `${escHtml(tzDayLabel(d, { month: 'short', day: 'numeric' }))}, ${escHtml(fmtTimeTz(d))}</span>` +
      `<div class="gd-sub">${escHtml(fmtAgo(d))}</div>`;
  }

  // One participation switch. It is NEVER disabled: the format lock filters where members
  // are chosen and writes nothing, so a member the lock is currently skipping keeps a live
  // control and the pill beside its name explains why it is not being used.
  function partCell(r, which) {
    const on = which === 'rec' ? r.recording_enabled : r.test_enabled;
    const label = COL_LABEL[which];
    const tip = COL_TIP[which];
    return `<td class="gd-c-part"><span class="gd-part">` +
      `<label class="switch tip-plain" data-tip="${tip}">` +
      `<input type="checkbox" autocomplete="off" data-part="${which}" data-cid="${r.channel_id}"${on ? ' checked' : ''}` +
      ` aria-label="${escHtml(label)} for ${escHtml(r.channel_name)}">` +
      `<span class="knob"></span></label></span></td>`;
  }

  function cell(r, k) {
    const t = r.last_test;
    if (PART_COLS[k]) return partCell(r, k);
    switch (k) {
      case 'select':
        return `<td class="gd-c-select${r.disabled ? '' : ' pick-cell'}">${r.disabled ? '' :
          `<input type="checkbox" autocomplete="off" data-sel="${r.channel_id}"${selected.has(r.channel_id) ? ' checked' : ''} aria-label="Select ${escHtml(r.channel_name)}">`}</td>`;
      case 'lead': return leadCell(r, r, `data-sel="${r.channel_id}"`, selected.has(r.channel_id));
      case 'name': return `<td class="gd-c-name row-main pc-main">${nameCell(r)}${statLine(r)}</td>`;
      case 'order': return `<td class="num gd-c-order">${r.order || ''}</td>`;
      case 'tested': return `<td>${testedCell(t)}</td>`;
      case 'status': return `<td class="gd-c-status">${statusBadge(r)}</td>`;
      case 'score': return `<td>${scoreCell(r)}</td>`;
      case 'res': {
        if (!t || !t.resolution) return '<td class="num"><span class="text-muted">&mdash;</span></td>';
        // FPS is repeated here as a subtitle so Format reads at a glance without the
        // separate FPS column; sorting still keys off resolution alone.
        const sub = t.fps ? `<div class="gd-sub num">${t.fps.toFixed(1)} fps</div>` : '';
        // The cell keeps rendering the row's latest FINISHED test, and the Format filter
        // buckets on the same value, so the column and the filter cannot drift apart. What
        // it may not do is state the value flat while the row's format verdict was reached
        // on a newer, unfinished one: that is the contradiction the tooltip exists to name
        // (dev/docs/BUGS.md 2026-09-14, dev/changelog/1887).
        if (r.format_source) {
          return `<td class="num"><span class="val-warn tip-plain" data-tip="A newer check disagrees.` +
            `&#10;${escHtml(formatSourceNote(r).trim())}">${escHtml(t.resolution)}</span>${sub}</td>`;
        }
        return `<td class="num">${escHtml(t.resolution)}${sub}</td>`;
      }
      case 'fps': return `<td class="num">${t && t.fps ? t.fps.toFixed(1) : '<span class="text-muted">&mdash;</span>'}</td>`;
      case 'audio': {
        if (!t || !t.audio_codec) return '<td><span class="text-muted">&mdash;</span></td>';
        // Language rides as the subtitle rather than a fourth term on one line: it is the
        // one audio fact that differs between members of a group that otherwise match, so
        // it needs to be readable at a glance rather than buried at the end of a string.
        const sub = t.audio_language ? `<div class="gd-sub">${escHtml(t.audio_language)}</div>` : '';
        return `<td>${escHtml(t.audio_summary || t.audio_codec.toUpperCase())}${sub}</td>`;
      }
      case 'framePct': {
        if (!t || t.frame_pct === null || t.frame_pct === undefined) return '<td class="num text-muted">&mdash;</td>';
        const cls = t.frame_pct >= 95 ? 'val-good' : (t.frame_pct >= 80 ? 'val-warn' : 'val-bad');
        // Derived from the stored pair, never recomputed as fps x duration: the server
        // measures the expected count over the clip's decode span, and a second formula
        // here would print a total that contradicts the percentage beside it
        // (dev/changelog/896).
        const expected = t.frame_pct > 0 ? Math.round((t.frame_count || 0) / t.frame_pct * 100) : 0;
        return `<td class="num ${cls} tip-plain" data-tip="Frame delivery ${t.frame_pct.toFixed(1)}%.&#10;${t.frame_count || 0} frames received of ${expected} expected over ${Math.round(t.duration_seconds || 0)}s captured. Below 100% means brief stalls or dropped frames during the test itself.">${t.frame_pct.toFixed(1)}%</td>`;
      }
      case 'bitrate': return `<td class="num">${bitrateCell(t)}</td>`;
      case 'drops': {
        if (!t || t.drop_count === null || t.drop_count === undefined) return '<td class="num text-muted">&mdash;</td>';
        const d = t.drop_count || 0;
        const cls = d === 0 ? '' : (d <= 2 ? 'val-warn' : 'val-bad');
        return `<td class="num ${cls}">${d}</td>`;
      }
      case 'shot': return `<td>${shotCell(t)}</td>`;
      case 'epg': {
        if (!r.epg_channel_id) return '<td><span class="text-muted">&mdash;</span></td>';
        // Truncated on an inner span rather than on the <td>: the header cell of a sortable
        // column carries `sortable` instead of a `gd-c-*` class, so a width put on the body
        // cell alone is a coupled value with nothing holding the two ends together.
        return `<td><span class="gd-epg-id tip-plain" data-tip="EPG id.&#10;${escHtml(r.epg_channel_id)}">` +
          `${escHtml(r.epg_channel_id)}</span></td>`;
      }
      case 'account': {
        const name = r.account_name || 'Account';
        // Clamped on the inner span for the same reason the EPG id is: a sortable column's
        // <th> carries `sortable` rather than a `gd-c-*` class, so a width put on the body
        // cell alone is a coupled value with nothing holding the other end. The full name
        // rides the tooltip, so clamping a long one loses nothing.
        return `<td><span class="gd-acct tip-plain" data-tip="${escHtml(name)}.&#10;Provider account this feed comes from.">` +
          `<span class="acct-dot" style="background:${escHtml(r.account_color || '')}"></span>` +
          `<span class="gd-acct-name">${escHtml(name)}</span></span></td>`;
      }
      case 'acts':
        return `<td class="row-menu pc-menu"><button class="btn btn-sm btn-icon" data-rowmenu="${r.channel_id}" aria-label="More actions">${icon('more')}</button></td>`;
      default: return '<td></td>';
    }
  }

  // duplicated from app/fmt_utils.py (fmt_chroma + the *_TIP constants) - this drawer is
  // rebuilt client-side after every poll, so the labels and tooltip prose cannot come from
  // the server-rendered copies the recording and channel detail pages use. Change one, change
  // both: the same measurement must read the same on all three surfaces (dev/changelog/351).
  function chroma(v) { return v ? v.split('').join(':') : null; }

  function drawer(r) {
    const t = r.last_test;
    const shot = t && t.screenshot_filename && !t.screenshot_pruned
      ? `<div class="gd-q-shot"><img class="gd-shot-lg" src="/channel-tests/screenshots/${encodeURIComponent(t.screenshot_filename)}" alt="Last test screenshot" data-shot="/channel-tests/screenshots/${encodeURIComponent(t.screenshot_filename)}">` +
        `<div class="gd-shot-cap">Last test${t.started_et ? ' - ' + escHtml(t.started_et) : ''}` +
        `${r.test_source ? ' - ' + escHtml(r.test_source.label) : ''}</div></div>`
      : `<div class="gd-q-shot"><div class="gd-shot-lg none">No screenshot</div>` +
        `<div class="gd-shot-cap">${rowStatus(r) === 'FAIL' ? 'Feed never produced video.' : 'Not captured on the last test.'}</div></div>`;

    const item = (label, value, cls, tip) =>
      `<div class="gd-q-item"><div class="gd-q-lbl">${label}</div>` +
      `<div class="gd-q-val${cls ? ' ' + cls : ''}${tip ? ' tip-plain' : ''}"${tip ? ` data-tip="${label}.&#10;${tip}"` : ''}>${value}</div></div>`;

    // Built once and appended by BOTH branches below. A test can carry audio without a video
    // profile, and the no-video branch used to return before any audio was rendered - so the
    // fix to canExpand() alone would only have opened a drawer that still threw it away
    // (dev/changelog/769). Each field is conditional rather than dashed: an absent bitrate or
    // language is not a measurement worth a row of its own.
    function audioItems() {
      if (!t || !t.audio_codec) return '';
      let out = item('Audio', escHtml(t.audio_summary || t.audio_codec.toUpperCase()));
      if (t.audio_bitrate_kbps) out += item('Audio bitrate', `${Math.round(t.audio_bitrate_kbps)} kbps`);
      if (t.audio_language) out += item('Language', escHtml(t.audio_language), '',
        'The audio track\'s declared language, as the provider tagged it.');
      return out;
    }

    if (!t || !t.video_codec) {
      const audio = audioItems();
      // Three readings of "no video profile", and they are not interchangeable. A failed
      // test keeps its own error whatever else was measured; a test that measured audio did
      // not predate profile capture, so saying it did would be false; only the third is the
      // original pre-capture case. The explanation stays even when audio is present - "no
      // video profile" is the thing being disclosed, and dropping it would leave a drawer
      // that reads as complete.
      let why;
      if (rowStatus(r) === 'FAIL') {
        why = `This test failed before any stream was probed${t && t.error_detail ? ': ' + escHtml(t.error_detail) : '.'}`;
      } else if (audio) {
        why = 'No video profile was recorded for this test, so codec, bit depth and chroma are missing. Its audio was measured:';
      } else {
        why = 'This test predates stream-profile capture, so codec, bit depth and chroma were not recorded.';
      }
      return `<div class="gd-q">${shot}<div class="gd-q-grid">` +
        `<div class="gd-q-empty">${why}</div>${audio}</div></div>`;
    }

    let grid = '';
    grid += item('Codec', escHtml(t.video_codec));
    grid += item('Bit depth', t.bit_depth ? `${t.bit_depth}-bit` : '&mdash;');
    grid += item('Chroma', escHtml(chroma(t.chroma_subsampling) || '-'), '',
      'Chroma subsampling. 4:2:2 keeps more color detail than the usual 4:2:0; some players and remuxers handle it differently.');
    if (t.interlaced === null || t.interlaced === undefined) grid += item('Scan', 'Unknown');
    else if (t.interlaced) grid += item('Scan', 'Interlaced', 'val-warn',
      'Interlaced source. Some players deinterlace it, some do not - the recording may show combing.');
    else grid += item('Scan', 'Progressive', '', 'Progressive - one full frame at a time.');
    if (t.is_vfr === null || t.is_vfr === undefined) grid += item('Frame rate', t.fps ? `${t.fps.toFixed(1)} fps` : '&mdash;');
    else if (t.is_vfr) grid += item('Frame rate', 'Variable', 'val-warn',
      'Variable frame rate: the declared and average frame rates disagree. Can drift audio sync in a long recording.');
    else grid += item('Frame rate', `${t.fps ? t.fps.toFixed(1) : '?'} fps constant`);
    if (t.bits_per_pixel_frame) grid += item('Bits per pixel', t.bits_per_pixel_frame.toFixed(4), '',
      'Bits per pixel per frame = bitrate / (width x height x fps): how much data the encoder spends on each pixel. A standard compression stat, not a better/worse verdict.');
    if (t.coded_resolution) grid += item('Coded size', escHtml(t.coded_resolution), '',
      'The encoder\'s padded frame size, which differs from the displayed resolution.');
    grid += audioItems() || item('Audio', '&mdash;');
    if (t.timeline_gap_count) {
      grid += item('Timeline gaps', `${t.timeline_gap_count} (${(t.timeline_gap_seconds || 0).toFixed(1)}s)`,
        (t.timeline_gap_seconds || 0) > 1 ? 'val-bad' : 'val-warn',
        'Presentation-time gaps found in the test clip - the source dropped or paused mid-stream.');
    }

    let flags = '';
    if (t.interlaced) flags += '<span class="badge b-warn">Interlaced</span>';
    if (t.is_vfr) flags += '<span class="badge b-warn">VFR</span>';
    if (t.timeline_gap_count) flags += `<span class="badge b-fail">${t.timeline_gap_count} timeline gap${t.timeline_gap_count === 1 ? '' : 's'}</span>`;
    if (!flags) flags = `<span class="h-mini ok">${icon('ok')} Clean profile</span>`;

    return `<div class="gd-q">${shot}<div class="gd-q-grid">${grid}<div class="gd-q-flags">${flags}</div></div></div>`;
  }

  // The row's switch for a channel on several accounts: on, off, or half way with "2 of 3"
  // under it. It moves every row of the channel this group holds, through the bulk route
  // and so the one writer, and the opened row is where one account is set. The count hangs
  // under the switch without taking part in the cell's layout, and the cell is padded by
  // its height above and below, so the switch is laid out exactly as the plain one in the
  // next column and stays level with it.
  // What a channel's switch stands at and what a click on it does (DESIGN.md 3.13).
  function streamPartTip(st, which) {
    const n = partTotal(st, which);
    const on = partCount(st, which);
    let said = on > 0 && on < n
      ? `On, through ${on} of the ${n} accounts that carry this channel. This switch turns it off for the channel.`
      : `${on === n ? 'On' : 'Off'} for this channel${n > 1 ? `, on all ${n} accounts that carry it` : ''}. ` +
        `This switch turns it ${on === n ? 'off' : 'on'}.`;
    if (which === 'rec' && on === 0 && st.others.length) {
      said = 'Off: this merged channel does not record this channel through any account. ' +
        'This switch turns it on for every account not turned off for it.';
    }
    return `${COL_LABEL[which]}.&#10;${escHtml(said)} Open the row to set one account.`;
  }

  function streamPartCell(st, which) {
    const n = partTotal(st, which);
    const on = partCount(st, which);
    const state = on === n ? 'on' : (on === 0 ? 'off' : 'mixed');
    const label = COL_LABEL[which];
    return `<td class="gd-c-part${state === 'mixed' ? ' has-count' : ''}"><span class="gd-part">` +
      `<label class="switch${state === 'mixed' ? ' mixed' : ''} tip-plain" data-tip="${streamPartTip(st, which)}">` +
      `<input type="checkbox" autocomplete="off" data-spart="${which}" data-skey="${st.lead.channel_id}"${state !== 'off' ? ' checked' : ''}` +
      ` aria-label="${escHtml(label)} for every copy of ${escHtml(st.named.channel_name)}">` +
      `<span class="knob"></span></label>` +
      (state === 'mixed' ? `<span class="gd-part-count">${on} of ${n}</span>` : '') + `</span></td>`;
  }

  // The Account cell: the account the row's facts are from, which is the one a recording
  // starts on, and how many more of the person's accounts carry the channel.
  function accountPills(st) {
    const a = st.lead;
    const rest = otherAccounts(st);
    const starts = G.hasChannel && a.recording_enabled && rest.length > 0;
    let h = `<span class="gd-acct-pill tip-plain" data-tip="${escHtml(`${a.account_name || 'Account'}.`)}&#10;` +
      `${escHtml(`Listed there as "${a.channel_name}".${starts ? ' A recording of this channel starts through this account.' : ''}`)}">` +
      `${accountPill({ name: a.account_name || 'Account', color: a.account_color })}</span>`;
    if (!rest.length) return h;
    const recorded = G.hasChannel && partCount(st, 'rec') > 0;
    const names = rest.map(o => `${o.name}${recorded && o.off ? ' (Recording off)' : ''}`);
    h += `<span class="gd-acct-more tip-plain" data-tip="${escHtml(`Also on ${counted(rest.length, 'more account')}.`)}&#10;` +
      `${escHtml(`${joinLabels(names)}. Open the row for each account's switches.`)}">+${rest.length} more</span>`;
    return h;
  }

  function streamCell(st, k) {
    const r = st.lead;
    if (!FOLD) return cell(r, k);
    if (PART_COLS[k] && st.rows.length > 1) return streamPartCell(st, k);
    switch (k) {
      case 'select': {
        const rows = pickable(st);
        if (!rows.length) return '<td class="gd-c-select"></td>';
        const all = rows.every(x => selected.has(x.channel_id));
        return `<td class="gd-c-select pick-cell"><input type="checkbox" autocomplete="off" data-ssel="${r.channel_id}"${all ? ' checked' : ''}` +
          ` aria-label="Select ${escHtml(st.named.channel_name)}"></td>`;
      }
      case 'lead': {
        const rows = pickable(st);
        return leadCell(r, st.named, `data-ssel="${r.channel_id}"`,
          rows.length > 0 && rows.every(x => selected.has(x.channel_id)), !rows.length);
      }
      case 'name':
        return `<td class="gd-c-name row-main pc-main">${nameCell(r, st)}${statLine(r)}</td>`;
      case 'account':
        return `<td><div class="gd-accts">${accountPills(st)}</div></td>`;
      case 'status':
        return streamTesting(st) && rowStatus(r) !== 'TESTING'
          ? `<td class="gd-c-status">${streamStatusBadge(st)}</td>` : cell(r, k);
      case 'epg': {
        // Accounts name a channel's listings differently, so the copies of one stream can
        // carry different ids, and the banner about that sends people to this column.
        const ids = epgIdsOf(st);
        if (ids.length < 2) return cell(r, k);
        const said = st.rows.map(x => `${x.account_name} has ${x.epg_channel_id || 'no EPG id'}`).join(', ');
        return cell(r, k).replace(/<\/td>$/, `<div class="gd-sub tip-plain" data-tip="EPG ids.&#10;${escHtml(
          `This channel's copies do not carry one id. ${said}.`)}">+${ids.length - 1} more</div></td>`);
      }
      default:
        return cell(r, k);
    }
  }

  const epgIdsOf = (st) => Array.from(new Set(st.rows.map(x => x.epg_channel_id || '')));

  // The row's lead: the logo, and on a phone the checkbox before it (a phone has no checkbox
  // column). The checkbox shows on every card, with no Select mode to turn it on first
  // (dev/changelog/2199), in a cell of its own so a click beside the box ticks it.
  function leadCell(r, named, selAttr, picked, unpickable) {
    const pick = isPhone() && !unpickable && !r.disabled
      ? `<span class="pick-cell gd-pc-pickcell"><input type="checkbox" autocomplete="off" class="gd-pc-pick" ${selAttr}${picked ? ' checked' : ''} aria-label="Select ${escHtml(named.channel_name)}"></span>` : '';
    return `<td class="row-lead pc-lead">${pick}${logoHtml(named)}</td>`;
  }

  // The phone card's chips (design/standard.md 4.10): the last check's word, and Records while a
  // recording of the group may use the channel. A cell the desktop never shows.
  function chipsCell(st) {
    const records = G.hasChannel && partCount(st, 'rec') > 0;
    return `<td class="pc-chips pc-only">${FOLD ? streamStatusBadge(st) : statusBadgeOwn(st.lead)}` +
      `${records ? '<span class="badge b-auto">Records</span>' : ''}</td>`;
  }

  // Off for this group: it neither records the channel nor checks it, so the row is dimmed
  // (design/standard.md 4.9), never hidden.
  const streamOff = (st) => G.hasChannel && partCount(st, 'rec') === 0 && partCount(st, 'test') === 0;

  // What an opened row offers, on a desktop and a phone alike: Test, Preview, and the channel's
  // own page (dev/changelog/1952). A phone also gets the row's two switches here,
  // since its card has no columns.
  function openActs(st) {
    const r = st.lead;
    let parts = '';
    if (G.hasChannel) {
      const sw = (which) => (st.rows.length > 1
        ? streamPartCell(st, which) : partCell(r, which)).replace(/^<td[^>]*>|<\/td>$/g, '');
      parts = `<div class="gd-open-parts pc-only">` +
        `<span class="gd-open-part">${sw('rec')}<span>${escHtml(COL_LABEL.rec)}</span></span>` +
        `<span class="gd-open-part">${sw('test')}<span>${escHtml(COL_LABEL.test)}</span></span></div>`;
    }
    return parts + `<div class="gd-open-acts">` +
      `<button class="btn btn-sm" data-openact="${isGame ? 'game-test' : 'retest'}" data-cid="${r.channel_id}">${icon('test')} Test</button>` +
      `<button class="btn btn-sm" data-openact="preview" data-cid="${r.channel_id}">${icon('preview')} Preview</button>` +
      `<a class="btn btn-sm" href="/channels/${st.named.channel_id}">Channel page ${icon('forward')}</a></div>`;
  }
  // The channel's status badge: Testing while a check is on any copy of it.
  const streamStatusBadge = (st) => (streamTesting(st) && rowStatus(st.lead) !== 'TESTING'
    ? '<span class="badge b-running"><span class="pulse"></span>Testing</span>' : statusBadgeOwn(st.lead));

  // The lines are in account-name order, so the one a recording starts on has to say so.
  // The line a recording of the channel starts on: the row's own, or the best other account
  // when the row's own account is turned off for the channel.
  const usedFirstLine = (st) => {
    // A game: the copy a recording takes when it comes to this channel, the listed row unless a
    // better carrier of the stream is where it would start now (`best_copy`, game_check_view.rows()).
    if (isGame) {
      if (linesOf(st).length < 2) return null;
      return (st.lead.best_copy && st.others.find(c => c.channel_id === st.lead.best_copy)) || st.lead;
    }
    if (!G.hasChannel || linesOf(st).length < 2 || !st.lead.recording_enabled) return null;
    return st.lead.account_off ? (st.others.find(c => !c.off) || null) : st.lead;
  };
  const usedFirstNote = (r, st) => (usedFirstLine(st) === r
    ? `<span class="gd-note tip-plain" data-tip="Used first.&#10;${isGame
      ? 'When a recording of it comes to this channel, it takes this account\'s copy first.'
      : 'The first account with Recording on, in health score order. A recording of this channel starts here.'}">used first</span>`
    : '');

  // A participation cell's switch without its <td>, for a line that is not a table row.
  const partSwitch = (r, which) => partCell(r, which).replace(/^<td[^>]*>|<\/td>$/g, '');

  // What one copy is flagged for on its own line: its warnings, its EPG id when the copies
  // do not share one, and whether it holds a guide row of its own.
  function copyFlags(r, st) {
    const out = warningFlags(r);
    if (epgIdsOf(st).length > 1) {
      out.push(`<span class="gd-note tip-plain" data-tip="EPG id.&#10;The id this copy's listings are matched on.">` +
        `EPG ${escHtml(r.epg_channel_id || 'none')}</span>`);
    }
    if (r.in_guide) out.push(`<span class="gd-note tip-plain" data-tip="Its own guide row.&#10;This channel appears in the TV Guide on its own as well as through this merged channel.">also its own guide row</span>`);
    return out;
  }

  // One account's line under the channel's row: the account, the name the channel is listed
  // under there, its own two switches, and what is known about it on that account.
  function copyLine(r, st) {
    const twice = accountsOf(st).some(rows => rows.length > 1 && rows.includes(r));
    const flags = [];
    if (usedFirstNote(r, st)) flags.push(usedFirstNote(r, st));
    if (twice) {
      flags.push(`<span class="gd-dup tip-plain" data-tip="Duplicate.&#10;${escHtml(
        `${r.account_name} has this channel here more than once. A second row on the same account is the same stream through the same connection, so it adds no backup. This line's menu removes it.`)}">DUP</span>`);
    }
    flags.push(...copyFlags(r, st));
    const t = r.last_test;
    const tested = r.covered && r.covered.kind === 'covered';
    const checked = t && t.tested_at
      ? `<span class="tip-plain" data-tip="Last checked ${escHtml(t.started_et || '')}.${tested
        ? `&#10;${escHtml(`Tested through ${r.covered.account_name}. What a test learns about the stream is the same on every account that carries it.`)}` : ''}">` +
        `${escHtml(fmtAgo(new Date(t.tested_at + 'Z')))}</span>` +
        (tested ? `<div class="gd-sub">on ${escHtml(r.covered.account_name)}</div>` : '')
      : '<span class="text-muted">Never</span>';
    return `<div class="gd-copy" data-copy="${r.channel_id}">` +
      `<span class="gd-copy-acct">${accountPill({ name: r.account_name || 'Account', color: r.account_color })}</span>` +
      `<span class="gd-copy-name"><a href="/channels/${r.channel_id}" class="gd-name-link">${escHtml(r.channel_name)}</a>` +
      `<span class="gd-flags">${flags.join('')}</span></span>` +
      (G.hasChannel ? `<span class="gd-copy-part">${linesOf(st).length > 1 ? accountSwitch(r, !!r.account_off) : partSwitch(r, 'rec')}</span>` +
        `<span class="gd-copy-part">${partSwitch(r, 'test')}</span>` : '<span></span><span></span>') +
      `<span>${statusBadgeOwn(r)}</span>` +
      `<span>${scoreCell(r)}</span>` +
      `<span>${checked}</span>` +
      `<span class="gd-copy-acts"><button class="btn btn-sm btn-icon" data-rowmenu="${r.channel_id}" aria-label="More actions for this account's copy">${icon('more')}</button></span>` +
      `</div>`;
  }

  // Another account that carries the channel: an auto backup. Its one switch is its own
  // answer and nothing else moves it. It is on until the person turns it off, and it is in
  // effect only while the channel's Recording switch is on.
  const BACKUP_SAID = 'This account carries the channel too. While the merged channel records this channel, it falls back to ' +
    'this account when the one it starts on cannot carry a recording.';
  const ACCOUNT_OFF_SAID = 'Off keeps this merged channel off this account for this channel.';
  const backupNote = () => `<span class="gd-note tip-plain" data-tip="Auto backup.&#10;${escHtml(BACKUP_SAID)}">auto backup</span>`;
  // One account's Recording switch for a channel, on the line of any row of it there.
  function accountSwitch(c, off) {
    return `<span class="gd-part"><label class="switch tip-plain" data-tip="Recording through this account.&#10;${escHtml(ACCOUNT_OFF_SAID)}">` +
      `<input type="checkbox" autocomplete="off" data-apart="rec" data-acid="${c.channel_id}"${off ? '' : ' checked'} ` +
      `aria-label="Recording ${escHtml(c.channel_name)} through ${escHtml(c.account_name)}">` +
      `<span class="knob"></span></label></span>`;
  }

  // A game's other copy: no switch (a game has none to give), and what a recording does with it.
  const GAME_COPY_SAID = 'This account carries the channel too. A recording moves to it when the account it starts on cannot carry it.';
  const GAME_KEPT_OFF_SAID = 'Kept off this game: you told ChannelBin not to use this account\'s copy for it. It is used only when nothing else can carry the recording.';
  function gameOtherLine(c, st) {
    const note = c.off
      ? `<span class="gd-note tip-plain" data-tip="Kept off.&#10;${escHtml(GAME_KEPT_OFF_SAID)}">kept off</span>`
      : `<span class="gd-note tip-plain" data-tip="Backup.&#10;${escHtml(GAME_COPY_SAID)}">backup</span>`;
    return `<div class="gd-copy" data-other="${c.channel_id}">` +
      `<span class="gd-copy-acct">${accountPill({ name: c.account_name || 'Account', color: c.account_color })}</span>` +
      `<span class="gd-copy-name"><a href="/channels/${c.channel_id}" class="gd-name-link">${escHtml(c.channel_name)}</a>` +
      `<span class="gd-flags">${note}</span></span>` +
      `<span></span><span></span><span></span><span>${scoreCell(c)}</span><span></span><span></span>` +
      `</div>`;
  }

  function otherLine(c, st) {
    if (isGame) return gameOtherLine(c, st);
    return `<div class="gd-copy" data-other="${c.channel_id}">` +
      `<span class="gd-copy-acct">${accountPill({ name: c.account_name || 'Account', color: c.account_color })}</span>` +
      `<span class="gd-copy-name"><a href="/channels/${c.channel_id}" class="gd-name-link">${escHtml(c.channel_name)}</a>` +
      `<span class="gd-flags">${usedFirstNote(c, st) || (c.off ? '' : backupNote())}</span></span>` +
      `<span class="gd-copy-part">${accountSwitch(c, !!c.off)}</span><span></span>` +
      `<span></span><span>${scoreCell(c)}</span><span></span><span></span>` +
      `</div>`;
  }

  // The accounts a channel is on, for the table's drawer. A list of grid lines rather than a
  // table: its tracks are fixed lengths and fr, so the head and every line share them.
  function copiesBlock(st) {
    if (linesOf(st).length < 2) return '';
    const head = `<div class="gd-copy gd-copy-h"><span>Account</span><span>Listed there as</span>` +
      (G.hasChannel ? '<span class="gd-copy-part">Recording</span><span class="gd-copy-part">Health check</span>' : '<span></span><span></span>') +
      `<span>Status</span><span>Score</span><span>Last checked</span><span></span></div>`;
    const n = new Set(linesOf(st).map(x => x.account_id)).size;
    let lede = `One channel, on ${counted(n, 'account')}.`;
    if (isGame) {
      lede += ' When a recording comes to this channel, it takes it from the account marked used first, and moves to ' +
        'another account\'s copy when that one cannot carry it. A health check tests the stream once.';
    } else if (G.hasChannel) {
      lede += partCount(st, 'rec') > 0
        ? ' A recording starts on the account marked used first. When that account cannot carry it, the merged channel moves to ' +
          'another with Recording on.'
        : ' This merged channel does not record it: Recording is off for the channel.';
    }
    return `<div class="gd-copies"><div class="gd-copies-lede">${escHtml(lede)}</div>${head}` +
      linesSorted(st).map(x => (st.rows.includes(x) ? copyLine(x, st) : otherLine(x, st))).join('') + `</div>`;
  }

  function streamDrawer(st) {
    return openActs(st) + copiesBlock(st) + (canExpand(st.lead) ? drawer(st.lead) : '');
  }

  function renderTable() {
    const cols = columns();
    byId('gd-thead').innerHTML = '<tr>' + cols.map(c => {
      if (c.k === 'lead') return '<th class="row-lead"></th>';
      if (c.k === 'acts') return '<th class="row-menu"></th>';
      if (!c.sort) return `<th class="gd-c-${c.k}">${escHtml(c.label)}</th>`;
      const on = sortKey === c.k;
      // A switch's header keeps its own tooltip, which says what the switch under it does; the
      // sort hint is added to it rather than replacing it.
      const tip = c.tip
        ? `${c.tip} Click to sort by it; click again to reverse.`
        : `Sort by ${escHtml(c.label)}.&#10;Click to sort; click again to reverse. Untested channels sort to the bottom either way.`;
      return `<th class="sortable${on ? ' sorted' : ''}${PART_COLS[c.k] ? ` gd-c-${c.k} gd-c-part` : ''}${c.k === 'order' ? ' gd-c-order' : ''}" data-sort="${c.k}"` +
        ` data-tip="${tip}">` +
        `${escHtml(c.label)}<span class="arr">${on ? ' ' + icon(sortDir < 0 ? 'sort-desc' : 'sort-asc') : ''}</span></th>`;
    }).join('') + '</tr>';

    const matching = visibleStreams();
    settleExpanded(matching);
    // A different filter, search or sort is a different list: start it at the top. A redraw that
    // changes none of them (a switch, a refresh) keeps the page, and a page that no longer exists
    // (rows removed, a bigger size) falls back to the last one.
    const view = JSON.stringify([filterBar.entries(), searchTerm, sortKey, sortDir]);
    if (view !== pagedView) page = 1;
    pagedView = view;
    const len = pageLen(matching.length);
    page = Math.min(page, Math.max(1, Math.ceil(matching.length / len)));
    const from = (page - 1) * len;
    const to = Math.min(matching.length, from + len);
    const list = matching.slice(from, to);
    const tbody = byId('gd-tbody');
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="${cols.length}" class="gd-empty pc-main">No channels match.</td></tr>`;
    } else {
      tbody.innerHTML = list.map(st => {
        const r = st.lead;
        const open = expanded.has(r.channel_id);
        const cls = 'gd-row' + (r.disabled ? ' is-disabled' : '') + (open ? ' expanded' : '') +
          (streamOff(st) ? ' row-off' : '');
        let out = `<tr class="${cls}" data-cid="${r.channel_id}">${cols.map(c => streamCell(st, c.k)).join('')}${chipsCell(st)}</tr>`;
        if (open) out += `<tr class="gd-drawer-row"><td class="pc-open" colspan="${cols.length}">${streamDrawer(st)}</td></tr>`;
        return out;
      }).join('');
    }
    renderPager(matching.length, from, to);
  }

  // The foot under the table: which channels are on screen and, once there are more than the
  // smallest size draws, the page turns and the size menu. Selection and the bulk verbs are
  // never per page: they act on every channel that matches, as the bar's count says.
  function renderPager(shown, from, to) {
    const total = allStreams().length;
    const pages = Math.max(1, Math.ceil(shown / pageLen(shown)));
    const paged = pages > 1;
    // The menu stays whenever a smaller size would page, so a person on All or 500 can get back.
    const menu = shown > PAGE_SIZES[0];
    byId('gd-row-foot').hidden = shown === total && !menu;
    const range = paged ? `${from + 1}-${to} of ${shown}` : `${shown} of ${total}`;
    byId('gd-row-count').textContent = `Showing ${range}` +
      (paged && shown !== total ? ` (${total} in the merged channel)` : '');
    const host = byId('gd-pager');
    host.innerHTML = (paged
      ? `<button type="button" class="btn btn-sm" data-pg="prev"${page <= 1 ? ' disabled' : ''}>${icon('back')} Prev</button>` +
        `<span class="gd-pg-lbl">Page ${page} of ${pages}</span>` +
        `<button type="button" class="btn btn-sm" data-pg="next"${page >= pages ? ' disabled' : ''}>Next ${icon('forward')}</button>`
      : '') +
      (menu ? `<select class="form-control gd-pg-size" data-pg-size aria-label="Channels per page">${PAGE_SIZES.map(n =>
        `<option value="${n}"${n === pageSize ? ' selected' : ''}>${n === 'all' ? 'All' : `${n} per page`}</option>`).join('')}</select>` : '');
  }

  // How many channels a page holds, for a list of `n` (All is the whole list).
  const pageLen = (n) => (pageSize === 'all' ? Math.max(1, n) : pageSize);

  // Which of the shared fields a phone card names on its line under the name, in the columns'
  // order so the phone and the desktop agree about what is on. `fps` is absent: Format carries
  // it. `account` is a field too (the account the row's facts are from, and how many more).
  const CARD_FIELDS = ['account', 'status', 'score', 'res', 'audio', 'bitrate', 'framePct', 'drops', 'epg', 'tested'];
  const PICKABLE_FIELDS = () => colOrder().filter(k => CARD_FIELDS.includes(k) && k !== 'status');

  // The stats the desktop puts in columns, on one line under the name on a phone (.pc-only).
  function statLine(r) {
    const t = r.last_test;
    const st = FOLD ? streamOfRow(r.channel_id) : null;
    const bits = [];
    colOrder().filter(k => CARD_FIELDS.includes(k) && fieldOn(k)).forEach(k => {
      if (k === 'status') return;               // the card's chip says it
      if (k === 'account') {
        const more = st ? otherAccounts(st).length : 0;
        bits.push(`${escHtml(r.account_name || 'Account')}${more ? ` +${more}` : ''}`);
      } else if (k === 'score') {
        const s = rowScore(r);
        bits.push(s === null ? '<span class="text-muted">no score</span>' : `score ${s}`);
      } else if (k === 'res') {
        const fmt = t && t.resolution
          ? escHtml(t.resolution) + (t.fps ? ` @ ${t.fps.toFixed(0)}` : '')
          : null;
        if (fmt && r.format_source) {
          // The disclosure the desktop Format cell carries (dev/docs/BUGS.md 2026-09-14).
          bits.push(`<span class="val-warn tip-plain" data-tip="A newer check disagrees.` +
            `&#10;${escHtml(formatSourceNote(r).trim())}">${fmt}</span>`);
        } else if (fmt) {
          bits.push(fmt);
        }
      } else if (k === 'audio') {
        if (t && t.audio_codec) {
          bits.push(escHtml(t.audio_summary || t.audio_codec.toUpperCase()) +
            (t.audio_language ? ` (${escHtml(t.audio_language)})` : ''));
        }
      } else if (k === 'bitrate') {
        if (t && t.bitrate_kbps) bits.push(bitrateCell(t));
      } else if (k === 'framePct' && t && t.frame_pct !== null && t.frame_pct !== undefined) {
        bits.push(`${t.frame_pct.toFixed(1)}% frames`);
      } else if (k === 'drops' && t && t.drop_count !== null && t.drop_count !== undefined) {
        bits.push(counted(t.drop_count, 'drop'));
      } else if (k === 'epg' && r.epg_channel_id) {
        // Labeled: a bare provider id beside a resolution reads as neither.
        bits.push(`EPG ${escHtml(r.epg_channel_id)}`);
      } else if (k === 'tested') {
        bits.push(t && t.tested_at ? `checked ${escHtml(fmtAgo(new Date(t.tested_at + 'Z')))}`
          : '<span class="text-muted">never checked</span>');
      }
    });
    if (!bits.length) return '';
    return `<div class="row-sub pc-only">${bits.join(' &middot; ')}</div>`;
  }

  // The card head's count and the header sentence count channels; the rows behind them are
  // in the count's tooltip.
  function renderCounts(phone) {
    const streams = allStreams();
    const total = streams.length;
    const shown = visibleStreams().length;
    const cnt = byId('gd-chan-count');
    cnt.textContent = (phone && shown !== total) ? `${shown} of ${total}` : total;
    const tabCount = byId('gd-tab-count');
    if (tabCount) tabCount.textContent = total;
    const multi = streams.filter(st => st.rows.length > 1).length;
    if (FOLD && ROWS.length !== total) {
      cnt.classList.add('tip-plain');
      // A real line break: setAttribute() takes text, not markup.
      cnt.setAttribute('data-tip', `${counted(total, 'channel')}.\nEach is counted once, however many of your accounts carry it. ` +
        `${multi === 1 ? 'One is' : `${multi} are`} here through more than one row, ${counted(ROWS.length, 'row')} in all.`);
    } else {
      cnt.classList.remove('tip-plain');
      cnt.removeAttribute('data-tip');
    }
    const lead = byId('gd-lead-count');
    if (lead) lead.textContent = counted(total, 'channel');
  }

  // The single entry point every caller uses: the table, which is also the phone's cards
  // (.pcard), so there is one drawing and one updater.
  function renderList() {
    renderTable();
    renderCounts(isPhone());
    renderStats();
    renderFormatCard();
    syncSelection();
  }

  // ── A phone's Fields ───────────────────────────────────────────────────────

  // Fields: which facts each phone card names under its name. The same visibility set as the
  // desktop's Columns, so a field hidden here is hidden there too.
  function renderFieldsMenu() {
    const menu = byId('gd-fields-menu');
    if (!menu) return;
    menu.innerHTML = '<div class="pop-title">Under each name</div>' + PICKABLE_FIELDS().map(k =>
      `<button type="button" class="menu-item" data-fieldpick="${k}" role="menuitemcheckbox" aria-checked="${fieldOn(k)}">` +
      `${icon(fieldOn(k) ? 'ok' : 'add')} ${escHtml(COL_LABEL[k])}</button>`).join('') +
      '<div class="pop-note">The same set as Columns on a desktop.</div>';
  }

  // ── Sort (design/standard.md 4.15) ─────────────────────────────────────────
  // A table's headers are a second way in, through set(). Untested channels sort last either way.
  const SORT_KEYS = [
    ...(isGame ? [{ k: 'order', label: 'Order', start: 1, up: 'first to last', down: 'last to first' }] : []),
    { k: 'name', label: 'Name', start: 1, up: 'A to Z', down: 'Z to A' },
    { k: 'score', label: 'Health score', start: -1, up: 'lowest first', down: 'highest first' },
    { k: 'status', label: 'Status', start: 1, up: 'A to Z', down: 'Z to A' },
    ...(G.hasChannel ? [
      { k: 'rec', label: 'Recording', start: -1, up: 'off first', down: 'on first' },
      { k: 'test', label: 'Health check', start: -1, up: 'off first', down: 'on first' },
    ] : []),
    { k: 'res', label: 'Format', start: -1, up: 'smallest first', down: 'largest first' },
    { k: 'bitrate', label: 'Bitrate', start: -1, up: 'lowest first', down: 'highest first' },
    { k: 'account', label: 'Account', start: 1, up: 'A to Z', down: 'Z to A' },
    { k: 'tested', label: 'Last checked', start: -1, up: 'oldest first', down: 'newest first' },
  ];
  const SORT_EXTRA = { fps: 'FPS', audio: 'Audio', framePct: 'Frames', drops: 'Drops', epg: 'EPG id' };
  Object.entries(SORT_EXTRA).forEach(([k, label]) => SORT_KEYS.push(
    { k, label, start: -1, up: 'lowest first', down: 'highest first' }));
  const sortMenu = createSortMenu({
    btnEl: byId('gd-sort-btn'), menuEl: byId('gd-sort-menu'), keys: SORT_KEYS,
    state: { k: sortKey, dir: sortDir },
    onChange: ({ k, dir }) => { sortKey = k; sortDir = dir; closeMenus(); renderList(); },
  });

  // ── What a big number shows ─────────────────────────────────────────────────
  // A big number opens what it counts as a + Filter chip, where it can be seen and taken off;
  // the page has no chip row of its own any more (dev/changelog/2199). Clicked again while it
  // is the only value of its filter, it comes off.
  const TILE_FILTERS = { rec: ['rec', 'on'], failed: ['status', 'FAIL'] };
  function showFromTile(which) {
    const [k, v] = TILE_FILTERS[which] || [];
    if (!k) return;
    const on = filterBar.selected(k);
    const only = on.size === 1 && on.has(v) && filterBar.opOf(k, v) === 'is';
    on.forEach(x => filterBar.toggle(k, x, filterBar.opOf(k, x)));
    if (!only) filterBar.toggle(k, v);
    filterBar.apply();
  }

  // ── The big numbers (design/standard.md 4.6) ───────────────────────────────
  // Every one the page produces: the group's health, how many work, how many record, its format.
  function renderStats() {
    const host = byId('gd-stats');
    if (!host || isGame) return;
    // Its innerHTML is rewritten below, Customize's tool strip with it, so the strip is put
    // back after (initSectionLayout's redraw() does nothing while nobody is arranging).
    requestAnimationFrame(() => sectionLayout.redraw());
    const streams = allStreams();
    const n = streams.length;
    const failed = streams.filter(st => filterStatus(st.lead) === 'FAIL').length;
    const unchecked = streams.filter(st => !st.lead.last_test).length;
    const works = streams.filter(st => ['PASS', 'WARN'].includes(filterStatus(st.lead))).length;
    const tile = (ic, tone, label, value, sub, opts = {}) =>
      `<div class="mtile${opts.warn ? ' warn' : ''}"${opts.quick ? ` data-quick="${opts.quick}"` : ''}${opts.tip ? ` data-tip="${opts.tip}"` : ''}>` +
      `${iconTile(ic, tone)}<div class="m-k">${escHtml(label)}</div><div class="m-v">${value}</div><div class="m-s">${sub}</div></div>`;
    let h = '';
    if (G.hasChannel) {
      const hs = G.groupHealth;
      h += tile('health-score', 'green', 'Merged channel health', hs === null || hs === undefined ? '<span class="text-faint">-</span>' : hs,
        hs === null || hs === undefined ? 'Record once from it to score it' : 'Weighted to the channels recordings use');
    } else {
      h += tile('channel', 'blue', 'Channels', n, 'Each counted once');
    }
    h += tile('ok', 'green', 'Work', works, `${failed} failed &middot; ${unchecked} not checked`,
      { warn: failed > 0, quick: failed ? 'failed' : null,
        tip: 'Channels whose latest test played, a warning included.&#10;Click to show the ones that failed.' });
    if (G.hasChannel) {
      const rec = streams.filter(st => partCount(st, 'rec') > 0).length;
      h += tile('record', 'red', 'Recording on', `${rec} <small>of ${n}</small>`, 'The channels a recording may use',
        { quick: 'rec', tip: 'Click to show them.' });
      const strategy = strategyValue();
      const fmt = groupStrategyManagesFormat(strategy) ? (G.lockLabel || G.referenceLabel) : null;
      h += tile('locked', 'violet', G.lockLabel && strategy === 'manual' ? 'Format, locked' : 'Format',
        fmt ? escHtml(fmt) : '<span class="text-faint">-</span>', escHtml(groupStrategyLabel(strategy)));
    } else {
      h += tile('failed', 'amber', 'Failed', failed, 'Their latest test did not play', { warn: failed > 0, quick: 'failed' });
    }
    host.innerHTML = h;
  }

  // The Format card under the list: the setting's own words (formatItems()), which say where
  // the format came from, then a line on what happens to a channel in another one.
  function renderFormatCard() {
    const host = byId('gd-format-card');
    if (!host) return;
    const rows = formatItems();
    host.innerHTML = rows.map(it => `<div class="gd-fmt-row tip-plain" data-tip="${escHtml(it.label)}.&#10;${escHtml(it.tip || '')}">` +
      `<span class="gd-fmt-k">${escHtml(it.label)}</span><span class="gd-fmt-v">${escHtml(it.value)}</span></div>`).join('') +
      '<p class="gd-fmt-note">A channel in another format stays in the merged channel, and a recording passes over it.</p>';
  }

  // ── Summary + settings bar ────────────────────────────────────────────────

  // A game's page: the game's last check, counted over what it did with each channel it
  // reached (game_check.pass_counts()), with when it ran and how far it was set to go.
  function renderGameSummary() {
    const track = byId('gd-sum-track');
    if (!track) return;
    const p = G.pass || {};
    const PS = G.passStates;      // game_check.PASS_STATES
    const c = COUNTS || {};
    const label = byId('gd-sum-lbl-run');
    const plan = byId('gd-sum-plan');
    if (p.state === PS.NEVER) {
      track.className = 'stackbar';
      track.removeAttribute('data-tip');
      track.innerHTML = '<div class="stackbar-seg untested" style="flex:1"></div>';
      byId('gd-sum-legend').innerHTML = `<span class="stackbar-key text-muted">No check of this ${escHtml(ONE)}'s ` +
        'channels has run. The rows show each channel\'s latest result from any other check.</span>';
      if (label) label.textContent = 'Last check';
      if (plan) plan.textContent = '';
      return;
    }
    const at = (iso) => (iso ? fmtAgo(new Date(iso + 'Z')) : '');
    let when;
    if (p.state === PS.RUNNING) when = `started ${at(p.started_at)}`;
    else if (p.state === PS.CUT_OFF) when = `started ${at(p.started_at)}, did not finish`;
    else if (p.state === PS.STOPPED) when = `stopped ${at(p.ended_at)}`;
    else if (p.state === PS.DONE) when = `finished ${at(p.ended_at)}`;
    else if (p.state === PS.ERROR) when = `ended on an error ${at(p.ended_at)}`;
    else if (p.state === PS.NOT_RUN) when = `could not run ${at(p.ended_at)}`;
    else when = `in a state this page does not name (${p.state})`;
    let whose = 'on its own';
    if (p.manual) whose = 'when asked';
    else if (p.recording_id) whose = 'for a recording';
    else if (p.auto) whose = 'by its automatic health check';
    if (label) label.innerHTML = `Last check <span class="gd-sum-when">${escHtml(when)}, ${escHtml(whose)}</span>`;
    const seg = (kind, n) => (n ? `<div class="stackbar-seg ${kind}" style="flex:${n}"></div>` : '');
    const other = (c.skipped || 0) + (c.cut_off || 0);
    track.innerHTML = (seg('pass', c.worked) + seg('fail', c.failed) + seg('warn', other)) ||
      '<div class="stackbar-seg untested" style="flex:1"></div>';
    track.className = 'stackbar tip-plain';
    track.setAttribute('data-tip', `Last check.&#10;${escHtml(
      `${p.state === PS.RUNNING ? 'So far it has' : 'It'} reached ${c.reached} of ${ROW_TOTAL} channels and opened ` +
      `${counted(c.checks, 'connection')}: ${c.worked} worked, ${c.failed} failed` +
      `${c.skipped ? `, ${c.skipped} skipped for want of a connection` : ''}${c.cut_off ? `, ${c.cut_off} cut off` : ''}. ` +
      'A channel that passed a check in the last 2 hours, or is the same stream as one that just worked, ' +
      'counts as working without a connection of its own.')}`);
    byId('gd-sum-legend').innerHTML =
      `<span class="stackbar-key"><i class="stackbar-dot pass"></i>Worked <strong>${c.worked}</strong></span>` +
      `<span class="stackbar-key"><i class="stackbar-dot fail"></i>Failed <strong>${c.failed}</strong></span>` +
      (other ? `<span class="stackbar-key"><i class="stackbar-dot warn"></i>` +
        [c.skipped ? `Skipped <strong>${c.skipped}</strong>` : '', c.cut_off ? `Cut off <strong>${c.cut_off}</strong>` : '']
          .filter(Boolean).join(', ') + '</span>' : '') +
      `<span class="stackbar-key text-muted">Reached <strong>${c.reached} / ${ROW_TOTAL}</strong>, ${counted(c.checks, 'check')}</span>`;
    // How far it was set to go, and nothing more: the rows below say what it did with each
    // channel, and game_check.summary()'s full words stay on the event and in the error and
    // could-not-run notices (dev/changelog/1910).
    if (plan) plan.textContent = p.plan ? `How far it goes: ${p.plan}.` : '';
  }

  function renderSummary() {
    if (isGame) { renderGameSummary(); return; }
    const track = byId('gd-sum-track');
    if (!track) return;
    const c = COUNTS;
    // Counted in provider streams, as the list is: a channel several accounts carry is
    // tested once and counted once.
    const TOTAL = c.total === undefined ? ROW_TOTAL : c.total;
    const untested = Math.max(0, TOTAL - c.tested_count);
    // Rows showing another test's result: the bar is this check's own run, the rows are
    // each channel's latest finished test from anything that ran one (dev/changelog/1887).
    const other = c.from_other_checks || 0;
    const seg = (kind, n) => (n ? `<div class="stackbar-seg ${kind}" style="flex:${n}"></div>` : '');
    const segs = seg('pass', c.pass_count) + seg('warn', c.warn_count) + seg('fail', c.fail_count) + seg('untested', untested);
    const pct = (n) => (TOTAL ? Math.round(n / TOTAL * 100) : 0);
    track.innerHTML = segs || '<div class="stackbar-seg untested" style="flex:1"></div>';
    track.className = 'stackbar tip-plain';
    track.setAttribute('data-tip',
      `Latest results.&#10;The most recent run of "${G.jobName || 'this check'}": ` +
      `${c.tested_count} of ${TOTAL} tested - ${c.pass_count} passed, ${c.warn_count} warned, ${c.fail_count} failed` +
      (untested ? `, ${untested} not tested` : '') + '.' +
      (other ? `&#10;${counted(other, 'channel')} in the list ${other === 1 ? 'shows' : 'show'} the result of another test - another check, a single test or a recording's pre-check - so ${other === 1 ? 'its row' : 'their rows'} can differ from this bar.` : ''));
    byId('gd-sum-legend').innerHTML =
      `<span class="stackbar-key"><i class="stackbar-dot pass"></i>Passed <strong>${c.pass_count}</strong> (${pct(c.pass_count)}%)</span>` +
      `<span class="stackbar-key"><i class="stackbar-dot warn"></i>Warned <strong>${c.warn_count}</strong> (${pct(c.warn_count)}%)</span>` +
      `<span class="stackbar-key"><i class="stackbar-dot fail"></i>Failed <strong>${c.fail_count}</strong> (${pct(c.fail_count)}%)</span>` +
      `<span class="stackbar-key text-muted">Tested <strong>${c.tested_count} / ${TOTAL}</strong></span>` +
      (other ? `<span class="stackbar-key text-muted">${counted(other, 'channel')} from another test</span>` : '');
  }

  function formatItems() {
    const items = [];
    if (G.hasChannel) {
      const strategy = strategyValue();
      items.push({
        focus: 'format', label: 'Format strategy', value: groupStrategyLabel(strategy),
        tip: `${groupStrategyHelp(strategy)} Format lock filters, health score ranks.`,
      });
      // The second chip has to say WHERE the format came from, not just what it is: a
      // format the strategy chose overnight and a format the user pinned look identical
      // otherwise, and only one of them will still be there tomorrow. It renders for any
      // recording source, including one enforcing nothing - "not enforced" is a value the
      // user needs to see, not an absence - and the stored lock is deliberately hidden
      // when nothing is enforcing it.
      const shown = groupStrategyManagesFormat(strategy)
        ? (G.lockLabel || G.referenceLabel) : null;
      if (shown || strategy === 'unmanaged') {
        let origin, tip;
        if (strategy === 'manual') {
          origin = 'pinned by you';
          tip = 'You pinned this format. Nothing moves it - not a health check run, not a provider change.';
        } else if (strategy === 'unmanaged') {
          origin = 'not enforced';
          tip = 'No format management. Nothing is filtered, so a recording may fail over between ' +
            'two different formats.';
        } else if (G.lockLabel) {
          origin = `selected automatically by ${groupStrategyLabel(strategy)}`;
          tip = `Chosen automatically by the "${groupStrategyLabel(strategy)}" strategy, and ` +
            're-chosen after every health check run - so it can move on its own. The Activity ' +
            'timeline records each time it does.';
        } else {
          origin = 'follows the healthiest channel';
          tip = 'Not locked. Taken from the highest-scoring channel with a known format, so it ' +
            'moves when that channel does. Nothing is filtered while there is no lock - channels ' +
            'reporting another format stay selectable, but a recording keeps the format it ' +
            'starts on, so it would not fail over to them.';
        }
        // How many willing members actually share that format, next to the format itself.
        // The rows dim one at a time and a group this size is scrolled, so without the
        // count the page states a format and leaves the reader to tally who is under it.
        // Server-counted against the same reference the dimming reads, so the tally and
        // the dimmed rows cannot disagree. Withheld when nothing is enforcing a format at
        // all (`unmanaged` shows "Any"), where there is no denominator to count against.
        const matched = WARN && WARN.format_match_count;
        const sub = (shown && matched !== null && matched !== undefined && WARN.recording_count)
          ? `${origin} · ${matched} of ${WARN.recording_count} match`
          : origin;
        items.push({
          focus: 'format', label: 'Merged channel format', value: shown || 'Any', sub, tip,
        });
      }
    }
    return items;
  }

  // ── The delete date (dev/changelog/1839) ──────────────────────────────────
  // Sole updater for #gd-delete-banner. Every state delete_status() names is drawn here; a state
  // it does not know is logged and drawn as nothing, never as one of these.
  function renderDeleteBanner() {
    const el = byId('gd-delete-banner');
    const ds = G.deleteStatus;
    if (!el) return;
    if (!G.hasChannel || !ds) { el.style.display = 'none'; el.innerHTML = ''; return; }
    const keep = '<button type="button" class="btn btn-sm" data-act="keep-group">Keep the merged channel</button>';
    const guide = G.inGuide ? ', and its TV Guide row goes with it' : '';
    let title;
    let sub;
    let actions = keep;
    let warn = false;
    if (ds.state === 'set') {
      title = `${icon('time')} This merged channel and its health check will be deleted ${escHtml(ds.at)}.`;
      sub = `Its channels stay as they are${guide}. Change or clear the date in Settings.`;
      actions = '<button type="button" class="btn btn-sm" data-act="settings" data-focus="delete">Change date&hellip;</button>' + keep;
    } else if (ds.state === 'recording') {
      title = `${icon('time')} This merged channel was due to be deleted ${escHtml(ds.at)}. It will be once the recording from it ends.`;
      sub = `"${escHtml(ds.recording.name)}" is recording from it now, and deleting the merged channel would stop it moving to ` +
        'another channel if its feed fails.';
    } else if (ds.state === 'check') {
      title = `${icon('time')} This merged channel was due to be deleted ${escHtml(ds.at)}. It will be once its health check finishes.`;
      sub = 'Deleting it mid-run would throw away the checks it is making.';
    } else if (ds.state === 'scheduled') {
      warn = true;
      const r = ds.recording;
      title = `${icon('warning')} This merged channel was due to be deleted ${escHtml(ds.at)}, and is waiting for you.`;
      sub = `When its delete date came, a recording from it was scheduled: "${escHtml(r.name)}"` +
        (r.start ? `, ${escHtml(r.start)}` : '') + (r.more ? ` (and ${r.more} more)` : '') +
        '. Deleting the merged channel would have cancelled it, so ChannelBin kept the merged channel, and keeps it until you ' +
        'decide: delete it yourself (a recording still scheduled is cancelled with it), or keep it with no ' +
        'delete date.';
      actions = '<button type="button" class="btn btn-sm btn-danger-outline" data-act="delete-group">Delete merged channel&hellip;</button>' + keep;
    } else if (ds.state === 'clear') {
      title = `${icon('time')} This merged channel's delete date, ${escHtml(ds.at)}, has come.`;
      sub = 'It is deleted within a few minutes, with its health check.';
    } else {
      console.warn('group-detail: unknown delete state', ds.state);
      el.style.display = 'none';
      el.innerHTML = '';
      return;
    }
    el.className = `notice-banner${warn ? ' notice-banner-warn' : ''}`;
    el.innerHTML = `<div class="notice-banner-body"><div class="notice-banner-title">${title}</div>` +
      (sub ? `<div class="notice-banner-sub">${sub}</div>` : '') + `</div>${actions}`;
    el.style.display = '';
  }

  // ── Warning banners (DESIGN-channel-groups-model.md §16) ──────────────────
  // Sole updater for the five banner regions. Since nothing is auto-corrected any more
  // (§4.1) and almost nothing is refused (§4.3, §15), these ARE what the app does about
  // a questionable setup - which makes the copy load bearing rather than decorative.
  //
  // Every one of them is gated on the group being a recording source, i.e. on the
  // strategy, never on `in_guide`. That is one condition instead of two and it is the
  // right one: a group being prepared for the guide should be warned BEFORE it gets
  // there, and a group made purely for health checking should not be warned at all.

  // The four mutable banners, as the Settings > Warnings block lists them. Keyed on
  // app/database.py::GROUP_WARNING_KINDS, which the route validates against - this list
  // is the copy, never the authority.
  const WARN_SETTINGS = [
    ['epg', 'Warn about mismatched EPG data',
     'This merged channel fills one guide row from whichever channel wins each program, so channels ' +
     'carrying unrelated listings paint a row that looks right and is wrong. Turn this off ' +
     'for a merged channel whose channels you know are the same channel despite different EPG ids.'],
    ['override', 'Warn when no channel matches the merged channel format',
     'ChannelBin records rather than skips when every recording-enabled channel is filtered ' +
     'out, so the file exists but is not the format you asked for. Hiding this does not ' +
     'affect the alerts or what the recording itself records.'],
    ['unmonitored', 'Warn about channels no health check covers',
     'Channels outside every active recurring health check are never re-checked, so a ' +
     'provider changing their resolution or frame rate goes unnoticed until a recording ' +
     'runs. Turn this off for a merged channel you check by hand, or one whose extra channels are ' +
     'only there as spares.'],
    ['collection', 'Offer to move channels to a channel collection',
     'A set of channels kept only to be tested is a channel collection. Turn this off to keep ' +
     'them here without being asked again. The More menu has the move either way.'],
  ];

  // The hide control every mutable banner carries. One function so four banners cannot
  // drift apart in wording or behavior.
  function muteBtn(kind, why) {
    const tip = `Hide this warning for this merged channel.&#10;${escHtml(why)} Turn it back on ` +
      'any time under Settings &gt; Warnings.';
    return `<button type="button" class="btn btn-sm tip-plain" data-act="mute" ` +
      `data-mute="${kind}" data-tip="${tip}">Hide this warning</button>`;
  }

  // What the banners are for, rendered once above the stack
  // into #gd-banner-explainer (which already carries the gd-sub/gd-bannote styling)
  // rather than repeated inside each mutable banner.
  function bannerNote() {
    return 'These warnings flag an invalid recording configuration. They clear on their ' +
      'own once the merged channel is set up cleanly. You can hide any of them if you would ' +
      'rather not see it.';
  }

  // A banner's inside in the shared notice (design/standard.md 4.17): what is wrong, then its
  // buttons on the right, as every other notice on the page has them (dev/changelog/2199).
  function noticeHtml(title, sub, acts) {
    return `<div class="notice-banner-body"><div class="notice-banner-title">${title}</div>` +
      `<div class="notice-banner-sub">${sub}</div></div>` +
      (acts ? `<div class="notice-banner-acts">${acts}</div>` : '');
  }

  function strategyBtn(label) {
    return `<button type="button" class="btn btn-sm" data-act="settings" data-focus="format">` +
      `${escHtml(label)}</button>`;
  }

  // The offer to move channels kept only to be tested (app/group_moves.py::offer). Whether to
  // make it is the server's, read when the page was drawn; a Recording switch turned on since
  // answers it. "Not now" is for this visit, "Keep it here" for good.
  let moveLater = false;
  function renderMoveOffer(muted, set) {
    let html = '';
    const total = allStreams().length;
    if (G.moveOffer === 'all' && !WARN.is_source && !moveLater && !muted.has('collection')) {
      html = noticeHtml(`${icon('collection')} This looks like a set of channels to check`,
        `None of its ${counted(total, 'channel')} has Recording on, so nothing records from it. A set like ` +
        'this is a channel collection now. Move it and it keeps its channels, its health check\'s ' +
        'schedule and its results.',
        '<button type="button" class="btn btn-sm btn-primary" data-act="move">Move it to a channel collection</button> ' +
        '<button type="button" class="btn btn-sm" data-act="mute" data-mute="collection">Keep it here</button>');
    } else if (G.moveOffer === 'test_only' && WARN.is_source && !moveLater && !muted.has('collection')) {
      html = noticeHtml(`${icon('collection')} Most of these channels are only being tested`,
        'Recording is off on them, so nothing records from them. Move them to a channel collection and ' +
        'this page is about the channels you record from. Their health check goes on, on the same schedule.',
        '<button type="button" class="btn btn-sm btn-primary" data-act="move">Move them to a channel collection</button> ' +
        '<button type="button" class="btn btn-sm" data-act="move-later">Not now</button>');
    }
    set('gd-move-banner', html);
  }

  function renderBanners() {
    if (!WARN) return;
    const muted = new Set(WARN.muted || []);
    const strategy = strategyValue();
    const label = groupStrategyLabel(strategy);
    const fmt = G.lockLabel || G.referenceLabel || 'unknown';
    const set = (id, html) => {
      const el = byId(id);
      if (!el) return;
      el.style.display = html ? '' : 'none';
      if (html) el.innerHTML = html;
    };

    // A member on another format than the one pinned by hand says so on its own row (the
    // Format mismatch pill); the page has no banner for it any more (dev/changelog/2199).

    // §15.2: every willing member filtered out. The recording is NOT skipped - it runs
    // from the best-ranked enabled member and says so. This banner is one of the two
    // voices; the other (the recording's own RECORDING_FORMAT_OVERRIDE event) is
    // unaffected by hiding it, which its tooltip says out loud.
    let override = '';
    if (WARN.format_warns && WARN.format_override && !muted.has('override')) {
      const who = WARN.override_member_name || 'the highest-ranked channel';
      const at = WARN.override_member_format
        ? ` at ${escHtml(WARN.override_member_format)}` : '';
      override = noticeHtml(`${icon('blocking')} No channel matches the merged channel format`,
        `All ${counted(WARN.recording_count, 'recording-enabled channel')} report a format other ` +
        `than <strong>${escHtml(fmt)}</strong>. ChannelBin will still record rather than skip: ` +
        `the next recording runs from <strong>${escHtml(who)}</strong>${at}, and the recording ` +
        'itself will say so on its detail page.',
        `${strategyBtn('Change the format strategy')} ` +
        muteBtn('override', "The recording's own record is unaffected by hiding this."));
    }
    set('gd-override-banner', override);
    renderMoveOffer(muted, set);

    // EPG mismatch (§8). Warn, never block - and only for a group already in the guide,
    // because that is the only state in which two schedules would actually paint one row.
    let epg = '';
    const ids = WARN.epg_ids || [];
    // The warning and what it means, then the buttons; Review members lists the ids
    // (dev/changelog/2199).
    if (G.inGuide && ids.length > 1 && !muted.has('epg')) {
      epg = noticeHtml(`${icon('warning')} These channels carry different EPG data`,
        'This merged channel fills one guide row per program from whichever channel wins, so ' +
        `${ids.length} different program schedules would paint one row. The listings would ` +
        'look plausible and be wrong.',
        '<button type="button" class="btn btn-sm" data-act="review-members" data-review="epg">' +
        'Review channels</button> ' +
        // The What's On card answers what the tally cannot: whether the ids carry different
        // programs or the same ones (dev/changelog/1324). Offered only where it is drawn.
        (byId('sched-card')
          ? '<button type="button" class="btn btn-sm" data-act="compare-schedules">Compare schedules</button> '
          : '') +
        muteBtn('epg', 'For when you know these feeds are the same channel even though their EPG ids differ.'));
    }
    set('gd-epg-banner', epg);
    // Shown once above the whole stack whenever any of the three banners above needs it,
    // rather than repeated inside each one - DESIGN-channel-groups-model.md:1108. The
    // unmonitored banner is mutable too but stays off this gate on purpose: the note
    // describes an invalid recording configuration, and missing health-check coverage is
    // not one (dev/changelog/1048).
    set('gd-banner-explainer', (override || epg) ? bannerNote() : '');

    // The no-winner state, shown while it is TRUE rather than only in the one
    // GROUP_FORMAT_STRATEGY_BLOCKED event written on the way into it. Right after a
    // database wipe every group is here, so a banner that appeared only at the
    // transition would be missing for exactly the people who need it. Not mutable:
    // nobody chose this state, and it is the reason the group is not doing what its
    // settings say it does.
    let noWinner = '';
    if (WARN.no_winner) {
      noWinner = '<div class="notice-banner-body"><span class="notice-banner-title">' +
        `"${escHtml(label)}" could not choose a format.</span><div class="notice-banner-sub">` +
        `${escHtml(WARN.no_winner_rationale || '')} Nothing is filtered while that is true, so ` +
        'the merged channel records from whichever channel ranks highest.</div></div>';
    }
    const nw = byId('gd-nowinner-banner');
    if (nw) {
      nw.className = 'notice-banner notice-banner-warn';
      nw.style.display = noWinner ? '' : 'none';
      if (noWinner) nw.innerHTML = noWinner;
    }

    // §15's invariant, breached. Only reachable down the paths that cannot ask - a bulk
    // delete of channels the provider dropped, or a dedup transfer on another group - so
    // the row is deliberately still here and this says why rather than pretending
    // otherwise. Not mutable: this is the explanation for why the group cannot do what
    // its settings say, which §16.2 keeps out of the hide-able set.
    let broken = '';
    if (WARN.guide_broken) {
      broken = noticeHtml(`${icon('blocking')} In the TV Guide with nothing to record from`,
        'No channel of this merged channel is switched on for recording, so its guide row cannot ' +
        'produce a file. The row is still here on purpose - pulling it without asking is ' +
        'not something ChannelBin does - but a recording started from it now has no ' +
        'channel to use.',
        '<button type="button" class="btn btn-sm btn-primary" data-act="walkthrough">Set up recording</button> ' +
        '<button type="button" class="btn btn-sm" data-act="guide-toggle">Remove from the TV Guide</button>');
    }
    set('gd-broken-banner', broken);

    // Drift coverage. Rendered here rather than by the template so it follows the Health
    // check switches, which move without a reload (dev/changelog/757). Mutable since
    // dev/changelog/1048: leaving members off every check is a setup a user can choose on
    // purpose, which is the test 16.2 applies.
    let unmon = '';
    const un = WARN.unmonitored_count || 0;
    if (un && !muted.has('unmonitored')) {
      unmon = noticeHtml(`${icon('warning')} ${counted(un, 'channel')} not monitored`,
        `No active recurring health check covers ${un === 1 ? 'it' : 'them'}, so a ` +
        'provider-side resolution or frame-rate change will not be re-checked automatically.' +
        ' <a href="#" data-act="schedule">Schedule this merged channel\'s health check</a>.',
        muteBtn('unmonitored', 'For a merged channel you check by hand, or whose extra channels are only spares.'));
    }
    set('gd-unmonitored-banner', unmon);
  }

  // §16.2's "fix" half: every banner that names a problem with the members has to be able to
  // put them in front of you. The mockup left this as a placeholder toast because a mockup has
  // no member list to filter; here it filters the real one to the recording-enabled members -
  // exactly the set every one of these banners is counting - and scrolls to it. A button that
  // only explained itself would be the dead knob §16.1 refuses one control down.
  //
  // The target says WHICH set, because the button is shared and the banners are not asking
  // the same question. Everything §16 counts is recording-enabled, so that is the floor on
  // every target; the EPG banner adds the ids it named, and turns on the column that shows
  // them - a filter chip reading "EPG id: x" over a table with no such column names the
  // answer without showing it (dev/changelog/898).
  // The EPG banner's Compare schedules: the What's On card, which the user may have hidden
  // with Customize sections - said, rather than a button that scrolls to nothing.
  // A banner sits above the tabs, so its button opens the tab its target is on first.
  function goTab(id) {
    const strip = byId('gd-tabs');
    if (strip && strip.tabsSelect) strip.tabsSelect(id, false);
  }

  function showScheduleCard() {
    const card = byId('sched-card');
    if (!card) return;
    goTab('whatson');
    card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function reviewMembers(target) {
    // Replaces whatever was filtered rather than adding to it: the banner is naming one
    // specific set, so the list has to end up showing that set and not an intersection
    // with something left on from earlier. The chip it leaves behind is what says so.
    filterBar.clear();
    // The duplicates banner counts every repeat whatever its switches say, so its Show is
    // the one target without the recording-enabled floor.
    if (target === 'dup') {
      filterBar.toggle('dup', 'repeat');
    } else {
      filterBar.toggle('rec', 'on');
    }
    let revealed = false;
    if (target === 'epg') {
      // Every id the banner counted, never a subset: "all but the most common" would read as
      // the mismatch, but it would also hide members the banner just counted. Narrowing from
      // here is a chip away; the banner no longer lists the ids one by one
      // (dev/changelog/2199).
      epgValues().filter(o => o.v !== EPG_NONE).forEach(o => filterBar.toggle('epg', o.v));
      if (!fieldOn('epg')) { toggleField('epg', true); revealed = true; }
    }
    searchTerm = '';
    const box = byId('gd-search');
    if (box) box.value = '';
    // apply() redraws the chips and the list from the one state; the column it turned on put
    // its own checkbox back in agreement through the picker.
    filterBar.apply();
    if (revealed) {
      // Turning a column on is a stored preference this button changed on the user's
      // behalf, and a display setting that moves with nothing said is the silence this app
      // exists to refuse. It stays on afterwards, like any other column: the Columns menu
      // is where it goes back off.
      showToast('Filtered the channel list, and turned on the EPG id column so you can see ' +
        'which channel carries which. Turn it back off under Columns.');
    }
    goTab('channels');
    const card = document.querySelector('[data-section="channels"]');
    if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function muteWarning(kind) {
    jsonFetch(api('warnings'), {
      method: 'POST',
      body: JSON.stringify({ warnings: { [kind]: false } }),
    }).then(data => {
      WARN.muted = data.muted;
      renderBanners();
      syncWarnSwitches();
      showToast('Hidden for this merged channel. Turn it back on under Settings > Warnings - nothing ' +
        'about the merged channel itself has changed.');
    }).catch(err => showToast(err.message || 'Could not hide that warning.', { type: 'error' }));
  }

  // ── Duplicates ────────────────────────────────────────────────────────────
  // Sole updater for #gd-dup-banner. A copy of a channel on another account is not a
  // duplicate to warn about: it is the same channel on one row, and a group falls back to
  // that account's copy anyway (dev/changelog/1893). What is left to warn about is a second
  // row on an account that already has the channel: the same stream through the same
  // connection, which adds no backup.

  // The sets Remove duplicates is handed: only the rows that repeat on one account, each
  // set starting on that account's first row.
  function repeatSets() {
    const out = [];
    allStreams().forEach(st => accountsOf(st).forEach(rows => {
      if (rows.length < 2) return;
      const full = DUP_GROUPS.find(g => (g.channels || []).some(c => c.channel_id === rows[0].channel_id));
      if (!full) return;
      const ids = rows.map(r => r.channel_id);
      // Starts on the row the group records from, so taking the default never changes
      // which feed it records.
      const keep = rows.find(r => r.recording_enabled) || rows[0];
      out.push({ ...full, suggested_keep_id: keep.channel_id, channels: full.channels.filter(c => ids.includes(c.channel_id)) });
    }));
    return out;
  }

  function renderDupBanner() {
    const el = byId('gd-dup-banner');
    if (!el) return;   // a game's page lists every copy on purpose, and has no banner for them
    const repeats = allStreams().reduce((n, st) => n + repeatRows(st).length, 0);
    const kebab = byId('gd-kebab-dedup');
    if (kebab) kebab.disabled = G.isSystem || !repeats;
    if (!repeats) { el.style.display = 'none'; return; }
    const where = G.hasChannel ? 'in this merged channel' : 'in this health check';
    // The TV Guide's check works out its own channels, so there is nothing to remove
    // here - the fix is in Browse, where the channels themselves live.
    const action = G.isSystem
      ? `<a class="btn btn-sm" href="${escHtml(G.browseUrl)}">Manage in Browse</a>`
      : '<button type="button" class="btn btn-sm btn-danger-outline" data-act="dedup">Remove duplicates&hellip;</button>';
    el.className = 'notice-banner notice-banner-warn';
    el.innerHTML = `<div class="notice-banner-body"><div class="notice-banner-title">` +
      `${icon('warning')} ${counted(repeats, 'row')} ${where} ${repeats === 1 ? 'repeats' : 'repeat'} a channel on an account that already has it</div>` +
      `<div class="notice-banner-sub">A second row on the same account is the same stream through the same connection, so it adds no backup.</div></div>` +
      '<button type="button" class="btn btn-sm" data-act="review-members" data-review="dup">Show</button>' + action;
    el.style.display = '';
  }

  // What "remove" means differs per page state, and dup-modal.js makes every caller
  // spell it out for exactly that reason.
  // The dedup submit, named rather than inline so §15's confirm can re-run the identical
  // removal list. Removing duplicates empties the recording-enabled set as surely as
  // unticking them does, so it takes the same gate - and the retry must resubmit exactly
  // what the user reviewed, not a set recomputed from a table that has since refreshed.
  function submitDedup(removals, transfer, confirmed) {
    const req = G.hasChannel
      ? jsonFetch(api('members/remove'), {
          method: 'POST', body: JSON.stringify({ removals, transfer, confirm: !!confirmed }),
        })
      : jsonFetch(jobApi('remove-duplicates'), {
          method: 'POST', body: JSON.stringify({ removals, transfer }),
        });
    return req.then((resp) => {
      refreshRows();
      if (resp && resp.left_guide) {
        showToast(`${G.groupName} has left the TV Guide - the duplicates you removed were ` +
          'the only channels switched on for recording' +
          (resp.cancelled_recordings
            ? `, and ${counted(resp.cancelled_recordings, 'scheduled recording')} was cancelled.`
            : '.'), { type: 'warning' });
      }
      return { ok: true };
    }).catch(e => {
      if (handleInvariantError(e, () => submitDedup(removals, transfer, true), () => {})) {
        // Handled: the dialog now owns the outcome, so the modal closes rather than
        // showing an error beside a question the user is already being asked.
        return { ok: true };
      }
      return { error: e.message || 'Request failed.' };
    });
  }

  function openDedup() {
    const sets = repeatSets();
    if (!sets.length) { showToast('No duplicate channels here - nothing to review.', { type: 'error' }); return; }
    // Joining a group no longer takes a channel out of the guide (dev/changelog/751), so
    // leaving one puts nothing back there and the intro does not say it does.
    const intro = G.hasChannel
      ? 'Each of these is a channel this merged channel holds twice on one account. The row you do not ' +
        'keep is removed from <strong>this merged channel</strong> and its health check, not deleted - it ' +
        'stays in your channel list.'
      : 'The channels you don\'t keep are removed from <strong>this health check</strong> only, along ' +
        'with their test history here. They are not deleted &mdash; they stay in your channel list and ' +
        'in the TV Guide unless you choose otherwise below.';
    openDupModal({
      groups: sets,
      showGuideChoice: !G.hasChannel,
      introHtml: intro,
      submitLabel: `Keep selected, remove ${dupSetsSummary(sets).extras}`,
      onSubmit: (removals, transfer) => submitDedup(removals, transfer, false),
    });
  }

  // ── Missing channels ────────────────────────────────────────────────────────
  // Sole updater for #gd-missing-banner. A missing channel is one the provider has
  // stopped sending in a sync for a while (channel_lifecycle_state() 'missing') -
  // scoped delete of the same mechanism channel search's own "Delete Missing
  // Channels" uses, via the shared static/js/missing-modal.js (dev/changelog/653).

  // Sole updater for #gd-stranded-banner: members their account's last sync did not list,
  // how many have a replacement waiting, and the way to the review (section 9).
  function renderStrandedBanner() {
    const el = byId('gd-stranded-banner');
    if (!el) return;
    const ids = Object.keys(STRANDED);
    if (!ids.length) { el.style.display = 'none'; return; }
    const n = ids.length;
    const ready = ids.filter(id => STRANDED[id].matches.length).length;
    const recOn = ids.filter(id => (rowById(Number(id)) || {}).recording_enabled).length;
    let sub;
    if (!ready) sub = 'No channel carries the same stream yet.';
    else if (ready === n) sub = `${n === 1 ? 'It has' : 'Each has'} a replacement waiting.`;
    else sub = `${ready} ${ready === 1 ? 'has' : 'have'} a replacement waiting.`;
    if (recOn) sub += ` ${recOn} of them ${recOn === 1 ? 'has' : 'have'} Recording on.`;
    if (ready) sub += ' Nothing moves until you accept.';
    el.className = 'notice-banner notice-banner-warn';
    el.innerHTML =
      `<div class="notice-banner-body">` +
      `<div class="notice-banner-title">${icon('warning')} ${counted(n, 'channel')} in this merged channel ` +
      `${n === 1 ? 'was' : 'were'} not in the last sync</div>` +
      `<div class="notice-banner-sub">${escHtml(sub)}</div></div>` +
      `<a class="btn btn-sm" href="${escHtml(G.replacementsUrl)}">Replacements ${icon('forward')}</a>`;
    el.style.display = '';
  }

  function renderMissingBanner() {
    const el = byId('gd-missing-banner');
    if (!el) return;   // a game's page: its rows carry the Missing badge, with no banner
    const kebab = byId('gd-kebab-missing');
    if (kebab) kebab.disabled = !MISSING_CHANNELS.length;
    if (!MISSING_CHANNELS.length) { el.style.display = 'none'; return; }

    const where = G.hasChannel ? 'in this merged channel' : 'in this health check';
    el.className = 'notice-banner notice-banner-warn';
    el.innerHTML =
      `<div class="notice-banner-body">` +
      `<div class="notice-banner-title">${icon('warning')} ${counted(MISSING_CHANNELS.length, 'channel')} ${where} ` +
      `no longer seen in a provider sync</div>` +
      `<div class="notice-banner-sub">Still listed here, but the provider has stopped sending ` +
      `${MISSING_CHANNELS.length === 1 ? 'it' : 'them'} for a while.</div></div>` +
      `<button type="button" class="btn btn-sm btn-danger-outline" data-act="delete-missing">Delete missing channels&hellip;</button>`;
    el.style.display = '';
  }

  // Channels of the group that no account carries any more. They have no row to draw, so
  // they are counted here, where they can be removed.
  function renderUncarriedBanner() {
    const el = byId('gd-uncarried-banner');
    if (!el) return;
    if (!UNCARRIED) { el.style.display = 'none'; return; }
    el.className = 'notice-banner notice-banner-warn';
    el.innerHTML =
      `<div class="notice-banner-body">` +
      `<div class="notice-banner-title">${icon('warning')} ${counted(UNCARRIED, 'channel')} in this merged channel ` +
      `${UNCARRIED === 1 ? 'is' : 'are'} on none of your accounts right now</div>` +
      `<div class="notice-banner-sub">No account carries ${UNCARRIED === 1 ? 'it' : 'them'}, so nothing records or checks ` +
      `${UNCARRIED === 1 ? 'it' : 'them'}. ${UNCARRIED === 1 ? 'It starts' : 'They start'} working again if a sync lists the stream.` +
      `${uncarriedNames()}</div></div>` +
      `<button type="button" class="btn btn-sm btn-danger-outline" data-act="remove-uncarried">Remove ${UNCARRIED === 1 ? 'it' : 'them'}</button>`;
    el.style.display = '';
  }

  // Each by the name its lineup gives it, linked to its own page. A long list names the
  // first few and counts the rest; the page they open lists nothing else about the group.
  const UNCARRIED_NAMED = 6;
  function uncarriedNames() {
    if (!UNCARRIED_LIST.length) return '';
    const links = UNCARRIED_LIST.slice(0, UNCARRIED_NAMED).map((c) =>
      `<a href="${G.providerChannelUrlBase}${Number(c.id)}">${escHtml(c.name)}</a>`);
    const more = UNCARRIED_LIST.length - links.length;
    return `<br>${links.join(', ')}${more > 0 ? ` and ${more} more` : ''}`;
  }

  function removeUncarried() {
    confirmModal({
      title: 'Remove channels none of your accounts carries',
      message: `${counted(UNCARRIED, 'channel')} will be taken out of ${G.groupName}. Nothing else is deleted.`,
      confirmLabel: 'Remove',
    }).then((ok) => {
      if (!ok) return;
      jsonFetch(api('members/remove-uncarried'), { method: 'POST', body: '{}' })
        .then((resp) => { showToast(`${counted(resp.removed, 'channel')} removed from ${G.groupName}.`); refreshRows(); })
        .catch(e => showToast(e.message || 'Request failed.', { type: 'error' }));
    });
  }

  function openDeleteMissing() {
    if (!MISSING_CHANNELS.length) { showToast('No missing channels here.', { type: 'error' }); return; }
    openMissingModal({
      title: 'Delete Missing Channels',
      scopeText: G.hasChannel ? 'in this merged channel' : 'in this health check',
      previewUrl: `${G.missingPreviewUrl}?${new URLSearchParams(G.missingScope)}`,
      deleteUrl: G.missingDeleteUrl,
      deleteBody: { ...G.missingScope },
      onDone: () => refreshRows(),
    });
  }

  // The phone bulk sheet's scoped counterpart to openDeleteMissing() above - the
  // selection narrows WHICH of this group's channels are considered, exactly as
  // static/js/channel-search.js's own selection-delete does against the same shared
  // modal (dev/changelog/772). group_id is sent alongside channel_ids, not instead of
  // it: without it, being a member of THIS group would itself count as "in a group" and
  // block every row, since only group_id carries the exemption for the group the request
  // is already scoped to. The server intersects the two rather than letting either win.
  // Which of the selection the server already flagged missing (r.lifecycle, from the lookup the
  // banner counts from): what openDeleteMissingSelected() acts on, and whether the bulk bar
  // offers it at all.
  function selectedMissingIds() {
    return selectedVisibleIds().filter((id) => {
      const r = rowById(id);
      return r && r.lifecycle === 'missing';
    });
  }

  function openDeleteMissingSelected() {
    const ids = selectedMissingIds();
    if (!ids.length) { showToast('None of the selected channels are missing.', { type: 'error' }); return; }
    openMissingModal({
      title: 'Delete Missing Channels',
      scopeText: 'from your selection',
      emptyText: 'None of the selected channels can be deleted right now.',
      previewUrl: `${G.missingPreviewUrl}?${new URLSearchParams(G.missingScope)}&channel_ids=${ids.join(',')}`,
      deleteUrl: G.missingDeleteUrl,
      deleteBody: { ...G.missingScope, channel_ids: ids },
      onDone: () => { selected.clear(); refreshRows(); },
    });
  }

  // ── The Settings tab (design/standard.md 4.14) ────────────────────────────
  // One list in one card: Basic and Advanced at its top, a band per subject, a row per
  // setting with its default and, once it differs, "Changed from default". Every control saves
  // the moment it changes, through its own endpoint, so one failing never takes another with
  // it; a failed save puts the control back and says why. Nothing here reloads the page: a
  // save redraws what it moves (the banners, the Format card, the health check's card).
  // Basic is the strategy, the schedule and the recording profile (mockup 88's picks, each
  // a setting most people change, DESIGN.md 15.9); everything else is Advanced.

  // fieldRow() lives in util.js and is the dialogs' row; this list draws util.js settingRow().

  // The bucket table comes from the server (GET /format-plan) through format-plan.js. The
  // approved mockup reimplemented the whole bucket engine in JS because a mockup has no
  // server; the shipped page must not, or the table and the lock can disagree about which
  // format won.
  const fmtEdit = { strategy: null, pin: null, plan: null, planState: 'loading' };
  const DEFAULT_STRATEGY = 'highest_score';
  let setView = G.settingsView === 'advanced' ? 'advanced' : 'basic';
  // What the schedule was when last saved, so a change that lands back on it posts nothing:
  // a reschedule resumes a paused check, is refused while the check runs, and puts a skipped
  // run back (dev/changelog/1928).
  let schedSaved = null;
  let gdSched = null;
  let schedTimer = null;
  let delTimer = null;
  // The newest strategy pick: an older save resolving after it must not undo it.
  let strategySeq = 0;

  // How many members have a measured format at all. The format summary needs it to tell
  // "measures a different format, so it is skipped" apart from "never tested, so it is
  // still eligible" - the two behave differently and one number covering both was wrong
  // in the direction that matters (dev/changelog/757).
  //
  // Taken from the plan, not from ROWS: the plan counts the lock population over each
  // member's own latest test exactly as the engine does, and the rows list every member,
  // so counting them here answered a different question than the sentence it appears in
  // (dev/changelog/890).
  function measuredMemberCount() {
    return fmtEdit.plan ? fmtEdit.plan.rank_measured : null;
  }

  const switchHtml = (attrs, on) => `<label class="switch"><input type="checkbox" autocomplete="off" ${attrs}${on ? ' checked' : ''}>` +
    '<span class="knob"></span></label>';
  const setBlock = (key, title, tier, rows) => `<div class="set-block" data-set-block="${key}" data-tier="${tier}">` +
    `<div class="band"><span class="band-name">${escHtml(title)}</span><span class="band-n"></span></div>${rows}</div>`;

  // The Format band's rows. Redrawn on every strategy change (the help text, the Pinned
  // format row and the bucket table's winner marker all move with it), so it has a host of its
  // own - the Health check band hosts the mounted schedule fields and is never rebuilt.
  function drawFormatBlock() {
    const host = byId('gd-set-format');
    if (!host) return;
    // Settings edits a group that already records; the walkthrough is what promotes one
    // (dev/changelog/1077). On a group no member of which has Recording on, a strategy
    // picker would promise "Records from N of M members" for a group that records from
    // nobody, so the row says the state in one sentence and offers the one door. The server
    // refuses a format write on such a group with `needs_promotion`, so this is the
    // convenience and not the gate.
    if (needsPromotion()) {
      host.innerHTML = settingRow({
        id: 'strategy', tier: 'basic', label: 'Format strategy',
        desc: 'No channel here is switched on for recording, so it is a health check and has no ' +
          'format to choose yet. Setting up recording asks which format it should be and which ' +
          'channels it may record from, in one step.',
        control: '<button type="button" class="btn btn-primary btn-sm" id="gd-setup-recording">Set up recording&hellip;</button>',
      });
      syncTierBar();
      return;
    }
    const strategy = fmtEdit.strategy;
    const manages = groupStrategyManagesFormat(strategy);
    // The format the group's DATA points at, never its lock: "Healthiest member's format"
    // offered back the group's own lock once while the healthiest member measured another
    // (dev/changelog/890).
    const derived = G.derivedReferenceLabel || null;
    const plan = fmtEdit.plan;
    const opts = fmtEdit.planState === 'loading'
      ? '<option>Loading&hellip;</option>'
      : GROUP_FORMAT_STRATEGIES.map(([key]) =>
        `<option value="${key}"${key === strategy ? ' selected' : ''}>` +
        `${escHtml(formatPlanOptionLabel(plan, key, derived))}</option>`).join('');
    let h = settingRow({
      id: 'strategy', tier: 'basic', label: 'Format strategy',
      desc: 'Which video format this merged channel records in, so a recording never changes format partway. ' +
        'Re-chosen after every health check run, so the format follows the data.' +
        // `.none` colors the sentence as a warning for the one value that enforces nothing:
        // the one thing about this control a person can get wrong quietly.
        `<div class="gd-strategy-help${manages ? '' : ' none'}">${escHtml(groupStrategyHelp(strategy))}</div>`,
      def: groupStrategyLabel(DEFAULT_STRATEGY), changed: strategy !== DEFAULT_STRATEGY,
      control: `<select id="gd-strategy" aria-label="Format strategy"${fmtEdit.planState === 'loading' ? ' disabled' : ''}>${opts}</select>`,
    });
    // `manual` is the one value that needs a second control: without it the strategy could be
    // set to "Pinned format" with no way to say to what.
    if (strategy === 'manual') {
      h += settingRow({
        id: 'pin', tier: 'basic', sub: true, label: 'Pinned format',
        desc: 'The format this merged channel is locked to. Nothing moves it: not a health check run, not a provider change.',
        control: formatPlanPinSelect('gd-pin', plan, fmtEdit.pin),
      });
    }
    // The sentence that summarizes the whole three-layer story, kept where the choice is made
    // rather than only in the design doc.
    h += settingRow({
      tier: 'basic', full: true, label: 'What it means today',
      desc: escHtml(formatPlanSummary(plan, strategy, fmtEdit.pin, derived, ROW_TOTAL, measuredMemberCount())) +
        (manages && fmtEdit.planState === 'ready'
          ? `<div class="cg-auto-details">${formatPlanTable(plan, strategy, fmtEdit.pin, derived)}</div>` : '') +
        (fmtEdit.planState === 'error'
          ? '<p class="text-muted">The measured formats could not be loaded, so the table is unavailable. ' +
            'The strategy itself still saves.</p>' : '') +
        '<p><strong>Format lock filters, health score ranks.</strong> The lock protects you within one ' +
        'recording; the strategy chooses between recordings.' +
        (manages ? ' Nothing is switched off for you: a channel whose format does not match is passed over ' +
          'when a recording picks one, keeps its switches as you set them, and is picked again by itself ' +
          'once its format matches.' : '') + '</p>',
    });
    host.innerHTML = h;
    syncTierBar();
  }

  // The schedule's own row under Schedule: the one-off or recurring picker, and a line saying
  // when what is on screen is not saved yet (a run with no time picked).
  function schedWait(msg) {
    const el = byId('gd-sched-wait');
    if (!el) return;
    el.textContent = msg || '';
    el.hidden = !msg;
  }

  function renderSettingsTab() {
    const host = byId('gd-settings-body');
    if (!host) return;
    const s = G.schedule || { mode: 'manual' };
    let h = settingsTierBar(setView, 0);
    if (G.hasChannel) h += setBlock('format', 'Format', 'basic', '<div id="gd-set-format"></div>');
    h += setBlock('check', 'Health check', 'basic',
      settingRow({
        id: 'sched', tier: 'basic', label: 'Schedule',
        desc: `When ${G.isSystem ? 'the TV Guide' : 'this merged channel'}'s channels are tested: ` + 'no automatic run (start it yourself from Test now), ' +
          'once at a date and time, or on a day and time each week. Runs are queued, so a check never ' +
          'competes with a recording for the same feed.',
        def: 'None', changed: s.mode !== 'manual',
        control: '<select id="gd-sched-mode" aria-label="Schedule">' +
          `<option value="manual"${s.mode === 'manual' ? ' selected' : ''}>None</option>` +
          `<option value="once"${s.mode === 'once' ? ' selected' : ''}>One time</option>` +
          `<option value="recur"${s.mode === 'recur' ? ' selected' : ''}>Recurring</option></select>`,
      }) +
      settingRow({
        id: 'sched-when', tier: 'basic', sub: true, label: 'When', hide: s.mode === 'manual',
        desc: 'In your display time zone. <span class="text-warning" id="gd-sched-wait" hidden></span>',
        control: '<div id="gd-sched-fields"></div>',
      }) +
      settingRow({
        id: 'profile', tier: 'advanced', label: 'Test profile',
        desc: 'How long each channel is watched and how strict the pass thresholds are. Longer profiles catch ' +
          `stalls a short one misses, at the cost of a longer run. Profiles are edited under <a href="${escHtml(G.profilesUrl)}">` +
          'Health check profiles</a>.',
        def: G.noProfile, changed: G.profileId != null,
        control: '<select id="gd-profile" aria-label="Test profile"><option value="">' + escHtml(G.noProfile) + '</option>' +
          G.profiles.map((p) => `<option value="${p.id}"${p.id === G.profileId ? ' selected' : ''}>${escHtml(p.name)}</option>`).join('') +
          '</select>',
      }));
    if (G.hasChannel && G.defaultProfile) {
      const dp = G.defaultProfile;
      h += setBlock('recording', 'Recording', 'basic', settingRow({
        id: 'rec-profile', tier: 'basic', label: 'Default recording profile',
        desc: 'Picked first when you record a show from this merged channel\'s TV Guide row or from Search; you can still ' +
          'change it for each recording. None falls back to the default profile of the channel it would ' +
          `record from. Profiles are edited under <a href="${escHtml(G.recordingProfilesUrl)}">Recording profiles</a>.`,
        def: 'None', changed: dp.profile_id != null,
        control: '<select id="gd-rec-profile" aria-label="Default recording profile"><option value="">None</option>' +
          G.recordingProfiles.map((p) => `<option value="${p.id}"${p.id === dp.profile_id ? ' selected' : ''}>${escHtml(p.name)}</option>`).join('') +
          '</select>',
      }));
    }
    if (G.hasChannel && G.guideListings) {
      const gl = G.guideListings;
      const members = ROWS.slice().sort((a, b) => a.channel_name.localeCompare(b.channel_name));
      h += setBlock('guide', 'TV Guide', 'advanced', settingRow({
        id: 'listings', tier: 'advanced', label: 'Guide listings from',
        desc: 'Which channel\'s listings the merged channel\'s TV Guide row shows. Automatic takes the channel it ' +
          'would record from; pick another when it carries more days of guide data, or better data. This only ' +
          'changes what the row shows, and any time the chosen listings miss is filled from the other channels.' +
          (gl.stale ? ' <span class="text-warning" id="gd-listings-stale">The channel you picked is no longer in this merged channel, ' +
            'so the row is back on Automatic until you pick again.</span>' : ''),
        def: 'Automatic', changed: gl.channel_id != null || !!gl.stale,
        control: '<select id="gd-listings" aria-label="Guide listings from">' +
          // A stale pin is still stored, so Automatic has to be a change that clears it.
          (gl.stale ? '<option value="stale" selected>The channel you picked (no longer here)</option>' : '') +
          '<option value="">Automatic</option>' +
          members.map((r) => `<option value="${r.channel_id}"${r.channel_id === gl.channel_id ? ' selected' : ''}>` +
            `${escHtml(r.channel_name)}${r.account_name ? ` (${escHtml(r.account_name)})` : ''}</option>`).join('') +
          '</select>',
      }));
    }
    // The way back for every warning hidden from its banner. Without it, "Hide this warning"
    // is a one-way door - and there are four of them, so the band is built from the list.
    if (G.hasChannel && WARN) {
      const muted = new Set(WARN.muted || []);
      h += setBlock('warnings', 'Warnings', 'advanced', WARN_SETTINGS.map(([kind, label, meta]) => settingRow({
        id: `warn-${kind}`, tier: 'advanced', label, desc: escHtml(meta), def: 'On', changed: muted.has(kind),
        control: switchHtml(`data-warn="${kind}" aria-label="${escHtml(label)}"`, !muted.has(kind)),
      })).join(''));
    }
    if (G.hasChannel) {
      const at = G.deleteAt ? dateToTzInputValue(new Date(`${G.deleteAt}Z`), displayTz()) : '';
      const rules = (G.autoRules || []).length
        ? ` ${G.autoRules.length === 1 ? 'The auto-record rule' : 'The auto-record rules'} ` +
          `${G.autoRules.map((n) => `"${escHtml(n)}"`).join(', ')} ${G.autoRules.length === 1 ? 'names' : 'name'} this merged channel; ` +
          'once it is gone, it records nothing from it.'
        : '';
      h += setBlock('delete', 'Delete date', 'advanced',
        settingRow({
          id: 'del', tier: 'advanced', label: 'Delete this merged channel on a date',
          desc: 'For a merged channel made for one event. It and its health check go at the time you pick; its channels ' +
            'stay as they are. A check or a recording from it running then is let finish first, and a recording from ' +
            `it scheduled for later keeps the merged channel until you decide.${G.inGuide ? ' Its TV Guide row goes with it.' : ''}${rules}`,
          def: 'Off', changed: !!G.deleteAt,
          control: switchHtml('id="gd-del" aria-label="Delete this merged channel on a date"', !!G.deleteAt),
        }) +
        settingRow({
          id: 'del-at', tier: 'advanced', sub: true, label: 'Delete on', hide: !G.deleteAt,
          desc: 'In your display time zone. <span class="text-warning" id="gd-del-wait" hidden>Pick when to delete it.</span>',
          control: `<input type="datetime-local" id="gd-del-at" aria-label="Delete on" value="${escHtml(at)}">`,
        }));
    }
    host.innerHTML = h;
    syncTierBar();

    if (G.hasChannel && !needsPromotion()) {
      fmtEdit.strategy = strategyValue();
      fmtEdit.pin = G.lockLabel || G.referenceLabel || null;
      fmtEdit.plan = null;
      fmtEdit.planState = 'loading';
      fetchFormatPlan(G.groupId)
        .then((plan) => { fmtEdit.plan = plan; fmtEdit.planState = 'ready'; })
        .catch(() => { fmtEdit.planState = 'error'; })
        // Redrawn either way: a picker stuck on "Loading..." because the plan failed would
        // make the setting unreachable over a table that only explains it.
        .then(drawFormatBlock);
    }
    drawFormatBlock();

    // The shared one-off or recurring picker (static/js/schedule-fields.js), one copy of that
    // logic, shared with check-modal.js's schedule block.
    gdSched = mountScheduleFields({ host: byId('gd-sched-fields'), templateId: 'gd-schedule-fields', prefix: 'gdsched' });
    gdSched.prefill({
      oneoff_value: s.oneoff_value, oneoff_utc: s.oneoff_utc,
      recur_day: s.recur_day, recur_time: s.recur_time, use_window: s.use_window,
    });
    gdSched.setMode(s.mode === 'manual' ? 'recur' : s.mode);
    schedSaved = { mode: s.mode, payload: s.mode === 'manual' ? null : JSON.stringify(gdSched.payload()) };
    // Typing a time fires on every keystroke, so a save waits for a pause in it.
    gdSched.onChange(() => { clearTimeout(schedTimer); schedTimer = setTimeout(saveSchedule, 700); });
  }

  // Basic or Advanced: which rows show, the band counts, and the line under the switch.
  function syncTierBar() {
    const card = byId('gd-settings');
    if (!card) return;
    card.dataset.view = setView;
    syncSettingsBands(card, setView, (el) => Array.from(el.querySelectorAll('.frow:not(.full):not(.sub)')));
  }

  function setTierView(view, keep) {
    setView = view === 'advanced' ? 'advanced' : 'basic';
    syncTierBar();
    if (!keep) return;
    jsonFetch('/api/user-prefs/group_detail_settings_view', { method: 'POST', body: JSON.stringify({ value: setView }) })
      .catch(() => showToast('Could not keep that view for next time.', { type: 'error' }));
  }

  // The tab, scrolled to one band and lit up a moment: the Format card's link, the delete
  // banner's Change date, the menu's Schedule health check and ?settings=<block>. A band that
  // only Advanced shows opens Advanced for this visit, without keeping it.
  function openSettings(focus) {
    const strip = byId('gd-tabs');
    if (strip && strip.tabsSelect) strip.tabsSelect('settings', false);
    // `focus` is the address's own ?settings=, so it is never put into a selector as it came.
    const want = focus === 'schedule' ? 'check' : focus;
    const block = focus && Array.from(document.querySelectorAll('[data-set-block]'))
      .find((el) => el.dataset.setBlock === want);
    if (!block) return;
    if (block.dataset.tier === 'advanced' && setView !== 'advanced') setTierView('advanced', false);
    block.classList.add('hi');
    if (block.scrollIntoView) block.scrollIntoView({ block: 'start', behavior: 'smooth' });
    setTimeout(() => block.classList.remove('hi'), 2400);
  }

  const markChanged = (id, on) => {
    const row = document.querySelector(`#gd-settings [data-frow="${id}"]`);
    if (row) row.toggleAttribute('data-changed', !!on);
  };

  // One save: its own request, a toast naming what was saved, and the reason when it was not.
  function saveSetting(url, body, what) {
    return jsonFetch(url, { method: 'POST', body: JSON.stringify(body || {}) })
      .then((res) => { showToast(`${what} saved.`); return res; })
      .catch((e) => { showToast(e.message || `Could not save ${what.toLowerCase()}.`, { type: 'error' }); throw e; });
  }

  // "1920x1080 @ 60" back into the {resolution, fps} pair the /format endpoint takes.
  // format_label() on the server is what produced the string, so this is its inverse and
  // the only place that reads it apart - a second parse elsewhere would be two spellings
  // of one format.
  function parseFormatLabel(label) {
    const m = /^(\d+x\d+)\s*@\s*(\d+)$/.exec(String(label || '').trim());
    return m ? { resolution: m[1], fps: Number(m[2]) } : null;
  }

  // Pinning is ONE request: /format sets the `manual` strategy along with the lock, because
  // writing a pin by hand is what choosing manual means (dev/changelog/762). Choosing Pinned
  // format pins the group's format as it stands (its lock, else the format its data points at,
  // else the one the plan ranks first), and the Pinned format row changes it.
  function saveStrategy(strategy, pin) {
    let req;
    const seq = ++strategySeq;
    if (strategy === 'manual') {
      const p = parseFormatLabel(pin);
      if (!p) {
        showToast(fmtEdit.planState === 'error'
          ? 'The measured formats could not be loaded, so there is no format to pin. Try again in a moment.'
          : 'No channel has a measured format to pin yet. Run a health check first, or pick a strategy that follows the data.',
        { type: 'error' });
        drawFormatBlock();
        return;
      }
      req = saveSetting(api('format'), p, 'Pinned format');
    } else {
      req = saveSetting(api('format-strategy'), { strategy }, 'Format strategy');
    }
    req.then(() => {
      if (seq !== strategySeq) return;
      fmtEdit.strategy = strategy;
      fmtEdit.pin = pin;
      if (WARN) WARN.strategy = strategy;
      if (strategy === 'manual') G.lockLabel = pin;
      renderFormatCard();
      refreshRows();
    }).catch(() => {}).then(() => { if (seq === strategySeq) drawFormatBlock(); });
  }

  let schedSeq = 0;
  let schedSavedSeq = 0;
  // The newest save still out. "Nothing to send" is asked of it, not of the last one the
  // server answered: a value put back while its change is still out would otherwise send
  // nothing, and the change would land with the fields showing the old value.
  let schedSent = null;
  function saveSchedule() {
    const mode = byId('gd-sched-mode').value;
    const last = schedSent || schedSaved;
    let req;
    let payload = null;
    if (mode === 'manual') {
      clearTimeout(schedTimer);
      schedWait('');
      if (last.mode === 'manual') return;
      req = saveSetting(jobApi('unschedule'), null, 'Schedule');
    } else {
      // gdSched.payload() (schedule-fields.js) is the single author of the once/recur/window
      // shape - hand-reading the inputs here would be a second copy of that branching.
      const p = gdSched.payload();
      if (p && p.error) { schedWait(`Not saved yet: ${p.error}`); return; }
      schedWait('');
      payload = JSON.stringify(p);
      if (mode === last.mode && payload === last.payload) return;
      req = saveSetting(jobApi('reschedule'), p, 'Schedule');
    }
    // Two saves can be out at once (a time typed, a pause, a time typed again), and the
    // older answer landing last must not become what "already saved" means.
    const seq = ++schedSeq;
    schedSent = { mode, payload, seq };
    const answered = () => { if (schedSent && schedSent.seq === seq) schedSent = null; };
    req.then(() => {
      answered();
      // The newest save the server took is what is saved, in the order they were sent.
      if (seq < schedSavedSeq) return;
      schedSavedSeq = seq;
      schedSaved = { mode, payload };
      G.schedule = Object.assign({}, G.schedule || {}, { mode });
      markChanged('sched', mode !== 'manual');
      // The check's card, the main button and the menu say when it runs next, and the server
      // is what knows; their own renders are swapped in rather than rebuilt here.
      swapFromServer(['#gd-check-card', '#gd-inline-actions', '#gd-kebab']).then(renderSummary)
        .catch((e) => console.warn('group-detail: the check card could not be redrawn', e));
      // Which channels a recurring check covers moves with it: the "not monitored" banner
      // and notes are re-decided with the rows.
      refreshRows();
    }).catch((e) => {
      answered();
      if (seq !== schedSeq) return;
      if (mode === 'manual' && schedSaved.mode !== 'manual') {
        // Refused (a running check): the picker goes back to the schedule still saved.
        byId('gd-sched-mode').value = schedSaved.mode;
        const row = document.querySelector('[data-frow="sched-when"]');
        if (row) row.hidden = false;
        gdSched.setMode(schedSaved.mode);
        return;
      }
      schedWait(`Not saved: ${(e && e.message) || 'the schedule could not be saved.'}`);
    });
  }

  function saveDelete() {
    const on = byId('gd-del').checked;
    const raw = byId('gd-del-at').value;
    byId('gd-del-wait').hidden = !(on && !raw);
    if (on && !raw) return;
    const want = on ? tzInputValueToDate(raw, displayTz()) : null;
    const have = G.deleteAt ? new Date(`${G.deleteAt}Z`) : null;
    // Compared to the minute: the field holds no seconds.
    const minute = (d) => (d ? Math.floor(d.getTime() / 60000) : null);
    if (minute(want) === minute(have)) return;
    saveSetting(api('delete-at'), { delete_at: want ? want.toISOString() : null }, 'Delete date')
      .then((res) => {
        G.deleteAt = want ? want.toISOString().slice(0, 19) : null;
        G.deleteStatus = res.status;
        markChanged('del', !!G.deleteAt);
        renderDeleteBanner();
      })
      .catch(() => {
        const field = byId('gd-del-at');
        if (document.activeElement === field) return;
        byId('gd-del').checked = !!G.deleteAt;
        field.value = G.deleteAt ? dateToTzInputValue(new Date(`${G.deleteAt}Z`), displayTz()) : '';
        document.querySelector('[data-frow="del-at"]').hidden = !G.deleteAt;
      });
  }

  // The warning switches follow the banners' own Hide this warning, which writes the same list.
  function syncWarnSwitches() {
    const muted = new Set((WARN && WARN.muted) || []);
    document.querySelectorAll('#gd-settings [data-warn]').forEach((el) => {
      el.checked = !muted.has(el.dataset.warn);
      markChanged(`warn-${el.dataset.warn}`, muted.has(el.dataset.warn));
    });
  }

  function onSettingsChange(e) {
    const t = e.target;
    if (t.id === 'gd-strategy') {
      let pin = fmtEdit.pin;
      if (t.value === 'manual' && !pin) {
        pin = (fmtEdit.plan && fmtEdit.plan.buckets && fmtEdit.plan.buckets.length) ? fmtEdit.plan.buckets[0].label : null;
      }
      saveStrategy(t.value, pin);
    } else if (t.id === 'gd-pin') {
      saveStrategy('manual', t.value);
    } else if (t.id === 'gd-sched-mode') {
      const row = document.querySelector('[data-frow="sched-when"]');
      if (row) row.hidden = t.value === 'manual';
      // Moving the picker fires its own change, which saves.
      if (t.value !== 'manual') gdSched.setMode(t.value);
      else saveSchedule();
    } else if (t.id === 'gd-profile') {
      const picked = t.value || null;
      saveSetting(jobApi('profile'), { profile_id: picked }, 'Test profile')
        .then(() => { G.profileId = picked ? Number(picked) : null; markChanged('profile', !!picked); })
        .catch(() => { t.value = G.profileId == null ? '' : String(G.profileId); });
    } else if (t.id === 'gd-rec-profile') {
      const picked = t.value ? Number(t.value) : null;
      saveSetting(api('default-profile'), { profile_id: picked }, 'Default recording profile')
        .then(() => {
          G.defaultProfile.profile_id = picked;
          G.defaultProfile.profile_name = picked ? t.options[t.selectedIndex].text : null;
          markChanged('rec-profile', picked != null);
        })
        .catch(() => { t.value = G.defaultProfile.profile_id == null ? '' : String(G.defaultProfile.profile_id); });
    } else if (t.id === 'gd-listings') {
      if (t.value === 'stale') return;
      const picked = t.value ? Number(t.value) : null;
      saveSetting(api('guide-listings'), { channel_id: picked }, 'Guide listings')
        .then(() => {
          G.guideListings = Object.assign({}, G.guideListings, { channel_id: picked, stale: false });
          const stale = byId('gd-listings-stale');
          if (stale) stale.remove();
          const opt = t.querySelector('option[value="stale"]');
          if (opt) opt.remove();
          markChanged('listings', picked != null);
        })
        .catch(() => {
          const gl = G.guideListings;
          t.value = gl.stale ? 'stale' : (gl.channel_id == null ? '' : String(gl.channel_id));
        });
    } else if (t.dataset.warn) {
      const kind = t.dataset.warn;
      saveSetting(api('warnings'), { warnings: { [kind]: t.checked } }, 'Warning')
        .then((data) => { WARN.muted = data.muted; renderBanners(); syncWarnSwitches(); })
        .catch(() => { t.checked = !t.checked; });
    } else if (t.id === 'gd-del') {
      const row = document.querySelector('[data-frow="del-at"]');
      if (row) row.hidden = !t.checked;
      saveDelete();
    } else if (t.id === 'gd-del-at') {
      clearTimeout(delTimer);
      delTimer = setTimeout(saveDelete, 900);
    }
  }

  const settingsCard = byId('gd-settings');
  if (settingsCard) {
    settingsCard.addEventListener('change', onSettingsChange);
    settingsCard.addEventListener('click', (e) => {
      const tier = e.target.closest('[data-tier-set]');
      if (tier) { setTierView(tier.dataset.tierSet, true); return; }
      // The one door for a group nobody records from: the walkthrough completes the
      // promotion in one request and reloads the page.
      if (e.target.closest('#gd-setup-recording')) openWalkthrough('manual');
    });
  }

  // ── Row + page actions ────────────────────────────────────────────────────

  function rowById(cid) { return ROWS.find(r => r.channel_id === cid); }

  // Would taking this row out of the group take its line off the list. Not while the group
  // records a channel through every account that carries it: the account still carries it,
  // so the line would stay as an auto backup, and the Recording switch is how the group is
  // kept off it.
  function lineCanGo(r, st) {
    if (!BRINGS) return true;
    return accountsOf(st).some(rows => rows.length > 1 && rows.includes(r));
  }

  // The kebab of a channel's row acts on the channel; the kebab of one account's line, inside
  // the opened row, acts on that copy.
  function openRowMenu(cid, trigger) {
    const r = rowById(cid);
    if (!r) return;
    const st = streamOfRow(cid);
    const oneCopy = !!trigger.closest('.gd-copies');
    const items = [];
    if (isGame) {
      // A game's page (mockup 77): no group to edit, so Preview, a test of this one channel as
      // the game's check, and Remove from the game (the stop-using dialog, dev/changelog/1889).
      items.push({ act: 'details', label: 'Channel details' });
      items.push({ act: 'preview', label: 'Preview' });
      items.push({ act: 'game-test', label: 'Test this channel now' });
      items.push({ sep: true });
      items.push({ act: 'remove-game', label: 'Remove…', danger: true });
    } else {
      items.push({ act: 'details', label: 'Channel details' });
      items.push({ act: 'retest', label: oneCopy ? 'Test this copy now' : 'Test this feed now' });
      if (!oneCopy) {
        if (!r.in_guide) items.push({ act: 'add-guide', label: 'Add to TV Guide' });
        items.push({ act: 'group', label: 'Merge with duplicates…' });
      }
      const last = [];
      // A stored group's member has its two switches in its own row, so the kebab carries
      // no participation item: a third control writing the same columns from a third place
      // is what the one-writer rule exists to prevent. The health check's own channel list
      // keeps its toggle, which writes Channel.test_enabled through the job route.
      if (!G.hasChannel) {
        last.push({ act: 'toggle', label: r.disabled ? 'Enable here' : 'Disable here' });
      }
      if (!G.isSystem) {
        // A row's menu removes the channel, every row of it. A line's menu removes that
        // copy, and only when the line would really go.
        if (!oneCopy && st.rows.length > 1) last.push({ act: 'remove-stream', label: 'Remove from merged channel', danger: true });
        else if (!oneCopy) last.push({ act: 'remove', label: 'Remove from merged channel', danger: true });
        else if (lineCanGo(r, st)) last.push({ act: 'remove', label: 'Remove this copy from the merged channel', danger: true });
      }
      if (last.length) items.push({ sep: true }, ...last);
    }

    const pick = (act) => (act === 'remove-stream' ? askRemove(st.rows) : rowAction(act, r));
    // A phone's menu is a sheet from the bottom (design/standard.md 4.26).
    if (isPhone()) {
      openMenuSheet(items, { title: (st ? st.named : r).channel_name, onAct: pick });
      return;
    }
    const menu = document.createElement('div');
    menu.className = 'menu open gd-rowmenu';
    menu.innerHTML = items.map(it => it.sep ? '<div class="sep"></div>' :
      `<button class="menu-item${it.danger ? ' danger' : ''}" data-rowact="${it.act}">${escHtml(it.label)}</button>`).join('');
    document.body.appendChild(menu);
    positionMenu(menu, trigger);
    syncScrollLock();
    const dismiss = () => {
      menu.remove();
      document.removeEventListener('click', onDoc, true);
      syncScrollLock();
    };
    const onDoc = (e) => {
      const b = e.target.closest('[data-rowact]');
      if (b && menu.contains(b)) {
        e.preventDefault();
        e.stopPropagation();
        dismiss();
        pick(b.dataset.rowact);
        return;
      }
      dismiss();
    };
    setTimeout(() => document.addEventListener('click', onDoc, true), 0);
  }

  function rowAction(act, r) {
    if (act === 'details') { location.href = `/channels/${r.channel_id}`; return; }  // nav-ok: kebab menu item
    // A game's page (dev/changelog/1888).
    if (act === 'preview') { openLivePreview({ channelId: r.channel_id, channelName: r.channel_name }); return; }
    if (act === 'game-test') { startGameTest([r.channel_id]); return; }
    if (act === 'remove-game') { removeFromThisGame([r]); return; }
    if (act === 'group') {
      openGroupModal({
        channels: [{
          channel_id: r.channel_id, channel_name: r.channel_name,
          // The account carries through so the picked list draws its dot: which provider a
          // feed came from is what tells two same-named copies apart.
          account_color: r.account_color, account_name: r.account_name,
        }],
        onDone: () => refreshRows(),
      });
      return;
    }
    if (act === 'add-guide') {
      jsonFetch(`/api/guide/channels/${r.channel_id}/add`, { method: 'POST' })
        .then(data => {
          if (data.success) {
            showToast(`"${r.channel_name}" added to the TV Guide.${data.note ? ` ${data.note}` : ''}`);
            refreshRows();
          }
          else showToast(data.error || 'Already in the guide, or needs confirmation from Search.', { type: 'warning' });
        })
        .catch(e => showToast(e.message || 'Could not add to the guide.', { type: 'error' }));
      return;
    }
    if (act === 'retest') {
      runOrWait(jobApi('test-selected'), { channel_ids: [r.channel_id] })
        .catch(e => showToast(e.message || 'Could not start the test.', { type: 'error' }));
      return;
    }
    if (act === 'toggle') {
      // Only ever offered on the TV Guide's check / a check's own channel list now - a stored
      // group's member is switched in its own row (openRowMenu says why).
      jsonFetch(jobApi(`channels/${r.channel_id}/toggle`), { method: 'POST' })
        .then(() => { showToast(r.disabled ? `"${r.channel_name}" re-enabled.` : `"${r.channel_name}" disabled here.`); refreshRows(); })
        .catch(e => showToast(e.message || 'Request failed.', { type: 'error' }));
      return;
    }
    if (act === 'remove') askRemove([r]);
  }

  // One row or a selection, one dialog and one request. Only a stored group offers Remove:
  // a stored check is a group's (dev/changelog/1077), and the TV Guide's own check's channels
  // leave it through "Disable here" instead.
  // The name a set of rows goes by when they are one channel: the channel's own when they
  // are every row of it, the row's when it is one copy.
  function removedName(rows) {
    const st = streamOfRow(rows[0].channel_id);
    return st && st.rows.length === rows.length ? st.named.channel_name : rows[0].channel_name;
  }

  function askRemove(rows) {
    if (!rows.length) return;
    const n = channelsIn(rows);
    // Joining a group never took a channel out of the guide (dev/changelog/751), so leaving
    // one puts nothing back there and the sentence does not say it does.
    let message;
    if (rows.length === 1) {
      message = `"${rows[0].channel_name}" is removed from this merged channel. It is not deleted - it stays in your channel list.`;
    } else if (n === 1) {
      message = `"${removedName(rows)}" is removed from this merged channel, with every account's copy of it. ` +
        'Nothing is deleted - the channels stay in your channel list.';
    } else {
      message = `${counted(n, 'channel')} are removed from this merged channel. They are not deleted - they stay in your channel list.`;
    }
    confirmModal({ title: 'Remove from merged channel', message, confirmLabel: 'Remove' })
      .then((ok) => { if (ok) removeMembers(rows, false); });
  }

  // §15 breach path 3: members LEAVING empty the recording-enabled set exactly as unticking
  // them does, so a removal of one or of many takes the same server gate and the same
  // dialogs rather than a second, weaker check of its own.
  function removeMembers(rows, confirmed) {
    // Named before the request: the rows are gone from the list once it answers.
    const what = channelsIn(rows) === 1 ? `"${removedName(rows)}"` : counted(channelsIn(rows), 'channel');
    jsonFetch(api('members/remove'), {
      method: 'POST',
      body: JSON.stringify({ channel_ids: rows.map(r => r.channel_id), confirm: !!confirmed }),
    }).then((resp) => {
      const gone = (resp && resp.removed) || [];
      gone.forEach(id => selected.delete(id));
      showToast(`${what} removed.` + (resp && resp.left_guide
        ? ` ${G.groupName} has left the TV Guide - it was the last channel switched on for ` +
          'recording' + (resp.cancelled_recordings
          ? `, and ${counted(resp.cancelled_recordings, 'scheduled recording')} was cancelled.`
          : '.')
        : ''), { type: (resp && resp.left_guide) ? 'warning' : 'success' });
      refreshRows();
    }).catch(e => {
      if (handleInvariantError(e, () => removeMembers(rows, true), () => {})) return;
      showToast(e.message || 'Request failed.', { type: 'error' });
    });
  }

  function removeSelected() {
    askRemove(selectableVisible().filter(r => selected.has(r.channel_id)));
  }

  function pageAction(act, el) {
    switch (act) {
      case 'preview':
        previewFrom(el && el.dataset.feed ? el : document.querySelector('#gd-kebab [data-act="preview"]'));
        return;
      case 'test-selected': byId('gd-test-selected').click(); return;
      case 'delete-missing-selected': openDeleteMissingSelected(); return;
      case 'remove-selected': removeSelected(); return;
      case 'settings': openSettings(el && el.dataset.focus); return;
      case 'keep-group':
        // Clearing a delete date loses nothing, so it asks nothing (dev/changelog/1839).
        postAndReload(api('delete-at'), 'POST', { delete_at: null });
        return;
      case 'mute': muteWarning(el.dataset.mute); return;
      case 'move':
        openMoveToCollection({ groupName: G.groupName, url: api('collection'), onError: showActionError });
        return;
      case 'move-later': moveLater = true; renderBanners(); return;
      case 'review-members': reviewMembers(el && el.dataset.review); return;
      case 'compare-schedules': showScheduleCard(); return;
      case 'schedule': openSettings('check'); return;
      case 'sections':
        if (byId('gd-tabs') && byId('gd-tabs').tabsSelect) byId('gd-tabs').tabsSelect('channels', false);
        sectionLayout.open();
        return;
      case 'dedup': openDedup(); return;
      case 'delete-missing': openDeleteMissing(); return;
      case 'remove-uncarried': removeUncarried(); return;
      // No 'create-group' case: promoting a health check into a channel group was the
      // two-object model's only reason to exist, and there is one object now
      // (DESIGN-channel-groups-model.md DECIDED 2, dev/changelog/752). Cloning a group
      // still opens that modal - from clone-modal.js, not here.
      case 'suggest':
        openGroupModal({ channels: [], fixedGroup: { id: G.groupId, name: G.groupName } });
        return;
      case 'rename':
        openRenameModal();
        return;
      case 'guide-toggle': {
        // §14.1's first trigger. The guide button on a group that is still a health check
        // does not refuse - it asks the format question and then does what was clicked.
        // Taking a group OUT of the guide is never gated: nothing is lost by it.
        if (!G.inGuide && needsPromotion()) { openWalkthrough('guide'); return; }
        showActionError('');
        jsonFetch(api('guide-toggle'), { method: 'POST' })
          .then(() => { reloading = true; location.reload(); })
          .catch(err => {
            // §15 breach path 1, refused server-side. The dialog offers the fix rather
            // than only naming the problem, which is what makes blocking the right answer
            // here instead of a warning.
            if (handleInvariantError(err, null, null)) return;
            showActionError(err.message || 'Request failed.');
          });
        return;
      }
      case 'walkthrough': openWalkthrough('manual'); return;
      case 'clone':
        openCloneModal(G.groupId, {
          existingNames: G.groupNames,
          resolutionOptions: G.resolutionOptions,
          fpsOptions: G.fpsOptions,
          onDone: () => { reloading = true; location.reload(); },
        });
        return;
      case 'delete-group':
        // The dialog, the live-capture refusal and the scheduled-recordings confirm all
        // live in group-delete.js, shared with the groups list - both pages offer the
        // same destructive action and must describe it the same way.
        openDeleteGroupModal({
          groupName: G.groupName,
          deleteUrl: api('delete'),
          attachedChecks: [{ name: G.jobName }],
          attachedRules: G.autoRules || [],
          onDeleted: () => { reloading = true; location.href = G.groupsUrl; },  // nav-ok: redirect after deleting the group
          onError: (msg) => showActionError(msg),
        });
        return;
      case 'start': runAndReload(jobApi('start')); return;
      case 'run-now':
        runCheckNowPrompt({
          name: G.jobName,
          nextRun: G.schedule && G.schedule.next_run_et,
          onRun: (keep) => runAndReload(jobApi('start'), { keep_schedule: keep }),
        });
        return;
      case 'resume': runAndReload(jobApi('resume')); return;
      case 'cancel-wait':
        cancelCheckWait(el.dataset.url, () => {
          showToastAfterLoad('The waiting run was cancelled.');
          reloading = true;
          location.reload();
        });
        return;
      case 'force-cancel':
        confirmModal({
          title: 'Force cancel check',
          message: 'This check is marked as running, but nothing is running it. Marking it ' +
            'stopped lets you test again; a recurring schedule keeps going.',
          confirmLabel: 'Force cancel',
        }).then((ok) => { if (ok) postAndReload(jobApi('force-cancel')); });
        return;
      case 'unschedule':
        confirmModal({
          title: 'Remove schedule',
          message: 'This check stops running on a schedule. The health check itself is kept as-is.',
          confirmLabel: 'Remove schedule',
        }).then((ok) => { if (ok) postAndReload(jobApi('unschedule')); });
        return;
      case 'pause-schedule': postAndReload(jobApi('pause-schedule')); return;
      case 'resume-schedule': postAndReload(jobApi('resume-schedule')); return;
      case 'skip-next':
        confirmModal({
          title: 'Skip next run',
          message: 'The next scheduled run is skipped. The check runs at the following occurrence instead.',
          confirmLabel: 'Skip next run',
        }).then((ok) => { if (ok) postAndReload(jobApi('skip-next')); });
        return;
      case 'stop': {
        const btn = el;
        if (btn) { btn.disabled = true; btn.textContent = 'Stopping…'; }
        // A game's check stops through its own route, which stops only a check of this game.
        jsonFetch(isGame ? G.stopUrl : jobApi('stop'), { method: 'POST' })
          .then(() => { if (isGame) showToast('Stopping. The channel being checked is cut off, and the check ends there.'); })
          .catch(e => showActionError(e.message || 'Could not stop the run.'))
          .finally(() => setTimeout(() => { if (btn) { btn.disabled = false; btn.textContent = 'Stop'; } }, 3000));
        return;
      }
      // A game's page (dev/changelog/1888): its own health check dialog, Remove, the
      // league page's Record and Manage recording, and Make a channel collection, each the
      // function those surfaces already use (game-channels.js).
      case 'run-game-check': openGameCheck(G.eventId); return;
      case 'remove-game-selected': removeFromThisGame(selectableVisible().filter(r => selected.has(r.channel_id))); return;
      case 'record': gameRecord(el, () => location.reload()); return;
      case 'edit-rec': gameEditRecording(el); return;
      case 'cancel-rec': gameCancelRecording(el, () => location.reload()); return;
      case 'stop-rec': gameStopRecording(el, () => location.reload()); return;
      case 'make-collection': openMakeCollection(G.eventId); return;
      default: showToast(`No handler for "${act}" - that is a bug.`, { type: 'error' });
    }
  }

  // ── A game's page: Test selected and Remove (dev/changelog/1888, 1889) ──────
  // Test selected is the game's own check over the picked channels, in the order a recording
  // takes them (the "#" column; POST .../check with channel_ids); the page reloads onto the
  // running check, as a group's Test selected reloads onto its run. A picked channel the check
  // cannot take (switched off for health checks, its account blocked or off, no longer carrying
  // the game) is left out, and the page says how many.
  function startGameTest(ids) {
    if (!ids.length) return Promise.resolve();
    return runOrWait(G.checkUrl, { channel_ids: ids }, (res) => {
        const out = (res && res.left_out) || [];
        if (out.length) {
          showToastAfterLoad(`Checking ${counted(ids.length - out.length, 'channel')}. ` +
            `${counted(out.length, 'picked channel')} could not be checked: switched off for health ` +
            `checks, on an account that is blocked or switched off, or no longer carrying this ${ONE}.`,
          { type: 'warning' });
        }
        reloading = true;
        location.reload();
      });
  }

  // Remove: the stop-using dialog asks why, and how far and over which copies to keep these
  // channels off (avoid-channel.js, dev/changelog/1889); the rows that leave the game leave the
  // list. Its Undo is on the channel's page and in the game's listings, under Removed.
  function removeFromThisGame(rows) {
    if (!rows.length) return;
    removeFromGame({
      eventId: G.eventId,
      channelIds: rows.map(r => r.channel_id),
      onDone: () => { rows.forEach(r => selected.delete(r.channel_id)); refreshRows(); },
    });
  }

  // ── Participation: the two switches, single and bulk ──────────────────────
  //
  // Both write through the same route, which writes through the app's single
  // set_participation() - so every move lands in the group's Activity Timeline whichever
  // control was used. Nothing here decides anything the server does not re-check.

  // ── §15's invariant, client side ──────────────────────────────────────────
  //
  // Nothing here enforces anything - the routes do, and they refuse whether or not this
  // code asks first. What this half owns is the sentence: a 409 carrying
  // `confirm_required` or `recording_in_progress` is a server refusal with the facts
  // attached, and these turn those facts into the dialog DESIGN.md §4 describes.

  // The §15 dialogs, on the app's own buildModal: their lines carry markup (a bolded group
  // name) and their confirm can navigate, which util.js::confirmModal's plain-text promise
  // does not do. Named apart from it on purpose - a page-local confirmModal shadowed the
  // shared one and broke every caller written to its shape (dev/docs/BUGS.md 2026-12-05).
  function confirmLines(o) {
    const body = document.createElement('div');
    body.innerHTML = o.lines.map(l => `<p class="card-note">${l}</p>`).join('');
    return buildModal({
      title: o.title,
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => { c(); if (o.onCancel) o.onCancel(); } },
        { label: o.confirm, class: o.confirmClass || 'btn btn-danger',
          onClick: (c) => { c(); o.onConfirm(); } },
      ],
    });
  }

  // §15.1. A capture running right now is not something a checkbox may end. The dialog
  // has one way forward and it is the deliberate verb: go to the recording and abort it.
  function liveRecordingModal(info, onCancel) {
    return confirmLines({
      title: 'This merged channel is recording right now',
      lines: [
        `<strong>${escHtml(G.groupName)}</strong> is recording ${escHtml(info.name || '')} ` +
        `until ${escHtml(info.until || 'later')}.`,
        'Turning off the last channel it can record from would leave that recording with ' +
        'nowhere to fail over to. Let it finish, or abort it deliberately, and then come ' +
        'back to this.',
      ],
      confirm: 'Open the recording',
      confirmClass: 'btn btn-primary',
      onCancel,
      onConfirm: () => { location.href = `/recordings/${info.recording_id}`; },  // nav-ok: confirm-dialog button
    });
  }

  // §15, breach paths 2 and 3. One dialog for one switch, a selection, or a removal -
  // what matters is that the group ends up with nothing to record from, not how many
  // controls the user moved to get there.
  function confirmLastMember(facts, retry, onCancel) {
    const names = facts.losing || [];
    const many = names.length > 1;
    const who = many
      ? `The ${names.length} selected channels are`
      : `<strong>${escHtml((names[0] || {}).channel_name || 'That channel')}</strong> is`;
    const lines = [`${who} the last ${many ? 'channels' : 'channel'} of ` +
      `<strong>${escHtml(facts.group_name || G.groupName)}</strong> switched on for recording.`];
    if (facts.in_guide) {
      lines.push('Turning it off removes this merged channel from the TV Guide, because a guide row ' +
        'with nothing to record from is a row that cannot produce a file.');
      if (facts.scheduled_count) {
        lines.push(`${counted(facts.scheduled_count, 'scheduled recording')} on this merged channel ` +
          `${facts.scheduled_count === 1 ? 'would be' : 'would be'} cancelled as well.`);
      }
    } else {
      lines.push('This merged channel is not in the TV Guide, so nothing else changes - it goes back ' +
        'to being a health check.');
    }
    return confirmLines({
      title: 'Turn off the last channel it records from?',
      lines,
      confirm: facts.in_guide ? 'Turn it off and remove from the guide' : 'Turn it off',
      onCancel,
      onConfirm: retry,
    });
  }

  // The one place a 409 from any of the participation/removal routes is read. Returns
  // true when it handled the error, so callers fall through to their own error toast for
  // everything else.
  function handleInvariantError(err, retry, onCancel) {
    const d = err && err.data;
    if (!d) return false;
    if (d.recording_in_progress) { liveRecordingModal(d.recording_in_progress, onCancel); return true; }
    if (d.confirm_required) { confirmLastMember(d.confirm_required, retry, onCancel); return true; }
    // A format write on a group nobody records from: the server's answer is the
    // walkthrough, which is the one path that turns Recording on and chooses the format
    // together (dev/changelog/1077).
    if (d.needs_promotion) {
      if (onCancel) onCancel();
      openWalkthrough('manual');
      return true;
    }
    if (d.needs_recording_member) {
      confirmLines({
        title: 'Turn on recording for at least one channel',
        lines: [
          'A TV Guide row exists to be recorded from, and no channel of ' +
          `<strong>${escHtml(G.groupName)}</strong> is switched on for recording.`,
          'Turn Recording on for at least one channel, then add the merged channel to the guide.',
        ],
        confirm: 'Set them up now',
        confirmClass: 'btn btn-primary',
        onCancel,
        onConfirm: () => openWalkthrough('guide'),
      });
      return true;
    }
    return false;
  }

  // §14.1's dialog, with the page's own data handed to it. Opened by the guide button,
  // by the first Recording switch on a group nobody records from yet, by the bulk
  // Recording-on action, and by the Settings modal's "Set up recording" button - all of
  // them complete the click that opened them.
  function openWalkthrough(trigger, pendingIds) {
    openPromoteModal({
      groupId: G.groupId,
      groupName: G.groupName,
      strategy: strategyValue(),
      rows: ROWS,
      derived: G.derivedReferenceLabel || null,
      inGuide: !!G.inGuide,
      trigger,
      pendingIds: pendingIds || [],
      onDone: () => { reloading = true; location.reload(); },
    });
  }

  // Is this group still a health check rather than a recording source - no member has
  // Recording on? The trigger for the walkthrough, read from the same server-decided
  // field the banners are gated on (routes/channel_groups.py::_banner_facts is_source).
  // A convenience: the format routes refuse with `needs_promotion` on their own.
  function needsPromotion() {
    return G.hasChannel && !!WARN && !WARN.is_source;
  }

  // What the user is owed after a switch moves. Turning a switch OFF is the half that
  // needs saying: the row keeps its place and nothing else about the member changed, so
  // without a sentence the only feedback is a knob sliding.
  function partToast(r, which, on, resp) {
    if (which === 'test') {
      if (!on && r.recording_enabled) {
        showToast(`"${r.channel_name}" is switched on for recording and will no longer be checked. ` +
          'ChannelBin may pick it for a recording without knowing whether it still works.',
        { type: 'warning' });
      } else {
        showToast(`"${r.channel_name}" is ${on ? 'included in' : 'excluded from'} this merged channel's health check.`);
      }
      return;
    }
    if (on) {
      showToast(`"${r.channel_name}" is eligible for recording.` +
        (r.test_enabled ? '' : ' It is not being health checked, so nothing knows whether it works.'),
      { type: r.test_enabled ? 'success' : 'warning' });
      return;
    }
    // Whether this emptied the group is the SERVER's answer (`left_guide`), not a count
    // of the rows this page happens to be holding - the two disagree the moment another
    // tab moves a switch, and this sentence is the record of what actually happened.
    const left = ROWS.filter(x => x.recording_enabled && x.channel_id !== r.channel_id).length;
    showToast(`"${r.channel_name}" will not be picked for a recording. Nothing else about it changed.` +
      (resp && resp.left_guide
        ? ` ${G.groupName} has left the TV Guide` +
          (resp.cancelled_recordings
            ? `, and ${counted(resp.cancelled_recordings, 'scheduled recording')} was cancelled.`
            : '.')
        : (left ? '' : ' No channel is enabled for recording now, so nothing can record from ' +
          'this merged channel.')),
    { type: (resp && resp.left_guide) || !left ? 'warning' : 'success' });
  }

  function changePart(cid, which, on, confirmed) {
    const r = rowById(cid);
    if (!r) return;
    const field = PART_COLS[which];
    // §14.1's second trigger: the first Recording switch on a group that is still a
    // health check asks the format question, then completes the switch that opened it.
    if (which === 'rec' && on && needsPromotion()) {
      renderList();      // put the knob back until the walkthrough writes it
      openWalkthrough('member', [cid]);
      return;
    }
    jsonFetch(api('members/participation'), {
      method: 'POST',
      body: JSON.stringify({ channel_id: cid, field, enabled: on, confirm: !!confirmed }),
    }).then((resp) => {
      partToast(r, which, on, resp);
      // Re-read rather than patching the row locally: turning a switch can move the
      // group's derived format reference, which changes who is format-blocked and which
      // member carries the star - facts this file does not compute.
      refreshRows();
    }).catch(err => {
      // §15: a refusal carrying the facts, turned into the dialog that names them. Both
      // the cancel path and the unhandled path put the knob back where the server has it.
      const revert = () => renderList();
      if (handleInvariantError(err, () => changePart(cid, which, on, true), revert)) {
        revert();
        return;
      }
      showToast(err.message || 'Could not change that setting.', { type: 'error' });
      revert();
    });
  }

  // The row's switch: every row of the channel this group holds, through the bulk route and
  // so through the one writer and the same guards as any other bulk change. Its auto backups
  // follow by themselves: the group falls back to them while any row has Recording on.
  function changeStreamPart(cid, which, on, confirmed) {
    const st = streamOfRow(cid);
    if (!st) return;
    const ids = st.rows.map(r => r.channel_id);
    const field = PART_COLS[which];
    const label = COL_LABEL[which];
    if (which === 'rec' && on && needsPromotion()) {
      renderList();      // put the knob back until the walkthrough writes it
      openWalkthrough('bulk', ids);
      return;
    }
    jsonFetch(api('members/participation/bulk'), {
      method: 'POST',
      body: JSON.stringify({ channel_ids: ids, field, enabled: on, confirm: !!confirmed }),
    }).then((resp) => {
      const name = `"${st.named.channel_name}"`;
      if (resp && resp.left_guide) {
        showToast(`${label} turned off for ${name}. ${G.groupName} has left the TV Guide - nothing is ` +
          'switched on for recording any more' + (resp.cancelled_recordings
          ? `, and ${counted(resp.cancelled_recordings, 'scheduled recording')} was cancelled.` : '.'),
        { type: 'warning' });
      } else if (which === 'rec') {
        showToast(on
          ? `${name} is eligible for recording through every account that carries it.`
          : `${name} will not be picked for a recording, through any account. Nothing else about it changed.`);
      } else {
        showToast(`${label} turned ${on ? 'on' : 'off'} for ${name} on every account.`);
      }
      refreshRows();
    }).catch(err => {
      const revert = () => renderList();
      if (handleInvariantError(err, () => changeStreamPart(cid, which, on, true), revert)) { revert(); return; }
      showToast(err.message || 'Could not change that setting.', { type: 'error' });
      revert();
    });
  }

  // One account's switch for a channel. Off is the person's answer that this group stays
  // off that account for this channel; the channel's own switches do not move.
  function setAccount(cid, off) {
    const st = allStreams().find(x => linesOf(x).some(c => c.channel_id === cid));
    const c = st && linesOf(st).find(x => x.channel_id === cid);
    if (!c) { renderList(); return; }
    jsonFetch(api('members/account'), { method: 'POST', body: JSON.stringify({ channel_id: cid, off }) })
      .then(() => {
        showToast(off
          ? `This merged channel will not use ${c.account_name} for "${st.named.channel_name}". Turn its switch back on to use that account again.`
          : `This merged channel can use ${c.account_name} for "${st.named.channel_name}" again.`);
        refreshRows();
      })
      .catch(e => { showToast(e.message || 'Request failed.', { type: 'error' }); renderList(); });
  }

  function bulkPart(which, on, confirmed) {
    const ids = selectableVisible().filter(r => selected.has(r.channel_id)).map(r => r.channel_id);
    if (!ids.length) return;
    const field = PART_COLS[which];
    const label = COL_LABEL[which];
    // Counted in channels, before the request: how many are picked, and how many of them
    // have a row this would move.
    const picked = allStreams().filter(st => st.rows.some(r => ids.includes(r.channel_id)));
    const moving = picked.filter(st => st.rows.some(r => ids.includes(r.channel_id) && !!r[field] !== on)).length;
    // §14.1's trigger reached from a selection rather than from one switch. The
    // walkthrough finishes the job it interrupted, for the whole selection.
    if (which === 'rec' && on && needsPromotion()) {
      openWalkthrough('bulk', ids);
      return;
    }
    jsonFetch(api('members/participation/bulk'), {
      method: 'POST',
      body: JSON.stringify({ channel_ids: ids, field, enabled: on, confirm: !!confirmed }),
    }).then(data => {
      const moved = data.moved || 0;
      if (data.left_guide) {
        showToast(`${label} turned off for ${counted(moving, 'channel')}. ${G.groupName} has ` +
          'left the TV Guide - nothing is switched on for recording any more' +
          (data.cancelled_recordings
            ? `, and ${counted(data.cancelled_recordings, 'scheduled recording')} was cancelled.`
            : '.'), { type: 'warning' });
        return;
      }
      if (!moved) {
        showToast(`All ${counted(picked.length, 'selected channel')} already had ` +
          `${label.toLowerCase()} ${on ? 'on' : 'off'}. Nothing changed.`);
        return;
      }
      // The dangerous combination is reachable here one action at a time, so the toast
      // names the result rather than reporting a count and stopping.
      const risky = (which === 'test' && !on)
        ? picked.filter(st => st.rows.some(r => ids.includes(r.channel_id) && r.recording_enabled)).length : 0;
      showToast(`${label} turned ${on ? 'on' : 'off'} for ${counted(moving, 'channel')}.` + (risky
        ? ` ${risky} of them ${risky === 1 ? 'is' : 'are'} switched on for recording and will no ` +
          `longer be checked - ChannelBin may pick ${risky === 1 ? 'it' : 'one of them'} for a ` +
          'recording without knowing whether it still works.'
        : ''), { type: risky ? 'warning' : 'success' });
    }).catch(err => {
      // The bulk path takes the SAME §15 dialogs the single switch takes - a guard a
      // bulk action can walk around is not a guard, and this is the half of it the user
      // sees. Nothing is retried without the confirm the server asked for.
      if (handleInvariantError(err, () => bulkPart(which, on, true), () => refreshRows())) return;
      showToast(err.message || 'Could not change those settings.', { type: 'error' });
    }).finally(() => refreshRows());
  }

  // ── Bulk selection ────────────────────────────────────────────────────────

  // Nothing on a stored group is unselectable any more - `disabled` survives only on the
  // TV Guide's check, whose rows carry Channel.test_enabled rather than a membership.
  function selectableVisible() { return visibleRows().filter(r => !r.disabled); }

  // Selection is by channel: a channel is selected when every one of its rows is, and the
  // bulk verbs still receive the row ids, since a switch is a row's.
  // The count on the bar and every bulk verb read the selection the same way: the picked
  // channels that are in view. One a search or filter hides stays picked and is said beside
  // the count, and no verb reaches it until it is in view again (dev/changelog/1932).
  const wholePicked = (st) => pickable(st).length && pickable(st).every(r => selected.has(r.channel_id));
  function selectedCount() { return visibleStreams().filter(wholePicked).length; }
  function hiddenSelectedCount() { return allStreams().filter(wholePicked).length - selectedCount(); }
  function selectedVisibleIds() {
    return selectableVisible().filter(r => selected.has(r.channel_id)).map(r => r.channel_id);
  }

  // After the rows change: a channel that was selected stays selected whole (a copy that
  // joined it since is one more row of it), and nothing switched off here stays picked. So
  // the count on the bar is always the rows the bulk verbs are sent.
  function settleSelection() {
    const present = new Set(ROWS.map(r => r.channel_id));
    Array.from(selected).forEach(id => { if (!present.has(id)) selected.delete(id); });
    allStreams().forEach(st => {
      const rows = pickable(st);
      const any = rows.some(r => selected.has(r.channel_id));
      st.rows.forEach(r => selected.delete(r.channel_id));
      if (any) rows.forEach(r => selected.add(r.channel_id));
    });
  }

  function syncSelection() {
    const n = selectedCount();
    const hidden = hiddenSelectedCount();
    // The bulk bar is there while anything is ticked (design/standard.md 4.13).
    byId('gd-bulk').hidden = !(n || hidden);
    picks.save(Array.from(selected));
    byId('gd-sel-count').textContent = `${counted(n, 'channel')} selected` + (hidden ? ` (${hidden} more not shown)` : '');
    const missing = byId('gd-delete-missing-selected');
    if (missing) missing.hidden = !selectedMissingIds().length;
    // Not dimmed while a check runs: Test selected then offers to wait in line (runOrWait(),
    // dev/changelog/1900).
    const btn = byId('gd-test-selected');
    if (btn) {
      btn.disabled = n === 0;
      btn.title = '';
      btn.innerHTML = n ? `${icon('test')} Test selected (${n})` : `${icon('test')} Test selected`;
    }
    // The two bulk participation menus and Remove selected, which exist on any stored group,
    // and a game's page's Remove.
    ['gd-bulk-rec', 'gd-bulk-test', 'gd-bulk-remove', 'gd-remove-game-selected'].forEach(id => {
      const b = byId(id);
      if (b) b.disabled = n === 0;
    });
    const vis = visibleStreams().filter(st => pickable(st).length);
    const sel = vis.filter(st => pickable(st).every(r => selected.has(r.channel_id))).length;
    const all = byId('gd-select-all');
    all.checked = vis.length > 0 && sel === vis.length;
    all.indeterminate = sel > 0 && sel < vis.length;
  }

  // ── Live status polling ───────────────────────────────────────────────────

  function refreshRows() {
    return jsonFetch(G.rowsUrl)
      .then(data => {
        ROWS = data.rows;
        streamsFor = [];      // the streams are rebuilt from what was just read
        if (isGame) {
          // A game's page: the rows, its pass and the bar, and nothing a group carries.
          G.pass = data.pass;
          OTHERS = data.others || {};
          COUNTS = data.counts;
          ROW_TOTAL = data.total;
          G.recordingIds = data.recording_ids || G.recordingIds;
          settleSelection();
          renderList();
          renderSummary();
          filterBar.render();
          return;
        }
        DUP_GROUPS = data.dup_groups;
        OTHERS = data.others || {};
        BRINGS = !!data.brings_copies;
        MISSING_CHANNELS = data.missing_channels;
        UNCARRIED = data.uncarried_count || 0;
        UNCARRIED_LIST = data.uncarried || [];
        STRANDED = data.stranded || {};
        COUNTS = data.counts;
        ROW_TOTAL = data.total;
        // The lock can move under a refresh (a check run re-evaluates the strategy), and
        // 16.1's mismatch pill names it - a stale label here would name a format the group
        // is no longer locked to.
        G.referenceLabel = data.reference_label;
        G.lockLabel = data.lock_label;
        if (fmtEdit.strategy !== 'manual') fmtEdit.pin = G.lockLabel || data.reference_label || fmtEdit.pin;
        // Moves for the same reason and is a different value: the format the data alone
        // points at, which is what "Healthiest member's format" follows.
        G.derivedReferenceLabel = data.derived_reference_label;
        // Same reason as the lock label above, one level up: moving a Recording switch
        // changes who is format-blocked, which formats the group spans and which EPG ids
        // are in play, so §16's banners are re-decided server-side on every refresh
        // rather than patched here from what the client thinks changed.
        WARN = data.warnings;
        // The group can leave the TV Guide in place (its last Recording switch went off, its
        // last recording channel was removed), and the header's button says which way it goes.
        if (typeof data.in_guide === 'boolean' && data.in_guide !== G.inGuide) {
          G.inGuide = data.in_guide;
          const guideBtn = document.querySelector('[data-act="guide-toggle"]');
          if (guideBtn) guideBtn.textContent = G.inGuide ? 'Remove from the TV Guide' : 'Add to the TV Guide';
        }
        // Drop selections for channels no longer in the table, and keep a selected channel whole.
        settleSelection();
        renderList();
        renderSummary();
        renderBanners();
        renderFormatCard();
        syncWarnSwitches();
        renderDupBanner();
        renderStrandedBanner();
        renderMissingBanner();
        renderUncarriedBanner();
        // The rows just changed underneath the bar, so its account values are re-derived
        // and any filter that no longer matches anything present is dropped with its chip.
        filterBar.render();
      })
      .catch(() => {});
  }

  function updateHero(isMine) {
    const hero = byId('gd-hero');
    const log = byId('gd-log-card');
    hero.style.display = isMine ? '' : 'none';
    log.style.display = isMine ? '' : 'none';
    if (!isMine) return;
    const s = testerStatus;
    hero.classList.toggle('is-many', !!s.live);
    log.classList.toggle('is-many', !!s.live);
    byId('gd-hs-progress').textContent = `${s.completed_channels}/${s.total_channels}`;
    // A magnitude, not a countdown: the server re-estimates about once per channel, so
    // this holds steady between samples while Run elapsed keeps moving. The tilde is what
    // says it is an estimate. Em dash while the run has not measured a channel yet.
    byId('gd-hs-eta').textContent = s.eta_seconds != null ? `~${fmtDur(s.eta_seconds, false)}` : '—';
    byId('gd-hero-bar').style.width = (s.total_channels > 0 ? Math.round(s.completed_channels / s.total_channels * 100) : 0) + '%';
    if (s.live) {
      byId('gd-hero-phase').textContent = s.live.heading;
      drawAccountLines(s.live.lines);
      drawLogAccounts(s.live.lines);
      return;
    }
    const t = firstTest(s);
    const waiting = (s.current_phase || 'testing') === 'waiting';
    byId('gd-hero-phase').textContent = waiting ? 'Between channels - waiting' : 'Testing channel';
    // A test is listed only while it runs. In the moments between one ending and the run
    // moving on (its result being settled, the next test taking its connection) the card
    // keeps the channel it last showed, never a heading with no channel under it.
    if (waiting) {
      byId('gd-hero-name').textContent = s.next_channel_name ? `Up next: ${s.next_channel_name}` : '';
      byId('gd-hero-url').textContent = '';
      byId('gd-hs-drops').textContent = 0;
      byId('gd-hs-data').textContent = fmtBytes(0);
    } else if (t) {
      byId('gd-hero-name').textContent = t.channel_name || '';
      byId('gd-hero-url').textContent = t.channel_url || '';
      byId('gd-hs-drops').textContent = t.drop_count ?? 0;
      byId('gd-hs-data').textContent = fmtBytes(t.live_bytes || 0);
    }
    byId('gd-hs-elapsed-stat').style.display = waiting ? 'none' : '';
    const wrap = byId('gd-hero-shot-wrap');
    const img = byId('gd-hero-shot');
    if (!waiting && t && t.screenshot_url) {
      if (img.src !== location.origin + t.screenshot_url) img.src = t.screenshot_url;
      wrap.style.display = '';
    } else if (waiting || t) {
      wrap.style.display = 'none';
    }
  }

  // ── A check on several accounts (app/tester_view.py, dev/changelog/2436) ───
  // A line per account. A line keeps its place and its node for the whole run, and a cell is
  // written only when it changed, so nothing moves and text you highlighted stays.
  const accountDot = (color) => `<span class="color-dot" style="background:${escHtml(color || 'var(--text-faint)')}"></span>`;
  const setHtml = (el, html) => { if (el.__drawn !== html) { el.innerHTML = html; el.__drawn = html; } };
  const setLine = (el, html, tip) => { setHtml(el, html); if (el.title !== tip) el.title = tip; };
  const sinceUtc = (iso) => (Date.now() - new Date(`${iso}Z`).getTime()) / 1000;

  function drawAccountLines(lines) {
    const body = byId('gd-accs');
    const ids = lines.map(l => String(l.account_id));
    if ([...body.children].map(tr => tr.dataset.account).join() !== ids.join()) {
      body.innerHTML = lines.map(l => `<tr data-account="${l.account_id}">` +
        `<td class="gd-la-acct"><div class="gd-la-who">${accountDot(l.color)}<b title="${escHtml(l.name)}">${escHtml(l.name)}</b></div></td>` +
        '<td class="gd-la-what"><div class="gd-la-one gd-la-title"></div><div class="gd-la-one gd-la-sub"></div></td><td class="gd-la-time num" data-l="Test"></td><td class="gd-la-data num" data-l="Data"></td>' +
        '<td class="gd-la-drops num" data-l="Drops"></td><td class="gd-la-shot"></td></tr>').join('');
    }
    lines.forEach((l, i) => {
      const row = body.children[i];
      const cell = (k) => row.querySelector(`.gd-la-${k}`);
      const testing = l.kind === 'testing';
      row.classList.toggle('is-still', !testing);
      const title = checkLineTitle(l);
      const sub = l.result ? `<span class="${l.result_cls}">${escHtml(l.result)}</span>: ${escHtml(l.sub)}` : escHtml(l.sub);
      // Two nodes: a countdown writes its title each second and leaves the line under it alone.
      setLine(cell('title'), escHtml(title), title);
      setLine(cell('sub'), sub, l.sub || '');
      setHtml(cell('time'), testing && l.started_at ? fmtDur(sinceUtc(l.started_at)) : '');
      setHtml(cell('data'), testing ? fmtBytes(l.live_bytes || 0) : '');
      setHtml(cell('drops'), testing ? String(l.drop_count || 0) : '');
      // The dashed box keeps the picture's place until there is one.
      setHtml(cell('shot'), l.screenshot_url
        ? `<button type="button" class="gd-la-pic" data-shot="${escHtml(l.screenshot_url)}" aria-label="Open the screenshot from ${escHtml(l.name)}"><img src="${escHtml(l.screenshot_url)}" alt=""></button>`
        : (testing || l.rest_ends_at ? '<span class="gd-la-pic is-none"></span>' : ''));
    });
  }

  // The log's list of accounts, and each account's color on its lines: a line written while
  // the check was on one account gets its dot when a second one joins.
  let logAccount = '';
  let logColors = new Map();
  function drawLogAccounts(lines) {
    const sig = JSON.stringify(lines.map(l => [l.account_id, l.name, l.color]));
    const pick = byId('gd-log-pick');
    if (pick.dataset.sig === sig) return;
    pick.dataset.sig = sig;
    logColors = new Map(lines.map(l => [String(l.account_id), l.color]));
    pick.innerHTML = '<option value="">All accounts</option>' +
      lines.map(l => `<option value="${l.account_id}">${escHtml(l.name)}</option>`).join('');
    if (!logColors.has(logAccount)) logAccount = '';
    pick.value = logAccount;
    byId('gd-test-log').querySelectorAll('[data-account]').forEach(paintLogDot);
    showLogLines();
  }
  function paintLogDot(row) {
    const dot = row.querySelector('.color-dot');
    if (dot) dot.style.background = logColors.get(row.dataset.account) || 'var(--text-faint)';
  }
  const logRows = () => [...byId('gd-test-log').children].filter(r => !r.classList.contains('gd-log-empty') && !r.hidden);
  function showLogLines() {
    [...byId('gd-test-log').children].forEach(r => { r.hidden = !!logAccount && r.dataset.account !== logAccount; });
    countLogLines();
  }
  function countLogLines() {
    byId('gd-log-count').textContent = counted(logRows().length, 'entry', 'entries');
  }

  // Sole live updater for the status bar's message. The bar is server-rendered from the
  // tester's state at page load and had no updater at all, so through a run of 104 channels
  // it sat on "Testing channel 1 of 104" - the one line on the page that says how far along
  // the run is, frozen at whatever was true when the page opened
  // (dev/docs/BUGS.md 2026-08-28 06:14 pm). Phrasing is duplicated in group_detail.html's
  // first frame of this region; the two must move together.
  function updateActionBarMsg(isMine) {
    if (!isMine) return;
    const el = byId('gd-check-msg');
    if (!el) return;
    const s = testerStatus;
    el.textContent = s.live ? s.live.summary : (s.current_phase || 'testing') === 'waiting'
      ? `Between channels - ${s.completed_channels} of ${s.total_channels} done.`
      : `Testing channel ${s.completed_channels + 1} of ${s.total_channels}.`;
  }

  // Append-only: rebuilding the node on every poll destroyed any text the user had
  // highlighted. Entries are matched by the server's monotonic `seq`, not by position,
  // because the server buffer evicts from the front past 500 entries.
  function updateLog(logs) {
    const el = byId('gd-test-log');
    if (!el || !logs || !logs.length) return;
    const fresh = logs.filter(e => (e.seq || 0) > lastLogSeq);
    if (fresh.length) {
      const placeholder = el.querySelector('.gd-log-empty');
      if (placeholder) placeholder.remove();
      const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
      fresh.forEach(e => {
        const row = document.createElement('div');
        row.dataset.account = e.account_id == null ? '' : e.account_id;
        row.hidden = !!logAccount && row.dataset.account !== logAccount;
        const t = fmtTimeTz(utcIsoToDate(e.ts), { seconds: true });
        const ts = document.createElement('span');
        ts.style.color = 'var(--text-muted)';
        ts.textContent = `[${t}]`;
        const msg = document.createElement('span');
        msg.style.color = LOG_COLORS[e.level] || 'var(--text-muted)';
        msg.textContent = e.msg;
        row.appendChild(ts);
        row.appendChild(document.createTextNode(' '));
        // Whose line it is, shown (and copied) only with several accounts.
        const who = document.createElement('span');
        who.className = 'gd-log-acct';
        if (e.account) {
          const dot = document.createElement('span');
          dot.className = 'color-dot';
          who.appendChild(dot);
        }
        who.appendChild(document.createTextNode(`${e.account || 'The run'} `));
        row.appendChild(who);
        paintLogDot(row);
        row.appendChild(msg);
        el.appendChild(row);
        lastLogSeq = Math.max(lastLogSeq, e.seq || 0);
      });
      // Hold the view still and defer trimming while the user has something highlighted.
      if (!hasSelectionIn(el)) {
        if (nearBottom) el.scrollTop = el.scrollHeight;
        while (el.childElementCount > 2000) el.removeChild(el.firstElementChild);
      }
    }
    countLogLines();
  }

  function pollStatus() {
    fetch('/api/channel-tests/status')
      .then(r => r.json())
      .then(s => {
        testerStatus = s;
        const isMine = isMineRun(s);
        updateHero(isMine);
        updateActionBarMsg(isMine);
        if (isMine) updateLog(s.logs || []);
        const justFinished = wasRunning && !isMine;
        // Another run (a game's check, another group's, a single test): any test it finishes
        // can be a row's latest result here - its own channel's, or another account's copy
        // of a row's stream - so while one is running the rows are re-read each time its
        // test moves on, and once when it ends. Keyed on the test, not the channel: a test
        // that starts and ends between two polls still moves the next one
        // (dev/changelog/1887).
        const otherSig = (s.is_running && !isMine)
          ? `${s.run_started_at}|${testsSig(s)}` : null;
        const otherMoved = otherSig !== otherTestSig;
        otherTestSig = otherSig;
        // A game's rows ask for a search each time (the star), so its own run re-reads them only
        // when the run moves on to another channel or finishes one, not on every poll.
        const mineSig = isMine ? `${s.run_started_at}|${(s.tests || []).map(x => x.channel_id).join(',')}|${s.completed_channels}` : null;
        const mineMoved = mineSig !== mineTestSig;
        mineTestSig = mineSig;
        if ((isMine && (!isGame || mineMoved)) || justFinished || otherMoved) refreshRows();
        // A run that STARTED while this page was open leaves the bar server-rendered from
        // the status it had then - the badge still says Scheduled and the action group
        // still offers Run rather than Stop. Only the message has an in-place updater, so
        // the rest needs the same reload the finish already takes. Guarded on jobStatus so
        // a page opened DURING a run (jobStatus already RUNNING) does not reload forever.
        const ownRunning = isGame ? !!G.running : G.jobStatus === statusVocab('OD_JOB_STATUS').RUNNING;
        const justStarted = isMine && !ownRunning;
        // The status badge and its action set are server-rendered per job status and have
        // no in-place JS updater, so a status that has moved on needs a full reload
        // rather than a table that quietly disagrees with the bar above it.
        if ((justFinished || justStarted) && !reloading) { reloading = true; location.reload(); return; }
        // A run of this check waits in line (dev/changelog/1900) and another run just ended: the
        // line moved, so the notice is drawn again - with this check running, or the next wait.
        const otherEnded = otherMoved && otherSig === null;
        if (otherEnded && byId('check-waiting') && !reloading) { reloading = true; location.reload(); return; }
        wasRunning = isMine;
        clearTimeout(pollTimer);
        pollTimer = setTimeout(pollStatus, isMine ? 2000 : ((ownRunning || otherSig !== null) ? 3000 : 15000));
      })
      .catch(() => { clearTimeout(pollTimer); pollTimer = setTimeout(pollStatus, 5000); });
  }

  setInterval(() => {
    if (!isMineRun(testerStatus)) return;
    const now = Date.now();
    if (testerStatus.live) drawAccountLines(testerStatus.live.lines);
    const t = firstTest(testerStatus);
    if (testerStatus.current_phase === 'testing' && t && t.started_at) {
      byId('gd-hs-elapsed').textContent = fmtDur((now - new Date(t.started_at + 'Z').getTime()) / 1000);
    }
    if (testerStatus.run_started_at) {
      byId('gd-hs-run-elapsed').textContent = fmtDur((now - new Date(testerStatus.run_started_at + 'Z').getTime()) / 1000);
    }
  }, 1000);

  // ── Wiring ────────────────────────────────────────────────────────────────

  // The Activity timeline's filter chips (app/history_filter.py): links swapped in place.
  bindHistoryChips('#gd-activity');

  document.addEventListener('click', (e) => {
    const shot = e.target.closest('[data-shot]');
    if (shot) { openLightbox(shot.dataset.shot); return; }

    const rowMenuBtn = e.target.closest('[data-rowmenu]');
    if (rowMenuBtn) { e.preventDefault(); openRowMenu(Number(rowMenuBtn.dataset.rowmenu), rowMenuBtn); return; }

    const expandBtn = e.target.closest('[data-expand]');
    // A plain click on the name opens the row; Ctrl, Cmd or a middle-click keeps the link's
    // own address, the channel's page, as a real link does.
    if (expandBtn && !(e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1)) {
      e.preventDefault();
      const id = Number(expandBtn.dataset.expand);
      if (expanded.has(id)) expanded.delete(id); else expanded.add(id);
      renderList();
      return;
    }

    const sortTh = e.target.closest('th[data-sort]');
    if (sortTh) { sortMenu.set(sortTh.dataset.sort); return; }

    const tileShow = e.target.closest('.mtile[data-quick]');
    if (tileShow) { e.preventDefault(); showFromTile(tileShow.dataset.quick); return; }

    const fieldPick = e.target.closest('[data-fieldpick]');
    if (fieldPick) {
      e.preventDefault();
      const k = fieldPick.dataset.fieldpick;
      toggleField(k, !fieldOn(k));
      renderFieldsMenu();
      renderList();
      return;
    }

    const openAct = e.target.closest('[data-openact]');
    if (openAct) {
      e.preventDefault();
      const r = rowById(Number(openAct.dataset.cid));
      if (r) rowAction(openAct.dataset.openact, r);
      return;
    }

    const bulk = e.target.closest('[data-bulk]');
    if (bulk) {
      e.preventDefault();
      const [which, dir] = bulk.dataset.bulk.split(':');
      closeMenus();
      // The one bulk route, and therefore the one writer.
      bulkPart(which, dir === 'on');
      return;
    }

    const act = e.target.closest('[data-act]');
    if (act) { e.preventDefault(); pageAction(act.dataset.act, act); return; }

    // Row-expand fallback, deliberately LAST: every real action inside the row (the
    // checkbox, a switch, the menu) is claimed above, and the name opens the row through
    // data-expand, so whatever is left over is dead space and opens the row too.
    //
    // `label.switch` has to be excluded by name. A .switch paints its .knob over its own
    // input (`position: absolute; inset: 0`, declared after it), so a real click lands on
    // the knob - which is a SIBLING of the input, not an ancestor, and `closest('input')`
    // misses it. Without this the fallback fired first and redrew the list, replacing
    // the tbody before the label's forwarded activation could reach the live input: the
    // row expanded, the switch sprang back, and nothing was ever posted.
    const row = e.target.closest('.gd-row');
    if (row && !e.target.closest('a, button, input, label.switch, .pick-cell')) {
      const id = Number(row.dataset.cid);
      if (expanded.has(id)) expanded.delete(id); else expanded.add(id);
      renderList();
    }
  });

  document.addEventListener('change', (e) => {
    const part = e.target.closest('[data-part]');
    if (part) { changePart(Number(part.dataset.cid), part.dataset.part, part.checked); return; }
    const streamPart = e.target.closest('[data-spart]');
    if (streamPart) { changeStreamPart(Number(streamPart.dataset.skey), streamPart.dataset.spart, streamPart.checked); return; }
    const account = e.target.closest('[data-apart]');
    if (account) { setAccount(Number(account.dataset.acid), !account.checked); return; }
    const streamSel = e.target.closest('[data-ssel]');
    if (streamSel) {
      const st = streamOfRow(Number(streamSel.dataset.ssel));
      if (!st) return;
      pickable(st).forEach(r => { if (streamSel.checked) selected.add(r.channel_id); else selected.delete(r.channel_id); });
      syncSelection();
      return;
    }
    if (e.target.id === 'gd-select-all') {
      selectableVisible().forEach(r => {
        if (e.target.checked) selected.add(r.channel_id); else selected.delete(r.channel_id);
      });
      renderList();
      return;
    }
    const sel = e.target.closest('[data-sel]');
    if (sel) {
      const id = Number(sel.dataset.sel);
      if (sel.checked) selected.add(id); else selected.delete(id);
      syncSelection();
    }
  });

  // The page turns and the size menu live in the table card's foot (renderPager). A new size is
  // stored once for every group and game page, and read back on each of them.
  const pagerHost = byId('gd-row-foot');
  pagerHost.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-pg]');
    if (!btn || btn.disabled) return;
    page += btn.dataset.pg === 'next' ? 1 : -1;
    renderList();
    // The next page starts at the top of the list, not wherever the foot was.
    const card = pagerHost.closest('.card');
    if (card) card.scrollIntoView({ block: 'start' });
  });
  pagerHost.addEventListener('change', (e) => {
    if (!e.target.matches('[data-pg-size]')) return;
    const picked = PAGE_SIZES.find(n => String(n) === e.target.value);
    if (picked === undefined || picked === pageSize) return;
    pageSize = picked;
    page = 1;
    renderList();
    jsonFetch('/api/user-prefs/group_detail_page_size', { method: 'POST', body: JSON.stringify({ value: picked }) })
      .catch(() => showToast('Could not keep that page size for next time.', { type: 'error' }));
  });

  const searchInput = byId('gd-search');
  if (searchInput) {
    searchInput.addEventListener('input', () => {
      searchTerm = searchInput.value;
      renderList();
    });
    searchInput.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || !searchInput.value) return;
      searchInput.value = '';
      searchTerm = '';
      renderList();
    });
  }

  const clearSel = byId('gd-clear-selection');
  if (clearSel) clearSel.addEventListener('click', () => { selected.clear(); renderList(); });

  const testSelected = byId('gd-test-selected');
  if (testSelected) {
    testSelected.addEventListener('click', () => {
      const ids = selectedVisibleIds();
      if (!ids.length) return;
      const err = byId('gd-bulk-error');
      err.style.display = 'none';
      testSelected.disabled = true;
      testSelected.textContent = 'Starting…';
      (isGame ? startGameTest(ids) : runOrWait(jobApi('test-selected'), { channel_ids: ids }))
        // Reached with the page staying: the offer to wait was shown (a reload follows a start).
        .then(() => syncSelection())
        .catch(e => {
          err.textContent = e.message || 'Request failed.';
          err.style.display = '';
          syncSelection();
        });
    });
  }

  const logPick = byId('gd-log-pick');
  if (logPick) {
    logPick.addEventListener('change', () => {
      logAccount = logPick.value;
      showLogLines();
      const el = byId('gd-test-log');
      el.scrollTop = el.scrollHeight;
    });
  }

  const logCopy = byId('gd-log-copy');
  if (logCopy) {
    logCopy.addEventListener('click', async () => {
      const rows = logRows();
      const many = byId('gd-log-card').classList.contains('is-many');
      const words = (r) => [...r.childNodes].filter(n => many || n.className !== 'gd-log-acct').map(n => n.textContent).join('');
      if (!rows.length) { showToast('Nothing to copy.', { type: 'error' }); return; }
      try {
        await copyText(rows.map(words).join('\n'));
        showToast(`Copied ${counted(rows.length, 'log line')}.`);
      } catch (err) {
        showToast(err.message, { type: 'error' });
      }
    });
  }

  // ── Start ─────────────────────────────────────────────────────────────────

  // `?settings=<block>` opens the Settings tab on that block, so a surface with no room for
  // a settings control of its own - the groups list kebab's `Schedule health check` - can
  // link at one instead of growing a second copy of it (dev/changelog/1078). An unknown
  // block opens the tab with nothing lit.
  const settingsFocus = new URLSearchParams(window.location.search).get('settings');

  renderSettingsTab();
  renderSummary();
  renderDeleteBanner();
  renderBanners();
  renderDupBanner();
  renderStrandedBanner();
  renderMissingBanner();
  renderUncarriedBanner();
  renderFieldsMenu();
  renderList();
  pollStatus();

  // The tabs (design/standard.md 4.5): each its own address (?tab=), the back button going to
  // the one before. A tab not on screen is hidden, never torn down, so its state survives.
  const tabStrip = byId('gd-tabs');
  if (tabStrip) {
    // goLinks: a card's link to another tab (Settings, on a card's foot) chooses it in place.
    initTabs(tabStrip, {
      param: 'tab',
      goLinks: true,
      onSelect: (id) => {
        document.querySelectorAll('[data-tab-panel]').forEach(p => { p.hidden = p.dataset.tabPanel !== id; });
        // What's on's grid measures its room when it draws; one drawn while hidden measures 0.
        if (id === 'whatson') window.dispatchEvent(new Event('resize'));
        // Customize arranges the Channels tab's cards, so it shows on that tab alone.
        const cust = byId('gd-customize');
        if (cust) cust.hidden = id !== 'channels';
        if (id !== 'channels') sectionLayout.close();
      },
    });
  }
  if (settingsFocus) openSettings(settingsFocus);
  // `?setup=guide`: the last screen of Search's Merge into one channel asked for the TV Guide
  // (dev/changelog/2266). Taken off the address once read, so a reload does not ask again.
  if (new URLSearchParams(window.location.search).get('setup') === 'guide') {
    const here = new URL(window.location.href);
    here.searchParams.delete('setup');
    window.history.replaceState(null, '', here);
    if (needsPromotion() && !G.inGuide) openWalkthrough('guide');
  }

  // Crossing the breakpoint redraws what branches on it: the phone's checkbox is in its lead.
  const onBreakpointChange = () => renderList();
  if (MOBILE_MQ.addEventListener) MOBILE_MQ.addEventListener('change', onBreakpointChange);
  else if (MOBILE_MQ.addListener) MOBILE_MQ.addListener(onBreakpointChange);
})();
