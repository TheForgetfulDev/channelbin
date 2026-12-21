/* The Readiness check page (templates/readiness.html): what this install can and cannot do,
   and what stands behind each answer. Server side is app/readiness.py, which owns the registries,
   the states and the verdict sentence. Rules and design record: dev/changelog/950, built
   from dev/mockups/40-readiness.html; its body redrawn from mockup 106 (dev/changelog/2139): the
   verdict as a banner, the capabilities as band rows under Needs you, Not set up and Working.

   ONE updater for the page: render(). Every action mutates `state` and calls it; nothing
   writes into #rd-content anywhere else. Events are delegated on #readiness, because render()
   replaces its innerHTML and per-element handlers bound once at load would be destroyed by
   the first rebuild.

   The nav counts are NOT written here. base.html owns those nodes and exposes
   window.__applyReadiness as their one writer - this page hands it the `nav` block of
   whatever payload it just fetched, so silencing a check moves the badge on the click
   rather than at the next poll. */
(() => {
  'use strict';

  const root = document.getElementById('readiness');
  if (!root) return;

  const content = document.getElementById('rd-content');
  const headPill = document.getElementById('rd-head-pill');
  const runAllBtn = document.getElementById('rd-runall');
  const copyBtn = document.getElementById('rd-copy');

  /* The seven states, every one named. `checking` is the client-side transient while a run
     is in flight - the server never sends it - and it is listed here rather than left to a
     trailing else, so the next state added has to be given a label instead of silently
     rendering as something it is not.
     The labels are duplicated in app/readiness.py::STATUS_LABELS, which writes the copied
     report - tests/test_readiness.py::ReportTests fails when the two drift. */
  const STATUS = {
    ready:     { label: 'Ready', cls: 'b-done',
                 tip: 'Checked, and it is fine.' },
    unknown:   { label: 'Could not check', cls: 'b-warn',
                 tip: 'The check could not run, so the result is unknown.' },
    attention: { label: 'Attention', cls: 'b-warn',
                 tip: 'It works for now, but needs fixing.' },
    problem:   { label: 'Problem', cls: 'b-fail',
                 tip: 'Something is broken right now.' },
    nothing:   { label: 'Nothing to check', cls: 'b-abort',
                 tip: 'There is nothing here to check yet.' },
    not_run:   { label: 'Not run yet', cls: 'b-abort',
                 tip: 'Runs only when you ask, because it starts a process, logs in to a provider\nor sends a message.' },
    checking:  { label: 'Checking', cls: 'b-running', tip: 'Running right now.' },
  };

  // A capability's icon tile: its mark (the server's CAP_MARK) in its state's tone.
  const CAP_TONE = { can: 'green', cannot: 'red', degraded: 'amber', unknown: 'amber', none: 'blue' };

  /* The three bands, in this order (mockup 106: what needs you first). Every capability state
     is named in one of them, so a new state has to be placed rather than vanish. */
  const BANDS = [
    { k: 'need', name: 'Needs you', note: 'Not working, or not fully', states: ['cannot', 'degraded', 'unknown'] },
    { k: 'none', name: 'Not set up', note: 'Nothing to check until you use it', states: ['none'] },
    { k: 'can', name: 'Working', note: '', states: ['can'] },
  ];

  const state = {
    data: null,
    open: new Set(),      // capability ids the user has expanded
    rows: new Set(),      // `${capId}:${checkId}` rows the user has expanded
    checking: new Set(),  // checks with a run in flight
    busy: new Set(),      // checks with a one-click fix in flight
    progress: null,
  };

  const byId = (id) => (state.data ? state.data.checks.find((c) => c.id === id) : null);

  function pill(status) {
    const s = STATUS[status] || STATUS.unknown;
    return `<span class="badge ${s.cls}" data-tip="${escHtml(s.tip)}">${
      status === 'checking' ? '<span class="pulse"></span>' : ''}${escHtml(s.label)}</span>`;
  }

  function statusOf(row) {
    return state.checking.has(row.id) ? 'checking' : row.status;
  }

  /* The reason line. When several things block one capability, every one of them is named
     on its own line rather than the first being named and the rest counted
     (dev/changelog/950). An ignored check never reaches here - the server left it out of
     the capability's state entirely. */
  function reasonLine(cap) {
    const rows = (ids) => ids.map(byId).filter(Boolean);
    const noun = (row) => {
      const short = row.short || row.label;
      // ffmpeg and ffprobe are command names and are never capitalized, not even at the
      // start of a sentence.
      if (short.startsWith('ffmpeg') || short.startsWith('ffprobe')) return short;
      return short.charAt(0).toUpperCase() + short.slice(1);
    };
    const list = (items) => `<ul class="rd-whylist">${items.map((r) =>
      `<li><strong>${escHtml(noun(r))}</strong> &middot; ${escHtml(r.found)}</li>`).join('')}</ul>`;
    const one = (r) => `${escHtml(noun(r))}: ${escHtml(r.found)}`;

    const blockers = rows(cap.blockers);
    if (blockers.length) {
      const lead = '<span class="rd-lead-bad">No.</span>';
      if (blockers.length > 1) {
        return `${lead} ${blockers.length} things are stopping this:${list(blockers)}`;
      }
      return `${lead} ${one(blockers[0])}`;
    }
    const soft = rows(cap.degraded);
    if (soft.length) {
      const lead = '<span class="rd-lead-warn">Yes, but not fully.</span>';
      if (soft.length > 1) {
        return `${lead} ${soft.length} things are degraded:${list(soft)}`;
      }
      return `${lead} ${one(soft[0])}`;
    }
    const unsure = rows(cap.unknown);
    if (unsure.length) {
      return `Not known. ${escHtml(noun(unsure[0]))} could not be checked.`;
    }
    if (cap.state === 'none') {
      const nothing = rows(cap.nothing);
      // A NOTHING finding is a whole sentence on its own ("There are no accounts to sync"),
      // so the check's noun in front of it only repeated it (dev/changelog/1366).
      return `Nothing is set up for this yet. ${escHtml(nothing[0].found)}.`;
    }
    const running = cap.needs.filter((id) => state.checking.has(id));
    if (running.length) {
      const row = byId(running[0]);
      return `Yes so far. Checking ${escHtml(row.short || row.label)} right now.`;
    }
    const notRun = rows(cap.not_run);
    if (notRun.length) {
      return `Yes so far. ${notRun.length}
        ${plural(notRun.length, 'check behind this has', 'checks behind this have')} not been run yet.`;
    }
    const ignored = cap.ignored.length
      ? ` <span class="rd-dv">(${cap.ignored.length} ignored)</span>` : '';
    return `Yes. ${cap.needs.length} ${plural(cap.needs.length, 'check')} behind this, all ready.${ignored}`;
  }

  /* One click here, or a link to the page that owns it - never both on one row. The server
     decides which by sending exactly one of `action` and `link`. A row with nothing to check
     offers its link only when it says how to set the thing up (`setup`), because only then
     is the empty state something the user can change (dev/changelog/1271). */
  function fixButtons(row) {
    const status = statusOf(row);
    if (status === 'nothing') {
      return row.setup && row.link ? `<a class="btn btn-sm" href="${escHtml(row.link.url)}">${
        escHtml(row.link.label)} ${icon('forward')}</a>` : '';
    }
    if (status === 'ready' || status === 'checking') return '';
    if (status === 'not_run') {
      return `<button class="btn btn-sm btn-primary" data-run="${escHtml(row.id)}">Run it</button>`;
    }
    if (state.busy.has(row.id)) {
      return '<span class="rd-dv">Working...</span>';
    }
    if (row.action) {
      return `<button class="btn btn-sm btn-primary" data-fix="${escHtml(row.id)}">${
        escHtml(row.action.label)}</button>`;
    }
    if (row.link) {
      return `<a class="btn btn-sm" href="${escHtml(row.link.url)}">${
        escHtml(row.link.label)} ${icon('forward')}</a>`;
    }
    return '';
  }

  /* Ignore and Stop ignoring are in the check's menu (mockup 106). A ready check that is not
     ignored has nothing to put there, so it has no menu. */
  function ignoreMenu(row) {
    if (!row.ignorable) return '';
    let item;
    if (row.ignored) {
      item = `<button type="button" class="menu-item tip-plain" data-act="unignore" data-unignore="${escHtml(row.id)}"
        data-tip="Count this one again.">Stop ignoring</button>`;
    } else if (statusOf(row) !== 'ready') {
      item = `<button type="button" class="menu-item tip-plain" data-act="ignore" data-ignore="${escHtml(row.id)}"
        data-tip="Stop counting this check. It stays on the page, dimmed, but no longer affects the verdict or the count beside Readiness in the menu.">Ignore this</button>`;
    } else return '';
    return `<span class="menu-wrap"><button type="button" class="btn btn-sm btn-icon" data-menu aria-label="More for ${
      escHtml(row.label)}">${icon('more')}</button><div class="menu">${item}</div></span>`;
  }

  function detailBlock(row) {
    const status = statusOf(row);
    const lines = [['What was checked', escHtml(row.tested), '']];
    lines.push(['What came back', escHtml(row.found),
      status === 'problem' ? 'bad' : (status === 'attention' ? 'warn' : '')]);
    if (status !== 'ready' && status !== 'nothing') {
      lines.push(['What breaks', escHtml(row.without), '']);
    }
    if (row.setup && status === 'nothing') {
      lines.push(['How to set it up', escHtml(row.setup), '']);
    }
    if (row.note && (status === 'not_run' || status === 'checking')) {
      lines.push(['When it runs', escHtml(row.note), '']);
    }
    if (row.ignored) {
      lines.push(['Ignored', 'Still checked, but not counted in the verdict or the count '
        + 'beside Readiness in the menu. Stop ignoring to count it again.', '']);
    }
    if (row.link && row.action) {
      lines.push(['Where to change it', escHtml(row.link.label), '']);
    }
    if (Array.isArray(row.detail) && row.detail.length) {
      lines.push(['Components', row.detail.map((c) => {
        const good = c.available === true;
        const mark = icon(good ? 'ok' : (c.available === null ? 'unknown' : 'failed'));
        return `<div class="rd-comp"><span class="${good ? 'rd-comp-ok' : 'rd-comp-x'}">${mark}</span>
          <span><strong>${escHtml(c.label)}</strong> &middot; ${escHtml(c.used_for)}${
          good ? '' : `<br><span class="rd-dv bad">${escHtml(c.without)}</span>`}</span></div>`;
      }).join(''), '']);
    }
    lines.push(['Last checked', row.last_run
      ? escHtml(fmtTimeTz(utcIsoToDate(row.last_run)))
      : (status === 'not_run' ? 'Never' : 'When the page loaded'), '']);
    return `<div class="rd-detail">${lines.map(([k, v, cls]) =>
      `<div class="rd-dk">${escHtml(k)}</div><div class="rd-dv ${cls}">${v}</div>`).join('')}</div>`;
  }

  function checkRow(capId, row) {
    const key = `${capId}:${row.id}`;
    const open = state.rows.has(key);
    const status = statusOf(row);
    return `<div class="rd-check s-${escHtml(status)}${open ? ' open' : ''}${
      row.ignored ? ' rd-muted' : ''}" data-row="${escHtml(key)}">
      <button type="button" class="rd-caret" data-rowtoggle="${escHtml(key)}" aria-expanded="${open}"
        aria-label="${open ? 'Hide' : 'Show'} what this check found">${icon('expand')}</button>
      <div class="rd-c-main">
        <div class="rd-c-name" data-rowtoggle="${escHtml(key)}">${escHtml(row.label)} ${pill(status)}</div>
        <div class="row-sub" data-rd="found">${escHtml(row.found)}</div>
        ${open ? detailBlock(row) : ''}
      </div>
      <div class="row-acts" data-rd="act">${fixButtons(row)}${ignoreMenu(row)}</div>
    </div>`;
  }

  /* One capability: a band row (design/standard.md 4.9) whose click opens its checks under it.
     Rows are NOT auto-opened: the reason line already says how many are wrong
     (dev/changelog/950). */
  function capRow(cap) {
    const open = state.open.has(cap.id);
    const bad = cap.blockers.length + cap.degraded.length + cap.unknown.length;
    const rows = cap.needs.map(byId).filter(Boolean);
    const single = bad === 1;
    const worst = byId(cap.blockers[0] || cap.degraded[0] || cap.unknown[0] || cap.not_run[0]);
    // One blocker gets its fix on the summary row. Several do not: there is no one button
    // for three different problems, so the row gets a count and the fixes live on the
    // individual checks inside it.
    let act = worst && single ? fixButtons(worst) : '';
    if (cap.state === 'none') {
      const settable = byId(cap.nothing.find((id) => (byId(id) || {}).setup));
      if (settable) act = fixButtons(settable);
    }
    const chip = bad > 1
      ? ` <span class="badge b-fail tip-plain" data-tip="Open this row to see what is wrong and how to fix each one.">${bad} to fix</span>`
      : '';
    const order = ['problem', 'unknown', 'attention', 'not_run', 'nothing', 'ready'];
    const ordered = rows.slice().sort((a, b) =>
      (order.indexOf(statusOf(a)) - order.indexOf(statusOf(b)))
      || (cap.needs.indexOf(a.id) - cap.needs.indexOf(b.id)));
    return `<div data-item="${escHtml(cap.id)}">
      <div class="band-row rd-cap${open ? ' open' : ''}" data-cap="${escHtml(cap.id)}">
        <div class="row-lead">${iconTile(cap.mark, CAP_TONE[cap.state] || 'amber')}</div>
        <div class="row-main">
          <div class="row-name" data-rd="name">${escHtml(cap.label)}${chip}</div>
          <div class="row-sub" data-rd="why">${reasonLine(cap)}</div>
        </div>
        <div class="row-acts" data-rd="act">${act}<button type="button" class="btn btn-sm btn-icon rd-open" data-cap="${
          escHtml(cap.id)}" aria-expanded="${open}" aria-label="${open ? 'Hide' : 'Show'} the checks behind this">${
          icon('expand')}</button></div>
      </div>
      ${open ? `<div class="rd-checks">${ordered.map((r) => checkRow(cap.id, r)).join('')}</div>` : ''}
    </div>`;
  }

  function headPillFor(d) {
    const blocked = d.nav.blocked;
    const degraded = d.nav.degraded;
    const unsure = d.capabilities.filter((c) => c.state === 'unknown').length;
    if (blocked) {
      return ['b-fail', 'Not ready',
        `${blocked} ${plural(blocked, 'thing')} cannot be done right now.`];
    }
    if (degraded) {
      // The verdict's own words: "Degraded" beside "Ready to record, but 1 thing needs
      // attention" read as two answers (dev/changelog/1292).
      return ['b-warn', 'Needs attention',
        'Everything works, but some of it needs attention.'];
    }
    if (unsure) {
      return ['b-warn', 'Unknown',
        'At least one check could not get an answer.'];
    }
    return ['b-done', 'Ready', 'Every check passed.'];
  }

  function render() {
    const d = state.data;
    if (!d) return;
    // A redraw takes an open check menu with it; closing it first lets the scroll lock it set
    // go too (util.js closeMenus).
    if (root.querySelector('.menu.open')) closeMenus();
    const [cls, label, tip] = headPillFor(d);
    headPill.className = `badge ${cls}`;
    headPill.textContent = label;
    headPill.setAttribute('data-tip', tip);

    const notRun = d.counts.not_run;
    runAllBtn.textContent = notRun
      ? `Run ${notRun} more ${plural(notRun, 'check')}`
      : 'Run every check again';
    // What each check does when run: its own `note`, the sentence its row shows while it
    // waits, so the button and the rows cannot describe one check two ways.
    const costly = d.checks.filter((c) => c.cost === 'ondemand'
      && (!notRun || c.status === 'not_run'));
    runAllBtn.setAttribute('data-tip', costly.map((c) => `${c.label}: ${c.note}`).join('\n\n'));

    const v = d.verdict;
    const c = d.counts;
    // Every state that counted a check is named, so the parts add up to the total. Leaving
    // out "nothing to check" made "24 checks · 16 ready · 2 need attention · 4 not run yet"
    // add to 22 (dev/docs/BUGS.md 2026-10-26 09:35:03 AM).
    const meta = [`${c.counted} checks`, `${c.ready} ready`];
    if (c.attention) meta.push(`${c.attention} need attention`);
    if (c.problem) meta.push(`${c.problem} ${plural(c.problem, 'problem')}`);
    if (c.unknown) meta.push(`${c.unknown} could not be checked`);
    if (c.nothing) meta.push(`${c.nothing} with nothing to check yet`);
    if (c.not_run) meta.push(`${c.not_run} not run yet`);
    // Always named, even at zero-free: the point of silencing is that the count stops
    // shouting, not that the page stops admitting it was told to look away.
    if (c.ignored) meta.push(`${c.ignored} ignored`);

    const progress = state.progress
      ? `<div class="rd-progress"><div class="rd-bar"><span style="width:${state.progress.pct}%"></span></div>
         <span>${escHtml(state.progress.label)}</span></div>`
      : '';

    const caps = d.capabilities;
    const bands = BANDS.map((b) => {
      const list = caps.filter((cap) => b.states.includes(cap.state));
      if (!list.length) return '';
      return `<div data-section="${b.k}"><div class="band"><b class="band-name">${b.name}</b>${
        b.note ? `<span class="band-note">${b.note}</span>` : ''}<span class="band-n">${list.length}</span></div>${
        list.map(capRow).join('')}</div>`;
    }).join('');
    const placed = new Set(BANDS.flatMap((b) => b.states));
    caps.filter((cap) => !placed.has(cap.state))
      .forEach((cap) => console.error(`Readiness: no band for capability state "${cap.state}"`));

    content.innerHTML = `<div class="notice-banner notice-banner-${escHtml(v.level)}" id="rd-verdict">
        ${icon(v.mark)}
        <div class="notice-banner-body">
          <div class="notice-banner-title" data-rd="head">${escHtml(v.head)}</div>
          <div class="notice-banner-sub" data-rd="sub">${escHtml(v.sub)}</div>
          <div class="notice-banner-sub" data-rd="meta">${escHtml(meta.join(' · '))}</div>
        </div>
      </div>
      ${progress}
      <section class="card band-list" id="rd-list">
        <div class="card-head"><h2>${iconTile('nav-readiness', 'green')}What ChannelBin can do <span class="cnt">${
          caps.length}</span></h2><p class="card-note">Open one to see its checks.</p></div>
        ${bands}
      </section>`;
  }

  function apply(payload) {
    state.data = payload;
    // base.html owns the nav badge and is its one writer; this hands it the numbers that
    // arrived with the payload so a silenced check stops counting on the click.
    if (window.__applyReadiness) window.__applyReadiness(payload.nav);
    render();
    followSyncQueue(payload.sync_queue_active);
  }

  /* While a sync queue runs, the page re-reads itself so the row follows it, and says when it
     ends. A re-read waits out a drag-select, an open menu and a dialog, because render() would
     wipe them. */
  const QUEUE_POLL_MS = 10000;
  let queueTimer = null;
  let queueWasActive = false;

  function followSyncQueue(active) {
    clearTimeout(queueTimer);
    if (queueWasActive && !active) {
      showToast('The account syncs have finished. The check below shows how they went.');
    }
    queueWasActive = !!active;
    if (active) queueTimer = setTimeout(rereadForQueue, QUEUE_POLL_MS);
  }

  function rereadForQueue() {
    if (hasSelectionIn(root) || overlayOpen()) queueTimer = setTimeout(rereadForQueue, QUEUE_POLL_MS);
    else load();
  }

  function load() {
    jsonFetch('/api/readiness')
      .then(apply)
      .catch((e) => {
        content.innerHTML = `<p class="page-intro">Could not load the readiness check:
          ${escHtml(e.message)}</p>`;
      });
  }

  function runCheck(id) {
    state.checking.add(id);
    render();
    return jsonFetch('/api/readiness/run', {
      method: 'POST', body: JSON.stringify({ check: id }),
    }).then((payload) => {
      state.checking.delete(id);
      apply(payload);
    }).catch((e) => {
      state.checking.delete(id);
      render();
      showToast(`That check could not be run: ${e.message}`, { type: 'error' });
    });
  }

  // One run at a time: a second click would send every check again beside the first (a test
  // notification twice, a provider login twice at once).
  let runningAll = false;
  function runAll() {
    if (runningAll || !state.data) return Promise.resolve();
    runningAll = true;
    return runAllChecks().finally(() => { runningAll = false; });
  }

  function runAllChecks() {
    const pending = state.data.checks.filter((c) => c.status === 'not_run').map((c) => c.id);
    if (!pending.length) {
      // Nothing is waiting, so this is a re-run of the expensive ones rather than a first
      // run. The cheap checks never stopped being current - they are measured on every load.
      const all = state.data.checks.filter((c) => c.cost === 'ondemand').map((c) => c.id);
      return all.reduce((chain, id) => chain.then(() => runCheck(id)), Promise.resolve())
        .then(() => { state.progress = null; render(); showToast('Every check re-run.'); });
    }
    let done = 0;
    return pending.reduce((chain, id) => chain.then(() => {
      const row = byId(id);
      state.progress = { pct: Math.round((done / pending.length) * 100), label: row.label };
      return runCheck(id).then(() => { done += 1; });
    }), Promise.resolve()).then(() => {
      state.progress = null;
      render();
      showToast(`Ran ${pending.length} ${plural(pending.length, 'check')}.`);
    });
  }

  /* A one-click fix is a POST to the endpoint that already owns it - the index rebuild, the
     notification test, stopping the sync queue. */
  function applyFix(id) {
    const row = byId(id);
    if (!row || !row.action) return;
    if (row.action.accounts) {
      confirmSyncQueue({
        url: row.action.urls[0],
        label: row.action.label,
        accounts: row.action.accounts,
        onStart: () => { state.busy.add(id); render(); },
        onSettled: () => { state.busy.delete(id); load(); },
      });
      return;
    }
    state.busy.add(id);
    render();
    row.action.urls.reduce(
      (chain, url) => chain.then(() => jsonFetch(url, { method: 'POST' })),
      Promise.resolve(),
    ).then((res) => {
      showToast((res && res.message) || `${row.action.label} - done. Re-checking.`);
    }).catch((e) => {
      showToast(`${row.action.label} failed: ${e.message}`, { type: 'error' });
    }).finally(() => {
      state.busy.delete(id);
      load();
    });
  }

  function setIgnored(id, ignored) {
    jsonFetch('/api/readiness/ignore', {
      method: 'POST', body: JSON.stringify({ check: id, ignored }),
    }).then(apply)
      .catch((e) => showToast(`Could not change that: ${e.message}`, { type: 'error' }));
  }

  // On a phone a check's menu is the bottom sheet, as on every rebuilt list (util.js openMenuSheet).
  root.addEventListener('click', (ev) => {
    const btn = ev.target.closest('.rd-check [data-menu]');
    if (!btn || !isPhone()) return;
    ev.preventDefault();
    ev.stopPropagation();
    closeMenus();
    const row = byId(btn.closest('[data-row]').dataset.row.split(':')[1]);
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: row ? row.label : '',
      onAct: (act, copy) => setIgnored(copy.dataset.ignore || copy.dataset.unignore, act === 'ignore'),
    });
  }, true);

  root.addEventListener('click', (ev) => {
    const run = ev.target.closest('[data-run]');
    if (run) { ev.stopPropagation(); runCheck(run.dataset.run); return; }
    const fix = ev.target.closest('[data-fix]');
    if (fix) { ev.stopPropagation(); applyFix(fix.dataset.fix); return; }
    const ignore = ev.target.closest('[data-ignore]');
    if (ignore) { ev.stopPropagation(); closeMenus(); setIgnored(ignore.dataset.ignore, true); return; }
    const unignore = ev.target.closest('[data-unignore]');
    if (unignore) { ev.stopPropagation(); closeMenus(); setIgnored(unignore.dataset.unignore, false); return; }
    if (ev.target.closest('#rd-runall')) { runAll(); return; }
    if (ev.target.closest('#rd-copy')) {
      // Written server-side (app/readiness.py::report_text), the same text the support
      // bundle ships as readiness.txt.
      if (!state.data) return;
      copyText(state.data.report)
        .then(() => showToast('Report copied.'))
        .catch((e) => showToast(e.message, { type: 'error' }));
      return;
    }
    // A link out of the page is a real navigation, not a row toggle.
    if (ev.target.closest('a[href]')) return;
    // A drag that selected text to copy is not a click on the row: toggling re-renders the
    // list and wipes the selection (dev/docs/BUGS.md 2026-10-31 @ 01:47:58 PM).
    if (hasSelectionIn(root)) return;
    // The check row inside an expanded capability is matched BEFORE the capability itself:
    // the inner row is nested in the outer one and both would otherwise match.
    const rowToggle = ev.target.closest('[data-rowtoggle]');
    if (rowToggle) {
      const key = rowToggle.dataset.rowtoggle;
      if (state.rows.has(key)) state.rows.delete(key); else state.rows.add(key);
      render();
      return;
    }
    const cap = ev.target.closest('[data-cap]');
    if (cap) {
      const id = cap.dataset.cap;
      if (state.open.has(id)) state.open.delete(id); else state.open.add(id);
      render();
    }
  });

  load();
})();
