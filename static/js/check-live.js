/* The card of a running health check and its activity log (templates/channels/_check_live.html),
   for every page that shows one: a merged channel's, a game's health check page and a channel
   collection's. Loaded before the page's own script, which asks /api/channel-tests/status and
   hands each answer to checkLive.draw(status, isMine); this file is the sole updater of both
   cards. The page keeps the card's Stop button (data-act="stop") and the click on a screenshot
   ([data-shot]), which it may have elsewhere too. */
window.checkLive = (() => {
  const byId = (id) => document.getElementById(id);
  const LOG_COLORS = { INFO: 'var(--text-muted)', SUCCESS: 'var(--ok)', WARN: 'var(--warn)', ERROR: 'var(--bad)' };
  let status = {};
  let mine = false;
  let lastLogSeq = 0;             // highest server log `seq` already rendered
  let runStarted = null;          // the run the cards are about

  // The tester's tests in flight, one per account (channel_tester.get_status()'s `tests`).
  // A check on one account shows the first.
  const firstTest = (s) => ((s && s.tests) || [])[0] || null;

  // `isMine`: whether the run is the page's own check. When it is not, both cards are hidden.
  function draw(s, isMine) {
    status = s;
    mine = isMine;
    if (!byId('gd-hero')) return;
    if (isMine && runStarted !== s.run_started_at) {
      // A second run on a page that stayed open starts with a log of its own.
      if (runStarted !== null) clearLog();
      runStarted = s.run_started_at;
    }
    drawCard(s, isMine);
    if (isMine) updateLog(s.logs || []);
  }

  function drawCard(s, isMine) {
    const hero = byId('gd-hero');
    const log = byId('gd-log-card');
    hero.style.display = isMine ? '' : 'none';
    log.style.display = isMine ? '' : 'none';
    if (!isMine) return;
    hero.classList.toggle('is-many', !!s.live);
    log.classList.toggle('is-many', !!s.live);
    byId('gd-hs-progress').textContent = `${s.completed_channels}/${s.total_channels}`;
    // A magnitude, not a countdown: the server re-estimates about once per channel, so
    // this holds steady between samples while Run elapsed keeps moving. The tilde is what
    // says it is an estimate. Em dash while the run has not measured a channel yet.
    byId('gd-hs-eta').textContent = s.eta_seconds != null ? `~${fmtDur(s.eta_seconds, false)}` : '—';
    byId('gd-hero-bar').style.width = (s.total_channels > 0 ? Math.round(s.completed_channels / s.total_channels * 100) : 0) + '%';
    if (s.live) {
      byId('gd-hero-phase').textContent = s.live.heading;
      drawAccountLines(s.live.lines);
      drawLogAccounts(s.live.lines);
      return;
    }
    const t = firstTest(s);
    const waiting = (s.current_phase || 'testing') === 'waiting';
    byId('gd-hero-phase').textContent = waiting ? 'Between channels - waiting' : 'Testing channel';
    // A test is listed only while it runs. In the moments between one ending and the run
    // moving on (its result being settled, the next test taking its connection) the card
    // keeps the channel it last showed, never a heading with no channel under it.
    if (waiting) {
      byId('gd-hero-name').textContent = s.next_channel_name ? `Up next: ${s.next_channel_name}` : '';
      byId('gd-hero-url').textContent = '';
      byId('gd-hs-drops').textContent = 0;
      byId('gd-hs-data').textContent = fmtBytes(0);
    } else if (t) {
      byId('gd-hero-name').textContent = t.channel_name || '';
      byId('gd-hero-url').textContent = t.channel_url || '';
      byId('gd-hs-drops').textContent = t.drop_count ?? 0;
      byId('gd-hs-data').textContent = fmtBytes(t.live_bytes || 0);
    }
    byId('gd-hs-elapsed-stat').style.display = waiting ? 'none' : '';
    const wrap = byId('gd-hero-shot-wrap');
    const img = byId('gd-hero-shot');
    if (!waiting && t && t.screenshot_url) {
      if (img.src !== location.origin + t.screenshot_url) img.src = t.screenshot_url;
      wrap.style.display = '';
    } else if (waiting || t) {
      wrap.style.display = 'none';
    }
  }

  /* ---- A check on several accounts (app/tester_view.py, dev/changelog/2436) ---- */
  // A line per account. A line keeps its place and its node for the whole run, and a cell is
  // written only when it changed, so nothing moves and text you highlighted stays.
  const accountDot = (color) => `<span class="color-dot" style="background:${escHtml(color || 'var(--text-faint)')}"></span>`;
  const setHtml = (el, html) => { if (el.__drawn !== html) { el.innerHTML = html; el.__drawn = html; } };
  const setLine = (el, html, tip) => { setHtml(el, html); if (el.title !== tip) el.title = tip; };
  const sinceUtc = (iso) => (Date.now() - new Date(`${iso}Z`).getTime()) / 1000;

  function drawAccountLines(lines) {
    const body = byId('gd-accs');
    const ids = lines.map(l => String(l.account_id));
    if ([...body.children].map(tr => tr.dataset.account).join() !== ids.join()) {
      body.innerHTML = lines.map(l => `<tr data-account="${l.account_id}">` +
        `<td class="gd-la-acct"><div class="gd-la-who">${accountDot(l.color)}<b title="${escHtml(l.name)}">${escHtml(l.name)}</b></div></td>` +
        '<td class="gd-la-what"><div class="gd-la-one gd-la-title"></div><div class="gd-la-one gd-la-sub"></div></td><td class="gd-la-time num" data-l="Test"></td><td class="gd-la-data num" data-l="Data"></td>' +
        '<td class="gd-la-drops num" data-l="Drops"></td><td class="gd-la-shot"></td></tr>').join('');
    }
    lines.forEach((l, i) => {
      const row = body.children[i];
      const cell = (k) => row.querySelector(`.gd-la-${k}`);
      const testing = l.kind === 'testing';
      row.classList.toggle('is-still', !testing);
      const title = checkLineTitle(l);
      const sub = l.result ? `<span class="${l.result_cls}">${escHtml(l.result)}</span>: ${escHtml(l.sub)}` : escHtml(l.sub);
      // Two nodes: a countdown writes its title each second and leaves the line under it alone.
      setLine(cell('title'), escHtml(title), title);
      setLine(cell('sub'), sub, l.sub || '');
      setHtml(cell('time'), testing && l.started_at ? fmtDur(sinceUtc(l.started_at)) : '');
      setHtml(cell('data'), testing ? fmtBytes(l.live_bytes || 0) : '');
      setHtml(cell('drops'), testing ? String(l.drop_count || 0) : '');
      // The dashed box keeps the picture's place until there is one.
      setHtml(cell('shot'), l.screenshot_url
        ? `<button type="button" class="gd-la-pic" data-shot="${escHtml(l.screenshot_url)}" aria-label="Open the screenshot from ${escHtml(l.name)}"><img src="${escHtml(l.screenshot_url)}" alt=""></button>`
        : (testing || l.rest_ends_at ? '<span class="gd-la-pic is-none"></span>' : ''));
    });
  }

  // The log's list of accounts, and each account's color on its lines: a line written while
  // the check was on one account gets its dot when a second one joins.
  let logAccount = '';
  let logColors = new Map();
  function drawLogAccounts(lines) {
    const sig = JSON.stringify(lines.map(l => [l.account_id, l.name, l.color]));
    const pick = byId('gd-log-pick');
    if (pick.dataset.sig === sig) return;
    pick.dataset.sig = sig;
    logColors = new Map(lines.map(l => [String(l.account_id), l.color]));
    pick.innerHTML = '<option value="">All accounts</option>' +
      lines.map(l => `<option value="${l.account_id}">${escHtml(l.name)}</option>`).join('');
    if (!logColors.has(logAccount)) logAccount = '';
    pick.value = logAccount;
    byId('gd-test-log').querySelectorAll('[data-account]').forEach(paintLogDot);
    showLogLines();
  }
  function paintLogDot(row) {
    const dot = row.querySelector('.color-dot');
    if (dot) dot.style.background = logColors.get(row.dataset.account) || 'var(--text-faint)';
  }
  const logRows = () => [...byId('gd-test-log').children].filter(r => !r.classList.contains('gd-log-empty') && !r.hidden);
  function showLogLines() {
    [...byId('gd-test-log').children].forEach(r => { r.hidden = !!logAccount && r.dataset.account !== logAccount; });
    countLogLines();
  }
  function countLogLines() {
    byId('gd-log-count').textContent = counted(logRows().length, 'entry', 'entries');
  }

  // Append-only: rebuilding the node on every poll destroyed any text the user had
  // highlighted. Entries are matched by the server's monotonic `seq`, not by position,
  // because the server buffer evicts from the front past 500 entries.
  function updateLog(logs) {
    const el = byId('gd-test-log');
    if (!el || !logs || !logs.length) return;
    const fresh = logs.filter(e => (e.seq || 0) > lastLogSeq);
    if (fresh.length) {
      const placeholder = el.querySelector('.gd-log-empty');
      if (placeholder) placeholder.remove();
      const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
      fresh.forEach(e => {
        const row = document.createElement('div');
        row.dataset.account = e.account_id == null ? '' : e.account_id;
        row.hidden = !!logAccount && row.dataset.account !== logAccount;
        const t = fmtTimeTz(utcIsoToDate(e.ts), { seconds: true });
        const ts = document.createElement('span');
        ts.style.color = 'var(--text-muted)';
        ts.textContent = `[${t}]`;
        const msg = document.createElement('span');
        msg.style.color = LOG_COLORS[e.level] || 'var(--text-muted)';
        msg.textContent = e.msg;
        row.appendChild(ts);
        row.appendChild(document.createTextNode(' '));
        // Whose line it is, shown (and copied) only with several accounts.
        const who = document.createElement('span');
        who.className = 'gd-log-acct';
        if (e.account) {
          const dot = document.createElement('span');
          dot.className = 'color-dot';
          who.appendChild(dot);
        }
        who.appendChild(document.createTextNode(`${e.account || 'The run'} `));
        row.appendChild(who);
        paintLogDot(row);
        row.appendChild(msg);
        el.appendChild(row);
        lastLogSeq = Math.max(lastLogSeq, e.seq || 0);
      });
      // Hold the view still and defer trimming while the user has something highlighted.
      if (!hasSelectionIn(el)) {
        if (nearBottom) el.scrollTop = el.scrollHeight;
        while (el.childElementCount > 2000) el.removeChild(el.firstElementChild);
      }
    }
    countLogLines();
  }

  function clearLog() {
    lastLogSeq = 0;
    const none = document.createElement('span');
    none.className = 'gd-log-empty text-muted';
    none.textContent = 'No activity yet.';
    byId('gd-test-log').replaceChildren(none);
    countLogLines();
  }

  setInterval(() => {
    if (!mine) return;
    const now = Date.now();
    if (status.live) drawAccountLines(status.live.lines);
    const t = firstTest(status);
    if (status.current_phase === 'testing' && t && t.started_at) {
      byId('gd-hs-elapsed').textContent = fmtDur((now - new Date(t.started_at + 'Z').getTime()) / 1000);
    }
    if (status.run_started_at) {
      byId('gd-hs-run-elapsed').textContent = fmtDur((now - new Date(status.run_started_at + 'Z').getTime()) / 1000);
    }
  }, 1000);

  const logPick = byId('gd-log-pick');
  if (logPick) {
    logPick.addEventListener('change', () => {
      logAccount = logPick.value;
      showLogLines();
      const el = byId('gd-test-log');
      el.scrollTop = el.scrollHeight;
    });
  }

  const logCopy = byId('gd-log-copy');
  if (logCopy) {
    logCopy.addEventListener('click', async () => {
      const rows = logRows();
      const many = byId('gd-log-card').classList.contains('is-many');
      const words = (r) => [...r.childNodes].filter(n => many || n.className !== 'gd-log-acct').map(n => n.textContent).join('');
      if (!rows.length) { showToast('Nothing to copy.', { type: 'error' }); return; }
      try {
        await copyText(rows.map(words).join('\n'));
        showToast(`Copied ${counted(rows.length, 'log line')}.`);
      } catch (err) {
        showToast(err.message, { type: 'error' });
      }
    });
  }

  return { draw };
})();
