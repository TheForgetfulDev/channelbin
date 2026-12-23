/* Recording Profiles list page (templates/profiles.html).

   Thin wiring only: the form itself lives in profile-modal.js, which both profile types
   share. This file owns the page's triggers (Add, Edit from a row or its menu, Delete) and nothing else.

   The delete confirm names what is attached, because unlinking is silent otherwise - the
   recordings and channels keep working, they just fall back to the global settings, and
   that is exactly the kind of invisible behavior change the app is supposed to say out
   loud (CLAUDE.md - nothing silent). */
(() => {
  const CFG = window.RP_CONFIG || {};
  const byId = new Map((CFG.profiles || []).map((p) => [p.id, p]));

  const openEditor = (profile) => openRecordingProfileModal({
    profile,
    defaults: CFG.defaults,
    posterSpec: CFG.posterSpec,
    backgroundSpec: CFG.backgroundSpec,
  });

  function openDelete(profile) {
    const recs = (CFG.recCounts || {})[profile.id] || 0;
    const chans = (CFG.channelCounts || {})[profile.id] || 0;
    const groups = (CFG.groupCounts || {})[profile.id] || 0;
    const rules = (CFG.ruleCounts || {})[profile.id] || 0;
    const defaults = [];
    if (chans) defaults.push(counted(chans, 'channel'));
    if (groups) defaults.push(counted(groups, 'merged channel'));
    const attached = [];
    if (recs) attached.push(counted(recs, 'recording'));
    if (defaults.length) attached.push(`${defaults.join(' and ')} using it as a default`);
    const fallout = (attached.length
      ? `<p style="font-size:.9rem" class="text-muted">${escHtml(attached.join(', '))} ` +
        'will fall back to your global settings. Nothing is deleted except the profile ' +
        'itself.</p>'
      : '')
      // A rule's profile carries its padding, which is what keeps a race that runs long,
      // so losing it is said separately (DESIGN-autoschedule.md §8).
      + (rules
        ? `<p style="font-size:.9rem" class="text-muted">${escHtml(counted(rules, 'auto-record rule'))} ` +
          `${rules === 1 ? 'uses' : 'use'} it and will record with each showing's own default ` +
          'profile instead, padding included.</p>'
        : '');
    buildModal({
      title: 'Delete profile',
      body: `<p style="font-size:.9rem">"${escHtml(profile.name)}" will be deleted.</p>${fallout}`,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        { label: 'Delete profile', class: 'btn btn-danger', onClick: (close) => {
          jsonFetch(`/api/profiles/${profile.id}`, { method: 'DELETE' })
            .then(() => window.location.reload())
            .catch((err) => { close(); showToast(err.message, { type: 'error' }); });
          return false;
        } },
      ],
    });
  }

  document.addEventListener('click', (e) => {
    if (e.target.closest('#rp-add, #rp-add-empty')) { openEditor(null); return; }
    const act = e.target.closest('[data-act]');
    // A row opens its editor; its own links, buttons, menu and tooltips do what they say.
    const row = act ? null : e.target.closest('.pf-row');
    if (row && e.target.closest('.row-acts, .menu, a, button, [data-tip]')) return;
    const holder = act || row;
    if (!holder) return;
    const profile = byId.get(Number(holder.dataset.profile));
    if (!profile) return;
    if (act) e.preventDefault();
    if (!act || act.dataset.act === 'edit') openEditor(profile);
    else if (act.dataset.act === 'delete') openDelete(profile);
  });
})();
