/* A league's automatic health checks, and each team's own (app/game_auto_check.py, mockup 80):
   the dialog behind the league page's Automatic health checks card. Reads what it acts on from
   GET <card's data-ac-url>?events=<the games on the page> when it opens, saves one PUT of the whole
   answer, and hands the redraw back to the page (sports.js swaps it from the server). The plan rows
   are gkPlanFields() (game-channels.js) with its stored "every channel" choice; the profile readout
   and the time phrase are check-modal.js's. */

const AC_OFF = 'off';
const acIsOn = (a) => a !== null && a !== undefined && a !== AC_OFF;
const acWhole = (v) => (Number.isInteger(v) && v >= 1 ? v : null);

// How many checks an answer asks of a game, over `avail` streams it can check.
function acTarget(a, avail) {
  if (a.rule === GK_ALL) return avail;
  if (a.rule === GK_CHECKS) return Math.min(a.count, avail);
  if (a.rule === GK_WORKING || a.rule === GK_ACCOUNTS) return Math.min(a.max_checks, avail);
  throw new Error(`a rule acTarget() does not name: ${a.rule}`);
}

async function acLoad(card) {
  const events = card.dataset.events || '';
  return jsonFetch(`${card.dataset.acUrl}?events=${encodeURIComponent(events)}`);
}

