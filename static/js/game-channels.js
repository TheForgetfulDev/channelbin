/* A game's channels (dev/changelog/1806, mockup 68): the channels carrying a game in the order a
   recording starts on them and moves along them, each with its health and latest check, and Check
   channels to check them now. Two surfaces, one renderer:
     - Channel it would use (channelNow) on a league page's game rows and the IPTV Output page's
       sports rows opens the list in a dialog, its answer in the list's Details (GET .../channel-now,
       the answer since dev/changelog/1639, beside GET .../channels).
     - The recording page's Channels for this game card (#gc-card), that recording's own order.
   The words about the list fold under Details, closed when it opens, a short line each, so the
   rows come first (gcAbout, dev/changelog/2091, mockup 104).
   While a check of the game holds the tester the open list asks again every few seconds; nothing
   else redraws it.
   The league's recording and IPTV output quality (app/game_quality.py, dev/changelog/1807, mockup
   69): a line in Details naming what each lands on, and a badge on a channel one of them, or its
   channel group's own format setting, passes over (gcPassed). */

const GC_POLL_MS = 2500;
const GC_TOP = 12;

// The test running on a listed channel now, or undefined: of its own row, or of another account's
// copy of it that is no row of the list (dev/changelog/2439).
function gcTestOf(data, c) {
  const tests = (data.running && data.running.tests) || [];
  return tests.find((t) => t.channel_id === c.id)
    || tests.find((t) => t.stream === c.stream && !data.channels.some((o) => o.id === t.channel_id));
}

function gcCheckCell(c, now) {
  const T = statusVocab('TEST_STATUS');
  if (now) {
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
    : `Health score ${score}/100, from its health checks, recordings and IPTV output plays.`;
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
    const sub = [c.category, c.group ? `of the merged channel ${c.group.name}` : ''].filter(Boolean).join(' · ');
    const preview = typeof previewButton === 'function' ? previewButton({ channelId: c.id, name: c.name }) : '';
    const now = !!gcTestOf(data, c);
    const allMarks = (marks[c.id] || '') + gcPassed(c);
    return `<tr class="${c.out ? 'gc-out' : ''}${now ? ' gc-now' : ''}">
      <td class="gc-n">${i + 1}</td>
      <td class="gc-ch"><a class="name-link" href="${escHtml(c.url)}">${escHtml(c.name)}</a> ${c.account ? accountPill(c.account) : ''}${sub ? `<span class="s">${escHtml(sub)}</span>` : ''}${c.out ? `<span class="s">${escHtml(c.out)}</span>` : ''}${c.why ? `<span class="s">${escHtml(c.why)}</span>` : ''}${allMarks ? `<span class="gc-marks">${allMarks}</span>` : ''}</td>
      <td class="gc-health">${gcHealth(c.health)}</td>
      <td class="gc-check">${gcCheckCell(c, now)}</td>
      <td class="gc-act">${preview}</td></tr>`;
  }).join('');
  const more = data.channels.length > GC_TOP
    ? `<div class="gc-more"><button class="btn btn-sm" data-gc="more">${expanded ? `Show the first ${GC_TOP}` : `Show all ${data.channels.length} channels`}</button></div>` : '';
  return `<table class="tbl gc-tbl"><thead><tr><th>#</th><th>Channel</th><th>Health</th><th>Latest check</th><th></th></tr></thead><tbody>${body}</tbody></table>${more}`;
}

// The game's check page (dev/changelog/1888): where a running check is followed and stopped, and
// where its results are.
function gcCheckLink(data, label) {
  return data.check_url ? ` <a href="${escHtml(data.check_url)}">${escHtml(label)} ${icon('forward')}</a>` : '';
}

// A running check's progress: the one line kept above the list, since it is news.
function gcStatus(data) {
  if (!data.running) return '';
  // Every account tests at once (dev/changelog/2426), so there can be more than one.
  const on = data.channels.map((c) => [c, gcTestOf(data, c)]).filter(([, t]) => t)
    .map(([c, t]) => `${escHtml(c.name)}${t.account ? ` (${escHtml(t.account)})` : ''}`);
  const most = data.running.total || data.max_checks;
  return `<p class="gc-progress">Checking ${Math.min(data.running.done + 1, most)} of up to ${most}${on.length ? `: ${joinLabels(on)}` : ''}.${gcCheckLink(data, 'Open the check')}</p>`;
}

// A quality side in words: its format and the choice behind it, or the choice alone.
function gcQualityWords(side) {
  return side.format ? `${side.format} (${side.label})` : side.label;
}

