/* A game's channels (dev/changelog/1806, mockup 68): the channels carrying a game in the order a
   recording starts on them and moves along them, each with its health and latest check, and Check
   channels to check them now. Two surfaces, one renderer:
     - Channel it would use (channelNow) on a league page's game rows and the IPTV Output page's
       sports rows opens the list in a dialog, its answer at the top (GET .../channel-now, the
       answer since dev/changelog/1639, beside GET .../channels).
     - The recording page's Channels for this game card (#gc-card), that recording's own order.
   While a check of the game holds the tester the open list asks again every few seconds; nothing
   else redraws it.
   The league's recording and IPTV output quality (app/game_quality.py, dev/changelog/1807, mockup
   69): a line naming what each lands on (gcQuality), and a badge on a channel one of them, or its
   channel group's own format setting, passes over (gcPassed). */

const GC_POLL_MS = 2500;
const GC_TOP = 12;

function gcCheckCell(c, running) {
  const T = statusVocab('TEST_STATUS');
  if (running && running.channel_id === c.id) {
    return '<span class="badge b-running"><span class="pulse"></span>Checking now</span>';
  }
  const t = c.latest;
  if (!t) return '<span class="sp-none">Never checked</span>';
  const when = t.at ? fmtAgo(new Date(t.at)) : '';
  if (t.status === T.COMPLETED && t.error) {
    // testStatusLabel()'s WARN: it played, with a problem worth naming.
    return `Worked ${escHtml(when)}, with a problem<span class="s">${escHtml(t.error)}</span>`;
  }
  if (t.status === T.COMPLETED) {
    const h = Number(String(t.resolution || '').split('x')[1]);
    const fmt = t.resolution ? `${h >= 2000 ? '4K' : h ? `${h}p` : t.resolution}${t.fps ? `, ${Math.round(t.fps * 100) / 100} fps` : ''}` : '';
    return `Worked ${escHtml(when)}${fmt ? `<span class="s">${escHtml(fmt)}</span>` : ''}`;
  }
  if (t.status === T.FAILED) {
    return `<span class="text-warning">Failed ${escHtml(when)}</span>${t.error ? `<span class="s">${escHtml(t.error)}</span>` : ''}`;
  }
  if (t.status === T.CANCELLED) {
    return `Cut off ${escHtml(when)}<span class="s">A recording took the connection, so it says nothing about the channel.</span>`;
  }
  console.warn('game-channels: a test status this list does not name', t.status);
  return `<span class="s">${escHtml(t.status)}</span>`;
}

function gcHealth(score) {
  const tip = score == null
    ? 'Never tested: no health check has scored this channel, so the order cannot rank it on health.'
    : `Health score ${score}/100, from its health checks and recordings.`;
  return `<span class="h-mini ${healthBandCss(score)} tip-plain" data-tip="${escHtml(tip)}">${escHtml(score == null ? 'Never tested' : `${healthBandName(score)} · ${score}`)}</span>`;
}

// A channel's `passed` ({record, output}: each the sentence saying why that side passes it over)
// as one badge naming the side, its tooltip the reasons.
function gcPassed(c) {
  const p = c.passed || {};
  if (!p.record && !p.output) return '';
  const tip = [p.record, p.output && p.output !== p.record ? p.output : ''].filter(Boolean).join(' ');
  const label = p.record && p.output ? 'Passed over: another format'
    : p.record ? 'Recording passes over: another format' : 'IPTV output passes over: another format';
  return `<span class="badge hb-none tip-plain" data-tip="${escHtml(tip)}">${escHtml(label)}</span>`;
}

