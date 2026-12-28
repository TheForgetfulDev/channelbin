/* The account actions both Accounts surfaces run (DESIGN.md §17).

   The list page's row kebab and the account page's action bar offer the same things, so
   they are implemented once here rather than twice: a sync, a cancel, a force-EPG resync
   and a delete, each going through the JSON API in app/routes/accounts.py. Two surfaces
   with their own copy of "sync this account" is how the two end up behaving differently
   after one of them is edited.

   The load-bearing piece is the conflict override. DESIGN-concurrency.md §5.4 says a
   manual sync that clashes with a recording or a test run is a WARNING THE USER MAY
   OVERRIDE, not a refusal: the API answers 409 with the reasons, and the caller shows them
   and offers to resubmit with `force`. The old form-POST list page did this with a
   `?sync_conflict=<id>` redirect and a "Sync Anyway" button; when the account page moved to
   the JSON API it showed the 409's message and offered no way past it, which is the defect
   this file also fixes (dev/docs/BUGS.md 2026-08-04).

   Callers pass `onDone` (usually a reload) and `onError` (a surface's own error line, on
   top of the toast every failure already gets).

   Depends on util.js (escHtml, jsonFetch, showToast, buildModal, fieldRow, fmtDur,
   utcIsoToDate, tzDayLabel, fmtTimeTz).
*/

/* One reporting path for every action here: a toast always, plus the caller's own error
   surface if it has one. Never swallowed - an action that fails silently is the defect the
   Alerts page shipped with (dev/docs/BUGS.md 2026-08-03 @ 07:43:07 PM ET). */
function accountActionFailed(message, opts) {
  if (opts && opts.onError) opts.onError(message);
  showToast(message, { type: 'error' });
}

function accountActionDone(res, opts) {
  showToast((res && res.message) || 'Done.');
  if (opts && opts.onDone) opts.onDone(res);
  return res;
}

/* Start a sync. `force` overrides a concurrency conflict; `forceEpgResync` is an
   independent flag that bypasses the EPG collapse guard for this one run
   (DESIGN-sync-resilience.md §4) - the two mean different things and neither implies the
   other. */
function accountSync(id, opts = {}) {
  const body = { force: !!opts.force, force_epg_resync: !!opts.forceEpgResync };
  // Sent only when the user was asked. Left out, the server applies
  // sync.manual_sync_restarts_schedule, so every manual sync follows the one setting.
  if (typeof opts.restartSchedule === 'boolean') body.restart_schedule = opts.restartSchedule;
  return jsonFetch(`/api/accounts/${id}/sync`, {
    method: 'POST',
    body: JSON.stringify(body),
  })
    .then((res) => accountActionDone(res, opts))
    .catch((e) => {
      const conflicts = (e.data && e.data.conflicts) || [];
      if (e.status === 409 && conflicts.length) {
        confirmSyncAnyway(id, conflicts, opts);
        return;
      }
      accountActionFailed(e.message || 'The sync could not be started.', opts);
    });
}

/* Sync now, first asking whether this run should stand in for the account's next scheduled
   sync (dev/changelog/1134). `prompt` is the server's reading for this account
   (routes/accounts.py::_sync_prompts): automatic sync on or off, the next scheduled attempt
   in naive UTC, the interval, and where the switch starts. With automatic sync off, or
   nothing scheduled, there is nothing to skip, so the sync starts straight away as it
   always has. */
const SYNC_SCHEDULE_SETTING_URL = '/settings?q=sync.manual_sync_restarts_schedule';