// The words about the list, folded under Details and closed when it opens (dev/changelog/2091):
// a label and a short line each. The long ones live where they already are, the check's write-up
// on its page and why a channel is passed over in its badge's tooltip. `a` is /channel-now's
// answer, null on the recording page's card. Each [label, html].
function gcAboutRows(data, a) {
  const rows = [];
  const name = (side) => `<a class="name-link" href="${escHtml(side.channel.url)}">${escHtml(side.channel.name)}</a> ${accountPill(side.channel.account)}${side.group ? ` of the merged channel <a class="name-link" href="${escHtml(side.group.url)}">${escHtml(side.group.name)}</a>` : ''}`;
  const note = (text) => (text ? `<span class="sp-why">${escHtml(text)}</span>` : '');
  if (a) {
    const { record, play } = a;
    if (record.channel) rows.push(['Recording', `Starts on ${name(record)}.${note(record.note)}`]);
    else if (record.why) rows.push(['Recording', escHtml(record.why)]);
    if (play.channel) {
      const same = record.channel && play.channel.id === record.channel.id;
      rows.push(['IPTV output', `${same ? 'Plays the same channel.' : `Plays ${name(play)}.`}${note(same ? play.note : (play.differs || play.note))}`]);
    } else if (play.why || play.note) rows.push(['IPTV output', escHtml(play.why || play.note)]);
    if (a.footnote) rows.push(['Merged channel', escHtml(a.footnote)]);
  }
  const q = data.quality;
  if (q && q.record && q.output) {
    const words = q.record.words === q.output.words
      ? `${gcQualityWords(q.record)} for both.`
      : `Recording ${gcQualityWords(q.record)}. IPTV output ${gcQualityWords(q.output)}.`;
    rows.push(['Quality', `${escHtml(words)}${note(q.settings)}`]);
  }
  if (data.last) {
    const by = data.last.manual ? 'by hand' : (data.last.auto ? 'by the automatic health check' : 'on its own');
    rows.push(['Last check', `${escHtml(`${fmtAgo(new Date(data.last.at))}, ${by}.`)}${gcCheckLink(data, 'See the results')}`]);
  } else rows.push(['Last check', escHtml(`Not checked for this ${data.one} yet.`)]);
  if (data.plan) {
    const counts = q && q.record && q.record.format ? ` It counts only channels in ${q.record.format}.` : '';
    rows.push(['Checks', `${escHtml(data.plan)}${data.how ? note(`A check you run goes ${data.how}.${counts}`) : ''}`]);
  }
  const n = a && a.networks;
  if (n) {
    const lines = [n.nat.length ? joinLabels(n.nat) : 'Local networks only', ...n.local];
    rows.push(['ESPN', `<span class="tip-plain" data-tip="${escHtml(n.tip)}">${lines.map(escHtml).join('<br>')}</span>${note("ESPN's word on where it airs. Your guide's listings pick the channel.")}`]);
  }
  if (data.note) rows.push(['Note', escHtml(data.note)]);
  return rows;
}

function gcAbout(data, a) {
  const rows = gcAboutRows(data, a);
  return `<details class="ev-extra gc-about"><summary>Details</summary><dl class="ev-extra-rows">${rows.map(([k, v]) => `<dt>${escHtml(k)}</dt><dd>${v}</dd>`).join('')}</dl></details>`;
}

// The list's body: a running check's progress, Details (closed), then the rows. With no channel to
// list, the sentence saying so is the whole answer and stays open.
function gcBody(data, a, marks, expanded) {
  if (!data.channels.length) {
    return `<p class="sp-intro">No channel in your guide carries this ${escHtml(data.one)} live right now, so there is nothing to list or check.</p>${gcAbout(data, a)}`;
  }
  return `${gcStatus(data)}${gcAbout(data, a)}${gcTable(data, marks, expanded)}`;
}

function gcMarks(a) {
  const m = {};
  const add = (id, html) => { if (id != null) m[id] = (m[id] || '') + html; };
  if (a && a.record.channel) add(a.record.channel.id, `<span class="badge b-sched tip-plain" data-tip="If the ${escHtml(a.one || 'game')} started now, a recording would start on this channel.">A recording would start here</span>`);
  if (a && a.play.channel) add(a.play.channel.id, `<span class="badge b-auto tip-plain" data-tip="If the ${escHtml(a.one || 'game')} started now, its sports channel on your IPTV output would play this channel.">Its sports channel would play this</span>`);
  // Apart from the recording's channel, the play's row says why in words (dev/changelog/2186).
  if (a && a.play.channel && a.play.differs) add(a.play.channel.id, `<span class="sp-why">${escHtml(a.play.differs)}</span>`);
  return m;
}