// The list's table. `marks` maps a channel id to the badges it carries; `expanded` shows every row.
function gcTable(data, marks, expanded) {
  const rows = expanded ? data.channels : data.channels.slice(0, GC_TOP);
  const body = rows.map((c, i) => {
    const sub = [c.category, c.group ? `of the group ${c.group.name}` : ''].filter(Boolean).join(' · ');
    const preview = typeof previewButton === 'function' ? previewButton({ channelId: c.id, name: c.name }) : '';
    const now = data.running && data.running.channel_id === c.id;
    const allMarks = (marks[c.id] || '') + gcPassed(c);
    return `<tr class="${c.out ? 'gc-out' : ''}${now ? ' gc-now' : ''}">
      <td class="gc-n">${i + 1}</td>
      <td class="gc-ch"><a class="name-link" href="${escHtml(c.url)}">${escHtml(c.name)}</a> ${c.account ? accountPill(c.account) : ''}${sub ? `<span class="s">${escHtml(sub)}</span>` : ''}${c.out ? `<span class="s">${escHtml(c.out)}</span>` : ''}${allMarks ? `<span class="gc-marks">${allMarks}</span>` : ''}</td>
      <td class="gc-health">${gcHealth(c.health)}</td>
      <td class="gc-check">${gcCheckCell(c, data.running)}</td>
      <td class="gc-act">${preview}</td></tr>`;
  }).join('');
  const more = data.channels.length > GC_TOP
    ? `<div class="gc-more"><button class="btn btn-sm" data-gc="more">${expanded ? `Show the first ${GC_TOP}` : `Show all ${data.channels.length} channels`}</button></div>` : '';
  return `<table class="tbl gc-tbl"><thead><tr><th>#</th><th>Channel</th><th>Health</th><th>Latest check</th><th></th></tr></thead><tbody>${body}</tbody></table>${more}`;
}

function gcStatus(data) {
  if (data.running) {
    const at = data.channels.find((c) => c.id === data.running.channel_id);
    return `<p class="gc-progress">Checking ${Math.min(data.running.done + 1, data.max_checks)} of up to ${data.max_checks}${at ? `: ${escHtml(at.name)}${at.account ? ` (${escHtml(at.account.name)})` : ''}` : ''}</p>`;
  }
  if (data.last) {
    return `<p class="sp-intro">${escHtml(`${data.last.manual ? 'Checked' : 'Checked on its own'} ${fmtAgo(new Date(data.last.at))}.`)} ${escHtml(data.last.summary)}</p>`;
  }
  return `<p class="sp-intro">These channels have not been checked for this ${escHtml(data.one)}.</p>`;
}

// The quality each side is taken at: one line when both say the same, then where it is chosen.
function gcQuality(data) {
  const q = data.quality;
  if (!q || !q.record || !q.output) return '';
  const line = (label, side) => `<p class="sp-intro">${escHtml(label)} ${escHtml(side.words)}</p>`;
  const lines = q.record.words === q.output.words
    ? line('Recording and IPTV output quality:', q.record)
    : line('Recording quality:', q.record) + line('IPTV output quality:', q.output);
  return `${lines}${q.settings ? `<p class="sp-why">${escHtml(q.settings)}</p>` : ''}`;
}

function gcBody(data, answer, marks, expanded) {
  if (!data.channels.length) {
    return `<p class="sp-intro">No channel in your guide carries this ${escHtml(data.one)} live right now, so there is nothing to list or check.</p>${answer || ''}`;
  }
  return `${answer || ''}${gcQuality(data)}${gcStatus(data)}<p class="gc-plan">${escHtml(data.plan)}</p>${gcTable(data, marks, expanded)}`;
}

// The answer to "which channel would it use", from /channel-now, as the dialog's first lines.
function gcAnswer(a) {
  if (!a) return '';
  const name = (side) => `<a class="name-link" href="${escHtml(side.channel.url)}">${escHtml(side.channel.name)}</a> ${accountPill(side.channel.account)}${side.group ? ` <span class="sp-why">of the group <a class="name-link" href="${escHtml(side.group.url)}">${escHtml(side.group.name)}</a></span>` : ''}`;
  const { record, play } = a;
  const parts = [];
  if (record.channel) parts.push(`If this ${escHtml(a.one)} started now, a recording would start on ${name(record)}.`);
  else if (record.why) parts.push(escHtml(record.why));
  if (play.channel) {
    parts.push(record.channel && play.channel.id === record.channel.id
      ? 'Its sports channel on your IPTV output would play the same channel.'
      : `Its sports channel on your IPTV output would play ${name(play)}.`);
  } else if (play.why || play.note) parts.push(escHtml(play.why || play.note));
  if (record.channel && record.note) parts.push(escHtml(record.note));
  if (play.channel && play.note) parts.push(escHtml(play.note));
  if (a.footnote) parts.push(`<span class="sp-why">${escHtml(a.footnote)}</span>`);
  return parts.length ? `<p class="sp-intro">${parts.join(' ')}</p>` : '';
}

function gcMarks(a) {
  const m = {};
  const add = (id, html) => { if (id != null) m[id] = (m[id] || '') + html; };
  if (a && a.record.channel) add(a.record.channel.id, '<span class="badge b-sched tip-plain" data-tip="If the game started now, a recording would start on this channel.">A recording would start here</span>');
  if (a && a.play.channel) add(a.play.channel.id, '<span class="badge b-auto tip-plain" data-tip="If the game started now, its sports channel on your IPTV output would play this channel.">Its sports channel would play this</span>');
  return m;
}