function confirmAccountSync(id, name, prompt, opts = {}) {
  const next = prompt && prompt.auto ? utcIsoToDate(prompt.next_at) : null;
  if (!next) {
    accountSync(id, opts);
    return;
  }
  // An account that has never synced has nothing to skip: its scheduled sync IS the first
  // one, and this sync stands in for it if it succeeds (dev/changelog/1272).
  if (prompt.never_synced) {
    accountSync(id, Object.assign({}, opts, { restartSchedule: true }));
    return;
  }
  const clock = (d) => `${tzDayLabel(d)} ${fmtTimeTz(d)}`;
  const secs = (next.getTime() - Date.now()) / 1000;
  // Under a minute, or already overdue, a countdown would read wrong.
  const label = secs >= 60
    ? `And skip the scheduled sync in ${fmtDur(secs, false)}`
    : 'And skip the next scheduled sync';
  const hours = prompt.interval_hours;
  const moved = new Date(Date.now() + hours * 3600000);
  const onNote = `The next automatic sync then runs ${hours} hour${hours === 1 ? '' : 's'} ` +
    `after this one, around ${clock(moved)}. If this sync fails, the scheduled one still runs.`;
  const offNote = `The scheduled sync at ${clock(next)} still runs.`;
  const start = !!prompt.restart_default;

  const body = document.createElement('div');
  body.innerHTML =
    `<p>Fetch the channel list and guide for <strong>${escHtml(name || '')}</strong> from ` +
    'the provider now.</p>' +
    fieldRow({
      label: escHtml(label),
      meta: `<span id="sync-skip-note">${escHtml(start ? onNote : offNote)}</span>`,
      control: '<label class="switch"><input type="checkbox" id="sync-skip"' +
        `${start ? ' checked' : ''}><span class="knob"></span></label>`,
    }) +
    `<p class="text-muted small">This switch starts ${start ? 'on' : 'off'} because of the ` +
    `<a href="${SYNC_SCHEDULE_SETTING_URL}">Sync now skips the scheduled sync</a> setting. ` +
    'Change it there to change where the switch starts.</p>';
  const skip = body.querySelector('#sync-skip');
  skip.addEventListener('change', () => {
    body.querySelector('#sync-skip-note').textContent = skip.checked ? onNote : offNote;
  });

  buildModal({
    title: 'Sync now',
    body,
    footer: [
      { label: 'Cancel', class: 'btn', onClick: (c) => c() },
      {
        label: 'Sync now',
        class: 'btn btn-primary',
        onClick: (close) => {
          close();
          accountSync(id, Object.assign({}, opts, { restartSchedule: skip.checked }));
          return false;
        },
      },
    ],
  });
}

function confirmSyncAnyway(id, conflicts, opts) {
  buildModal({
    title: 'Something else is already running',
    body: '<p>This sync was not started, because it would overlap:</p><ul>' +
      conflicts.map((c) => `<li>${escHtml(c)}</li>`).join('') + '</ul>' +
      '<p class="text-muted small" style="margin-top:8px">Syncing anyway is allowed - it ' +
      'opens one brief connection to the provider - but it happens alongside whatever is ' +
      'listed above. Wait, then sync puts this sync in line: it starts by itself once ' +
      'nothing above is in the way, and the account says it is queued until then.</p>',
    footer: [
      { label: 'Leave it', class: 'btn', onClick: (c) => c() },
      {
        label: 'Wait, then sync',
        class: 'btn btn-primary',
        onClick: (close) => {
          close();
          accountQueueSync(id, opts);
          return false;
        },
      },
      {
        label: 'Sync anyway',
        class: 'btn btn-danger',
        onClick: (close) => {
          close();
          accountSync(id, Object.assign({}, opts, { force: true }));
          return false;
        },
      },
    ],
  });
}

/* Put the account's sync in line behind what is running (app/sync_queue.py::add()), and
   take it out again. */
function accountQueueSync(id, opts = {}) {
  return jsonFetch(`/api/accounts/${id}/sync/queue`, { method: 'POST' })
    .then((res) => accountActionDone(res, opts))
    .catch((e) => accountActionFailed(e.message || 'The sync could not be queued.', opts));
}

function accountUnqueueSync(id, opts = {}) {
  return jsonFetch(`/api/accounts/${id}/sync/queue`, { method: 'DELETE' })
    .then((res) => accountActionDone(res, opts))
    .catch((e) => accountActionFailed(e.message || 'The sync could not be taken out of the line.', opts));
}

function accountCancelSync(id, opts = {}) {
  return jsonFetch(`/api/accounts/${id}/sync/cancel`, { method: 'POST' })
    .then((res) => accountActionDone(res, opts))
    .catch((e) => accountActionFailed(e.message || 'The sync could not be cancelled.', opts));
}

function confirmForceEpgResync(id, opts = {}) {
  buildModal({
    title: 'Force EPG resync',
    body: '<p>Run a sync that imports this account\'s guide data <strong>even if it looks ' +
      'much smaller than last time</strong>?</p>' +
      '<p class="text-muted small" style="margin-top:8px">The collapse guard exists to stop ' +
      'a truncated provider feed wiping a good guide. This bypasses it for one run; ' +
      'everything else about the sync is normal.</p>',
    footer: [
      { label: 'Cancel', class: 'btn', onClick: (c) => c() },
      {
        label: 'Force EPG resync',
        class: 'btn btn-primary',
        onClick: (close) => {
          close();
          accountSync(id, Object.assign({}, opts, { forceEpgResync: true }));
          return false;
        },
      },
    ],
  });
}