// One open list: where it draws, how it asks again, and Check now (the recording's card). `opts.recording` is the
// recording page's card; otherwise the dialog with the answer above the rows.
function gcList(eventId, region, opts = {}) {
  const st = { data: null, answer: null, expanded: false, aboutOpen: false, timer: null, closed: false };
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
    // Details stays as the person left it: the list redraws every few seconds while a check runs.
    const was = region.querySelector('.gc-about');
    if (was) st.aboutOpen = was.open;
    region.innerHTML = gcBody(st.data, opts.recording ? null : st.answer, marks, st.expanded);
    const about = region.querySelector('.gc-about');
    if (about && st.aboutOpen) about.open = true;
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

/* A game's health check you set up (dev/changelog/1835, mockup 71): a health check profile, and
   how far it goes - check X channels, until X work at the league's recording quality, or until X
   work on at least Y accounts, at most N checks. Opened from Run a health check on a league
   page's game rows and Sports, and from the foot of the game's channel list. The
   numbers are checked again by the server (game_check.plan_from()); nothing here caps them. On
   start the game's check page opens and follows the check (dev/changelog/1888). Rule names are the server's
   game_check.RULE_*. */
const GK_CHECKS = 'checks';
const GK_WORKING = 'working';
const GK_ACCOUNTS = 'accounts';
// The dialog's own shortcut for "check a number of channels" set to every one it can check: sent
// to the server as GK_CHECKS with that number, so it is never a rule of its own
// (dev/changelog/1898). Offered only where the dialog knows that number (`opts.all`).
const GK_ALL = 'all';

// Seconds a run of `n` checks takes at least, walked as the server walks it
// (channel_tester._GameQueue, dev/changelog/2426): every account has a check running at once,
// each on the next channel in order that is on it, and rests `waitSec` after its own check.
// `order` is, for each channel in the order tried, the ids of the accounts that can check it:
// the first of them free takes it (dev/changelog/2439). `atOnce` is the most checks running
// together: no limit for a run that checks a number of channels, and the working channels still
// looked for otherwise (so with every check failing, that many at a time).
// Each check counts its watch time only; connecting adds to it, hence "at least".
function gkRunSeconds(order, n, durSec, waitSec, atOnce = Infinity) {
  const pending = order.slice();
  const free = new Map();   // account -> when it may start its next check
  let running = [];         // when each check running ends
  let t = 0;                // when the last check started
  let last = 0;
  for (let done = 0; done < n && pending.length; done++) {
    running = running.filter((end) => end > t).sort((x, y) => x - y);
    const slot = running.length >= atOnce ? running.shift() : t;
    let best = 0;
    let bestAt = Infinity;
    let acct = null;
    for (let i = 0; i < pending.length && bestAt > slot; i++) {
      for (const a of pending[i]) {
        const at = Math.max(slot, free.get(a) || 0);
        if (at < bestAt) { best = i; bestAt = at; acct = a; }
      }
    }
    pending.splice(best, 1);
    t = bestAt;
    running.push(t + durSec);
    free.set(acct, t + durSec + waitSec);
    last = Math.max(last, t + durSec);
  }
  return last;
}

// The most checks a run on `rule` has running together, for gkRunSeconds(): see there.
function gkAtOnce(rule, count, accounts) {
  if (rule === GK_CHECKS || rule === GK_ALL) return Infinity;
  if (rule === GK_WORKING) return count;
  if (rule === GK_ACCOUNTS) return Math.max(count, accounts);
  throw new Error(`a rule gkAtOnce() does not name: ${rule}`);
}

/* The "How far it goes" rows, one builder for the two dialogs that set a plan: a game's health
   check (openGameCheck) and a league's own plan for its automatic check (openCheckPlan,
   dev/changelog/1840). `d` is the plan they open on ({rule, count, accounts, max_checks});
   `opts.quality` says what "working at the league's quality" counts, and `opts.all`, when given,
   adds an "All N" button beside Channels to check and the GK_ALL choice; it is read again on every
   read() and show(), so a caller may change it while the dialog is open. read() takes the rows'
   values, problem() says why they cannot be used ('' when they can; the server asks the same,
   game_check.plan_from()), show() fits the rows to the rule, payload() is what the server takes,
   and byCount() says a rule counts checks rather than working channels. `opts.every` makes GK_ALL a
   stored "every channel" choice with no count, for a league's automatic health check (mockup 80):
   no All N button, and read() gives it a null count that problem() accepts. */
function gkPlanFields(d, opts = {}) {
  const num = (id, value, label) => `<input type="number" id="${id}" min="1" step="1" inputmode="numeric" value="${value}" aria-label="${escHtml(label)}">`;
  const RULE_LABEL = {
    [GK_CHECKS]: 'It has checked a number of channels',
    [GK_ALL]: 'It has checked all eligible channels',
    [GK_WORKING]: "Enough work at the league's quality",
    [GK_ACCOUNTS]: 'Enough work, across accounts',
  };
  // What the chosen rule does, in a sentence under it. Every rule is named.
  const ruleMeta = (rule) => {
    if (rule === GK_CHECKS) return 'Checks that many channels, whatever they find.';
    if (rule === GK_ALL && opts.every) return escHtml(opts.everyWords || 'Checks every channel that can be checked, whatever they find.');
    if (rule === GK_ALL) return escHtml(`Checks all ${counted(opts.all, 'channel')} that can be checked, whatever they find.`);
    if (rule === GK_WORKING) return escHtml(opts.quality || '');
    if (rule === GK_ACCOUNTS) return 'Counts the working channels once they are on enough different accounts, so one account going down does not take them all.';
    throw new Error(`a rule the dialog does not name: ${rule}`);
  };
  const rules = opts.all === undefined && !opts.every ? [GK_CHECKS, GK_WORKING, GK_ACCOUNTS] : [GK_CHECKS, GK_ALL, GK_WORKING, GK_ACCOUNTS];
  const byCount = (rule) => rule === GK_CHECKS || rule === GK_ALL;
  const allBtn = opts.all === undefined || opts.every ? ''
    : `<button type="button" class="btn btn-sm" data-gk="all"${opts.all ? '' : ' disabled'}>All ${opts.all}</button>`;
  const html =
    // `wide`: the rules' names do not fit the default 220px control.
    fieldRow({ label: 'Stop when', meta: `<span id="gk-rule-meta">${ruleMeta(d.rule)}</span>`, wide: true,
      control: `<select id="gk-rule">${rules.map((r) =>
        `<option value="${r}"${r === d.rule ? ' selected' : ''}>${escHtml(RULE_LABEL[r])}</option>`).join('')}</select>` }) +
    fieldRow({ id: 'checks', sub: true, label: 'Channels to check',
      control: `<div class="gk-pair">${num('gk-checks', d.rule === GK_CHECKS ? d.count : Math.max(d.max_checks, d.count), 'Channels to check')}${allBtn}</div>` }) +
    fieldRow({ id: 'count', sub: true, label: 'Working channels to find', control: num('gk-count', d.count, 'Working channels to find') }) +
    fieldRow({ id: 'accounts', sub: true, label: 'On at least this many accounts', control: num('gk-accounts', d.accounts, 'On at least this many accounts') }) +
    fieldRow({ id: 'max', sub: true, label: 'At most this many checks', meta: 'It stops here even when it has not found enough.',
      control: num('gk-max', d.max_checks, 'At most this many checks') });
  const whole = (v) => (/^\d+$/.test(String(v).trim()) && Number(v) >= 1 ? Number(v) : null);
  const read = ($) => {
    const rule = $('#gk-rule').value;
    if (rule === GK_ALL && opts.every) return { rule, count: null, accounts: whole($('#gk-accounts').value), max: whole($('#gk-max').value) };
    const count = rule === GK_ALL ? (opts.all || null) : whole($(rule === GK_CHECKS ? '#gk-checks' : '#gk-count').value);
    return { rule, count, accounts: whole($('#gk-accounts').value), max: whole($('#gk-max').value) };
  };
  const problem = (st) => {
    if (st.rule === GK_ALL && opts.every) return '';
    if (st.count === null) return 'The number of channels must be a whole number of 1 or more.';
    if (byCount(st.rule)) return '';
    if (st.max === null) return 'The most checks it makes must be a whole number of 1 or more.';
    if (st.max < st.count) return `Finding ${counted(st.count, 'working channel')} takes at least ${counted(st.count, 'check')}.`;
    if (st.rule === GK_ACCOUNTS) {
      if (st.accounts === null) return 'The number of accounts must be a whole number of 1 or more.';
      if (st.accounts > st.count) return `${counted(st.count, 'working channel')} cannot be on ${counted(st.accounts, 'different account')}.`;
    }
    return '';
  };
  const show = ($, st) => {
    const row = (id, on) => { $(`[data-frow="${id}"]`).style.display = on ? '' : 'none'; };
    row('checks', st.rule === GK_CHECKS);
    row('count', !byCount(st.rule));
    row('accounts', st.rule === GK_ACCOUNTS);
    row('max', !byCount(st.rule));
    $('#gk-rule-meta').innerHTML = ruleMeta(st.rule);
    const allBtn = $('[data-gk="all"]');
    if (allBtn) {
      allBtn.textContent = `All ${opts.all}`;
      allBtn.disabled = !opts.all;
    }
  };
  const payload = (st) => {
    const out = { rule: byCount(st.rule) ? GK_CHECKS : st.rule, count: st.count };
    if (!byCount(st.rule)) out.max_checks = st.max;
    if (st.rule === GK_ACCOUNTS) out.accounts = st.accounts;
    return out;
  };
  return { html, read, problem, show, payload, byCount };
}

async function openGameCheck(eventId) {
  let setup;
  try {
    setup = await jsonFetch(`/api/sports/events/${eventId}/check`);
  } catch (err) {
    showToast(err.message, { type: 'warning' });
    return;
  }
  const reach = setup.reach;
  const d = setup.defaults;
  const one = setup.one;
  // `all` follows Skip channels already checked: what is left to check (dev/changelog/1947).
  const planOpts = { quality: setup.quality, all: reach.channels };
  const plan = gkPlanFields(d, planOpts);
  const st = { rule: d.rule, count: d.count, accounts: d.accounts, max: d.max_checks,
    profile: d.profile_id === null || d.profile_id === undefined ? '' : String(d.profile_id),
    skip: null };
  const profileOf = () => setup.profiles.find((p) => String(p.id === null ? '' : p.id) === st.profile) || setup.profiles[0];
  // Skip channels already checked (dev/changelog/1947): only with a number of channels, since
  // under Enough work a channel checked lately is the one most worth counting. It starts on the
  // chosen profile's answer, and what it says when the check starts wins. `checkedAgo` is
  // each channel's seconds since its latest finished check, in reach.order's order, null for never.
  const checkedAgo = reach.checked_ago || [];
  st.skip = profileOf().skip_checked ?? null;
  const skipOn = () => st.skip !== null && plan.byCount(st.rule);
  const isSkipped = (i) => skipOn() && checkSkips(st.skip, checkedAgo[i]);
  const leftOrder = () => reach.order.filter((_a, i) => !isSkipped(i));
  const skipMeta = () => {
    if (!skipOn() || Number.isNaN(st.skip)) {
      return 'Leaves out each channel whose latest check, passed or failed, ended within the hours you set, or each one ever checked, so the checks go to the rest. It starts on what the health check profile says.';
    }
    const n = reach.order.length - leftOrder().length;
    if (!n) return `None of the ${counted(reach.channels, 'channel')} was ${checkSkipWas(st.skip)}, so none is skipped.`;
    return `${n} of the ${counted(reach.channels, 'channel')} ${n === 1 ? 'was' : 'were'} ${checkSkipWas(st.skip)} and ${n === 1 ? 'is' : 'are'} skipped.`;
  };
  const body = document.createElement('div');
  const left = reach.left_out
    ? ` ${counted(reach.left_out, 'other')} ${reach.left_out === 1 ? 'is' : 'are'} left out: switched off for health checks, or on an account that is blocked or switched off.`
    : '';
  const profiles = setup.profiles.map((p) => {
    const v = p.id === null ? '' : String(p.id);
    return `<option value="${v}"${v === st.profile ? ' selected' : ''}>${escHtml(p.name)}</option>`;
  }).join('');
  body.innerHTML =
    `<div class="notice notice-info">Checks the channels carrying this ${escHtml(one)} from the ones a recording would start on down its order, on several accounts at once: each account checks one channel at a time and rests between its checks. Every check counts toward the channel's health score, whether it works or not, except a check of an event or team channel before the ${escHtml(one)} starts: those channels usually show nothing of it until then, so that check is kept on their history and not counted.</div>` +
    (reach.why
      ? `<div class="notice notice-warn">${escHtml(reach.why)}</div>`
      : `<p class="sp-intro">${escHtml(`${counted(reach.channels, 'channel')} ${reach.at_start ? 'that carried' : 'carrying'} it can be checked, on ${counted(reach.accounts, 'account')}.${left}`)}</p>${reach.note ? `<p class="sp-why">${escHtml(reach.note)}</p>` : ''}`) +
    (setup.opens_on ? `<p class="sp-why">${escHtml(setup.opens_on)}</p>` : '') +
    '<fieldset class="gd-fset"><div class="gd-fset-head">How far it goes</div>' + plan.html +
    fieldRow({ id: 'skip', label: 'Skip channels already checked', meta: `<span id="gk-skip-meta">${escHtml(skipMeta())}</span>`,
      control: checkSkipHtml('gk-skip', st.skip, setup.skip_hours) }) +
    '</fieldset>' +
    '<fieldset class="gd-fset"><div class="gd-fset-head">Health check</div>' +
    fieldRow({ label: 'Profile',
      meta: 'How long each channel is watched and how hard a check tries to connect. Unset options fall back to the numbers in Settings. ' +
        `Profiles are made under <a href="${escHtml(setup.profiles_url)}" target="_blank" rel="noopener">Health Check Profiles</a>.`,
      control: `<select id="gk-profile">${profiles}</select>` }) +
    fieldRow({ full: true, label: 'What this will do', meta: '<div id="gk-readout"></div>' }) +
    '</fieldset>';

  const $ = (sel) => body.querySelector(sel);
  checkSkipWire(body, 'gk-skip');
  const read = () => {
    st.skip = checkSkipRead(body, 'gk-skip');
    // Before the plan's rows, whose All count it sets; the rule it needs is read first.
    st.rule = $('#gk-rule').value;
    planOpts.all = leftOrder().length;
    Object.assign(st, plan.read($));
    st.profile = $('#gk-profile').value;
  };
  // Why Start cannot be pressed, or ''.
  const problem = () => {
    if (reach.why) return reach.why;
    if (skipOn()) {
      const why = checkSkipProblem(st.skip);
      if (why) return why;
      if (!planOpts.all) return `Every channel was ${checkSkipWas(st.skip)}, so none is left to check.`;
    }
    return plan.problem(st);
  };
  const closing = () => {
    const p = profileOf();
    const most = plan.byCount(st.rule) ? st.count : st.max;
    const order = leftOrder();
    if (!most || !order.length) return '';
    const n = Math.min(most, order.length);
    const secs = gkRunSeconds(order, n, p.settings.test_duration_seconds, p.settings.wait_between_channels_seconds,
      gkAtOnce(st.rule, st.count, st.accounts));
    const upTo = plan.byCount(st.rule) ? '' : 'up to ';
    // The accounts of what is left: a skip can leave a single account's channels.
    const accounts = new Set(order.flat()).size;
    // Never more at once than the checks it makes.
    const spread = accounts > 1 && n === 1 ? '' : accounts > 1
      ? (plan.byCount(st.rule)
        ? ` It checks on ${n < accounts ? n : `your ${accounts}`} accounts at once.`
        : ` It checks on as many of your ${accounts} accounts at once as it still needs working channels.`)
      : ` All of them are on one account, so each check waits ${p.settings.wait_between_channels_seconds}s after the last.`;
    const short = st.rule === GK_ACCOUNTS && st.accounts > reach.accounts
      ? ` Only ${counted(reach.accounts, 'account')} can be reached, so it cannot find working channels on ${st.accounts}.` : '';
    // ccDurationPhrase (check-modal.js) is the group check's wording; this counts watching and
    // pauses only, and connecting adds to every check.
    return `It makes ${upTo}${counted(n, 'check')}: <strong>${escHtml(ccDurationPhrase(secs))}</strong> of watching and pauses, more with connecting.${escHtml(spread)}` +
      (most > order.length ? ` ${escHtml(`Only ${counted(order.length, 'channel')} can be checked, so it stops there.`)}` : '') +
      escHtml(short);
  };
  let startBtn = null;
  let note = null;
  const paint = () => {
    read();
    plan.show($, st);
    $('[data-frow="skip"]').style.display = plan.byCount(st.rule) ? '' : 'none';
    $('#gk-skip-meta').textContent = skipMeta();
    $('#gk-readout').innerHTML = ccProfileReadout(profileOf(), closing());
    const why = problem();
    if (startBtn) startBtn.disabled = !!why;
    if (note) note.textContent = why || (setup.busy ? 'The tester is busy with something else right now; Start check offers to wait in line.' : '');
  };
  $('#gk-profile').addEventListener('change', () => {
    st.profile = $('#gk-profile').value;
    checkSkipSet(body, 'gk-skip', profileOf().skip_checked ?? null);
  });
  body.addEventListener('input', paint);
  body.addEventListener('change', paint);
  body.addEventListener('click', (e) => {
    if (e.target.closest('[data-gk="all"]')) {
      $('#gk-checks').value = planOpts.all;
      paint();
    }
  });

  const start = async (close) => {
    read();
    const why = problem();
    if (why) { showToast(why, { type: 'warning' }); return; }
    const payload = { ...plan.payload(st), profile_id: st.profile === '' ? null : Number(st.profile) };
    if (skipOn()) payload.skip_checked_hours = st.skip;
    // Held while the request is out, so a second press cannot start a second run.
    startBtn.disabled = true;
    const url = `/api/sports/events/${eventId}/check`;
    // The check is followed, and stopped, on the game's check page (dev/changelog/1888); a check
    // waiting in line shows there too, with its Cancel (dev/changelog/1900).
    const follow = (msg) => {
      close();
      showToastAfterLoad(msg);
      window.location.href = `/sports/events/${eventId}/check`; // nav-ok: a check just started or waits, its page follows it
    };
    try {
      await jsonFetch(url, { method: 'POST', body: JSON.stringify(payload) });
    } catch (err) {
      paint();
      if (offerCheckWait(err, () => jsonFetch(url, { method: 'POST', body: JSON.stringify({ ...payload, wait: true }) }),
        (res) => follow(res.waiting ? res.message : 'Checking the channels now. The page shows each one as it goes.'))) return;
      showToast(err.message, { type: 'warning' });
      return;
    }
    follow('Checking the channels now. The page shows each one as it goes.');
  };
  const overlay = buildModal({
    title: `Health check: ${setup.game}`,
    body,
    footNote: ' ',
    footer: [
      { label: 'Cancel', class: 'btn', onClick: (close) => close() },
      { label: 'Start check', class: 'btn btn-primary', onClick: (close) => { start(close); return false; } },
    ],
  });
  startBtn = overlay.querySelector('.modal-foot .btn-primary');
  note = overlay.querySelector('.modal-foot-note');
  paint();
}

/* How far a league's own automatic check goes (dev/changelog/1840): the league page's Game time
   settings card, How far the check goes, Change. GET `url` says the default and the league's own
   plan, and `settings_url` opens Settings on the game check's rows. Save sends the whole plan in
   one PUT to the card's game-times address (`saveUrl`), or null to use the default again, since a
   field-by-field save would refuse the numbers on the way to a valid plan. `saved` runs after a
   save, to redraw the card. */
async function openCheckPlan(url, saveUrl, saved) {
  let s;
  try {
    s = await jsonFetch(url);
  } catch (err) {
    showToast(err.message, { type: 'warning' });
    return;
  }
  const own = s.own !== null;
  const plan = gkPlanFields(own ? s.own : s.default, { quality: s.quality });
  const body = document.createElement('div');
  body.innerHTML =
    `<div class="notice notice-info">${escHtml(s.intro)}</div>` +
    `<label class="fp-radio"><input type="radio" name="gk-use" value="default"${own ? '' : ' checked'}> Use the default` +
    `<span class="text-muted">${escHtml(s.default_words)}</span></label>` +
    `<label class="fp-radio"><input type="radio" name="gk-use" value="own"${own ? ' checked' : ''}> Its own, for ${escHtml(s.league)} only` +
    `<span class="text-muted">${escHtml(s.own_words)}</span></label>` +
    `<fieldset class="gd-fset" id="gk-own"><div class="gd-fset-head">How far it goes</div>${plan.html}</fieldset>` +
    `<p class="sp-why">The default is set in <a href="${escHtml(s.settings_url)}" target="_blank" rel="noopener">Settings, under Health checks</a>, where checks before a ${escHtml(s.one)} can be turned off for every league.</p>`;
  const $ = (sel) => body.querySelector(sel);
  const useOwn = () => $('input[name="gk-use"]:checked').value === 'own';
  let saveBtn = null;
  let note = null;
  let st = plan.read($);
  const paint = () => {
    st = plan.read($);
    plan.show($, st);
    $('#gk-own').style.display = useOwn() ? '' : 'none';
    const why = useOwn() ? plan.problem(st) : '';
    if (saveBtn) saveBtn.disabled = !!why;
    if (note) note.textContent = why;
  };
  body.addEventListener('input', paint);
  body.addEventListener('change', paint);
  const save = async (close) => {
    paint();
    const why = useOwn() ? plan.problem(st) : '';
    if (why) { showToast(why, { type: 'warning' }); return; }
    saveBtn.disabled = true;
    try {
      await jsonFetch(saveUrl, { method: 'PUT', body: JSON.stringify({ check_plan: useOwn() ? plan.payload(st) : null }) });
    } catch (err) {
      showToast(err.message, { type: 'error' });
      paint();
      return;
    }
    close();
    showToast('Saved.', { type: 'success' });
    if (saved) saved();
  };
  const overlay = buildModal({
    title: `How far the check goes: ${s.league}`,
    body,
    footNote: ' ',
    footer: [
      { label: 'Cancel', class: 'btn', onClick: (close) => close() },
      { label: 'Save', class: 'btn btn-primary', onClick: (close) => { save(close); return false; } },
    ],
  });
  saveBtn = overlay.querySelector('.modal-foot .btn-primary');
  note = overlay.querySelector('.modal-foot-note');
  paint();
}

/* Run a health check on a league page's game rows and the Sports page's event rows: the
   button carries data-event, or data-why when the game cannot be checked yet. */
function gameCheck(el, e) {
  e?.preventDefault?.();
  if (el.dataset.why) { showToast(el.dataset.why, { type: 'warning' }); return; }
  openGameCheck(el.dataset.event);
}

/* Make a channel collection on a league page's game rows, the Sports page's event rows, a game's
   health check page and the foot of a game's channel list (dev/changelog/1839, 2266, mockup 73):
   the channels carrying the game, added by hand to a new collection or to one there already. It
   starts on the game's name, and a new one's delete date starts when the game ends. Running its
   health check right away is a second request, asked once the channels are in. Needs
   group-modal.js for the list of channels (cgPickedHtml). */
async function openMakeCollection(eventId) {
  let o;
  let have;
  try {
    [o, have] = await Promise.all([
      jsonFetch(`/api/sports/events/${eventId}/collection`),
      jsonFetch('/api/channel-collections').then((d) => d.collections),
    ]);
  } catch (err) {
    showToast(err.message || 'The channels carrying it could not be read.', { type: 'warning' });
    return;
  }
  const one = escHtml(o.one);
  const n = o.channels.length;
  const when = (iso) => { const d = new Date(iso); return `${fmtDateTz(d, { weekday: 'short', month: 'short', day: 'numeric' })} at ${fmtTimeTz(d)}`; };
  const toggle = (id) => `<label class="switch"><input type="checkbox" id="${id}"><span class="knob"></span></label>`;
  const body = document.createElement('div');
  body.innerHTML = '<div id="mc-error" class="notice notice-bad" role="alert" style="display:none"></div>'
    + `<p class="cg-lead">${escHtml(o.why)}</p>`
    + '<fieldset class="gd-fset"><div class="gd-fset-head">The channel collection</div>'
    + (have.length ? fieldRow({
      label: '<label for="mc-pick">Channel collection</label>', wide: true,
      meta: 'Make a new one from these channels, or add them to one you already have.',
      control: `<select id="mc-pick"><option value="">Make a new one</option>${have.map((c) =>
        `<option value="${c.id}">Add to "${escHtml(c.name)}" (${counted(c.channels, 'channel')})</option>`).join('')}</select>`,
    }) : '')
    + fieldRow({
      id: 'mc-name', label: '<label for="mc-name">Name</label>', wide: true,
      meta: 'How it shows up in your channel collections, in alerts and in notifications.',
      control: `<input type="text" id="mc-name" maxlength="255" value="${escHtml(o.name)}">`,
    })
    + fieldRow({
      id: 'mc-del', label: `Delete it and its health check after the ${one}`,
      meta: 'Its channels stay in ChannelBin. You can change or clear the date later on its page.',
      control: toggle('mc-del'),
    })
    + fieldRow({
      id: 'mc-del-at', sub: true, hide: true, label: '<label for="mc-del-at">Delete it at</label>', wide: true,
      meta: (o.end ? `When the ${one} ends, going by the listings carrying it now. It does not move if the ${one}'s time changes.`
        : `Nothing says when the ${one} ends yet, so pick a time.`) + '<span class="form-hint" id="mc-del-note"></span>',
      control: '<input type="datetime-local" id="mc-del-at">',
    })
    + fieldRow({
      label: 'Run its health check now', id: 'mc-run',
      meta: '<span id="mc-run-meta"></span>', control: toggle('mc-run'),
    })
    + fieldRow({
      full: true, label: `Channels to add (${n})`,
      meta: `<p class="cg-picked-why">Every channel carrying it live, healthiest first. One with no health score yet sits where it would rank.</p>${cgPickedHtml(o.channels, () => null, false)}`,
    })
    + '</fieldset><div id="mc-notice"></div>';
  const $ = (sel) => body.querySelector(sel);
  const target = () => have.find((c) => $('#mc-pick') && String(c.id) === $('#mc-pick').value) || null;
  const at = wallTimeField($('#mc-del-at'), { note: $('#mc-del-note') });
  if (o.end) at.set(new Date(`${o.end}Z`));
  const showErr = (msg) => { $('#mc-error').textContent = msg; $('#mc-error').style.display = msg ? '' : 'none'; };
  let go = null;
  const paint = () => {
    const to = target();
    const row = (id, on) => { body.querySelector(`[data-frow="${id}"]`).style.display = on ? '' : 'none'; };
    row('mc-name', !to);
    row('mc-del', !to);
    row('mc-del-at', !to && $('#mc-del').checked);
    $('#mc-run-meta').textContent = to
      ? 'Checks every channel in it once, now. Its schedule stays as it is.'
      : 'Checks every channel in it once, now. After that it checks them every night in the maintenance window, which you can change on its page.';
    $('#mc-notice').innerHTML = to && to.delete_at
      ? `<div class="notice notice-warn">"${escHtml(to.name)}" is set to be deleted ${escHtml(when(to.delete_at))}, with its health check. Change or clear the date on its page.</div>` : '';
    if (go) go.textContent = to ? 'Add channels' : 'Make it';
  };
  body.addEventListener('change', paint);

  // Resolves to a sentence about the check, whatever came of asking for it: the channels are in.
  const runNow = (jobId) => jsonFetch(`/api/channel-tests/on-demand/${jobId}/start`, {
    method: 'POST', body: JSON.stringify({ wait: true, keep_schedule: true }),
  }).then((res) => (res.waiting ? res.message : 'Its health check is running now.'))
    .catch((err) => `Its health check did not start: ${err.message}`);

  const save = async (close) => {
    const to = target();
    const name = $('#mc-name').value.trim();
    const body2 = { channel_ids: o.channels.map((c) => c.channel_id), event_id: o.event_id };
    if (!to) {
      if (!name) { showErr('Give the channel collection a name.'); return; }
      body2.name = name;
      if ($('#mc-del').checked) {
        const due = at.instant();
        if (!due) { showErr(`Pick when to delete it, or turn off Delete it and its health check after the ${o.one}.`); return; }
        if (due.getTime() <= Date.now()) { showErr('That time has already passed. Pick a later one.'); return; }
        body2.delete_at = due.toISOString();
      }
    }
    const run = $('#mc-run').checked;
    showErr('');
    go.disabled = true;
    try {
      const res = await jsonFetch(to ? `/api/channel-collections/${to.id}/channels` : '/api/channel-collections',
        { method: 'POST', body: JSON.stringify(body2) });
      const did = to ? res : (res.added || {});
      const url = to ? to.url : res.url;
      const said = [to ? `${counted(did.added || 0, 'channel')} added to` : 'Made'];
      const rest = [];
      if (to && did.already) rest.push(`${counted(did.already, 'channel')} ${did.already === 1 ? 'was' : 'were'} in it already.`);
      if (did.skipped) rest.push(`${counted(did.skipped, 'channel')} could not be added yet. Try again after the next account sync.`);
      if (body2.delete_at) rest.push(`It will be deleted ${when(body2.delete_at)}.`);
      if (run) rest.push(await runNow(to ? to.job_id : res.job_id));
      close();
      showToast(`${said[0]} <a href="${escHtml(url)}">${escHtml(res.name)}</a>${to ? '' : ` with ${counted(did.added || 0, 'channel')}`}. ${escHtml(rest.join(' '))}`,
        { html: true, durationMs: 12000 });
    } catch (err) {
      showErr(err.message || 'That did not work.');
      go.disabled = false;
    }
  };
  const overlay = buildModal({
    title: 'Make a channel collection', body,
    footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Make it', class: 'btn btn-primary', onClick: (close) => { save(close); return false; } },
    ],
  });
  go = overlay.querySelector('.modal-foot .btn-primary');
  paint();
}

