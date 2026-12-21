/* The similarity scan's Scan now and its poll (dev/changelog/1325), on the EPG Manager page
   (templates/epg_manager.html) and the Maintenance page's EPG scan card.

   Every [data-act="epg-scan"] button starts a scan; while one runs the latest scan is polled,
   and when it ends an `epg-scan-finished` event goes to the document, which the EPG Manager's
   own script (epg-manager-page.js) answers by reloading its Similar schedules. A page that
   carries #epg-scan-card (Maintenance) has the latest scan drawn into it, and one that
   carries #em-main with data-running="1" starts polling at load. */
(() => {
  const POLL_MS = 3000;
  const STATUS = statusVocab('EPG_SCAN');
  let timer = null;

  const buttons = () => [...document.querySelectorAll('[data-act="epg-scan"]')];
  const setBusy = (busy) => buttons().forEach((b) => {
    b.disabled = busy;
    b.textContent = busy ? 'Scanning...' : 'Scan now';
  });

  // The Maintenance card (mockup 106, dev/changelog/2141): the latest scan's state on its badge,
  // when and how long, then what it found. Every status named.
  const card = () => document.getElementById('epg-scan-card');
  const renderCard = (scan) => {
    const el = card();
    if (!el) return;
    const n = (v) => (v === null || v === undefined ? '--' : Number(v).toLocaleString());
    let pill;
    if (!scan) pill = ['b-neutral', 'Never run'];
    else if (scan.status === STATUS.RUNNING) pill = ['b-running', 'Scanning'];
    else if (scan.status === STATUS.FAILED) pill = ['b-fail', 'Failed'];
    else if (scan.status === STATUS.SUCCESS) pill = ['b-done', 'Done'];
    else pill = ['b-warn', scan.status];
    const when = !scan ? 'Not run yet'
      : scan.status === STATUS.RUNNING ? `Started ${escHtml(scan.started_at)}`
        : escHtml(scan.finished_at || scan.started_at);
    const took = scan && scan.status !== STATUS.RUNNING && scan.elapsed_ms !== null && scan.elapsed_ms !== undefined
      ? `, in ${fmtDur(scan.elapsed_ms / 1000)}` : '';
    const found = scan && scan.status === STATUS.SUCCESS
      ? `<p class="mt-line">${n(scan.schedules)} schedules, ${n(scan.clusters)} carried by two or more ids, ${n(scan.links)} related pairs.</p>`
      : '';
    const err = scan && scan.error ? `<p class="mt-line row-note bad">Error: ${escHtml(scan.error)}</p>` : '';
    el.innerHTML = `<div class="mt-scan"><span class="badge ${pill[0]}">${escHtml(pill[1])}</span>
      <span>${when}${took}</span></div>${found}${err}`;
  };

  const finished = () => {
    setBusy(false);
    document.dispatchEvent(new CustomEvent('epg-scan-finished'));
  };

  const poll = async () => {
    let data;
    try {
      data = await jsonFetch('/api/epg-manager/scan');
    } catch (e) {
      return;   // a missed poll is retried on the next tick
    }
    renderCard(data.scan);
    const running = !!data.scan && data.scan.status === STATUS.RUNNING;
    setBusy(running);
    // Found running by a page that did not start it: keep asking until it ends.
    if (running) watch();
    if (!running) {
      clearInterval(timer);
      timer = null;
      finished();
    }
  };

  const watch = () => {
    if (timer === null) timer = setInterval(poll, POLL_MS);
  };

  document.addEventListener('click', async (ev) => {
    const btn = ev.target.closest('[data-act="epg-scan"]');
    if (!btn) return;
    setBusy(true);
    try {
      await jsonFetch('/api/epg-manager/scan', { method: 'POST', body: '{}' });
      showToast('Scan started. About a minute on a full guide.', { type: 'info' });
      document.dispatchEvent(new CustomEvent('epg-scan-started'));
      watch();
    } catch (e) {
      showToast(e.message, { type: 'error' });
      setBusy(false);
    }
  });

  document.addEventListener('DOMContentLoaded', () => {
    const main = document.getElementById('em-main');
    if (main && main.dataset.running === '1') watch();
    if (card()) poll();
  });
})();