/* The confirm names what goes with the account, per DESIGN.md §4's confirm anatomy: the
   counts are what makes "delete this account" a decision rather than a guess. `syncs` is
   optional - the list row does not carry a sync count, and inventing one would be worse
   than leaving the clause out. */
function confirmDeleteAccount(opts = {}) {
  // Other accounts reading this one's EPG lose it too (DESIGN-epg-sources.md §9.5). The
  // confirm still opens if that lookup fails - it only drops the sentence.
  jsonFetch(`/api/accounts/${opts.id}/epg-readers`)
    .then((res) => buildDeleteAccountModal(opts, res.readers || [], res))
    .catch(() => buildDeleteAccountModal(opts, [], {}));
}

/* What the delete does to channel groups: a group's channel is the stream, so it goes only
   when this is the last account carrying it (dev/changelog/2032). */
function groupsSaid(facts) {
  const n = (v) => Number(v || 0).toLocaleString('en-US');
  const gone = facts.group_channels_removed || 0;
  const kept = facts.group_channels_kept || 0;
  if (!gone && !kept) return '';
  const said = [];
  if (gone) said.push(`${n(gone)} merged channel ${gone === 1 ? 'entry goes' : 'entries go'} with it, because no other account carries ${gone === 1 ? 'that channel' : 'those channels'}`);
  if (kept) said.push(`${n(kept)} ${kept === 1 ? 'stays' : 'stay'} in ${kept === 1 ? 'its merged channel' : 'their merged channels'} on another account`);
  return `<p class="text-muted small" style="margin-top:8px">${escHtml(said.join('; '))}.</p>`;
}

/* The lineups the account owns go with it (dev/changelog/2051). */
function lineupsSaid(names) {
  if (!names || !names.length) return '';
  return `<p class="text-muted small" style="margin-top:8px">Its ${names.length === 1 ? 'lineup' : 'lineups'} ` +
    `${names.map((x) => `<strong>${escHtml(x)}</strong>`).join(', ')} ${names.length === 1 ? 'goes' : 'go'} with it.</p>`;
}

function buildDeleteAccountModal(opts, readers, facts = {}) {
  const n = (v) => Number(v || 0).toLocaleString('en-US');
  const parts = [`${n(opts.channels)} channels`, `${n(opts.epg)} program entries`];
  if (opts.syncs !== undefined && opts.syncs !== null) parts.push(`${n(opts.syncs)} sync records`);
  const epg = readers.length
    ? '<p class="text-muted small" style="margin-top:8px">' +
      readers.map((r) => `<strong>${escHtml(r.name)}</strong> takes its guide for ${n(r.guided)} ` +
        `channel${r.guided === 1 ? '' : 's'} from this account's EPG`).join('; ') +
      '. Those channels will switch to their next source or lose their guide.</p>'
    : '';
  buildModal({
    title: 'Delete account',
    body: `<p>Delete <strong>${escHtml(opts.name || '')}</strong>?</p>` +
      '<p class="text-muted small" style="margin-top:8px">This removes its ' +
      `${parts.join(', ')}. Recordings already on disk are not deleted, but they lose the ` +
      `channel they came from.</p>${groupsSaid(facts)}${epg}${lineupsSaid(facts.lineups)}`,
    footer: [
      { label: 'Cancel', class: 'btn', onClick: (c) => c() },
      {
        label: 'Delete account',
        class: 'btn btn-danger',
        onClick: (close, btn) => {
          runFromDialog(btn, 'Deleting', (onJob) => jsonFetch(`/api/accounts/${opts.id}`, { method: 'DELETE', onJob }))
            .then((res) => { close(); accountActionDone(res, opts); })
            .catch((e) => {
              if (!e.shown) accountActionFailed(e.message || 'The account could not be deleted.', opts);
            });
          return false;
        },
      },
    ],
  });
}

/* Block the account (app/account_blocks.py, dev/changelog/1151): nothing in ChannelBin opens
   a stream on it until the block ends, so a TV can watch live on it. Timed, or with no end at
   all - "Until I unblock it" holds until the user takes it off (dev/changelog/1667), and
   every surface that shows the block says so in place of an end time. `limit` is the
   account's connection limit; the slot count is only asked for above one. */
const BLOCK_DURATIONS = [[30, '30 minutes'], [60, '1 hour'], [120, '2 hours'], [180, '3 hours'],
  [240, '4 hours']];