function makeCollection(el, e) {
  e?.preventDefault?.();
  if (el.dataset.why) { showToast(el.dataset.why, { type: 'warning' }); return; }
  openMakeCollection(el.dataset.event);
}

/* Channel it would use: the game's channel list in a dialog. */
function channelNow(el, e) {
  const d = el.dataset;
  if (d.why) { showToast(d.why, { type: 'warning' }); return; }
  e?.preventDefault?.();
  openGameChannels(d.event);
}

async function openGameChannels(eventId) {
  const region = document.createElement('div');
  region.className = 'sp-dialog-body';
  region.innerHTML = '<p class="sp-intro">Loading the channels carrying it...</p>';
  let list = null;
  let checkBtn = null;
  const overlay = buildModal({
    title: 'Channel it would use',
    panelClass: 'gc-dialog',
    body: region,
    footer: [
      { label: 'Close', class: 'btn' },
      { label: 'Make a channel collection...', class: 'btn', onClick: (close) => { close(); openMakeCollection(eventId); return false; } },
      // The setup takes the dialog's place, and the list comes back once the check starts.
      { label: 'Run a health check...', class: 'btn btn-primary', onClick: (close) => { close(); openGameCheck(eventId); return false; } },
    ],
    onClose: () => list && list.close(),
  });
  checkBtn = overlay.querySelector('.modal-foot .btn-primary');
  const collBtn = overlay.querySelectorAll('.modal-foot .btn')[1];
  list = gcList(eventId, region, {
    onState: (running, broken = false) => {
      // Nothing carrying it live is nothing to put in a collection: the copies carrying it, which the walk
      // listed here can differ from (dev/changelog/1839), read only as yes or no.
      collBtn.disabled = broken || !list.st.data.carrying;
      checkBtn.disabled = running || broken || !list.st.data.channels.length;
      checkBtn.textContent = running ? 'Checking...' : 'Run a health check...';
    },
  });
  const [answer] = await Promise.all([
    jsonFetch(`/api/sports/events/${eventId}/channel-now`).catch(() => null),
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
      applyTile();
    },
  });
  // The page's big number for a scheduled game counts the same list (design/standard.md 4.6).
  // This script is its one writer; the page's 15s swap puts the server's placeholder back and
  // calls this to write the count again.
  function applyTile() {
    const n = document.getElementById('gc-tile-n');
    if (n && list && list.st.data) n.textContent = list.st.data.channels.length.toLocaleString();
  }
  window.__applyGameTile = applyTile;
  btn.addEventListener('click', () => list.check());
  list.load();
})();

