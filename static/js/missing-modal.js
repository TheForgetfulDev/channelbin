/* Shared "Delete Missing Channels" modal - channels no longer seen in a provider's synced
   feed for a while (channel_lifecycle_state() 'missing'). Call sites:
   static/js/channel-search.js (Browse tab, database-wide AND the selection delete),
   static/js/group-detail.js (this group/health check's own channels, dev/changelog/653)
   and static/js/channel-detail.js (this one channel, dev/changelog/772).

   The preview is always fetched fresh, never trusted from a page-load snapshot - this is
   the one irreversible action on any of these surfaces. It is also what makes the modal a
   legitimate confirm step for a single channel: when nothing in the requested set is
   eligible, the preview says which reason applies and no delete button is built, so the
   refusal IS the dialog rather than an error after a click. Depends on util.js (jsonFetch,
   escHtml, buildModal, showToast, nf). */

/**
 * opts:
 *   title      - optional heading override (default 'Delete Missing Channels')
 *   scopeText  - describes what's being scanned, e.g. 'across all accounts' /
 *                 'in this group' / 'in this health check' (blank is fine)
 *   previewUrl - GET, returns {buckets, eligible_count, eligible_hidden_count,
 *                 blocked_inuse_count, blocked_inuse, blocked_active_count, blocked_active,
 *                 not_missing_count, not_missing, replacement_waiting_count, replaced_count,
 *                 replacements_url}
 *   deleteUrl  - POST target for the actual delete
 *   deleteBody - object to JSON-stringify as the delete POST body
 *   emptyText  - the lead sentence when nothing is eligible, i.e. when this dialog is a
 *                 refusal rather than a confirm. Default 'Nothing here can be deleted
 *                 right now.'; a scoped caller can name what it asked about instead
 *   onDone(result) - called after a successful delete instead of the default
 *                 location.reload() (e.g. a scoped caller can just refresh its own rows)
 */