/* The "For" choices both block dialogs offer - the account's and a login's take one body
   shape (routes/accounts.py::_block_stop). Returns {html, wire(body) -> payload()}: `html`
   goes in the dialog, `wire` hooks its fields up once the dialog body exists and hands back
   the function that reads them into the request body. */
function blockForFields(unblockWhere) {
  const durations = BLOCK_DURATIONS.map(([m, label]) =>
    `<option value="${m}"${m === 120 ? ' selected' : ''}>${label}</option>`).join('');
  const html =
    fieldRow({ label: 'For', control:
      `<select id="block-for" class="form-control">${durations}` +
      '<option value="until">Until a time...</option>' +
      '<option value="unblocked">Until I unblock it</option></select>' }) +
    '<div id="block-until-row" style="display:none">' +
    fieldRow({ label: 'Until', control:
      '<input type="datetime-local" id="block-until" class="form-control">' +
      '<input type="hidden" id="block-until-utc">' +
      '<div class="text-muted small" id="block-until-note" style="display:none; margin-top:4px;"></div>' }) +
    '</div>';
  const unblockedNote =
    '<p class="text-muted small" id="block-unblocked-note" style="display:none; margin-top:8px">' +
    `This block has no end time. It stays until you choose Unblock ${unblockWhere}.</p>`;
  const wire = (body) => {
    const forSel = body.querySelector('#block-for');
    const untilRow = body.querySelector('#block-until-row');
    // The until field keeps the instant it stands for and says which pass of a repeated hour
    // it means (util.js::wallTimeField); the instant is posted beside the text as until_utc.
    const untilWall = wallTimeField(body.querySelector('#block-until'), {
      hidden: body.querySelector('#block-until-utc'), note: body.querySelector('#block-until-note') });
    const note = body.querySelector('#block-unblocked-note');
    forSel.addEventListener('change', () => {
      untilRow.style.display = forSel.value === 'until' ? '' : 'none';
      note.style.display = forSel.value === 'unblocked' ? '' : 'none';
    });
    return () => {
      if (forSel.value === 'until') {
        return { until: body.querySelector('#block-until').value, until_utc: untilWall.utc() };
      }
      if (forSel.value === 'unblocked') return { until_unblocked: true };
      return { minutes: Number(forSel.value) };
    };
  };
  return { html, unblockedNote, wire };
}

function confirmBlockAccount(opts = {}) {
  const limit = Number(opts.limit || 1);
  let slots = '';
  if (limit > 1) {
    const choices = [`<option value="">All ${limit} connections</option>`];
    for (let n = 1; n < limit; n++) choices.push(`<option value="${n}">${n} of ${limit}</option>`);
    slots = fieldRow({ label: 'Connections', control:
      `<select id="block-slots" class="form-control">${choices.join('')}</select>` });
  }
  const fields = blockForFields('on the account\'s page');
  const body = document.createElement('div');
  body.innerHTML =
    `<p>Keep ChannelBin off <strong>${escHtml(opts.name || '')}</strong>, so a ` +
    'TV can watch live on it.</p>' + fields.html + slots + fields.unblockedNote +
    '<p class="text-muted small" style="margin-top:8px">No recording, failover, health check ' +
    'or preview uses the account until then. A merged channel records from channels on other ' +
    'accounts; a recording with nowhere else to go waits for the block to end. A recording ' +
    'already running on it moves to another channel if it has one. If another account reaches ' +
    'the same provider account, block that one too.</p>';
  const payloadOf = fields.wire(body);

  buildModal({
    title: 'Block account use',
    body,
    footer: [
      { label: 'Cancel', class: 'btn', onClick: (c) => c() },
      {
        label: 'Block account use',
        class: 'btn btn-primary',
        onClick: (close) => {
          const payload = payloadOf();
          const slotSel = body.querySelector('#block-slots');
          if (slotSel && slotSel.value) payload.slots = Number(slotSel.value);
          jsonFetch(`/api/accounts/${opts.id}/blocks`, {
            method: 'POST',
            body: JSON.stringify(payload),
          })
            .then((res) => { close(); accountActionDone(res, opts); })
            .catch((e) => accountActionFailed(e.message || 'The account could not be blocked.', opts));
          return false;
        },
      },
    ],
  });
}

function accountUnblock(id, blockId, opts = {}) {
  return jsonFetch(`/api/accounts/${id}/blocks/${blockId}`, { method: 'DELETE' })
    .then((res) => accountActionDone(res, opts))
    .catch((e) => accountActionFailed(e.message || 'The block could not be ended.', opts));
}