/* A game's Record and Manage recording (mockup 54, dev/changelog/1539), shared by the league page's
   game rows and a game's health check page (dev/changelog/1888). Record asks the server what to
   record: it works the pick out from the game alone, the way an auto-record rule for the league
   would, and the shared record dialog (guide.js::openModal) opens on it with one notice saying
   which listing and why. A greyed Record keeps its click to say why. Manage recording's entries are
   the Recordings list's, with its confirm words. `done` runs after a change (the page's own swap
   from the server, or a reload); the record dialog's save calls window.onScheduleSaved. */
async function gameRecord(btn, done) {
  if (btn.dataset.why) { showToast(btn.dataset.why, { type: 'warning' }); return; }
  if (btn.dataset.busy) return;
  btn.dataset.busy = '1';
  try {
    const pick = await jsonFetch(`/api/sports/events/${btn.dataset.event}/record`);
    const notice = { ...pick.notice, searchUrl: pick.search_url || '' };
    if (pick.kind === 'event') {
      openModal(pick.program, pick.channel, { notice, sportsEventId: pick.sports_event_id });
      return;
    }
    const group = pick.group_id ? `?group=${pick.group_id}` : '';
    const ctx = await jsonFetch(`/api/channels/airings/${pick.epg_id}/record-context${group}`);
    // pick.times: where the league's answer to which time a game goes by puts the listing
    // (sports_view.listing_times()); the profile's padding goes on top, as for any listing.
    openModal(ctx.program, ctx.channel, { notice, sportsEventId: pick.sports_event_id, times: pick.times });
  } catch (err) {
    // A 409 is the page being out of date: a recording made elsewhere, or nothing left.
    showToast(err.message, { type: 'error' });
    if (err.status === 409 && done) done();
  } finally {
    delete btn.dataset.busy;
  }
}

