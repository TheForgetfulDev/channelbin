/* Scheduled jobs (templates/jobs.html).
   Rollout: dev/changelog/446; the table redrawn from mockup 106 in dev/changelog/2139.

   The list is a plain table (static/js/plain-table.js): a search, + Filter with Type and Near
   another job, headings that sort, a phone card a row. Row actions live behind a kebab
   (a phone's bottom sheet), bound through one delegated listener.

   The three confirm() prompts this replaced were all doing the same illegal
   thing: overloading OK/Cancel with two different outcomes, neither of which was
   "don't run it". Two said so in their own prose - "Click Cancel to clear the
   scheduled run" - which means Cancel ran the job. Each is now a modal with
   verb-named buttons (DESIGN.md 4), so the button pressed is the thing done. */
(() => {
  'use strict';

  const holder = document.getElementById('jb-table');
  if (!holder) return;

  // Every job type is named: a new one added to _build_job_list must be given its words here
  // rather than landing in a silent fallthrough (it is drawn by its raw key, neutral).
  const TYPE = {
    recurring: ['Recurring', 'b-neutral'],
    active: ['Active', 'b-running'],
    on_event: ['Per recording', 'b-sched'],
    one_off: ['One-off', 'b-sched'],
    waiting: ['Waiting', 'b-warn'],
  };
  const typeChip = (t) => {
    const [label, cls] = TYPE[t] || [t, 'b-abort'];
    return `<span class="badge ${cls}">${escHtml(label)}</span>`;
  };

  // The dot: how close a job's next run is to another job's. A quick check and a health
  // check waiting for the tester are not compared, and their dot says so rather than
  // claiming "nothing nearby".
  function dot(j) {
    let cls;
    let tip;
    if (j.overlap_waiting) {
      cls = 'none';
      tip = 'Not compared\nIt waits for the tester and starts as soon as it is free, so it has no time of its own to compare.';
    } else if (j.overlap_probe) {
      cls = 'none';
      tip = "Not compared\nA quick check that takes a moment and never gets in another job's way.";
    } else if (j.overlap === 'red') {
      cls = 'red';
      tip = 'Runs at the same time as another job\nJobs that would slow each other down take turns.';
    } else if (j.overlap === 'yellow') {
      cls = 'yellow';
      tip = 'Runs close to another job\nAnother job starts within 5 minutes of this one.';
    } else if (j.overlap === 'green') {
      cls = 'green';
      tip = 'Nothing near\nNothing else is scheduled near this job.';
    } else {
      cls = 'none';
      tip = `Not compared\nNo overlap reading ("${j.overlap}").`;
    }
    return `<span class="jb-dot ${cls} tip-plain" data-tip="${escHtml(tip)}"></span>`;
  }

  const next = (j) => `${escHtml(j.next_run_et || '-')}${j.next_run_relative ? ` (${escHtml(j.next_run_relative)})` : ''}`;
  const sub = (text, cls = '') => (text ? `<div class="row-sub${cls ? ` ${cls}` : ''}">${escHtml(text)}</div>` : '');
  const lastRun = (j) => sub(j.last_run_line, j.last_run_tone === 'bad' || j.last_run_tone === 'warn' ? j.last_run_tone : '');

  function nameCell(j) {
    // The phone card's lines (design/standard.md 4.10): what the Next run and Schedule
    // columns say on a desktop, every line of them, so a phone loses none.
    const phone = `<div class="row-sub pc-only">Next: ${next(j)}</div>`
      + (j.stop_run_et ? `<div class="row-sub pc-only">Stops ${escHtml(j.stop_run_et)}</div>` : '')
      + (j.pending_lines || []).map((l) => `<div class="row-sub pc-only">${escHtml(l)}</div>`).join('')
      + (j.schedule_description ? `<div class="row-sub pc-only">${escHtml(j.schedule_description)}</div>` : '')
      + (j.duration_line ? `<div class="row-sub pc-only">${escHtml(j.duration_line)}</div>` : '')
      + (j.last_run_line ? lastRun(j).replace('class="row-sub', 'class="row-sub pc-only') : '');
    return `<div class="jb-name">${dot(j)}<div><div class="row-name">${escHtml(j.display_name)}</div>${
      sub(j.what)}${phone}</div></div>`;
  }

  function nextCell(j) {
    return `<div class="mono">${escHtml(j.next_run_et || '-')}</div>${sub(j.next_run_relative)}`
      + (j.stop_run_et ? sub(`Stops ${j.stop_run_et}`) : '')
      + (j.pending_lines || []).map((l) => sub(l)).join('');
  }

  function scheduleCell(j) {
    return `<div>${escHtml(j.schedule_description || '-')}</div>${sub(j.duration_line)}${lastRun(j)}`;
  }

  function menuCell(j) {
    const items = [];
    if (j.edit_url) {
      const label = j.edit_label
        || (['one_off', 'active'].includes(j.type) && /^(start_|active_)/.test(j.id) ? 'Edit' : 'Settings');
      items.push(`<a href="${escHtml(j.edit_url)}">${escHtml(label)}</a>`);
    }
    if (j.run_url) {
      items.push(`<button type="button" class="menu-item" data-act="run" data-url="${escHtml(j.run_url)}" data-name="${escHtml(j.display_name)}"${
        j.run_keep_schedule_prompt ? ' data-keep-prompt="1"' : ''}${
        j.skip_url ? ` data-skip-url="${escHtml(j.skip_url)}" data-next-run="${escHtml(`${j.next_run_et} (${j.next_run_relative})`)}"` : ''}>Run now</button>`);
    } else if (j.run_disabled_reason) {
      items.push(`<button type="button" class="menu-item disabled" data-act="run-disabled" data-reason="${escHtml(j.run_disabled_reason)}">Run now</button>`);
    }
    if (j.skip_url) {
      items.push(`<button type="button" class="menu-item" data-act="skip" data-url="${escHtml(j.skip_url)}" data-next-run="${escHtml(j.next_run_et || '')}">Skip next run</button>`);
    }
    if (j.cancel_url) {
      if (items.length) items.push('<div class="sep"></div>');
      items.push(`<button type="button" class="menu-item danger" data-act="cancel" data-url="${escHtml(j.cancel_url)}" data-name="${escHtml(j.display_name)}"${
        j.cancel_waiting ? ' data-waiting="1">Cancel waiting run'
          : j.cancel_retry ? ' data-retry="1">Cancel this retry' : '>Cancel scheduled run'}</button>`);
    }
    if (!items.length) return '';
    return `<span class="menu-wrap"><button type="button" class="btn btn-sm btn-icon" data-menu aria-label="More for ${
      escHtml(j.display_name)}">${icon('more')}</button><div class="menu pop-left">${items.join('')}</div></span>`;
  }

  // The server's order is the scheduler's: health checks waiting for the tester first, then by
  // next run, then the jobs that run after each recording. "Soonest first" is that order.
  const ordered = (list) => list.map((j, i) => ({ ...j, _i: i }));
  const near = (j) => (j.overlap_probe || j.overlap_waiting ? '' : j.overlap);

  // The list the table holds, for + Filter's Type values (only the types it lists).
  let current = ordered(readBootJson('jobs-boot', []));
  const table = createPlainTable({
    el: holder,
    rows: current,
    key: (j) => j.id,
    noun: 'job',
    per: 200,
    search: { hint: 'Find a job', text: (j) => `${j.display_name} ${j.what || ''} ${j.schedule_description || ''}` },
    sort: { k: 'next', dir: 1 },
    rowCls: (j) => (near(j) === 'red' || near(j) === 'yellow' ? `jb-${near(j)}` : ''),
    dims: [
      { k: 'type', label: 'Type', values: () => Object.keys(TYPE).filter((t) => current.some((j) => j.type === t)).map((t) => ({ v: t, label: TYPE[t][0] })),
        match: (j, v) => j.type === v },
      { k: 'near', label: 'Near another job', values: [{ v: 'red', label: 'At the same time' }, { v: 'yellow', label: 'Within 5 minutes' }],
        match: (j, v) => near(j) === v },
    ],
    empty: '<div class="empty-state"><b>No scheduled jobs</b><span>Recordings, account syncs and health checks put jobs here once they are scheduled.</span>'
      + '<div class="es-act"><a class="btn btn-primary" href="/guide">Go to the TV Guide</a></div></div>',
    cols: [
      { k: 'name', label: 'Job name', cls: 'pc-main jb-c-name', sort: (j) => j.display_name.toLowerCase(), cell: nameCell },
      { k: 'type', label: 'Type', cls: 'pc-chips jb-c-type', sort: (j) => (TYPE[j.type] || [j.type])[0], cell: (j) => typeChip(j.type) },
      { k: 'next', label: 'Next run', cls: 'jb-c-next', sort: (j) => j._i, up: 'Soonest first', down: 'Latest first', cell: nextCell },
      { k: 'sched', label: 'Schedule', cls: 'jb-c-sched', cell: scheduleCell },
      { k: 'menu', label: '', cls: 'row-menu pc-menu jb-c-menu', cell: menuCell },
    ],
  });

  function setJobs(list) {
    current = ordered(list);
    table.setRows(current);
    const n = list.length;
    document.getElementById('jb-count').textContent = `${n} job${n === 1 ? '' : 's'}`;
    document.getElementById('jb-n').textContent = String(n);
  }

  // ── Live refresh (dev/changelog/1164) ───────────────────────────────────
  // The list is read again from /api/jobs/scheduled, the same _build_job_list() the page was
  // rendered from, and handed to the table, which keeps the search, the filters and the order.
  // Driven by base.html's /api/nav-status poll rather than a timer of its own. Three triggers:
  //   1. the running background work or the next background job changed - a sync or
  //      health check started or finished, so its rows moved;
  //   2. the recording signature changed - a recording's start/stop jobs came or went;
  //   3. the list is a minute old, so "in 23m" does not quietly drift. Skipped in a
  //      background tab, where nobody reads it.
  // A refresh waits while a row menu or a modal is open - redrawing the row out from
  // under an open menu would close it mid-choice. A change seen while it waits is kept
  // in `stale`, so the first poll after the menu closes refreshes rather than finding
  // the signature already recorded and nothing left to do.
  const RERENDER_MS = 60 * 1000;
  let renderedAt = Date.now();
  let inFlight = false;
  let stale = false;
  // What each trigger last saw. `undefined` until the first poll, which only records:
  // the page was rendered moments before it, and the minute tick covers that gap.
  let bgSig;
  let recSig;

  const busy = overlayOpen;

  function refresh() {
    if (inFlight || busy()) return;
    inFlight = true;
    // Cleared when the fetch starts, not when it lands: a change reported while it is in
    // flight may postdate the list it brings back, and sets `stale` again.
    stale = false;
    jsonFetch('/api/jobs/scheduled')
      .then((list) => { setJobs(Array.isArray(list) ? list : []); renderedAt = Date.now(); })
      .catch((err) => {
        stale = true;
        console.warn('Jobs table refresh failed; the next poll retries.', err);
      })
      .finally(() => { inFlight = false; });
  }

  // `relative` on next_scheduled is left out: it changes every minute by itself, which
  // the tick already answers.
  function backgroundSignature(bg) {
    const tasks = (bg && Array.isArray(bg.tasks)) ? bg.tasks : [];
    const nextBg = bg && bg.next_scheduled;
    return JSON.stringify([
      tasks.map((t) => [t && t.kind, t && t.label]),
      nextBg ? [nextBg.label, nextBg.time_et] : null,
    ]);
  }

  window.__applyBackgroundTasks = (bg) => {
    const sig = backgroundSignature(bg);
    if (bgSig !== undefined && sig !== bgSig) stale = true;
    bgSig = sig;
    if (stale || (!document.hidden && Date.now() - renderedAt >= RERENDER_MS)) refresh();
  };

  window.__applyRecordingSignature = (sig) => {
    if (typeof sig !== 'string') return;
    if (recSig !== undefined && sig !== recSig) stale = true;
    recSig = sig;
    if (stale) refresh();
  };

  // A schedule-changing action leaves every "next run" on the page stale, so the table
  // is re-read from the scheduler straight away rather than at the next tick.
  function refreshAfter(msg) {
    showToast(msg);
    stale = true;
    refresh();
  }

  // The server's own sentence when it sent one: Run now on an EPG refresh that admission
  // refused answers 200 with `refresh_started: false` and a message saying what it waits
  // behind, and "started." over that would report a run that did not happen.
  function startedMessage(res, name) {
    const said = (res && res.message) || `${name} started`;
    const msg = /[.!?]$/.test(said) ? said : `${said}.`;
    return { msg, notStarted: Boolean(res && res.refresh_started === false) };
  }

  function run(url, body, skipUrl, name) {
    const started = (res) => {
      const { msg, notStarted } = startedMessage(res, name);
      if (notStarted) { showToast(msg, { type: 'warning' }); stale = true; refresh(); return null; }
      if (!skipUrl) { refreshAfter(msg); return null; }
      return jsonFetch(skipUrl, { method: 'POST' })
        .then(() => refreshAfter(`${msg} Its next scheduled run was skipped.`))
        .catch((e) => showToast(
          `${name} started, but its next scheduled run could not be skipped: ${e.message}`,
          { type: 'warning' }));
    };
    jsonFetch(url, { method: 'POST', body })
      .then(started)
      .catch((e) => {
        // A health check with the tester busy can wait in line (dev/changelog/1900). A run that
        // waits skips nothing: its next scheduled run stays, since this one may be cancelled. One
        // that found the tester free on the second ask started, and skips as asked.
        if (offerCheckWait(e, () => jsonFetch(url, {
          method: 'POST', body: JSON.stringify({ ...(body ? JSON.parse(body) : {}), wait: true }),
        }), (res) => (res.waiting ? refreshAfter(res.message) : started(res)))) return;
        // A 409 carrying `conflicts` is the manual-sync warn-and-override path
        // (DESIGN-concurrency.md 5.4): show what the conflict is, then resubmit
        // with force only if the user says so. Any other error is terminal.
        const conflicts = e.data && e.data.conflicts;
        if (e.status === 409 && conflicts && conflicts.length) {
          buildModal({
            title: 'Something else is already running',
            body: `<p>Running <strong>${escHtml(name)}</strong> now would overlap:</p><ul>` +
                  conflicts.map((c) => `<li>${escHtml(c)}</li>`).join('') + '</ul>',
            footer: [
              { label: 'Leave it', class: 'btn' },
              // An account's sync can wait in line (app/sync_queue.py); the server says so
              // by naming where to ask. Other jobs have no line, so they get no button.
              ...(e.data.queue_url ? [{
                label: 'Wait, then run',
                class: 'btn btn-primary',
                onClick: (close) => {
                  close();
                  jsonFetch(e.data.queue_url, { method: 'POST' })
                    .then((res) => refreshAfter(res.message))
                    .catch((err) => showToast(`Could not queue ${name}: ${err.message}`, { type: 'error' }));
                },
              }] : []),
              {
                label: 'Run anyway',
                class: 'btn btn-danger',
                onClick: (close) => { close(); run(url, JSON.stringify({ force: true }), skipUrl, name); },
              },
            ],
          });
          return;
        }
        showToast(`Could not start ${name}: ${e.message}`, { type: 'error' });
      });
  }

  // Run now, for a job that also has a future run this one could replace. The
  // three outcomes are three buttons; the prompt this replaced had two, and
  // neither of them meant "don't run it".
  function runPrompt(btn) {
    const name = btn.dataset.name;
    const nextRun = btn.dataset.nextRun || 'time unknown';
    const keepPrompt = btn.dataset.keepPrompt === '1';
    const skipUrl = btn.dataset.skipUrl || null;
    const footer = [{ label: 'Cancel', class: 'btn' }];

    if (keepPrompt) {
      // The keep-prompt job answers in the request body; the skip-url job answers
      // with a second request. One question, two mechanisms - which is why both
      // used to be spelled as the same overloaded confirm().
      footer.push({
        label: 'Run and drop the schedule',
        class: 'btn',
        onClick: (c) => { c(); run(btn.dataset.url, JSON.stringify({ keep_schedule: false }), null, name); },
      });
      footer.push({
        label: 'Run and keep it',
        class: 'btn btn-primary',
        onClick: (c) => { c(); run(btn.dataset.url, JSON.stringify({ keep_schedule: true }), null, name); },
      });
    } else {
      footer.push({
        label: 'Run and skip the next one',
        class: 'btn',
        onClick: (c) => { c(); run(btn.dataset.url, null, skipUrl, name); },
      });
      footer.push({
        label: 'Run and keep the next one',
        class: 'btn btn-primary',
        onClick: (c) => { c(); run(btn.dataset.url, null, null, name); },
      });
    }

    buildModal({
      title: `Run ${name} now`,
      body: `<p>This job is scheduled to run again at <strong>${escHtml(nextRun)}</strong>. ` +
            'Running it now does not change that unless you say so.</p>',
      footer,
    });
  }

  function runPlain(btn) {
    buildModal({
      title: `Run ${btn.dataset.name} now`,
      body: '<p>This runs the job immediately, outside its schedule.</p>',
      footer: [
        { label: 'Cancel', class: 'btn' },
        {
          label: 'Run now',
          class: 'btn btn-primary',
          onClick: (c) => { c(); run(btn.dataset.url, null, null, btn.dataset.name); },
        },
      ],
    });
  }

  function skip(btn) {
    buildModal({
      title: 'Skip the next run',
      body: `<p>The run at <strong>${escHtml(btn.dataset.nextRun || 'the next scheduled time')}</strong> ` +
            'will not happen. The job itself is untouched and runs at the time after that.</p>',
      footer: [
        { label: 'Cancel', class: 'btn' },
        {
          label: 'Skip it',
          class: 'btn btn-primary',
          onClick: (c) => {
            c();
            jsonFetch(btn.dataset.url, { method: 'POST' })
              .then(() => refreshAfter('The next run was skipped.'))
              .catch((e) => showToast(`Could not skip that run: ${e.message}`, { type: 'error' }));
          },
        },
      ],
    });
  }

  function cancel(btn) {
    // A health check waiting for the tester (dev/changelog/1900): the shared Cancel for the line.
    if (btn.dataset.waiting) {
      cancelCheckWait(btn.dataset.url, () => refreshAfter('The waiting run was cancelled.'));
      return;
    }
    const retry = !!btn.dataset.retry;
    buildModal({
      title: retry ? 'Cancel this retry' : 'Cancel this scheduled run',
      body: retry
        ? `<p><strong>${escHtml(btn.dataset.name)}</strong> is removed. The next regular run goes on as planned.</p>`
        : `<p>The scheduled run of <strong>${escHtml(btn.dataset.name)}</strong> is removed. ` +
            'The health check itself is kept as it is - only this run goes away.</p>',
      footer: [
        { label: 'Keep it', class: 'btn' },
        {
          label: retry ? 'Cancel the retry' : 'Cancel the run',
          class: 'btn btn-danger',
          onClick: (c) => {
            c();
            jsonFetch(btn.dataset.url, { method: 'POST' })
              .then(() => refreshAfter(retry ? 'The retry was cancelled.' : 'The scheduled run was cancelled.'))
              .catch((e) => showToast(`Could not cancel that ${retry ? 'retry' : 'run'}: ${e.message}`, { type: 'error' }));
          },
        },
      ],
    });
  }

  function act(btn) {
    if (btn.dataset.act === 'run') {
      // A job with neither a keep-prompt nor a next run to skip has nothing to
      // ask beyond "really?", which is what the plain modal is.
      if (btn.dataset.keepPrompt === '1' || btn.dataset.skipUrl) runPrompt(btn);
      else runPlain(btn);
    } else if (btn.dataset.act === 'run-disabled') {
      // Greyed but clickable (CLAUDE.md "loud, safe, recoverable failure") - explains what
      // the job does and why Run Now isn't offered, instead of a working-looking button
      // that a real click would 400 on.
      showToast(btn.dataset.reason, { type: 'info' });
    } else if (btn.dataset.act === 'skip') skip(btn);
    else if (btn.dataset.act === 'cancel') cancel(btn);
  }

  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.menu-item[data-act]');
    if (btn) act(btn);
  });
  // On a phone a row's menu is the bottom sheet, as on every rebuilt list (util.js openMenuSheet).
  holder.addEventListener('click', (e) => {
    const btn = e.target.closest('td.pc-menu [data-menu]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    const row = btn.closest('tr');
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: row ? row.querySelector('.row-name').textContent : '',
      onAct: (_act, _copy, original) => act(original),
    });
  }, true);
})();
