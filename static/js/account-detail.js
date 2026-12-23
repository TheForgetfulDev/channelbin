/* An account's page (templates/account_detail.html, mockup 100, dev/changelog/2075).

   What lives here, and why each piece is shaped the way it is:

   1. **The sync history region has exactly ONE renderer** - `renderHistory()`, fed from
      `ACCOUNT_DETAIL.logs` (the first paint) or from /api/accounts/<id>/syncs (after "All
      N syncs"). Both sources are the same shape, produced by one server-side serializer,
      so a first paint and an expand cannot disagree about what a run looked like. There is
      no Jinja copy of a history row anywhere.

   2. **One markup, both breakpoints.** The row carries every column at every width; CSS
      reflows it to two lines on a phone with the error spanning full width. No column is
      dropped, because the error text is the only place a failed sync says WHY (§16.5 item
      5, §17.5 item 5). The desktop duration bar is scaled against the longest run SHOWN,
      and the header names that scale - a length nobody can explain is worse than none.

   3. **Five tabs, each its own address** (?tab=, design/standard.md 4.5). Overview's cards
      are arranged with Customize this page, a layout per device (4.4). The Settings tab is
      drawn here from #acct-settings-data and saved whole by its one Save; leaving it with a
      change not saved - another tab, a link, the browser going - asks Save or Don't save
      first, and either carries on where the person was going (dev/changelog/2075).

   4. **The page keeps itself current through a sync** (dev/changelog/1152), the way the
      Accounts list does (dev/changelog/921): driven by base.html's /api/nav-status poll, it
      swaps LIVE_REGIONS for a fresh server render when the sync signature moves or the
      render is a minute old. The template stays the only thing that knows how those regions
      look, so every handler here is delegated on document. What a sync changes as DATA -
      the status, the counts the confirms quote, the first page of history - comes from the
      swapped #acct-state blob, never from the load-time ACCOUNT_DETAIL, which keeps only
      what a sync cannot move.

   Depends on util.js (escHtml, fmtDur, jsonFetch, showToast, buildModal, closeMenus,
   initTabs, initSectionLayout, settingRow, settingsTierBar, colorPickerHtml), account-actions.js
   (confirmAccountSync, accountCancelSync, confirmForceEpgResync, confirmDeleteAccount,
   confirmBlockAccount, blockForFields, accountUnblock - shared with the list page) and
   account-modal.js (accountValidate, accountPayload, ACCOUNT_EYE_SVG).
*/
(function () {
  const A = window.ACCOUNT_DETAIL;
  if (!A) return;

  const $ = (sel, root = document) => root.querySelector(sel);

  const readState = () => readBootJson('acct-state', {});
  Object.assign(A, readState());

  // ── Formatting ───────────────────────────────────────────────────────────
  // Storage is naive UTC; display always goes through the configured timezone, never a
  // hardcoded one (CLAUDE.md Timezones). util.js owns both halves - parsing the naive-UTC
  // string back into an instant, and rendering it in the display timezone and clock format.
  const fmtWhen = (s) => {
    const d = utcIsoToDate(s);
    return d ? fmtDateTz(d, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
      : 'never';
  };
  const fmtNum = (n) => (n === null || n === undefined ? '--' : nf(n));

  // ── Action feedback ──────────────────────────────────────────────────────
  const errBox = $('#acct-action-error');
  function showActionError(msg) {
    if (!errBox) return;
    errBox.textContent = msg || '';
    errBox.style.display = msg ? '' : 'none';
  }

  function post(url, opts = {}) {
    showActionError('');
    return jsonFetch(url, opts)
      .then((res) => {
        showToast(res.message || 'Done.');
        return res;
      })
      .catch((e) => {
        if (e.cancelled) { showToast(e.message); throw e; }
        // Never swallowed: an action that fails silently is the defect the Alerts page
        // shipped with (dev/docs/BUGS.md 2026-08-03 @ 07:43:07 PM ET).
        showActionError(e.message || 'Request failed.');
        showToast(e.message || 'Request failed.', { type: 'error' });
        throw e;
      });
  }

  const reload = () => { window.location.reload(); };

  // ── The sync history region ──────────────────────────────────────────────
  let logs = A.logs || [];
  let expanded = false;

  // Keyed on the server's own spellings (util.js statusVocab), never on a literal.
  const SYNC_LOG = statusVocab('SYNC_LOG');
  const LOG_BADGE = {
    [SYNC_LOG.SUCCESS]: ['b-done', 'Success'],
    [SYNC_LOG.PARTIAL]: ['b-warn', 'Partial'],
    [SYNC_LOG.ERROR]: ['b-fail', 'Error'],
    [SYNC_LOG.CANCELLED]: ['b-abort', 'Cancelled'],
    // A scheduled sync that never ran (app/accounts.py::record_skipped_sync). Neutral, not
    // an error badge: nothing failed, the occurrence yielded to a recording or to heavier
    // database work and the reason is on the row (dev/changelog/928).
    [SYNC_LOG.SKIPPED]: ['b-paused', 'Skipped'],
  };
  function logBadge(status) {
    // b-running, not b-live: a sync in progress is not an alarm (dev/changelog/816). A
    // running sync's row says IN_PROGRESS (app/accounts.py opens it that way); a NULL is
    // read the same.
    if (!status || status === SYNC_LOG.IN_PROGRESS) return '<span class="badge b-running"><span class="pulse"></span>Running</span>';
    const hit = LOG_BADGE[status];
    // Every state is named; the fallthrough logs and renders the raw value rather than
    // quietly becoming the home for the next status anybody adds.
    if (!hit) {
      console.warn('unhandled sync log status', status);
      return `<span class="badge b-abort">${escHtml(status)}</span>`;
    }
    return `<span class="badge ${hit[0]}">${hit[1]}</span>`;
  }

  // Seconds kept under an hour, and a sub-second run said as one: a 48-channel sync takes
  // under a second, and fmtDur's minutes-only form read it as "0m" (dev/changelog/1291).
  const syncDur = (secs) => (secs < 1 ? 'under 1s' : fmtDur(secs, secs < 3600));

  function historyRow(log, maxDuration) {
    const secs = log.duration_seconds;
    const barClass = log.status === SYNC_LOG.ERROR ? ' err' : (log.status === SYNC_LOG.PARTIAL ? ' part' : '');
    const width = secs === null || !maxDuration
      ? 0 : Math.max(2, Math.round((secs / maxDuration) * 90));
    const duration = secs === null
      ? '<span class="text-faint">running</span>'
      : `<span class="hist-bar"><span class="bar${barClass}" style="width:${width}px"></span>` +
        `<span class="mono">${escHtml(syncDur(secs))}</span></span>`;
    return '<div class="hist-row">' +
      `<span class="h-when mono">${escHtml(fmtWhen(log.started_at))}</span>` +
      `<span class="h-res">${logBadge(log.status)}</span>` +
      `<span class="h-num"><span class="h-k">Channels</span>${log.channels ? fmtNum(log.channels) : '<span class="text-faint">--</span>'}</span>` +
      `<span class="h-num"><span class="h-k">EPG</span>${log.epg ? fmtNum(log.epg) : '<span class="text-faint">--</span>'}</span>` +
      `<span class="h-dur"><span class="h-k">Duration</span>${duration}</span>` +
      `<span class="h-err">${log.error ? escHtml(log.error) : '<span class="text-faint">--</span>'}</span>` +
      '</div>';
  }

  function renderHistory() {
    const box = $('#acct-hist');
    if (!box) return;
    if (!logs.length) return;
    const durations = logs.map((l) => l.duration_seconds).filter((d) => d !== null && d !== undefined);
    const maxDuration = durations.length ? Math.max(...durations) : 0;
    const head = '<div class="hist-head">' +
      '<span>Started</span><span>Result</span><span class="h-num">Channels</span>' +
      '<span class="h-num">EPG</span>' +
      `<span class="tip-plain" data-tip="How long the sync took.&#10;Bars are scaled against the longest run shown here, ${escHtml(syncDur(maxDuration))}.">Duration</span>` +
      '<span>Error</span></div>';
    box.innerHTML = head + logs.map((l) => historyRow(l, maxDuration)).join('');
  }

  const loadAllSyncs = () => jsonFetch(`/api/accounts/${A.id}/syncs`).then((res) => {
    logs = res.logs || [];
    renderHistory();
  });

  // "All N syncs" loads the rest into this same section and becomes "Show fewer" -
  // account_logs.html and its route are retired (§17.1), so there is no page to go to.
  // Delegated: the button lives in #acct-hist-head, which a refresh replaces.
  document.addEventListener('click', (e) => {
    const moreBtn = e.target.closest('#acct-hist-more');
    if (!moreBtn || moreBtn.disabled) return;
    if (expanded) {
      logs = (A.logs || []).slice();
      expanded = false;
      moreBtn.textContent = `All ${fmtNum(Number(moreBtn.dataset.total))} syncs`;
      renderHistory();
      return;
    }
    moreBtn.disabled = true;
    loadAllSyncs()
      .then(() => {
        expanded = true;
        // Looked up again: a refresh may have replaced the button while the fetch ran.
        const btn = $('#acct-hist-more');
        if (btn) btn.textContent = 'Show fewer';
      })
      .catch((err) => showToast(err.message || 'Could not load the sync history.', { type: 'error' }))
      .finally(() => { moreBtn.disabled = false; });
  });

  renderHistory();

  // ── Customize this page: the Overview's cards (design/standard.md 4.4) ─────────
  // A desktop and a phone each their own layout, a desktop's in two columns. The server drew
  // the first paint with the same rules (#acct-layout-first), which this takes over from.
  const LAY = readBootJson('acct-layout-data');
  const layoutHost = $('#acct-layout');
  const sectionLayout = LAY && layoutHost ? initSectionLayout({
    config: { sections: LAY.sections, sectionCols: LAY.cols, sectionPref: LAY.pref,
      sectionPrefPhone: LAY.pref_phone },
    saveUrl: `/api/user-prefs/${LAY.key}`,
    names: LAY.names,
    perDevice: true,
    barBefore: layoutHost,
  }) : null;
  if (sectionLayout) {
    const first = $('#acct-layout-first');
    if (first) first.remove();
  }
  // Every card hidden is a state Customize can reach, so it gets a real answer.
  function allHidden() {
    const note = $('#acct-allhidden');
    if (!note || !layoutHost) return;
    const cards = [...layoutHost.querySelectorAll('[data-section]')];
    note.hidden = !cards.length || cards.some((c) => getComputedStyle(c).display !== 'none');
  }
  document.addEventListener('click', () => setTimeout(allHidden, 0));
  allHidden();

  // ── Actions ──────────────────────────────────────────────────────────────
  // Sync, cancel, force-EPG and delete are the SHARED helpers in account-actions.js, the
  // same code the list row's kebab runs. They were written twice at first, and the second
  // copy is what lost the sync-conflict override on this page: DESIGN-concurrency.md §5.4
  // requires warn-and-override at every manual entry point, and this one only warned
  // (dev/docs/BUGS.md 2026-08-04). One implementation is the fix, not a tidier duplicate.
  // `onError` puts the reason in this page's own error line as well as the toast.
  // An action that only moves what a sync moves refreshes the page in place rather than
  // reloading it, so the history expansion and the scroll position survive it. `refresh`
  // is hoisted from the live-refresh section below.
  const hooks = () => {
    showActionError('');
    return { onDone: () => refresh(), onError: showActionError };
  };

  // ── Hosts (DESIGN-account-providers.md §4) ───────────────────────────────
  // The list is the user's and only the three explicit actions here move it. Each one
  // refreshes the page in place afterward, like a sync action, so the card shows the
  // server's view of the list rather than a copy this file would have to keep right.
  const hostUrl = (id) => `/api/accounts/${A.id}/hosts${id ? `/${id}` : ''}`;

  function openAddHost() {
    const body = document.createElement('div');
    body.innerHTML =
      fieldRow({
        label: 'Host', stack: true,
        meta: 'A host name, with its port if the stream URLs carry one - like ' +
          '<code>a2.skyline.example</code> or <code>a2.skyline.example:8080</code>. A pasted ' +
          'URL is reduced to its host.',
        control: '<input type="text" id="host-name" autocomplete="off" spellcheck="false">',
      }) +
      '<p class="text-muted small" style="margin-top:8px">Only list names your reseller gave ' +
      'you for this same account. The first one you add also lists the host this account\'s ' +
      'stream URLs use today, as the active one, so the list starts from what is true now.</p>';
    const input = body.querySelector('#host-name');
    const modal = buildModal({
      title: 'Add host',
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        {
          label: 'Add host',
          class: 'btn btn-primary',
          onClick: (close) => {
            const host = input.value.trim();
            if (!host) { showToast('Enter a host name.', { type: 'error' }); return false; }
            post(hostUrl(), { method: 'POST', body: JSON.stringify({ host }) })
              .then(() => { close(); refresh(); })
              .catch(() => {});
            return false;
          },
        },
      ],
    });
    setTimeout(() => input.focus(), 50);
    return modal;
  }

  function confirmActivateHost(el) {
    const host = el.dataset.host || '';
    confirmModal({
      title: 'Make this host active',
      message: `Move every stream URL on this account to ${host}?`,
      consequence: 'A running recording picks the new host up at its next segment.',
      confirmLabel: 'Make active',
    }).then((ok) => {
      if (!ok) return;
      post(`${hostUrl(el.dataset.hostId)}/activate`, { method: 'POST' })
        .then(() => refresh()).catch(() => {});
    });
  }

  function confirmRemoveHost(el) {
    const host = el.dataset.host || '';
    const isActive = el.dataset.active === '1';
    const others = Number(el.dataset.others || 0);
    if (isActive && others > 0) {
      showToast(`${host} is the active host. Make another host active first.`, { type: 'error' });
      return;
    }
    confirmModal({
      title: 'Remove host',
      message: `Remove ${host} from this account's host list?`,
      consequence: isActive
        ? 'It is the only host listed, so the list empties and the stream URLs stay as they are.'
        : 'Stream URLs are not changed.',
      confirmLabel: 'Remove',
      danger: true,
    }).then((ok) => {
      if (!ok) return;
      post(hostUrl(el.dataset.hostId), { method: 'DELETE' })
        .then(() => refresh()).catch(() => {});
    });
  }

  // ── Logins (DESIGN-account-providers.md §5, §6.3) ────────────────────────
  // Add and Edit share one dialog. The password is never served back: the edit form shows
  // a blank field that means "keep", and the eye reveals only what is being typed, exactly
  // as the account's own password works (DESIGN.md §17.4).
  const loginUrl = (id) => `/api/accounts/${A.id}/logins${id ? `/${id}` : ''}`;

  function openLoginDialog(existing, seatPrefill, sharedWith) {
    const edit = !!existing;
    const body = document.createElement('div');
    body.innerHTML =
      (sharedWith
        ? `<p class="card-note">This login is shared with ${escHtml(sharedWith)}. A change ` +
          'here applies to every account holding it.</p>'
        : '') +
      fieldRow({
        label: 'Name', stack: true,
        meta: 'What this login is called here, like <code>main</code> or <code>spare</code>.',
        control: '<input type="text" id="login-name" autocomplete="off">',
      }) +
      fieldRow({
        label: 'Username', stack: true,
        control: '<input type="text" id="login-user" autocomplete="off" spellcheck="false">',
      }) +
      fieldRow({
        label: 'Password', stack: true,
        meta: edit
          ? 'Leave blank to keep the existing password. ChannelBin never shows a stored ' +
            'password back to you - the eye only reveals what you type here.'
          : 'The eye only reveals what you type here - ChannelBin never shows a stored ' +
            'password back to you.',
        control: '<span class="secret-field">' +
          '<input type="password" id="login-pass" autocomplete="new-password">' +
          '<button type="button" class="secret-reveal-btn" ' +
          'aria-label="Show what I am typing" title="Show what I am typing">' +
          ACCOUNT_EYE_SVG + '</button></span>',
      }) +
      fieldRow({
        label: 'Seats', stack: true,
        meta: 'How many streams this login may have open at once. Pre-filled from what the ' +
          'provider reports for the account, or the account\'s own limit.',
        control: '<input type="number" id="login-seats" min="1" step="1">',
      }) +
      fieldRow({
        label: 'End date', stack: true,
        meta: 'Optional. The day this login\'s IPTV subscription ends. Used in place of ' +
          'what the provider reports, for a provider that reports a wrong date or none. ' +
          'A week before it, the account says so and an alert is raised.',
        control: '<input type="date" id="login-ends">',
      }) +
      // A login's own hosts (DESIGN-account-providers.md §14, dev/changelog/1778): given where
      // the login is typed, so the two are connected in one place. Edited afterward with
      // Hosts... on the login's row, where each one has its switch.
      (edit
        ? '<p class="card-note">This login\'s own hosts are on its row: Hosts... in its menu.</p>'
        : fieldRow({
          label: 'Hosts', stack: true,
          meta: 'Optional. The host names of the reseller who sold this login, one per line, ' +
            'like <code>tv1.reseller.example:8080</code>. Its streams go out on the first one ' +
            'and fall back to the next. Leave empty to use this account\'s hosts.',
          control: '<textarea id="login-hosts" rows="3" autocomplete="off" spellcheck="false"></textarea>',
        }));
    const $f = (id) => body.querySelector(`#${id}`);
    if (edit) {
      $f('login-name').value = existing.name || '';
      $f('login-user').value = existing.username || '';
      $f('login-seats').value = existing.max_connections || 1;
      $f('login-ends').value = existing.exp_date_override || '';
    } else {
      $f('login-seats').value = seatPrefill || 1;
    }
    initLocalReveal(body);
    const modal = buildModal({
      title: edit ? 'Edit login' : 'Add login',
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        {
          label: edit ? 'Save' : 'Add login',
          class: 'btn btn-primary',
          onClick: (close) => {
            const payload = {
              name: $f('login-name').value.trim(),
              username: $f('login-user').value.trim(),
              password: $f('login-pass').value,
              max_connections: $f('login-seats').value,
              exp_date_override: $f('login-ends').value,
            };
            if (!edit) payload.hosts = $f('login-hosts').value.split('\n').map((h) => h.trim()).filter(Boolean);
            if (!payload.name) { showToast('Give the login a name.', { type: 'error' }); return false; }
            if (!payload.username) { showToast('Enter the username.', { type: 'error' }); return false; }
            if (!edit && !payload.password) { showToast('Enter the password.', { type: 'error' }); return false; }
            post(loginUrl(edit ? existing.id : null), { method: 'POST', body: JSON.stringify(payload) })
              .then(() => { close(); refresh(); })
              .catch(() => {});
            return false;
          },
        },
      ],
    });
    setTimeout(() => $f('login-name').focus(), 50);
    return modal;
  }

  function openAddLogin() {
    jsonFetch(loginUrl())
      .then((res) => openLoginDialog(null, res.seat_prefill))
      .catch((e) => showToast(e.message || 'Request failed.', { type: 'error' }));
  }

  function openEditLogin(el) {
    jsonFetch(loginUrl())
      .then((res) => {
        const login = (res.logins || []).find((l) => String(l.id) === el.dataset.loginId);
        if (!login) { showToast('Login not found.', { type: 'error' }); return; }
        openLoginDialog(login, null, el.dataset.sharedWith || '');
      })
      .catch((e) => showToast(e.message || 'Request failed.', { type: 'error' }));
  }

  // ── A login's own hosts (DESIGN-account-providers.md §14.9) ────────────
  // The dialog's body is server-rendered: each login row carries a <template> with its list,
  // inside the Logins card's live region, so the page's refresh brings a fresh copy and the
  // open dialog is refilled from it. No second renderer of the list in this file.
  let hostsDialog = null;   // { loginId, body }
  const loginHostUrl = (loginId, hostId) =>
    `${loginUrl(loginId)}/hosts${hostId ? `/${hostId}` : ''}`;

  function fillHostsDialog() {
    if (!hostsDialog) return;
    const tpl = document.querySelector(`template[data-login-hosts="${hostsDialog.loginId}"]`);
    if (!tpl) { hostsDialog.close(); return; }
    const typed = hostsDialog.body.querySelector('.lhost-input');
    const keep = typed ? typed.value : '';
    hostsDialog.body.innerHTML = tpl.innerHTML;
    const again = hostsDialog.body.querySelector('.lhost-input');
    if (again) again.value = keep;
  }

  function hostsDialogAction(promise) {
    return promise.then(() => refresh()).then(fillHostsDialog).catch(() => {});
  }

  function openLoginHosts(el) {
    const body = document.createElement('div');
    const modal = buildModal({
      title: `Hosts for login ${el.dataset.login || ''}`,
      body,
      footer: [{ label: 'Close', class: 'btn' }],
      onClose: () => { hostsDialog = null; },
    });
    hostsDialog = { loginId: el.dataset.loginId, body, close: () => modal.closeModal() };
    fillHostsDialog();
  }

  function addLoginHost() {
    const input = hostsDialog && hostsDialog.body.querySelector('.lhost-input');
    const host = input ? input.value.trim() : '';
    if (!host) { showToast('Enter a host name.', { type: 'error' }); return; }
    hostsDialogAction(post(loginHostUrl(hostsDialog.loginId), { method: 'POST', body: JSON.stringify({ host }) })
      .then((res) => { input.value = ''; return res; }));
  }

  function confirmRemoveLoginHost(el) {
    const last = el.dataset.last === '1';
    confirmModal({
      title: 'Remove host',
      message: `Remove ${el.dataset.host} from this login's hosts?`,
      consequence: (el.dataset.sharedWith ? `It goes from ${el.dataset.sharedWith} too, which uses this login. ` : '') +
        (last ? 'It is the last one, so this login goes back to the hosts of the account it streams for.' : ''),
      confirmLabel: 'Remove',
      danger: true,
    }).then((ok) => {
      if (!ok) return;
      hostsDialogAction(post(loginHostUrl(hostsDialog.loginId, el.dataset.hostId), { method: 'DELETE' }));
    });
  }

  function moveLogin(el) {
    post(`${loginUrl(el.dataset.loginId)}/move`,
      { method: 'POST', body: JSON.stringify({ direction: el.dataset.direction }) })
      .then(() => refresh()).catch(() => {});
  }

  function confirmRemoveLogin(el) {
    const name = el.dataset.login || '';
    const held = Number(el.dataset.held || 0);
    const sharedWith = el.dataset.sharedWith || '';
    confirmModal({
      title: 'Remove login',
      message: `Remove login "${name}" from this account's list?`,
      consequence: sharedWith
        ? `${sharedWith} keeps it, with its seats. This account's connection limit drops by its seats.`
        : held > 0
        ? 'A recording, health check or preview seated on it keeps its seat until it ends; nothing is cancelled. The account\'s connection limit drops by its seats.'
        : 'The account\'s connection limit drops by its seats.',
      confirmLabel: 'Remove',
      danger: true,
    }).then((ok) => {
      if (!ok) return;
      post(loginUrl(el.dataset.loginId), { method: 'DELETE' })
        .then(() => refresh()).catch(() => {});
    });
  }

  // ── Block use on one login (dev/changelog/1672) ────────────────────────
  // The account block's choices (account-actions.js::blockForFields) and no connection count:
  // the block takes the whole login, on every account holding it.
  function openBlockLogin(el) {
    const name = el.dataset.login || '';
    const sharedWith = el.dataset.sharedWith || '';
    const fields = blockForFields('on the Logins card');
    const body = document.createElement('div');
    body.innerHTML =
      `<p>Keep ChannelBin off login <strong>${escHtml(name)}</strong>, so a TV or another ` +
      'app can use its seat.</p>' + fields.html + fields.unblockedNote +
      '<p class="text-muted small" style="margin-top:8px">No new recording, health check or ' +
      'preview takes a seat on it until then; they use the account\'s other logins, or wait ' +
      'for a seat. Streams already running on it keep going.' +
      (sharedWith ? ` This covers every account it's on: ${escHtml(sharedWith)} too.` : '') +
      '</p>';
    const payloadOf = fields.wire(body);
    buildModal({
      title: `Block use of login ${name}`,
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        {
          label: 'Block',
          class: 'btn btn-primary',
          onClick: (close) => {
            post(`${loginUrl(el.dataset.loginId)}/block`,
              { method: 'POST', body: JSON.stringify(payloadOf()) })
              .then(() => { close(); return refresh(); }).catch(() => {});
            return false;
          },
        },
      ],
    });
  }

  function unblockLogin(el) {
    return post(`${loginUrl(el.dataset.loginId)}/block`, { method: 'DELETE' })
      .then(() => refresh()).catch(() => {});
  }

  // The notice of an account that is a curated list already: the server answers with the
  // question, and jsonFetch asks it and sends the request again.
  const becomeLineup = () => post(`/api/accounts/${A.id}/become-lineup`, { method: 'POST' })
    .then(() => refresh()).catch(() => {});

  // ── The Use switches (dev/changelog/1671) ───────────────────────────────
  // One per host and per login row. The server is the authority: the page refreshes in place
  // after a flip so the Role/Seats cells, the notice and the next-stream line come from its
  // render, and a refused flip puts the switch back where the server says it is.
  document.addEventListener('change', (e) => {
    const input = e.target.closest('input[data-switch]');
    if (!input) return;
    const kind = input.dataset.switch;
    const url = kind === 'host' ? `${hostUrl(input.dataset.hostId)}/enabled`
      : kind === 'lhost' ? `${loginHostUrl(input.dataset.loginId, input.dataset.hostId)}/enabled`
        : `${loginUrl(input.dataset.loginId)}/enabled`;
    const wanted = input.checked;
    input.disabled = true;
    // Reverted only when the POST itself fails: a refresh that fails after a saved flip must
    // not put the switch back over what the server now holds.
    post(url, { method: 'POST', body: JSON.stringify({ enabled: wanted }) })
      .then(() => { input.disabled = false; return refresh(); },
        () => { input.checked = !wanted; input.disabled = false; })
      .then(fillHostsDialog);
  });

  // ── EPG sources (DESIGN-epg-sources.md §9.2) ────────────────────────────
  // Add and Edit share one dialog. A new or re-pointed source is fetched straight away by
  // the server, which says so in its message; the page reloads to show the new row.
  const sourceUrl = (id) => `/api/accounts/${A.id}/epg-sources${id ? `/${id}` : ''}`;

  // `provider` ({id, name}) adds the source to the account's provider instead
  // (DESIGN-epg-sources.md §15.2): every account on it reads it, and with no account sync to
  // ride it must refresh on an interval of its own.
  function openSourceModal(src, provider = null) {
    const editing = !!src;
    const s = src || { name: '', url: '', refresh_interval_hours: provider ? 24 : '', enabled: true };
    const hours = (A.sourceHours || []).map((h) =>
      `<option value="${h}"${String(s.refresh_interval_hours) === String(h) ? ' selected' : ''}>` +
      `Every ${h} hour${h === 1 ? '' : 's'}</option>`).join('');
    const body = document.createElement('div');
    body.innerHTML =
      fieldRow({
        label: 'XMLTV URL', stack: true,
        meta: 'A TV guide file, plain or <code>.gz</code>. Kept secret like the account\'s ' +
          'own URLs.' + (editing ? ' Changing it fetches the new file straight away.' : ''),
        control: `<input type="url" id="src-url" value="${escHtml(s.url)}" ` +
          'placeholder="http://example.com/guide.xml.gz">',
      }) +
      fieldRow({
        label: 'Name',
        meta: 'Shown wherever this source is named. Blank uses the account name.',
        control: `<input type="text" id="src-name" value="${escHtml(s.name)}">`,
        wide: true,
      }) +
      fieldRow({
        label: 'Refresh',
        meta: 'How often the file is fetched again. With the account\'s sync, Sync now ' +
          'fetches it too.',
        control: '<select id="src-hours">' +
          (provider ? '' : `<option value=""${s.refresh_interval_hours ? '' : ' selected'}>With this account's sync</option>`) +
          `${hours}</select>`,
      }) +
      fieldRow({
        // "A week" is epg_sources.EXPIRY_NOTICE_DAYS (dev/changelog/1724).
        label: 'Expires on',
        meta: 'Optional. The day a paid guide\'s subscription ends: you get a heads-up a week ' +
          'before and an alert on the day. Nothing stops using it by itself.',
        control: `<input type="date" id="src-expires" value="${escHtml(s.expires_on || '')}">`,
      }) +
      (editing ? fieldRow({
        label: 'On',
        meta: 'Turned off, the source keeps its listings and is not fetched again.',
        control: '<label class="switch"><input type="checkbox" id="src-on"' +
          `${s.enabled ? ' checked' : ''}><span class="knob"></span></label>`,
      }) : '');
    const $m = (sel) => body.querySelector(sel);
    buildModal({
      title: editing ? 'Edit EPG source' : (provider ? `Add EPG source to ${provider.name}` : 'Add EPG source'),
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        {
          label: editing ? 'Save' : 'Add source',
          class: 'btn btn-primary',
          onClick: (close) => {
            const url = $m('#src-url').value.trim();
            if (!url) { showToast('An XMLTV URL is required.', { type: 'error' }); return false; }
            const payload = {
              url,
              name: $m('#src-name').value,
              refresh_interval_hours: $m('#src-hours').value,
              expires_on: $m('#src-expires').value,
              enabled: editing ? $m('#src-on').checked : true,
            };
            const target = provider ? `/api/providers/${provider.id}/epg-sources`
              : sourceUrl(editing ? s.id : null);
            jsonFetch(target, {
              method: 'POST', body: JSON.stringify(payload),
            }).then((res) => {
              close();
              showToast(res.message || 'Saved.', { durationMs: 7000 });
              setTimeout(reload, 1500);
            }).catch((e) => showToast(e.message || 'Could not save the source.', { type: 'error' }));
            return false;
          },
        },
      ],
    });
  }

  function editSource(el) {
    jsonFetch(sourceUrl(el.dataset.sourceId))
      .then((res) => openSourceModal(res.source))
      .catch((e) => showToast(e.message || 'Could not load the source.', { type: 'error' }));
  }

  // "Another account's guide" (DESIGN-epg-sources.md §3): a subscription to a source some
  // other account owns and refreshes. Each option says what it would do here today, which
  // is what makes the choice between two sources a decision rather than a guess.

  function borrowNote(s) {
    if (s.covers === null) {
      return 'No successful refresh yet, so which of this account\'s channels it covers is not known.';
    }
    if (!s.covers) return 'Its last refresh has no listings for any channel on this account.';
    const out = [`Covers ${nf(s.covers)} of this account's channels.`];
    if (s.fills) out.push(`${nf(s.fills)} with no guide now would get one.`);
    if (s.switches) out.push(`${nf(s.switches)} would switch to it from a source listing one program all day.`);
    if (!s.fills && !s.switches) out.push('Every one of them keeps the guide it has now.');
    return out.join(' ');
  }

  function openAddSource() {
    jsonFetch(sourceUrl('borrowable'))
      .then((res) => {
        if (!(res.sources || []).length && !A.epgProvider) { openSourceModal(null); return; }
        openBorrowModal(res.sources || []);
      })
      .catch(() => openSourceModal(null));
  }

  function openBorrowModal(sources) {
    const body = document.createElement('div');
    const opt = (value, title, sub) =>
      `<label class="fp-radio"><input type="radio" name="src-pick" value="${value}">` +
      `<strong>${title}</strong><span class="text-muted small">${sub}</span></label>`;
    body.innerHTML =
      (sources.length ? '<p class="text-muted small">Another account\'s guide goes last in this account\'s ' +
      'order, so it only gives a guide to channels nothing above it covers. Nothing is ' +
      'downloaded twice: the account or provider it belongs to keeps refreshing it.</p>' : '') +
      '<div style="margin-top:8px">' +
      // On a provider, a guide added once to the provider serves every account on it, so
      // that is offered first (DESIGN-epg-sources.md §15.4).
      (A.epgProvider ? opt('provider', `Add to ${escHtml(A.epgProvider.name)}`,
        `An XMLTV URL every account on ${escHtml(A.epgProvider.name)} reads, fetched right away.`) : '') +
      opt('url', A.epgProvider ? 'Add to this account only' : 'An XMLTV URL',
        'A guide file of your own, fetched right away.') +
      sources.map((s) => opt(String(s.id), escHtml(s.name),
        `${escHtml(s.owner_name || '')} - ${escHtml(s.kind)}` +
        `${s.last_success_at ? `, refreshed ${escHtml(s.last_success_at)}` : ''}` +
        `${s.is_url && !s.enabled ? ', turned off on its account' : ''}<br>${borrowNote(s)}`)).join('') +
      '</div>';
    buildModal({
      title: 'Add EPG source',
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        {
          label: 'Add source',
          class: 'btn btn-primary',
          onClick: (close) => {
            const picked = body.querySelector('input[name="src-pick"]:checked');
            if (!picked) { showToast('Choose a source.', { type: 'error' }); return false; }
            if (picked.value === 'url') { close(); openSourceModal(null); return false; }
            if (picked.value === 'provider') { close(); openSourceModal(null, A.epgProvider); return false; }
            // Copying a large feed's listings takes a few seconds (dev/changelog/1106).
            showToast('Adding the source and copying the listings it already has...',
              { durationMs: 15000 });
            jsonFetch(sourceUrl('subscribe'), {
              method: 'POST', body: JSON.stringify({ source_id: Number(picked.value) }),
            }).then((res) => {
              close();
              showToast(res.message || 'Added.', { durationMs: 10000 });
              setTimeout(reload, 1500);
            }).catch((e) => showToast(e.message || 'Could not add the source.', { type: 'error' }));
            return false;
          },
        },
      ],
    });
  }

  // Before an order change, say what it would do (DESIGN-epg-sources.md §15.3): the server
  // works it out without doing it (util.js previewChange()), and the action runs only once the
  // user agrees. When the change would also give the account its own order, that sentence is in
  // the same dialog and the action is sent with `confirm`, so the server's own-order refusal
  // does not ask again. Resolves to the extras the action is sent with, or null on Cancel.
  function previewThenConfirm(url, { title, message, confirmLabel }) {
    showActionError('');
    return previewChange(url).then((p) => {
      if (p.noop) return {};
      return confirmModal({
        title,
        message,
        list: p.lines,
        consequence: p.own_order
          ? `${p.own_order} You can follow the provider's order again from this card.` : '',
        confirmLabel,
      }).then((ok) => (ok ? (p.own_order ? { confirm: true } : {}) : null));
    });
  }

  // Sentence one says what happens; sentence two what it costs, counted from the row, or,
  // with `previewUrl`, the server's preview of it.
  function confirmSourceRemoval(el, { title, verb, url, what, previewUrl }) {
    const n = Number(el.dataset.activeHere || 0);
    const more = Number(el.dataset.extendsHere || 0);
    let cost = n
      ? `${nf(n)} channel${n === 1 ? "'s guide on this account starts" : "s' guides on this account start"} ` +
        'with it now. Each switches to the next source that covers it, or has no guide.'
      : "No channel's guide on this account starts with it right now.";
    if (more) {
      cost += ` It also continues ${nf(more)} channel${more === 1 ? "'s guide" : "s' guides"} past the end of ` +
        'an earlier source. Each of those ends sooner, unless another source runs further.';
    }
    if (el.dataset.readers && verb === 'Delete source') {
      cost += ` Other accounts read it too, and lose it: ${escHtml(el.dataset.readers)}. ` +
        'Each of those channels switches to its next source, or has no guide.';
    }
    const open = (preview) => {
      const extra = preview && preview.own_order ? { confirm: true } : {};
      const costHtml = preview
        ? preview.lines.map((line) => `<p class="text-muted small" style="margin-top:8px">${escHtml(line)}</p>`).join('') +
          (preview.own_order ? `<p class="small" style="margin-top:8px">${escHtml(preview.own_order)}</p>` : '')
        : `<p class="text-muted small" style="margin-top:8px">${cost}</p>`;
      buildModal({
        title,
        body: `<p>${what(escHtml(el.dataset.sourceName || ''), el.dataset)}</p>${costHtml}`,
        footer: [
          { label: 'Cancel', class: 'btn', onClick: (c) => c() },
          {
            label: verb,
            class: 'btn btn-danger',
            onClick: (close) => {
              const method = url.endsWith('stop-using') ? 'POST' : 'DELETE';
              close();
              /* Said at once: on a large account the change runs for tens of seconds, and
                 util.js's job toast takes over once the server says it is still going. */
              showToast(method === 'DELETE' ? 'Deleting the source...' : 'Stopping the source...',
                { type: 'busy', durationMs: 3600000 });
              withOwnOrderConfirm(url, method, extra).then(() => setTimeout(reload, 1500)).catch(() => {});
              return false;
            },
          },
        ],
      });
    };
    if (!previewUrl) { open(null); return; }
    // A failed preview falls back to the counts read from the row.
    previewChange(previewUrl).then((p) => open(p.failed ? null : p));
  }

  // A following account that moves or stops a source its provider's list placed gets its
  // own order (DESIGN-epg-sources.md §15.3). The server refuses with `confirm_required` and
  // the sentence to show; the request goes again with `confirm` once the user agrees.
  function withOwnOrderConfirm(url, method, body) {
    showActionError('');
    const send = (extra) => jsonFetch(url, { method, body: JSON.stringify({ ...body, ...extra }) });
    return send({}).catch((e) => {
      const need = e && e.data && e.data.confirm_required;
      if (!need) throw e;
      hideToast();   // a "working" toast from the caller is not true while this asks
      return confirmModal({
        title: 'Give this account its own order?',
        message: need.message,
        consequence: 'You can follow the provider\'s order again from this card.',
        confirmLabel: 'Continue',
      }).then((ok) => {
        if (!ok) { const stop = new Error(''); stop.cancelled = true; throw stop; }
        return send({ confirm: true });
      });
    }).then((res) => {
      showToast(res.message || 'Done.', { durationMs: 7000 });
      return res;
    }).catch((e) => {
      if (!e.cancelled) {
        showActionError(e.message || 'Request failed.');
        showToast(e.message || 'Request failed.', { type: 'error' });
      }
      throw e;
    });
  }

  function openMoveToProvider(el) {
    const prov = A.epgProvider;
    const body = document.createElement('div');
    const hours = (A.sourceHours || []).map((h) =>
      `<option value="${h}"${h === 24 ? ' selected' : ''}>Every ${h} hour${h === 1 ? '' : 's'}</option>`).join('');
    body.innerHTML = `<p>Move <strong>${escHtml(el.dataset.sourceName || '')}</strong> to ` +
      `${escHtml(prov.name)}? Every account on it reads it, and it is no longer deleted with ` +
      'this account. Nothing is downloaded again: the other accounts get the listings it already has.</p>' +
      (el.dataset.hasInterval ? '' : fieldRow({
        label: 'Refresh',
        meta: 'It refreshed with this account\'s sync. A provider\'s source refreshes on its own.',
        control: `<select id="src-move-hours">${hours}</select>`,
      }));
    buildModal({
      title: `Move to ${prov.name}`,
      body,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        {
          label: `Move to ${prov.name}`,
          class: 'btn btn-primary',
          onClick: (close) => {
            const sel = body.querySelector('#src-move-hours');
            showToast('Moving the source and copying the listings it already has...',
              { durationMs: 15000 });
            post(`${sourceUrl(el.dataset.sourceId)}/move-to-provider`, {
              method: 'POST',
              body: JSON.stringify(sel ? { refresh_interval_hours: Number(sel.value) } : {}),
            }).then(() => { close(); setTimeout(reload, 1500); }).catch(() => {});
            return false;
          },
        },
      ],
    });
  }

  const ACTIONS = {
    'source-add': openAddSource,
    'source-follow': () => previewThenConfirm(`/api/accounts/${A.id}/epg-order/follow-preview`, {
      title: 'Follow the provider\'s order again',
      message: 'This account takes its provider\'s EPG order again, its own sources after.',
      confirmLabel: 'Follow again',
    }).then((extra) => {
      if (!extra) return null;
      showToast('Following the provider\'s order and re-deciding each channel\'s guide...');
      return post(`/api/accounts/${A.id}/epg-order/follow`, { method: 'POST' })
        .then(() => setTimeout(reload, 1500));
    }).catch(() => {}),
    'source-to-provider': openMoveToProvider,
    'source-account-guide': (el) => post(`${sourceUrl(el.dataset.sourceId)}/account-guide`,
      { method: 'POST' }).then(() => setTimeout(reload, 1500)),
    'source-edit': editSource,
    'source-refresh': (el) => post(`${sourceUrl(el.dataset.sourceId)}/refresh`, { method: 'POST' })
      .then(() => setTimeout(reload, 1500)),
    'source-delete': (el) => confirmSourceRemoval(el, {
      title: 'Delete EPG source', verb: 'Delete source', url: sourceUrl(el.dataset.sourceId),
      previewUrl: `${sourceUrl(el.dataset.sourceId)}/delete-preview`,
      what: (name) => `Delete <strong>${name}</strong> and every listing it imported?`,
    }),
    'source-stop': (el) => confirmSourceRemoval(el, {
      title: 'Stop using this guide', verb: 'Stop using',
      url: `${sourceUrl(el.dataset.sourceId)}/stop-using`,
      previewUrl: `${sourceUrl(el.dataset.sourceId)}/stop-using-preview`,
      what: (name, d) => {
        const head = `Stop using <strong>${name}</strong> on this account? Its listings are removed`;
        if (d.providerOwned) {
          return `${head} from this account's channels. ${escHtml(d.ownerName)} keeps it, and ` +
            'Use again on its row brings it back.';
        }
        if (d.ownerName) {
          return `${head} from this account's channels. ${escHtml(d.ownerName)} keeps it, and ` +
            'Add source brings it back.';
        }
        if (d.readers) {
          return `${head}. It is still downloaded for the other accounts reading it: ` +
            `${escHtml(d.readers)}. ` +
            'Use again brings it back at the next sync.';
        }
        return `${head} and it is no longer downloaded. Use again brings it back at the next sync.`;
      },
    }),
    'source-use': (el) => post(`${sourceUrl(el.dataset.sourceId)}/use-again`, { method: 'POST' })
      .then(() => setTimeout(reload, 1500)),
    // Re-deciding every channel's guide can take a few seconds on a large account, so the
    // toast says the move is under way rather than leaving the menu looking dead.
    'source-move': (el) => {
      const dir = el.dataset.direction;
      const name = el.dataset.sourceName || 'this source';
      return previewThenConfirm(`${sourceUrl(el.dataset.sourceId)}/move-preview?direction=${dir}`, {
        title: `Move ${name} ${dir}`,
        message: `Move ${name} one place ${dir} in this account's EPG order.`,
        confirmLabel: `Move ${dir}`,
      }).then((extra) => {
        if (!extra) return null;
        showToast('Moving the source and re-deciding each channel\'s guide...');
        return withOwnOrderConfirm(`${sourceUrl(el.dataset.sourceId)}/move`, 'POST',
          { direction: dir, ...extra })
          .then(() => setTimeout(reload, 1500));
      }).catch(() => {});
    },
    'host-add': openAddHost,
    'host-activate': confirmActivateHost,
    'host-remove': confirmRemoveHost,
    // Checks run one host at a time on the server's own line (app/host_checks.py); each one
    // moves the account signature, so the page's refresh shows them going by.
    'host-check': (el) => post(`/api/accounts/${A.id}/hosts/${el.dataset.hostId}/check`, { method: 'POST' })
      .then(() => refresh()),
    'hosts-check': () => post(`/api/accounts/${A.id}/hosts/check`, { method: 'POST' })
      .then(() => refresh()),
    'hosts-check-stop': () => post('/api/accounts/hosts/check/stop', { method: 'POST' })
      .then(() => refresh()),
    'login-hosts': openLoginHosts,
    'lhost-add': addLoginHost,
    'lhost-copy': () => hostsDialogAction(post(`${loginHostUrl(hostsDialog.loginId)}/copy`, { method: 'POST' })),
    'lhost-check': (el) => hostsDialogAction(post(`${loginHostUrl(hostsDialog.loginId, el.dataset.hostId)}/check`, { method: 'POST' })),
    'lhost-activate': (el) => hostsDialogAction(post(`${loginHostUrl(hostsDialog.loginId, el.dataset.hostId)}/activate`, { method: 'POST' })),
    'lhost-remove': confirmRemoveLoginHost,
    'login-add': openAddLogin,
    'login-edit': openEditLogin,
    'login-move': moveLogin,
    'login-remove': confirmRemoveLogin,
    'login-block': openBlockLogin,
    'login-unblock': unblockLogin,
    sync: () => confirmAccountSync(A.id, A.name, A.syncPrompt, hooks()),
    'cancel-sync': () => accountCancelSync(A.id, hooks()),
    'unqueue-sync': () => accountUnqueueSync(A.id, hooks()),
    'force-epg': () => confirmForceEpgResync(A.id, hooks()),
    block: () => confirmBlockAccount(Object.assign(hooks(), {
      id: A.id, name: A.name, limit: A.maxConnections,
    })),
    unblock: (el) => accountUnblock(A.id, el.dataset.blockId, hooks()),
    sections: () => sectionLayout && sectionLayout.open(),
    'become-lineup': becomeLineup,
    // The check runs in the background; the page's own refresh follows it from here, since
    // each channel it tests moves the account signature (dev/changelog/1665).
    'stream-check': () => post(`/api/accounts/${A.id}/stream-check`, { method: 'POST' })
      .then(() => refresh()),
    dump: () => post(`/api/accounts/${A.id}/dump`, { method: 'POST' }),
    'sync-dump': () => post(`/api/accounts/${A.id}/sync-from-dump`, { method: 'POST' }).then(reload),
    // The account page knows its own sync count, so its confirm names all three totals;
    // the list row omits that clause rather than inventing a number it does not have.
    'examples-remove': () => window.removeExamples(),
    delete: () => confirmDeleteAccount(Object.assign(hooks(), {
      id: A.id,
      name: A.name,
      channels: A.channels,
      epg: A.epg,
      syncs: A.totalSyncs,
      onDone: () => { window.location.href = A.accountsUrl; },  // nav-ok: redirect after deleting the account
    })),
  };

  function run(act, el) {
    const handler = ACTIONS[act];
    if (!handler) { console.warn('unhandled account action', act); return; }
    handler(el);
  }

  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-act]');
    if (!el || el.disabled) return;
    if (el.tagName === 'A') return;
    e.preventDefault();
    closeMenus();
    run(el.dataset.act, el);
  });

  // ── The tabs (design/standard.md 4.5) ─────────────────────────────────────
  // Each its own address (?tab=), the back button going to the one before. A tab not on screen
  // is hidden, never torn down. Customize arranges the Overview's cards, so it shows there alone.
  const tabStrip = $('#acct-tabs');
  const activeTab = () => {
    const t = tabStrip && tabStrip.querySelector('.tab.active');
    return t ? t.dataset.tab : 'overview';
  };
  let shownTab = activeTab();

  function showTab(id) {
    // The lineups card's dialog on the Guide tab can move the Settings tab's lineup switch; it
    // swaps #acct-settings-data, so the tab is drawn again from it unless a change is waiting.
    if (id === 'settings' && shownTab !== 'settings' && setBody && !dirty()) {
      SF = readBootJson('acct-settings-data', SF);
      drawSettings();
    }
    shownTab = id;
    document.querySelectorAll('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; });
    const cust = $('#acct-customize');
    if (cust) cust.hidden = id !== 'overview';
    if (id !== 'overview' && sectionLayout) sectionLayout.close();
  }

  if (tabStrip) {
    initTabs(tabStrip, {
      param: 'tab',
      onSelect: (id, { fromHistory } = {}) => {
        if (shownTab === 'settings' && id !== 'settings') {
          // The strip already marks the tab chosen and the address names it; the Settings tab
          // stays on screen until the person answers. Staying after a click steps back over the
          // entry the click pushed; after Back or Forward, whose direction is not known, it adds
          // a Settings entry rather than rewriting the one the person went to.
          askLeave(() => showTab(id), () => {
            if (!fromHistory) { history.back(); return; }
            tabStrip.tabsSelect('settings', false);
          });
          return;
        }
        showTab(id);
      },
    });
  }

  // A link to another tab (a banner's button, a big number, the own login's menu). A plain
  // click switches in place; Ctrl/Cmd and the middle button open the address in a new tab.
  function goTab(el, e) {
    if (!tabStrip || !tabStrip.tabsSelect || (e && wantsNewTab(e))) return false;
    if (e) e.preventDefault();
    closeMenus();
    tabStrip.tabsSelect(el.dataset.tabGo, false);
    window.scrollTo(0, 0);
    return true;
  }
  document.addEventListener('click', (e) => {
    const go = e.target.closest('[data-tab-go]');
    if (go) goTab(go, e);
  });
  document.addEventListener('keydown', (e) => {
    const go = e.target.closest && e.target.closest('[data-tab-go][role="button"]');
    if (go && (e.key === 'Enter' || e.key === ' ')) goTab(go, e);
  });

  // ── The Settings tab (design/standard.md 4.14) ──────────────────────────────
  // One list, a band per subject, Basic and Advanced at its top, and one Save for the whole
  // tab. The account's URLs arrive masked and stay masked on screen: Change asks the server
  // for the stored one to edit, and a save that leaves one alone fetches the stored one and
  // sends it back unseen, since the save route takes the whole account. The password is never
  // sent to the page at all.
  let SF = readBootJson('acct-settings-data', null);
  const setCard = $('#acct-settings');
  const setBody = $('#acct-settings-body');
  const saveBtn = $('#acct-set-save');
  let stored = null;       // the stored URLs, from GET /api/accounts/<id>, once asked for
  let savedSnap = '';      // what the form held when it was drawn or last saved
  let readColor = () => '';
  let saving = null;       // the save in flight, so a second press waits on it

  const sel = (id, opts, value, name) => `<select id="${id}" aria-label="${escHtml(name)}">${opts.map(([v, label]) =>
    `<option value="${escHtml(String(v))}"${String(v) === String(value) ? ' selected' : ''}>${escHtml(label)}</option>`).join('')}</select>`;
  const sw = (id, on, label, disabled = false) => `<label class="switch"><input type="checkbox" id="${id}" aria-label="${escHtml(label)}"` +
    `${on ? ' checked' : ''}${disabled ? ' disabled' : ''}><span class="knob"></span></label>`;
  const masked = (id, value, label) => `<div class="fr-addr"><input type="text" class="form-control" id="${id}" value="${escHtml(value)}" readonly aria-label="${escHtml(label)}">` +
    `<button type="button" class="btn btn-sm" data-set-unmask="${id}">Change</button></div>`;
  const block = (key, name, rows, note = '') => `<div class="set-block" data-set-block="${key}"><div class="band"><span class="band-name">${escHtml(name)}</span><span class="band-n"></span></div>` +
    `${note ? `<p class="card-note sp-block-note">${note}</p>` : ''}${rows.join('')}</div>`;

  function drawSettings() {
    if (!SF || !setBody) return;
    const a = SF.account;
    const xt = a.account_type === 'xtream';
    const gHours = SF.global_sync_hours;
    const gConn = SF.global_max_connections;
    const normDefault = (SF.norm_options.find((o) => o.value === '') || {}).label || 'Use global default';
    const logins = SF.login_names || [];
    const lu = SF.lineups;
    let h = settingsTierBar(setCard.dataset.view, 0);
    h += block('account', 'The account', [
      settingRow({ id: 'name', tier: 'basic', label: 'Name', desc: 'How the account is named everywhere in ChannelBin.',
        control: `<input type="text" class="form-control" id="as-name" value="${escHtml(a.name)}" aria-label="Name">` }),
      settingRow({ id: 'color', tier: 'basic', label: 'Color',
        desc: 'Marks this account\'s channels in the TV Guide and the channel lists. Avoid the alert colors (red, orange, yellow, green and blue).',
        control: colorPickerHtml('as-', a.color, SF.default_color, SF.preset_colors) }),
      settingRow({ id: 'type', tier: 'advanced', label: 'Account type',
        desc: 'A server address, a username and a password is Xtream Codes. One long playlist link is M3U playlist.',
        control: sel('as-type', [['xtream', 'Xtream Codes'], ['m3u', 'M3U playlist']], a.account_type, 'Account type') }),
      settingRow({ id: 'ends', tier: 'advanced', label: 'IPTV subscription ends', def: 'The provider\'s date', changed: a.exp_date_override !== '',
        desc: 'The day this IPTV subscription ends, used in place of what the provider reports. For a provider that reports a wrong date or none. A week before it, the account says so and an alert is raised. Clear it to go back to the provider\'s date.',
        control: `<input type="date" class="form-control" id="as-ends" value="${escHtml(a.exp_date_override)}" aria-label="IPTV subscription ends">` }),
    ]);
    h += block('connection', 'Connection', [
      settingRow({ id: 'base', tier: 'basic', label: 'Server', hide: !xt,
        desc: 'Where the channel list and guide are fetched from, like <code>http://provider.com:8080</code>. Not where the streams come from: they are often another host, which is normal. Shown masked; Change shows the stored address to edit.',
        control: masked('as-base', a.base_url, 'Server') }),
      settingRow({ id: 'user', tier: 'basic', label: 'Username', hide: !xt, desc: 'The login ChannelBin syncs with.',
        control: `<input type="text" class="form-control" id="as-user" value="${escHtml(a.username)}" autocomplete="off" spellcheck="false" aria-label="Username">` }),
      settingRow({ id: 'pass', tier: 'basic', label: 'Password', hide: !xt,
        desc: a.has_password ? 'ChannelBin never shows a stored password back. Leave it blank to keep it; the eye only shows what you type here.'
          : 'No password is stored for this account yet.',
        // The local eye: no data-secret-path, so nothing fetches a stored value (DESIGN.md §17.4).
        control: '<span class="secret-field"><input type="password" class="form-control" id="as-pass" autocomplete="new-password" ' +
          `placeholder="${a.has_password ? 'Leave blank to keep it' : 'Password'}" aria-label="Password">` +
          '<button type="button" class="secret-reveal-btn" aria-label="Show what I am typing" title="Show what I am typing">' +
          `${ACCOUNT_EYE_SVG}</button></span>` }),
      settingRow({ id: 'debug', tier: 'advanced', label: 'Xtream debug mode', hide: !xt, def: 'Off', changed: a.xtream_debug_override,
        desc: (SF.global_xtream_debug ? 'Debug mode is already on for every account in Settings, so Fetch &amp; dump and Sync from dump are already in this page\'s menu.'
          : 'Turns on Fetch &amp; dump and Sync from dump for this account only.') +
          ' A dump stores this account\'s username and password in plain text, since every stream URL in it carries them.',
        control: sw('as-debug', a.xtream_debug_override, 'Xtream debug mode', SF.global_xtream_debug) }),
      settingRow({ id: 'm3u', tier: 'basic', label: 'M3U URL', hide: xt,
        desc: 'Where the playlist is fetched from. Not where the streams come from, and guide data is set under EPG sources on the Guide tab. Shown masked; Change shows the stored address to edit.',
        control: masked('as-m3u', a.m3u_url, 'M3U URL') }),
    ], 'Where the account data comes from.');
    h += block('sync', 'Sync', [
      settingRow({ id: 'auto', tier: 'basic', label: 'Automatic sync', def: 'On', changed: !a.sync_enabled,
        desc: 'When it is off, nothing changes until you sync by hand. Sync now still works.',
        control: sw('as-auto', a.sync_enabled, 'Automatic sync') }),
      settingRow({ id: 'hours', tier: 'advanced', label: 'Sync interval', def: `Every ${gHours} hours (Settings)`, changed: a.sync_interval_hours !== '',
        desc: 'How often the channel list and guide are fetched.',
        control: sel('as-hours', [['', `Default (${gHours}h, follows Settings)`], ...SF.sync_hours_choices.map((x) => [x, `Every ${x} hour${x === 1 ? '' : 's'}`])], a.sync_interval_hours, 'Sync interval') }),
    ]);
    h += block('streams', 'Streams', [
      settingRow({ id: 'conn', tier: 'basic', label: 'Max simultaneous connections', def: `${gConn} (Settings)`, changed: a.max_connections !== '',
        desc: 'How many streams ChannelBin may open on this account at once: recordings, health checks and previews each take one; a sync does not. Set it to your plan\'s limit.' +
          (logins.length ? ` While the account holds logins its limit is the seats on the ones turned on (${escHtml(logins.join(', '))}), and this number is used again only once it holds none.` : ''),
        control: `<input type="number" class="form-control" id="as-conn" min="1" step="1" value="${escHtml(String(a.max_connections))}" placeholder="Default (${escHtml(String(gConn))})" aria-label="Max simultaneous connections">` }),
      settingRow({ id: 'norm', tier: 'advanced', label: 'URL normalization', def: normDefault, changed: a.url_normalization !== '',
        desc: 'Rewrites every stream URL into one form. Only the shape changes: the address and credentials the provider supplied are kept, and a URL with no user, password and id in it is left alone. <span id="as-norm-eg"></span>',
        control: `${sel('as-norm', SF.norm_options.map((o) => [o.value, o.label]), a.url_normalization, 'URL normalization')}` +
          '<button type="button" class="btn btn-sm fr-ctl-act" id="as-renorm">Re-normalize existing channels</button>' }),
    ]);
    if (lu) {
      const out = lu.outside || 0;
      h += block('lineups', 'Lineups', [
        settingRow({ id: 'lu-outside', tier: 'basic', label: 'Show channels outside your lineups', def: 'Off', changed: lu.on,
          desc: `Off: search and the channel pickers show only the channels ${escHtml(a.name)}'s lineups list${out ? `, and leave out the other ${nf(out)}` : ''}. A channel you already record, watch or have in a merged channel keeps working either way.`,
          control: sw('as-lu-outside', lu.on, 'Show channels outside your lineups') }),
      ], lu.count ? '' : `Does nothing until ${escHtml(a.name)} has a lineup, on the Guide tab.`);
    }
    // A fresh element each time, so the color picker's and the eye's listeners are wired once.
    const list = document.createElement('div');
    list.innerHTML = h;
    setBody.replaceChildren(list);
    initLocalReveal(list);
    readColor = wireColorPicker(list, 'as-', SF.default_color);
    showNormExample();
    syncTierBar();
    savedSnap = snapshot();
    markChanged();
  }

  const val = (id) => { const el = setBody.querySelector(`#${id}`); return el ? el.value : ''; };
  const on = (id) => { const el = setBody.querySelector(`#${id}`); return !!(el && el.checked); };
  // An address left masked (or shown and put back as it was) is no change: null.
  const addr = (id, key) => {
    const el = setBody.querySelector(`#${id}`);
    if (!el || el.readOnly) return null;
    return stored && el.value.trim() === (stored[key] || '') ? null : el.value.trim();
  };
  function read() {
    return {
      name: val('as-name'), color: readColor(), account_type: val('as-type'),
      base_url: addr('as-base', 'base_url'), username: val('as-user'), password: val('as-pass'),
      xtream_debug_override: on('as-debug'), m3u_url: addr('as-m3u', 'm3u_url'),
      exp_date_override: val('as-ends'),
      sync_enabled: on('as-auto'), sync_interval_hours: val('as-hours'),
      max_connections: val('as-conn'), url_normalization: val('as-norm'),
      lineup_outside: SF.lineups ? on('as-lu-outside') : null,
    };
  }
  const snapshot = () => JSON.stringify(read());
  const dirty = () => Boolean(SF && setBody && setBody.childElementCount) && snapshot() !== savedSnap;

  function showNormExample() {
    const eg = setBody.querySelector('#as-norm-eg');
    const pick = SF.norm_options.find((o) => o.value === val('as-norm'));
    if (eg) eg.innerHTML = pick && pick.example ? `Example: <code>${escHtml(pick.example)}</code>` : '';
  }

  // Each row's "Changed from default", Save on only while something changed, and the type's
  // own rows: one set of connection fields at a time, the other kept as typed.
  function markChanged() {
    const v = read();
    const mark = (id, changed) => {
      const row = setBody.querySelector(`[data-frow="${id}"]`);
      if (row) row.toggleAttribute('data-changed', !!changed);
    };
    mark('debug', v.xtream_debug_override);
    mark('ends', v.exp_date_override !== '');
    mark('auto', !v.sync_enabled);
    mark('hours', v.sync_interval_hours !== '');
    mark('conn', v.max_connections.trim() !== '');
    mark('norm', v.url_normalization !== '');
    mark('lu-outside', v.lineup_outside);
    const xt = v.account_type === 'xtream';
    ['base', 'user', 'pass', 'debug'].forEach((id) => { const r = setBody.querySelector(`[data-frow="${id}"]`); if (r) r.hidden = !xt; });
    const m3u = setBody.querySelector('[data-frow="m3u"]');
    if (m3u) m3u.hidden = xt;
    syncTierBar();
    if (saveBtn) saveBtn.disabled = !dirty() || !!saving;
  }

  // Basic or Advanced: which rows show, each band's count, and the line under the switch.
  function syncTierBar() {
    const view = setCard.dataset.view === 'advanced' ? 'advanced' : 'basic';
    const rowsOf = (el) => Array.from(el.querySelectorAll('.frow')).filter((r) => !r.hidden);
    const nAdv = rowsOf(setBody).filter((r) => r.dataset.tier === 'advanced').length;
    const note = setBody.querySelector('.set-note');
    if (note) note.outerHTML = settingsTierBar(view, nAdv);
    setBody.querySelectorAll('.set-block').forEach((b) => {
      const all = rowsOf(b).length;
      const basic = rowsOf(b).filter((r) => r.dataset.tier !== 'advanced').length;
      b.toggleAttribute('data-tier', false);
      if (!basic) b.dataset.tier = 'advanced';
      const n = b.querySelector('.band-n');
      if (n) n.textContent = view === 'advanced' || basic === all ? counted(all, 'setting') : `${basic} of ${all}`;
    });
  }

  function ensureStored() {
    if (stored) return Promise.resolve(stored);
    return jsonFetch(`/api/accounts/${A.id}`).then((res) => { stored = res.account; return stored; });
  }

  function unmask(id) {
    ensureStored().then((s) => {
      const el = setBody.querySelector(`#${id}`);
      if (!el) return;
      el.value = (id === 'as-base' ? s.base_url : s.m3u_url) || '';
      el.readOnly = false;
      const btn = setBody.querySelector(`[data-set-unmask="${id}"]`);
      if (btn) btn.remove();
      el.focus();
      markChanged();
    }).catch((e) => showToast(e.message || 'Could not load the stored address.', { type: 'error' }));
  }

  // Saves the whole tab: the account, then its lineup setting when that changed. Resolves true
  // once saved, false when a check refused it (said in a toast).
  function saveSettings() {
    if (saving) return saving;
    const v = read();
    const lineupChanged = SF.lineups && v.lineup_outside !== SF.lineups.on;
    saving = ensureStored().then((s) => {
      const values = { ...v, base_url: v.base_url ?? s.base_url, m3u_url: v.m3u_url ?? s.m3u_url };
      const error = accountValidate(values);
      if (error) { showToast(error, { type: 'error' }); return false; }
      return jsonFetch(`/api/accounts/${A.id}`, { method: 'POST', body: JSON.stringify(accountPayload(values)) })
        .then((res) => {
          if (res.warning) showToast(res.warning, { type: 'error', durationMs: 9000 });
          if (!lineupChanged) return res;
          return jsonFetch(`${SF.lineups.api}/listing-switches`, { method: 'POST',
            body: JSON.stringify({ switch: 'show_outside_lineups', value: v.lineup_outside }) }).then(() => res);
        })
        .then(() => {
          showToast('Settings saved.');
          stored = null;
          // The saved values, masked again, the dates under the list, the card's name and the
          // Guide tab's lineups note when the switch moved; then every region a name, a color or
          // a limit appears in (#acct-state carries the name and the limit the confirms quote).
          return swapFromServer(['#acct-settings-data', '#acct-set-dates', '#acct-settings-head']
            .concat(lineupChanged ? ['#acct-lineups'] : []))
            .then(() => { SF = readBootJson('acct-settings-data', SF); drawSettings(); })
            .catch(() => { savedSnap = snapshot(); markChanged(); })
            .then(() => { refresh(); return true; });
        });
    }).catch((e) => { showToast(e.message || 'Could not save the settings.', { type: 'error' }); return false; })
      .finally(() => { saving = null; markChanged(); });
    markChanged();
    return saving;
  }

  // Saves, then rewrites every existing channel's stream URL to the form just saved. The only
  // reason to re-normalize is that the form changed, so it always saves first (no provider call,
  // routes/accounts.py::renormalize_urls_api).
  function renormalize() {
    const label = (SF.norm_options.find((o) => o.value === val('as-norm')) || {}).label || 'the chosen form';
    confirmModal({
      title: 'Re-normalize existing channels',
      message: `Save this tab, then rewrite every existing channel's stream URL to the ${label} form now?`,
      consequence: 'The provider is not contacted.',
      confirmLabel: 'Save and re-normalize',
    }).then((ok) => {
      if (!ok) return null;
      return saveSettings().then((saved) => {
        if (!saved) return null;
        return post(`/api/accounts/${A.id}/renormalize-urls`, { method: 'POST' }).then(() => refresh());
      });
    }).catch(() => {});
  }

  // Leaving the tab with a change not saved: Save or Don't save, and either carries on to
  // `go`. Closing the question (Escape, its close button) stays, through `stay`.
  function askLeave(go, stay = () => {}) {
    if (!dirty()) { go(); return; }
    let decided = false;
    let closed = false;
    buildModal({
      title: 'Save your changes?',
      body: '<p>You changed settings on the Settings tab and have not saved them.</p>' +
        '<p class="text-muted small">Save keeps them and carries on. Don\'t save puts the tab back as it was and carries on.</p>',
      footer: [
        { label: 'Don\'t save', class: 'btn', onClick: (close) => { decided = true; close(); drawSettings(); go(); } },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          // Closed while the save runs means stay: the save still lands, the page stays put.
          saveSettings().then((saved) => { if (saved && !closed) { decided = true; close(); go(); } });
          return false;
        } },
      ],
      onClose: () => { closed = true; if (!decided) stay(); },
    });
  }

  if (setBody && SF) {
    drawSettings();
    setBody.addEventListener('input', markChanged);
    setBody.addEventListener('change', (e) => {
      if (e.target.id === 'as-norm') showNormExample();
      markChanged();
    });
    setBody.addEventListener('click', (e) => {
      const tier = e.target.closest('[data-tier-set]');
      if (tier) {
        setCard.dataset.view = tier.dataset.tierSet === 'advanced' ? 'advanced' : 'basic';
        syncTierBar();
        jsonFetch('/api/user-prefs/account_settings_view', { method: 'POST', body: JSON.stringify({ value: setCard.dataset.view }) })
          .catch(() => showToast('Could not keep that view for next time.', { type: 'error' }));
        return;
      }
      const un = e.target.closest('[data-set-unmask]');
      if (un) { unmask(un.dataset.setUnmask); return; }
      if (e.target.closest('#as-renorm')) renormalize();
    });
    if (saveBtn) saveBtn.addEventListener('click', () => { saveSettings(); });
    // A link anywhere on the page (the sidebar included) asks first, then goes where it led.
    document.addEventListener('click', (e) => {
      const link = e.target.closest('a[href]');
      if (!link || !dirty() || wantsNewTab(e) || e.button !== 0 || link.target === '_blank'
        || link.hasAttribute('data-tab-go') || link.hasAttribute('data-hist') || link.hasAttribute('data-hist-more')
        || link.getAttribute('href').startsWith('#')) return;
      e.preventDefault();
      e.stopPropagation();
      askLeave(() => followHref(null, link.href));
    }, true);
    // A reload or a closed tab: the browser's own question is all a page can ask there.
    window.addEventListener('beforeunload', (e) => {
      if (!dirty()) return;
      e.preventDefault();
      e.returnValue = '';
    });
  }

  // ── Live refresh (dev/changelog/1152) ────────────────────────────────────
  // Two triggers, as on the Accounts list, and each covers what the other cannot:
  //   1. the signature differs from the one this page was rendered at - some sync started,
  //      finished, failed or was cancelled since. This is what stops "Syncing now" and a
  //      Sync now button outliving the sync they describe;
  //   2. the render is a minute old, so "Synced 4m ago" and "Next sync in 23h 44m" do not
  //      quietly drift. Skipped in a background tab, where nobody reads them.
  // The history body is swapped only while it holds the "No syncs yet" state - once
  // #acct-hist exists, renderHistory() is its one writer. The Usage card is left out: a sync
  // moves none of its numbers. So is the Settings tab, which holds what a person is typing.
  // A card whose body is here has its head here too when the head carries a count, or the
  // count goes stale beside a fresh body (dev/docs/BUGS.md 2026-11-20), and so is a tab's.
  const LIVE_REGIONS = ['#acct-state', '#acct-head', '#acct-notices',
    '#acct-tab-n-access', '#acct-tab-n-guide', '#acct-tab-n-history', '#acct-stats',
    '#acct-content-body', '#acct-health-body', '#acct-provider-body',
    '#acct-hosts-head', '#acct-hosts-body', '#acct-logins-head', '#acct-logins-body',
    '#acct-sources-head', '#acct-sources-body', '#acct-hist-head',
    '#acct-activity-head', '#acct-activity-body'];
  const RERENDER_MS = 60 * 1000;
  // The Activity card's filter chips and "Show more" (app/history_filter.py). The body is one
  // of LIVE_REGIONS, swapped from location.href, which the chip click updates - so the live
  // refresh keeps the filter and the region keeps one updater.
  bindHistoryChips('#acct-activity-body');
  let renderedAt = Date.now();
  let inFlight = false;
  let again = false;

  // Replacing a region under an open menu, or a card while Customize is arranging it, would
  // close it mid-choice; the next poll simply asks again.
  const busy = () => Boolean(document.querySelector('.menu.open, .customize-bar'));

  function reapply() {
    // The header came from the server's render of this address, whose tab may be behind the
    // one on screen when the address changed while it was in flight.
    const cust = $('#acct-customize');
    if (cust) cust.hidden = shownTab !== 'overview';
    const btn = $('#acct-hist-more');
    if (btn && expanded) btn.textContent = 'Show fewer';
  }

  function refresh() {
    // One at a time. A request made while one is running (an action's own refresh landing
    // on a poll's) runs once it finishes, so the page ends on the later state.
    if (inFlight) { again = true; return Promise.resolve(); }
    inFlight = true;
    const regions = $('#acct-hist') ? LIVE_REGIONS : LIVE_REGIONS.concat('#acct-hist-body');
    const shownLogs = JSON.stringify(A.logs || []);
    return swapFromServer(regions)
      .then(() => {
        renderedAt = Date.now();
        Object.assign(A, readState());
        reapply();
        if (A.syncSig !== scoresSig) loadScores(); else applyScores();
        const moved = JSON.stringify(A.logs || []) !== shownLogs;
        // Redrawn only when the runs changed, so a minute tick leaves a hovered row alone.
        if (!moved && $('#acct-hist') && $('#acct-hist').childElementCount) return null;
        if (expanded) return loadAllSyncs();
        logs = (A.logs || []).slice();
        renderHistory();
        return null;
      })
      .catch((err) => console.warn('Account page refresh failed; the next poll retries.', err))
      .finally(() => {
        inFlight = false;
        if (again) { again = false; refresh(); }
      });
  }

  // ── The EPG sources scorecard line (dev/changelog/1717) ──────────────────────
  // Read after the page draws, from the API's card view: it costs 0.6 s on the largest
  // accounts, and the page should not wait for it. The server renders each placeholder
  // empty and hidden, so a page whose read fails shows what it showed before. The live
  // swap redraws those placeholders, so the last answer is applied again after every swap
  // and read again only when a sync has run since it was read.
  let scores = null;
  let scoresSig = null;
  const reachTip = (el) => el && (el.dataset.baseTip || (el.dataset.baseTip = el.getAttribute('data-tip') || ''));

  function applyScores() {
    if (!scores) return;
    const lines = new Map((scores.sources || []).map((r) => [String(r.source_id), r]));
    document.querySelectorAll('[data-score-for]').forEach((el) => {
      const r = lines.get(el.dataset.scoreFor);
      el.hidden = !r;
      el.innerHTML = r ? `<span class="tip-plain" data-tip="${escHtml(r.tip)}">${escHtml(r.line)}</span>` : '';
    });
    const key = $('#acct-reach-key');
    const base = reachTip(key);
    if (key) key.setAttribute('data-tip', scores.guide_days ? `${base}\n\n${scores.guide_days}` : base);
  }

  function loadScores() {
    if (!document.querySelector('[data-score-for]')) return Promise.resolve();
    const sig = A.syncSig;
    return jsonFetch(`/api/accounts/${A.id}/epg-scorecard?view=card`)
      .then((body) => { scores = body; scoresSig = sig; applyScores(); })
      .catch((err) => console.warn('EPG source scorecard did not load.', err));
  }
  loadScores();

  window.__applyAccountSync = (sig) => {
    if (typeof sig !== 'string' || inFlight || busy()) return;
    const changed = sig !== A.syncSig;
    if (!changed && (Date.now() - renderedAt < RERENDER_MS || document.hidden)) return;
    refresh();
  };
}());