function gameEditRecording(btn) {
  const d = JSON.parse(btn.dataset.edit);
  const name = btn.dataset.recName;
  openModal({
    has_recording: true, recording_id: Number(btn.dataset.rec), recording_status: statusVocab('REC_STATUS').SCHEDULED,
    recording_start_time: d.start_iso, recording_stop_time: d.stop_iso, recording_profile_id: d.profile_id,
    recording_move_when_full: d.move_when_full,
    suggested_name: name, title: name, stream_url: d.url, channel_id: d.channel_id, group_id: d.group_id,
    id: null, description: null,
  }, null);
}

async function gameCancelRecording(btn, done) {
  const ok = await confirmModal({
    title: 'Cancel scheduled recording',
    message: `"${btn.dataset.recName}" will be removed.`,
    consequence: btn.dataset.consequence || '',
    confirmLabel: 'Cancel recording',
    danger: true,
  });
  if (!ok) return;
  jsonFetch(`/recordings/${btn.dataset.rec}/cancel-json`, {
    method: 'POST',
    body: JSON.stringify({ expect: statusVocab('REC_STATUS').SCHEDULED }),
  })
    .catch((err) => showToast(err.message, { type: 'error' }))
    .finally(() => { if (done) done(); });
}

async function gameStopRecording(btn, done) {
  const ok = await confirmModal({
    title: 'Stop recording',
    message: `Capture of "${btn.dataset.recName}" will end now and its segments will be joined into the final file.`,
    consequence: "It can't be resumed.",
    confirmLabel: 'Stop recording',
    danger: true,
  });
  if (!ok) return;
  jsonFetch(`/recordings/${btn.dataset.rec}/stop-json`, { method: 'POST' })
    .catch((err) => showToast(err.message, { type: 'error' }))
    .finally(() => { if (done) done(); });
}
