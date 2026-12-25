/* The TV Guide's two tabs, the grid and its own Health check (mockup 105, dev/changelog/2118).
   The check pane is server-rendered (templates/_guide_check.html) and swapped in whole after
   every action and, while a run is on, every 15 seconds: this file's one updater of it. Its
   actions are the check's own routes (routes/channel_tests.py), the ones its full
   page calls. */
(() => {
  const strip = document.getElementById('guide-tabs');
  if (!strip) return;
  const byId = (id) => document.getElementById(id);
  const pane = () => byId('guide-check-pane');
  const check = () => readBootJson('guide-check-boot', null);
  const jobApi = (tail) => `/api/channel-tests/on-demand/${check().job_id}/${tail}`;
  const post = (url, body) => jsonFetch(url, { method: 'POST', body: JSON.stringify(body || {}) });
  const fail = (err) => showToast((err && err.message) || 'That did not work.', { type: 'error' });

  function showTab(id) {
    const onCheck = id === 'check';
    byId('guide-toolbar').hidden = onCheck;
    byId('guide-card').hidden = onCheck;
    if (pane()) pane().hidden = !onCheck;
    if (onCheck) { refresh(); return; }
    // A grid first drawn on the Health check tab had no width: guide.js draws it again now.
    document.dispatchEvent(new CustomEvent('guide:shown'));
    if (typeof measureToolbarHeight === 'function') measureToolbarHeight();
  }
  initTabs(strip, { param: 'tab', onSelect: (id) => showTab(id) });

  // The pane again from the server, and the tab's Paused word from the same answer.
  let timer = null;
  async function refresh() {
    let doc;
    try {
      doc = await swapFromServer(['#guide-check-pane']);
    } catch (err) {
      // One read that failed must not end the watch: the pane would say "running" with its
      // last counts for good. The next tick asks again.
      watch();
      return;
    }
    // The server drew the pane for the address it was asked; which tab shows is this page's.
    if (pane()) pane().hidden = !byId('guide-card').hidden;
    const tab = strip.querySelector('.tab[data-tab="check"]');
    const mine = byId('guide-check-paused');
    const fresh = doc.getElementById('guide-check-paused');
    if (mine && !fresh) mine.remove();
    if (!mine && fresh && tab) tab.appendChild(document.importNode(fresh, true));
    watch();
  }
  function watch() {
    clearTimeout(timer);
    const p = pane();
    if (p && !p.hidden && p.dataset.state === 'running') timer = setTimeout(refresh, 15000);
  }

  function start() {
    const c = check();
    const send = (body) => post(jobApi('start'), body);
    const run = (body) => send(body).then(() => { showToast('The health check has started.'); return refresh(); })
      .catch((err) => {
        // Another check holds the tester: offer to wait in line (dev/changelog/1900).
        if (offerCheckWait(err, () => send({ ...(body || {}), wait: true }),
          (res) => { if (res.waiting) showToast(res.message); refresh(); })) return;
        fail(err);
      });
    // Running a one-time check early would use up its schedule: the person says which.
    if (c.state !== 'scheduled_once') { run({}); return; }
    runCheckNowPrompt({ name: c.name, nextRun: (c.schedule || {}).next_run_et, onRun: (keep) => run({ keep_schedule: keep }) });
  }

  const ACTIONS = {
    start,
    resume: () => post(jobApi('resume')).then(refresh).catch(fail),
    stop: () => post(jobApi('stop')).then(() => { showToast('Stopping after the channel being tested.'); return refresh(); }).catch(fail),
    'force-cancel': () => confirmModal({
      title: 'Force cancel check',
      message: 'This check is marked as running, but nothing is running it. Marking it stopped lets you test again; a recurring schedule keeps going.',
      confirmLabel: 'Force cancel',
    }).then((ok) => (ok ? post(jobApi('force-cancel')).then(refresh).catch(fail) : null)),
    'resume-schedule': () => post(jobApi('resume-schedule')).then(() => { showToast('Its schedule is on again.'); return refresh(); }).catch(fail),
    schedule: () => openCheckSchedule({ check: check(), templateId: 'gc-schedule-fields', prefix: 'gcsched', onSaved: refresh, onError: fail }),
  };
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-gc-act]');
    if (!btn || !pane() || !pane().contains(btn)) return;
    const act = ACTIONS[btn.dataset.gcAct];
    if (act) act();
    else showToast(`No handler for "${btn.dataset.gcAct}" - that is a bug.`, { type: 'error' });
  });
  watch();
})();