async function openAutoCheck(card, teamId, adding, done) {
  let data;
  try {
    data = await acLoad(card);
  } catch (err) {
    showToast(err.message, { type: 'warning' });
    return;
  }
  const { one, many } = data;
  const LEAGUE = data.league;
  const teams = Object.fromEntries(data.teams.map((t) => [t.id, t]));
  const teamName = (id) => (teams[id] || data.pickable.find((t) => t.id === id) || {}).name || `Team ${id}`;
  if (adding && !data.pickable.length) {
    showToast(data.followed ? 'Every team you follow already has its own setting.'
      : `Follow ${LEAGUE}, or a team in it, to give a team its own setting.`, { type: 'info' });
    return;
  }
  const isTeam = teamId !== null;
  const cur = isTeam ? (teams[teamId] || {}).answer : data.league_answer;
  const base = acIsOn(cur) ? cur : (acIsOn(data.league_answer) ? data.league_answer : null);
  const d = data.defaults;
  const start = base || { rule: d.rule, count: d.count, accounts: d.accounts, max_checks: d.max_checks, skip: null, profile: null };
  const st = {
    use: isTeam || adding ? (adding || cur !== AC_OFF ? 'own' : 'off') : (acIsOn(cur) ? 'on' : 'off'),
    team: adding ? (data.pickable[0] || {}).id : teamId,
    skip: !!start.skip, hours: start.skip || data.skip_hours,
    profile: start.profile === null || start.profile === undefined ? '' : String(start.profile),
  };
  const plan = gkPlanFields({ rule: start.rule, count: start.count || d.count, accounts: start.accounts || 1,
    max_checks: start.max_checks || d.max_checks }, { quality: data.quality, every: true,
    everyWords: `Checks every channel carrying each ${one}, as your guide lists them, whatever they find.` });
  const who = () => (isTeam || adding ? teamName(st.team) : LEAGUE);
  const scope = data.whole ? `every ${LEAGUE} ${one} you follow` : `your teams' ${many}`;

  const radios = () => {
    if (!isTeam && !adding) {
      return `<label class="fp-radio"><input type="radio" name="ac-use" value="off"${st.use === 'off' ? ' checked' : ''}> Off` +
        `<span class="text-muted">${escHtml(`Nothing checks a ${one}'s channels until the check before a ${one}.`)}</span></label>` +
        `<label class="fp-radio"><input type="radio" name="ac-use" value="on"${st.use === 'on' ? ' checked' : ''}> ${escHtml(`On, for ${scope}`)}` +
        '<span class="text-muted">A team below with its own setting goes by that instead.</span></label>';
    }
    return `<label class="fp-radio"><input type="radio" name="ac-use" value="league"${st.use === 'league' ? ' checked' : ''}> ${escHtml(`Same as the ${LEAGUE}`)}` +
      `<span class="text-muted">${escHtml(data.league_words)}</span></label>` +
      `<label class="fp-radio"><input type="radio" name="ac-use" value="own"${st.use === 'own' ? ' checked' : ''}> Its own, for <span data-ac-who>${escHtml(who())}</span> ${escHtml(many)}` +
      '<span class="text-muted">Set below.</span></label>' +
      `<label class="fp-radio"><input type="radio" name="ac-use" value="off"${st.use === 'off' ? ' checked' : ''}> Off for <span data-ac-who>${escHtml(who())}</span> ${escHtml(many)}` +
      `<span class="text-muted">${escHtml(`Even while the ${LEAGUE} is on.`)}</span></label>`;
  };
  const profiles = data.profiles.map((p) => {
    const v = p.id === null ? '' : String(p.id);
    return `<option value="${v}"${v === st.profile ? ' selected' : ''}>${escHtml(p.name)}</option>`;
  }).join('');
  const body = document.createElement('div');
  body.innerHTML =
    `<div class="notice notice-info">${escHtml(`Checks the channels carrying each ${one} as soon as your guide lists it, from the ones a recording would start on down its order, and checks each channel that starts carrying it later, until the ${one} has what you set below. Each channel is checked once for a ${one}; a check of it you or the check before a ${one} already made counts. It stops when the ${one} starts.`)}</div>` +
    (adding ? fieldRow({ label: 'Team', wide: true, control: `<select id="ac-team">${data.pickable.map((t) =>
      `<option value="${t.id}"${t.id === st.team ? ' selected' : ''}>${escHtml(t.name)}</option>`).join('')}</select>` }) : '') +
    radios() +
    `<div id="ac-own"><fieldset class="gd-fset"><div class="gd-fset-head">${escHtml(`How far it goes, for each ${one}`)}</div>${plan.html}` +
    fieldRow({ id: 'skip', label: 'Skip channels checked lately', meta: '<span id="ac-skip-meta"></span>',
      control: `<label class="switch"><input type="checkbox" id="ac-skip"${st.skip ? ' checked' : ''}><span class="knob"></span></label>` }) +
    fieldRow({ id: 'skip-hours', sub: true, label: 'Checked in the last this many hours',
      control: `<input type="number" id="ac-skip-hours" min="1" step="1" inputmode="numeric" value="${st.hours}" aria-label="Checked in the last this many hours">` }) +
    '</fieldset>' +
    '<fieldset class="gd-fset"><div class="gd-fset-head">Health check</div>' +
    fieldRow({ label: 'Profile',
      meta: 'How long each channel is watched and how hard a check tries to connect. Unset options fall back to your global defaults. ' +
        `Profiles are made under <a href="${escHtml(data.profiles_url)}" target="_blank" rel="noopener">Health Check Profiles</a>.`,
      control: `<select id="ac-profile">${profiles}</select>` }) +
    fieldRow({ full: true, label: 'What this will do', meta: '<div id="ac-readout"></div>' }) +
    '</fieldset></div>' +
    '<p class="sp-why" id="ac-off-why"></p>';

  const $ = (sel) => body.querySelector(sel);
  let pst = plan.read($);
  const byCount = () => pst.rule === GK_ALL || pst.rule === GK_CHECKS;
  const answer = () => ({ rule: pst.rule, count: pst.rule === GK_ALL ? null : pst.count,
    accounts: pst.rule === GK_ACCOUNTS ? pst.accounts : 1, max_checks: byCount() ? null : pst.max,
    skip: st.skip && byCount() ? st.hours : null, profile: st.profile === '' ? null : Number(st.profile) });
  const ownOn = () => st.use === 'on' || st.use === 'own';
  const problem = () => {
    if (!ownOn()) return '';
    if (st.skip && byCount() && st.hours === null) return 'The hours must be a whole number of 1 or more.';
    return plan.problem(pst);
  };
  // The games on the page an answer for `team` (null: the league) would decide if saved: those it
  // covers that no team with its own setting takes, the home team's first.
  const governed = (team) => data.games.filter((g) => g.followed).filter((g) => {
    if (team === null) return teams[g.home] === undefined && teams[g.away] === undefined;
    if (g.home === team) return true;
    return g.away === team && teams[g.home] === undefined;
  });
  const estimate = (list, a, prof) => {
    let checks = 0; let secs = 0; let listed = 0; let waiting = 0; let started = 0; let skipped = 0;
    list.forEach((g) => {
      if (g.started) { started++; return; }
      if (!g.order.length) { waiting++; return; }
      listed++;
      let order = g.order;
      if (a.skip) {
        const keep = order.filter((_x, i) => !(g.checked_ago[i] !== null && g.checked_ago[i] < a.skip * 3600));
        skipped += order.length - keep.length;
        order = keep;
      }
      const n = Math.max(0, Math.min(acTarget(a, order.length), order.length) - g.checked);
      checks += n;
      secs += gkRunSeconds(order, n, prof.settings.test_duration_seconds, prof.settings.wait_between_channels_seconds);
    });
    return { checks, secs, listed, waiting, started, skipped };
  };
  const profileById = (v) => data.profiles.find((p) => (p.id === null ? '' : String(p.id)) === v) || data.profiles[0];
  const closing = () => {
    const a = answer();
    const list = governed(isTeam || adding ? st.team : null);
    const e = estimate(list, a, profileById(st.profile));
    const whom = isTeam || adding ? `${teamName(st.team)} ${many}` : `${LEAGUE} ${many}`;
    if (!list.length) return escHtml(`None of the upcoming ${many} on this page is one of ${whom} it would decide. It starts on the next one your guide lists.`);
    let out = escHtml(`Of the ${counted(list.length, `upcoming ${one}`)} on this page it would decide, ${e.listed} ${e.listed === 1 ? 'is' : 'are'} listed on channels it can check. `);
    out += e.checks
      ? `It still has up to ${escHtml(counted(e.checks, 'check'))} to make on them: <strong>${escHtml(ccDurationPhrase(e.secs))}</strong> of watching and pauses, more with connecting, spread over the time before each ${escHtml(one)} while the tester is free.`
      : 'They already have what this asks for, so it makes no check until a new channel is listed for one.';
    if (a.skip) out += escHtml(` ${counted(e.skipped, 'channel')} checked in the last ${counted(a.skip, 'hour')} ${e.skipped === 1 ? 'waits' : 'wait'} until that check is ${counted(a.skip, 'hour')} old.`);
    if (e.waiting) out += escHtml(` ${counted(e.waiting, one)} ${e.waiting === 1 ? 'is' : 'are'} not in your guide yet; ${e.waiting === 1 ? 'its' : 'their'} channels are checked once it lists them.`);
    if (e.started) out += escHtml(` ${counted(e.started, one)} ${e.started === 1 ? 'has' : 'have'} started, so ${e.started === 1 ? 'it is' : 'they are'} not checked.`);
    if (a.rule === GK_ALL) out += escHtml(` Every channel means every one: a ${one} carried on hundreds of channels takes hundreds of checks.`);
    return out;
  };
  let saveBtn = null; let note = null;
  const paint = () => {
    if ($('#ac-team')) st.team = Number($('#ac-team').value);
    body.querySelectorAll('[data-ac-who]').forEach((n) => { n.textContent = who(); });
    st.use = $('input[name="ac-use"]:checked').value;
    st.skip = $('#ac-skip').checked;
    st.hours = acWhole(Number($('#ac-skip-hours').value));
    st.profile = $('#ac-profile').value;
    pst = plan.read($);
    plan.show($, pst);
    if (pst.rule === GK_WORKING) $('#gk-rule-meta').textContent = `${data.quality} If a channel that worked fails a later check, it looks for another within the hour, while it has checks left.`;
    $('#ac-own').style.display = ownOn() ? '' : 'none';
    $('[data-frow="skip"]').style.display = byCount() ? '' : 'none';
    $('[data-frow="skip-hours"]').style.display = st.skip && byCount() ? '' : 'none';
    $('#ac-skip-meta').textContent = byCount()
      ? 'Leaves out each channel whose latest check, by anything, passed or failed, ended within the hours you set. It gets its turn once that check is older.'
      : '';
    const offWhy = $('#ac-off-why');
    offWhy.textContent = st.use === 'off' && !isTeam && !adding
      ? "Checks already made stay in each channel's health score."
      : (st.use === 'league' ? `${who()} ${many} go by the ${LEAGUE}'s setting, as above.` : '');
    offWhy.style.display = offWhy.textContent ? '' : 'none';
    if (ownOn()) $('#ac-readout').innerHTML = ccProfileReadout(profileById(st.profile), closing());
    const why = problem();
    if (saveBtn) saveBtn.disabled = !!why;
    if (note) note.textContent = why;
  };
  body.addEventListener('input', paint);
  body.addEventListener('change', paint);

  const save = async (close) => {
    paint();
    if (problem()) return;
    let a;
    if (ownOn()) a = answer();
    else if (st.use === 'off') a = isTeam || adding ? AC_OFF : null;
    else a = null;
    saveBtn.disabled = true;
    try {
      await jsonFetch(card.dataset.acUrl, { method: 'PUT', body: JSON.stringify({ team: isTeam || adding ? st.team : null, answer: a }) });
    } catch (err) {
      showToast(err.message, { type: 'error' });
      paint();
      return;
    }
    close();
    showToast('Saved. The next sweep, within 10 minutes, picks it up.', { type: 'success' });
    done();
  };
  const overlay = buildModal({
    title: `Automatic health checks: ${adding ? 'a team' : who()}`,
    panelClass: 'modal-xwide',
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

async function removeAutoCheckTeam(card, teamId, name, done) {
  const { league, many } = card.dataset;
  const ok = await confirmModal({
    title: `Remove ${name.endsWith('s') ? `${name}'` : `${name}'s`} own setting?`,
    message: `${name} ${many} go by the ${league}'s setting again.`,
    confirmLabel: 'Remove',
  });
  if (!ok) return;
  try {
    await jsonFetch(card.dataset.acUrl, { method: 'PUT', body: JSON.stringify({ team: teamId, answer: null }) });
  } catch (err) {
    showToast(err.message, { type: 'error' });
    return;
  }
  showToast('Removed.', { type: 'success' });
  done();
}
