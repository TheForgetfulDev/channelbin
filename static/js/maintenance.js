/* Maintenance page (templates/maintenance.html).
   Design: DESIGN.md 16; rollout dev/changelog/444; its cards as mockup 106 draws them,
   dev/changelog/2141. Lifted out of settings.js when the four panels moved off Settings.

   One updater per DOM region, per CLAUDE.md's frontend rules: #search-index-rows
   has exactly one writer and #storage-details-content has exactly one, so a poll
   tick and a manual refresh can never leave the panel describing two states. */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);

  const BOOT = readBootJson('maintenance-boot');
  if (!BOOT) return;

  const toast = (msg, isError) =>
    showToast(msg, { type: isError ? 'error' : 'success', durationMs: 2500 });

  // ── Backup & Restore ────────────────────────────────────────────────────
  const backupSel = $('#backup-select');

  const updateBackupButtons = () => {
    const has = backupSel.value !== '';
    $('#btn-show-diff').disabled = !has;
    $('#btn-apply-backup').disabled = !has;
  };

  // The count rides on the picker's first line; the line under the buttons speaks only when
  // there is nothing to pick, or the list could not be read.
  const loadBackups = () =>
    jsonFetch('/api/settings/backups')
      .then((backups) => {
        backupSel.innerHTML = `<option value="">${backups.length
          ? `Pick a backup (${backups.length.toLocaleString()})` : 'No backups yet'}</option>`;
        backups.forEach((b) => {
          const opt = document.createElement('option');
          opt.value = b.filename;
          opt.textContent = `${b.created_at}  (${b.filename})`;
          backupSel.appendChild(opt);
        });
        $('#backup-list-meta').textContent = backups.length ? ''
          : `No backups found yet. ${BOOT.backup.enabled
            ? 'The first is made at the next scheduled time, or by Back up now.'
            : 'Automatic backups are off; Back up now makes one.'}`;
        updateBackupButtons();
      })
      .catch(() => { $('#backup-list-meta').textContent = 'Could not read the backup list.'; });

  backupSel.addEventListener('change', updateBackupButtons);

  // The list is re-read on a slow tick so the nightly backup, or one taken from another
  // tab, turns up without a reload (dev/changelog/1356). There is no nav-status signal
  // for it, so a timer rather than a hook. loadBackups() rebuilds the <select>, which
  // would drop a backup the user has picked but not yet applied - so the tick holds while
  // one is selected, and in a hidden tab, where nobody is reading it.
  const BACKUP_LIST_MS = 60 * 1000;
  setInterval(() => {
    if (document.hidden || backupSel.value !== '') return;
    loadBackups();
  }, BACKUP_LIST_MS);

  (() => {
    const { hour, enabled } = BOOT.backup;
    const label = $('#backup-schedule-label');
    if (!enabled) { label.textContent = 'Automatic backups are off.'; return; }
    // A whole-hour local wall clock, not an instant, so it goes through fmtHhmm rather than
    // fmtTimeTz - there is no timezone to convert it through.
    label.textContent = `Daily at ${fmtHhmm(`${hour}:00`)}.`;
  })();

  $('#btn-backup-now').addEventListener('click', (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = 'Backing up...';
    jsonFetch('/api/settings/backup', { method: 'POST' })
      .then((d) => { toast(`Backup created: ${d.filename}`); return loadBackups(); })
      .catch((err) => toast(`Backup failed: ${err.message || 'unknown'}`, true))
      .finally(() => { btn.disabled = false; btn.textContent = 'Back up now'; });
  });

  const diffLineHtml = (line) => {
    let cls = '';
    if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-header';
    else if (line.startsWith('@@')) cls = 'diff-hunk';
    else if (line.startsWith('+')) cls = 'diff-add';
    else if (line.startsWith('-')) cls = 'diff-remove';
    return `<div class="diff-line ${cls}">${escHtml(line)}</div>`;
  };

  const applyBackup = (filename, close) =>
    jsonFetch('/api/settings/rollback', {
      method: 'POST',
      body: JSON.stringify({ filename }),
    })
      .then(() => {
        if (close) close();
        toast('Backup applied - restart to finish. Reloading the page...');
        setTimeout(() => window.location.reload(), 1300);
      })
      .catch((e) => toast(`Applying the backup failed: ${e.message || 'unknown'}`, true));

  // Every restore asks for a restart (app/config_backup.py::apply_backup), so the dialog
  // says so before the click, whatever state the diff is in, rather than leaving the
  // banner to explain it afterward.
  const restartNote = `<p class="text-muted">Applying a backup asks for a restart, so every
    restored setting takes effect.</p>`;

  const openDiffModal = (filename) => {
    const modal = buildModal({
      title: `Diff - ${filename}`,
      body: `${restartNote}<p class="diff-empty">Loading...</p>`,
      footer: [
        { label: 'Cancel', class: 'btn' },
        {
          label: 'Apply backup',
          class: 'btn btn-danger',
          onClick: (close) => { applyBackup(filename, close); return false; },
        },
      ],
    });
    const body = $('.modal-body', modal);
    jsonFetch(`/api/settings/diff/${encodeURIComponent(filename)}`)
      .then((d) => {
        const lines = d.diff || [];
        body.innerHTML = restartNote + (lines.length
          ? `<p class="diff-legend"><span style="color:var(--bad)">- red</span> = removed from the
              current config when this backup is applied &nbsp;
              <span style="color:var(--ok)">+ green</span> = restored from the backup</p>
             <div class="diff-container">${lines.map(diffLineHtml).join('')}</div>`
          : '<p class="diff-empty">No differences - this backup is identical to the current config.</p>');
      })
      .catch((e) => {
        body.innerHTML = `${restartNote}<p class="diff-empty">Failed to load the diff: ${escHtml(e.message || 'unknown')}</p>`;
      });
  };

  $('#btn-show-diff').addEventListener('click', () => {
    if (backupSel.value) openDiffModal(backupSel.value);
  });
  // Applying goes through the diff too: the diff is what makes "apply" an informed
  // choice rather than a blind overwrite of the running config.
  $('#btn-apply-backup').addEventListener('click', () => {
    if (backupSel.value) openDiffModal(backupSel.value);
  });

  // ── Search index ────────────────────────────────────────────────────────
  // One updater for #search-index-rows. The poll only runs while a rebuild is in
  // flight - a programs rebuild measured 76s, so the panel would otherwise sit on a
  // stale readout for over a minute with no way to know it had finished.
  const indexRowsEl = $('#search-index-rows');
  const rebuildBtn = $('#btn-rebuild-index');
  let indexPollTimer = null;

  // Every status the server can send is named. A new one must land here rather than
  // in a trailing else, or it renders as a real state it is not. `ready` is asked
  // per index and is NOT the same as `status`: OK-but-stale reports as healthy on
  // `status` alone, and hiding that is the silence this panel exists to end.
  const indexPill = (ix) => {
    // vocab-literal-ok: the search index's own status words (app/search_index.py STATUS_*),
    // not a database.py family.
    if (ix.status === 'BUILDING') return ['b-running', 'Rebuilding'];
    if (ix.status === 'FAILED') return ['b-fail', 'Failed'];  // vocab-literal-ok: search index status
    if (ix.status === 'NEVER_BUILT') return ['b-warn', 'Never built'];
    if (ix.status === 'OK') return ix.ready ? ['b-done', 'Ready'] : ['b-warn', 'Stale'];  // vocab-literal-ok: search index status
    return ['b-warn', ix.status];
  };

  const DASH = '--';

  // A band row per index (design/standard.md 4.9): what it holds, how long it took and when,
  // with its state on the right.
  const renderIndexRows = (data) => {
    indexRowsEl.innerHTML = data.indexes.map((ix) => {
      const [cls, label] = indexPill(ix);
      // The reason string is the server's own wording (search_index_readiness),
      // deliberately not re-worded here - two spellings of one condition drift apart.
      const why = !ix.ready && ix.reason
        ? `<div class="row-note warn">${escHtml(ix.reason)}</div>` : '';
      const err = ix.error
        ? `<div class="row-note bad">Error: ${escHtml(ix.error)}</div>` : '';
      const facts = [
        ix.row_count === null ? DASH : `${ix.row_count.toLocaleString()} ${escHtml(ix.unit)}`,
        ix.duration_ms === null ? `built in ${DASH}` : `built in ${fmtDur(ix.duration_ms / 1000)}`,
        ix.rebuilt_at === null ? 'never built' : escHtml(ix.rebuilt_at),
      ];
      return `<div class="band-row mt-ix">
        <div class="row-lead">${iconTile('search', 'teal')}</div>
        <div class="row-main"><div class="row-name">${escHtml(ix.label)}</div>
          <div class="row-sub">${facts.join(' &middot; ')}</div>${why}${err}</div>
        <div class="row-acts"><span class="badge ${cls}">${escHtml(label)}</span></div>
      </div>`;
    }).join('');
    const busy = data.rebuilding || data.indexes.some((ix) => ix.status === 'BUILDING');
    rebuildBtn.disabled = busy;
    rebuildBtn.textContent = busy ? 'Rebuilding...' : 'Rebuild now';
    if (busy && indexPollTimer === null) {
      indexPollTimer = setInterval(loadIndexStatus, 3000);
    } else if (!busy && indexPollTimer !== null) {
      clearInterval(indexPollTimer);
      indexPollTimer = null;
    }
  };

  function loadIndexStatus() {
    return jsonFetch('/api/settings/search-index')
      .then(renderIndexRows)
      .catch((e) => {
        indexRowsEl.innerHTML = `<div class="band-row mt-ix"><div class="row-main"><div class="row-note bad">
          Could not read index status: ${escHtml(e.message || 'unknown')}</div></div></div>`;
      });
  }

  // A rebuild that starts AFTER this page loaded - which is how every account sync ends -
  // would otherwise leave READY rows and an enabled Rebuild button on screen for its whole
  // run, because the poll above only ever starts when a fetch has already found one in
  // flight. /api/nav-status carries index readiness to every page in the app, so a change
  // in what it reports is the signal that this card's own status is worth re-reading.
  //
  // This hook never writes #search-index-rows: it calls the one loader, which stays the
  // region's single writer and keeps owning both ends of the poll. The name is per page -
  // the channel search page defines its own - and it is registered inside this IIFE, which
  // only runs on the Maintenance page.
  //
  // The comparison is on the WHOLE answer, not on `ready` alone. A sync moves the source
  // watermark before it rebuilds, so an index goes stale (ready false) and only then
  // BUILDING (ready still false): watching the boolean would fire on the staleness and
  // then sleep through the rebuild this exists to catch. The reason string names which of
  // the four states it is in, so it moves when the boolean does not.
  let readinessSig = null;
  window.__applySearchReadiness = (payload) => {
    if (!payload) return;
    const sig = JSON.stringify(payload);
    if (sig === readinessSig) return;
    const first = readinessSig === null;
    readinessSig = sig;
    // The first payload is the baseline - the page's own boot load already covers it. And
    // while the 3s poll runs it is already re-reading this card, so the hook stands off.
    if (first || indexPollTimer !== null) return;
    loadIndexStatus();
  };

  rebuildBtn.addEventListener('click', () => {
    rebuildBtn.disabled = true;
    jsonFetch('/api/settings/search-index/rebuild', { method: 'POST' })
      .then(() => {
        toast('Rebuilding the search indexes - this can take a couple of minutes.');
        return loadIndexStatus();
      })
      .catch((e) => {
        // 409 carries the server's reason (a sync is running, or a rebuild already is).
        toast(e.message || 'Rebuild failed', true);
        return loadIndexStatus();
      });
  });

  // ── Storage ─────────────────────────────────────────────────────────────
  const storageEl = $('#storage-details-content');

  const srow = (k, v, { cls = '', sub = '', wide = false } = {}) =>
    `<div class="srow${wide ? ' wide' : ''}"><span class="sk">${escHtml(k)}${sub ? `<span class="srow-sub">${escHtml(sub)}</span>` : ''}</span>
       <span class="sv${cls ? ` ${cls}` : ''}">${v}</span></div>`;

  // The database is dvr.db and its -wal together, and the share still in the -wal is said,
  // since on a new install that is nearly all of it (dev/docs/BUGS.md 2026-10-26 09:35:01 AM).
  const dbSub = (d) => (d.db_wal_bytes
    ? `Of which the write-ahead log, recent changes it folds in over time: ${fmtBytes(d.db_wal_bytes)}`
    : '');

  // A directory the server could not measure reports null rather than 0. Keeping
  // the row and dashing the value says so: "we did not measure this" and "this is
  // empty" are different answers and the panel must not collapse them into one.
  const bytesOrDash = (n) => (n === null || n === undefined ? DASH : fmtBytes(n));

  const recordingsLine = (d) => {
    const files = d.dvr_file_count === null || d.dvr_file_count === undefined
      ? '' : ` in ${counted(d.dvr_file_count, 'file')}`;
    return `${bytesOrDash(d.dvr_bytes)}${files}`;
  };

  // Drawn only when the server sent both ends of the proportion; an unmounted /dvr
  // sends null for each, and a meter at 0% would be a number nothing backs.
  const diskMeterHtml = (d) => {
    if (!d.disk_total || d.disk_free === null || d.disk_free === undefined) return '';
    // Judged server-side (routes/system.disk_level), so this meter, the dashboard's Disk
    // free tile and the readiness row on this same page color by one pair of thresholds.
    const usedPct = d.disk_used_pct;
    const cls = d.disk_level === 'ok' ? '' : (d.disk_level || '');
    // A block of its own (.mt-meter), never a flex item: see the rule's comment in
    // maintenance.html.
    return `<div class="mt-meter">
      <div class="disk-head">
        <strong>Disk on ${escHtml(d.dvr_dir || '')}</strong>
        <span class="dh-n">${usedPct}% used &middot; ${fmtBytes(d.disk_free)} free of ${fmtBytes(d.disk_total)}</span>
      </div>
      <div class="meter ${cls}"><span style="width:${usedPct}%"></span></div>
    </div>`;
  };

  const loadStorageDetails = () => {
    storageEl.innerHTML = '<p class="mt-line">Loading...</p>';
    return jsonFetch('/api/system/storage-details')
      .then((d) => {
        const rows = [
          srow('Recordings', escHtml(recordingsLine(d))),
          srow('Database', escHtml(bytesOrDash(d.db_bytes)), { sub: dbSub(d) }),
          srow('Images', escHtml(bytesOrDash(d.images_bytes))),
          srow('Config backups', escHtml(bytesOrDash(d.backup_bytes))),
        ];
        // No meter (nothing measured both ends) still says what is free when that one is known.
        if (!diskMeterHtml(d) && d.disk_free !== null && d.disk_free !== undefined) {
          rows.push(srow('Disk free', escHtml(fmtBytes(d.disk_free)), { cls: d.disk_level || '' }));
        }
        // The paths are what turn a number into something actionable, and they are long
        // enough that they get their own full-width row rather than a value column that
        // word-breaks a /dvr path down to one character per line.
        const paths = [];
        if (d.dvr_dir) paths.push(srow('Recordings folder', `<code>${escHtml(d.dvr_dir)}</code>`, { wide: true }));
        if (d.images_dir) paths.push(srow('Images folder', `<code>${escHtml(d.images_dir)}</code>`, { wide: true }));
        if (d.db_path) paths.push(srow('Database file', `<code>${escHtml(d.db_path)}</code>`, { wide: true }));
        storageEl.innerHTML = diskMeterHtml(d)
          + `<div class="statlist${paths.length ? ' has-wide' : ''}">${rows.join('')}${paths.join('')}</div>`;
      })
      .catch(() => {
        storageEl.innerHTML = '<p class="mt-line">Could not read the storage details.</p>';
      });
  };

  $('#btn-refresh-storage').addEventListener('click', loadStorageDetails);

  // ── External tools ──────────────────────────────────────────────────────
  // Reuses .statlist/.srow above rather than styling of its own, so the card reads
  // as the same kind of readout Storage is and restacks at 375px for free.
  const toolsEl = $('#tools-content');

  // Where the binary came from, which is the half of the answer a path does not give. The
  // words are the payload's own (toolchain.source_label), shared with the readiness row on
  // this page, so the two cannot describe one fact differently; an absent label falls
  // through to no provenance line rather than rendering `undefined`.
  const toolSource = (t) => t.source_label || '';

  // Every row is full-width, so the four read down the card as two labelled pairs
  // (ffmpeg, its path, ffprobe, its path), keeping a binary beside the path it was found at.
  const toolRows = (t) => {
    const suffix = t.found && toolSource(t) ? ` (${toolSource(t)})` : '';
    return srow(t.name, t.found ? escHtml(t.version || 'unknown version') : 'not found',
      { cls: t.found ? 'ok' : 'bad', wide: true })
      + srow(`${t.name} path`, `<code>${escHtml(t.path)}</code>${escHtml(suffix)}`, { wide: true });
  };

  // The alert raised at startup says the same thing, but an operator who is already
  // looking at this card should not have to go find it - and a card that shows "not
  // found" without saying what breaks or what to do is half an answer.
  const toolsWarning = (missing) => {
    if (!missing.length) return '';
    const what = missing.includes('ffmpeg')
      ? 'Recordings and health checks cannot run at all.'
      : 'Recording still works, but nothing can be probed: no format detection, no '
        + 'recording health numbers, and no channel-group format matching.';
    return `<div class="notice notice-bad"><strong>${escHtml(missing.join(' and '))}</strong>
      could not be run. ${escHtml(what)} Install ffmpeg on this machine (it supplies both
      binaries), or set <code>ffmpeg.path</code> in Settings to an absolute path - ffprobe is
      taken from the same directory automatically.</div>`;
  };

  // What the resolved ffmpeg build includes, limited to the components ChannelBin invokes.
  // Three states, never two: `available: null` means the listing that would answer it could
  // not be read, and rendering that as "not in this build" would be a false alarm. The words
  // after the name say what uses the component, or what breaks when it is absent.
  const capabilityStatus = (c) => {
    if (c.available === true) return ['ok', 'ok', 'In this build'];
    if (c.available === false) return ['bad', 'failed', 'Not in this build'];
    return ['warn', 'unknown', 'Could not be checked'];
  };

  const capabilityRows = (caps) => {
    if (!caps || !caps.length) return '';
    const rows = caps.map((c) => {
      const [cls, ic, text] = capabilityStatus(c);
      // A part that is there says what uses it; one that is not says so, then what breaks.
      const sub = c.available === true ? c.used_for
        : `${text}. ${c.available === false ? c.without : c.used_for}`;
      return `<div class="mt-cap ${cls}">${icon(ic)}<span><b>${escHtml(c.label)}</b>
        <span class="text-faint">${escHtml(sub)}</span></span></div>`;
    }).join('');
    return `<p class="mt-line">What this ffmpeg build includes, limited to the parts ChannelBin
      uses.</p><div class="mt-caps">${rows}</div>`;
  };

  const loadTools = () => {
    toolsEl.innerHTML = '<p class="mt-line">Loading...</p>';
    return jsonFetch('/api/system/tools')
      .then((d) => {
        const tools = [d.tools.ffmpeg, d.tools.ffprobe];
        const caps = d.capabilities || [];
        $('#tools-n').textContent = caps.length
          ? `${caps.filter((c) => c.available === true).length} of ${counted(caps.length, 'part')}` : '';
        toolsEl.innerHTML = toolsWarning(d.missing || [])
          + `<div class="statlist has-wide">${tools.map(toolRows).join('')}</div>`
          + capabilityRows(caps);
      })
      .catch(() => {
        toolsEl.innerHTML = '<p class="mt-line">Could not read the external tool versions.</p>';
      });
  };

  // ── Support bundle ──────────────────────────────────────────────────────
  // The opt-in rides on the download link's href rather than a form post, so the
  // server decides from ?names=1 alone and the link keeps working with JS off (as
  // the safe, pseudonymized default). Server-side enforcement, per CLAUDE.md: the
  // route reads the parameter itself and never trusts the page's state.
  const bundleNames = $('#bundle-names');
  const bundleLink = $('#bundle-download');
  if (bundleNames && bundleLink) {
    const bundleHref = bundleLink.getAttribute('href');
    bundleNames.addEventListener('change', () => {
      bundleLink.setAttribute('href', bundleNames.checked ? `${bundleHref}?names=1` : bundleHref);
    });
  }

  // ── Boot ────────────────────────────────────────────────────────────────
  loadBackups();
  loadIndexStatus();
  loadStorageDetails();
  loadTools();
})();
