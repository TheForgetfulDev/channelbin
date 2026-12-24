/* Health Check Profiles list page (templates/health_check_profiles.html).

   Thin wiring only: the form itself lives in profile-modal.js, which both profile types
   share. This file owns the page's triggers (Add, Edit from a row or its menu, Delete) and nothing else.

   The delete confirm names the health checks that will be affected, because unlinking is
   silent otherwise - the checks keep running, they just fall back to the default,
   and that is exactly the kind of invisible behavior change the app is supposed to say
   out loud (CLAUDE.md - nothing silent). */
(() => {
  const CFG = window.HCP_CONFIG || {};
  const byId = new Map((CFG.profiles || []).map((p) => [p.id, p]));

  const openEditor = (profile) => openHealthCheckProfileModal({
    profile,
    defaults: CFG.defaults,
  });

  function openDelete(profile) {
    const used = (CFG.jobCounts || {})[profile.id] || 0;
    const fallout = used
      ? `<p style="font-size:.9rem" class="text-muted">${used} health check${used === 1 ? '' : 's'} ` +
        `use${used === 1 ? 's' : ''} it right now. ${used === 1 ? 'It' : 'They'} will keep running, ` +
        'but go by the default in Settings.</p>'
      : '';
    const isDefault = CFG.defaultId === profile.id
      ? '<p style="font-size:.9rem" class="text-muted">It is the default, so every check that names no profile ' +
        'runs on it. They will go by the numbers in Settings.</p>'
      : '';
    // The checks before a game that run on it fall back too (dev/changelog/1840).
    const games = (CFG.gameCheckUses || {})[profile.id] || [];
    const gameFallout = games.length
      ? `<p style="font-size:.9rem" class="text-muted">${escHtml(joinLabels(games).replace(/^./, (c) => c.toUpperCase()))} ${games.length === 1 ? 'runs' : 'run'} on it. ` +
        'A league goes back to the default for games in Settings, and that one to the default for every check.</p>'
      : '';
    buildModal({
      title: 'Delete profile',
      body: `<p style="font-size:.9rem">"${escHtml(profile.name)}" will be deleted.</p>${isDefault}${fallout}${gameFallout}`,
      footer: [
        { label: 'Cancel', class: 'btn', onClick: (c) => c() },
        { label: 'Delete profile', class: 'btn btn-danger', onClick: (close) => {
          jsonFetch(`/api/health-check-profiles/${profile.id}`, { method: 'DELETE' })
            .then(() => window.location.reload())
            .catch((err) => { close(); showToast(err.message, { type: 'error' }); });
          return false;
        } },
      ],
    });
  }

  document.addEventListener('click', (e) => {
    if (e.target.closest('#hcp-add, #hcp-add-empty')) { openEditor(null); return; }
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