// One open list: where it draws, how it asks again, and Check channels. `opts.recording` is the
// recording page's card; otherwise the dialog with the answer above the rows.
function gcList(eventId, region, opts = {}) {
  const st = { data: null, answer: null, expanded: false, timer: null, closed: false };
  const q = opts.recording ? `?recording=${opts.recording}` : '';
  const draw = () => {
    if (!st.data) return;
    const marks = opts.recording ? {} : gcMarks(st.answer);
    if (opts.recording) {
      st.data.channels.forEach((c, i) => {
        if (c.own) marks[c.id] = `<span class="badge b-sched">${opts.live ? 'Recording from' : 'Starts here'}</span>`;
        else if (i === 0 && !st.data.channels.some((x) => x.own)) marks[c.id] = '<span class="badge b-sched">Starts here</span>';
      });
    }
    region.innerHTML = gcBody(st.data, opts.recording ? '' : gcAnswer(st.answer), marks, st.expanded);
    if (opts.onState) opts.onState(!!st.data.running);
  };
  const load = async () => {
    try {
      st.data = await jsonFetch(`/api/sports/events/${eventId}/channels${q}`);
    } catch (err) {
      region.innerHTML = `<p class="sp-intro text-warning">${escHtml(err.message)}</p>`;
      if (opts.onState) opts.onState(false, true);
      return;
    }
    if (st.closed) return;
    draw();
    clearTimeout(st.timer);
    if (st.data.running) st.timer = setTimeout(load, GC_POLL_MS);
  };
  region.addEventListener('click', (e) => {
    if (e.target.closest('[data-gc="more"]')) { st.expanded = !st.expanded; draw(); }
  });
  return {
    st,
    load,
    redraw: draw,
    setAnswer(a) { st.answer = a; },
    async check() {
      try {
        await jsonFetch(`/api/sports/events/${eventId}/check`, {
          method: 'POST', body: JSON.stringify(opts.recording ? { recording_id: Number(opts.recording) } : {}),
        });
      } catch (err) {
        showToast(err.message, { type: 'warning' });
        return;
      }
      showToast('Checking the channels now. The list shows each one as it goes.');
      setTimeout(load, 500);
    },
    close() { st.closed = true; clearTimeout(st.timer); },
  };
}

/* Channel it would use: the game's channel list in a dialog. */
async function channelNow(el, e) {
  const d = el.dataset;
  if (d.why) { showToast(d.why, { type: 'warning' }); return; }
  e?.preventDefault?.();
  const region = document.createElement('div');
  region.className = 'sp-dialog-body';
  region.innerHTML = '<p class="sp-intro">Loading the channels carrying this game...</p>';
  let list = null;
  let checkBtn = null;
  const overlay = buildModal({
    title: 'Channel it would use',
    panelClass: 'sp-dialog gc-dialog',
    body: region,
    footer: [
      { label: 'Close', class: 'btn' },
      { label: 'Check channels', class: 'btn btn-primary', onClick: () => { list.check(); return false; } },
    ],
    onClose: () => list && list.close(),
  });
  checkBtn = overlay.querySelector('.modal-foot .btn-primary');
  list = gcList(d.event, region, {
    onState: (running, broken = false) => {
      checkBtn.disabled = running || broken || !list.st.data.channels.length;
      checkBtn.textContent = running ? 'Checking...' : 'Check channels';
    },
  });
  const [answer] = await Promise.all([
    jsonFetch(`/api/sports/events/${d.event}/channel-now`).catch(() => null),
    list.load(),
  ]);
  list.setAnswer(answer);
  if (list.st.data) {
    overlay.querySelector('.modal-head h2').textContent = `${list.st.data.game}: channel it would use`;
    list.redraw();
  }
}

/* The recording page's Channels for this game card. */
(() => {
  const card = document.getElementById('gc-card');
  if (!card) return;
  const btn = card.querySelector('[data-gc="check"]');
  const live = !!document.querySelector(`#status-badge[data-status="${statusVocab('REC_STATUS').IN_PROGRESS}"]`);
  const list = gcList(card.dataset.event, document.getElementById('gc-card-body'), {
    recording: card.dataset.recording,
    live,
    onState: (running) => {
      btn.disabled = running;
      btn.textContent = running ? 'Checking...' : 'Check now';
    },
  });
  btn.addEventListener('click', () => list.check());
  list.load();
})();