async function openMissingModal(opts) {
  const body = document.createElement('div');
  body.innerHTML = '<p class="text-muted small">Loading…</p>';
  const modal = buildModal({ title: opts.title || 'Delete Missing Channels', body,
                             footer: [{ label: 'Cancel', class: 'btn', onClick: (c) => c() }] });
  let data;
  try {
    data = await jsonFetch(opts.previewUrl);
  } catch (err) {
    body.innerHTML = `<p class="notice notice-bad">${escHtml(err.message || 'Failed to load preview.')}</p>`;
    return;
  }

  function blockedListHtml(items, total) {
    if (!items.length) return '';
    const rows = items.map((c) => `<li><a href="${escHtml(c.url)}">${escHtml(c.name)}</a></li>`).join('');
    const more = total > items.length
      ? `<li class="text-muted small">+ ${nf(total - items.length)} more</li>` : '';
    return `<ul class="rec-block-list">${rows}${more}</ul>`;
  }

  const buckets = data.buckets.filter((b) => b.count > 0)
    .map((b) => `<li>${nf(b.count)} missing ${escHtml(b.label)}</li>`).join('') || '<li>None</li>';
  let warn = '';
  if (data.blocked_inuse_count) {
    warn += `<div class="notice notice-warn"><strong>${nf(data.blocked_inuse_count)}</strong> `
      + 'excluded - in the guide or in a merged channel (visit each to remove first):'
      + `${blockedListHtml(data.blocked_inuse, data.blocked_inuse_count)}</div>`;
  }
  if (data.blocked_active_count) {
    warn += `<div class="notice notice-warn"><strong>${nf(data.blocked_active_count)}</strong> `
      + 'excluded - has a recording scheduled or in progress:'
      + `${blockedListHtml(data.blocked_active, data.blocked_active_count)}</div>`;
  }
  /* Only the explicitly-requested scopes (one channel, or a selection) can produce this:
     an id that is neither eligible nor blocked is still listed by its provider, so it is
     not a missing channel at all. Saying so beats letting it vanish from the arithmetic. */
  if (data.not_missing_count) {
    warn += `<div class="notice notice-warn"><strong>${nf(data.not_missing_count)}</strong> `
      + "excluded - still listed in the provider's feed:"
      + `${blockedListHtml(data.not_missing || [], data.not_missing_count)}</div>`;
  }
  const n = data.eligible_count;
  /* The reassuring "nothing is in use" note belongs to a batch that HAS something in it.
     With nothing eligible and nothing blocked there is simply nothing here at all, and
     the note would answer a question the reader did not ask. */
  if (!warn && n) warn = '<div class="notice notice-ok">No channels in this batch are in use.</div>';
  const scope = opts.scopeText ? `${opts.scopeText} ` : '';
  /* Nothing eligible means no delete button is coming, so the lead sentence must not
     promise one. "This will permanently delete 0 channels" reads as a broken dialog on
     the single-channel surface, where zero eligible is the ordinary refusal rather than
     an empty sweep. The reasons are already in `warn` either way. */
  /* Hidden channels stay eligible for this sweep - hidden means out of the way, not
     protected - so the batch is named honestly rather than letting a delete count include
     channels nobody could currently see in the search with no way to tell. */
  const hiddenNote = data.eligible_hidden_count
    ? ` (${nf(data.eligible_hidden_count)} already hidden)` : '';
  const lead = n
    ? `<p>This will permanently delete <strong>${nf(n)}</strong> channel${n === 1 ? '' : 's'}${hiddenNote} `
      + `${scope}that ${n === 1 ? 'has' : 'have'} not appeared in a sync in a while:</p>`
      + `<ul class="confirm-list">${buckets}</ul>`
    : `<p>${escHtml(opts.emptyText || 'Nothing here can be deleted right now.')}</p>`;
  /* First, before the count: a channel with a replacement waiting loses its place in its
     groups and its health history with it, which Replace would have kept
     (DESIGN-channel-successors.md section 9). A replaced one is said too, because its
     history moves rather than goes. */
  let first = '';
  const waiting = data.replacement_waiting_count || 0;
  if (waiting) {
    first += `<div class="notice notice-warn"><strong>${nf(waiting)}</strong> ${waiting === 1 ? 'has' : 'have'} a replacement waiting. `
      + `Deleting ${waiting === 1 ? 'it' : 'them'} takes ${waiting === 1 ? 'its' : 'their'} place in ${waiting === 1 ? 'its merged channels' : 'their merged channels'} and ${waiting === 1 ? 'its' : 'their'} health history with ${waiting === 1 ? 'it' : 'them'}. `
      + `<a href="${escHtml(data.replacements_url)}">Replace ${waiting === 1 ? 'it' : 'them'} first ${icon('forward')}</a></div>`;
  }
  if (data.replaced_count) {
    const r = data.replaced_count;
    first += `<div class="notice notice-ok">${nf(r)} ${r === 1 ? 'was' : 'were'} replaced, and ${r === 1 ? 'its' : 'their'} history moves to the channel that replaced ${r === 1 ? 'it' : 'them'}.</div>`;
  }
  /* A group's channel is the stream, so it leaves its groups only when these are the last
     rows of it; one another account still carries stays (dev/changelog/2032). */
  if (data.group_channels_removed) {
    const g = data.group_channels_removed;
    first += `<div class="notice notice-warn"><strong>${nf(g)}</strong> merged channel ${g === 1 ? 'entry goes' : 'entries go'} with them: `
      + `no other account carries ${g === 1 ? 'that channel' : 'those channels'}.</div>`;
  }
  /* The channels themselves, as rows: the Channels search for Status Removed in this scope
     (dev/changelog/2202). Not offered for a selection, whose rows the person is looking at. */
  const see = data.search_url && !(opts.deleteBody && opts.deleteBody.channel_ids) && (n || warn)
    ? `<p><a href="${escHtml(data.search_url)}" target="_blank" rel="noopener">See them in Search ${icon('forward')}</a></p>` : '';
  /* The body's parts are spaced as one stack: the page's reset leaves a <p> and a list with
     no margin, so a notice sat flush under the text above it (dev/docs/BUGS.md 2026-12-22). */
  body.innerHTML = `<div class="mm-stack">${first}${lead}${see}${warn}`
    + '<p class="text-muted small">Completed, failed and cancelled recordings from these channels are kept '
    + '(name only); a scheduled or running recording keeps its channel out of this batch.</p></div>';
  const foot = modal.querySelector('.modal-foot');
  if (!foot || !n) return;
  const del = document.createElement('button');
  del.className = 'btn btn-danger';
  const idleText = `Delete ${nf(n)} channel${n === 1 ? '' : 's'}`;
  del.textContent = idleText;
  del.addEventListener('click', () => {
    del.disabled = true;
    /* The account/duplicate-stream-url counters this recomputes are whole-table passes
       that run regardless of scope size (dev/changelog/684/685), so even a handful of
       channels can take a second or two - this is the honest-progress answer to that,
       not a fix for it (CLAUDE.md product principle 1). */
    del.textContent = 'Deleting…';
    /* A big delete runs as a job and commits a chunk at a time (dev/changelog/1943); the
       button counts what it has got through, so a minutes-long delete never looks frozen. */
    const onJob = (job) => {
      if (job.total) del.textContent = `Deleting… ${nf(job.done || 0)} of ${nf(job.total)}`;
    };
    jsonFetch(opts.deleteUrl, { method: 'POST', body: JSON.stringify(opts.deleteBody || {}), onJob })
      .then((res) => {
        /* Close now rather than after the toast delay below: a caller whose onDone does
           an in-place refresh instead of navigating away (group-detail.js) has nothing
           else that would ever dismiss this dialog. */
        modal.closeModal();
        /* The skipped count is named here as well as in the dialog: on the selection
           surface the dialog is gone by now and a bare "Deleted 7" against 10 selected
           rows reads as a bug rather than as the exclusions the user was just shown. */
        const skipped = (res.blocked_inuse_count || 0) + (res.blocked_active_count || 0)
          + (res.not_missing_count || 0) + (res.kept_count || 0);
        showToast(`Deleted ${nf(res.deleted_count)} channel${res.deleted_count === 1 ? '' : 's'}`
          + (res.recordings_preserved
            ? ` (${nf(res.recordings_preserved)} recording${res.recordings_preserved === 1 ? '' : 's'} kept, name-only)`
            : '')
          + (skipped ? `; ${nf(skipped)} skipped.` : '.'));
        setTimeout(() => { if (opts.onDone) opts.onDone(res); else location.reload(); }, 900);
      })
      .catch((err) => {
        showToast(err.message || 'Delete failed.', { type: 'error' });
        del.disabled = false;
        del.textContent = idleText;
      });
  });
  foot.appendChild(del);
}
