/* The Sports pages (templates/sports.html, sports_league.html, dev/docs/DESIGN-sports-data.md 5
   and 11), rebuilt to design/standard.md: a league's page (dev/changelog/1971) and the Sports page
   of every league.

   Add league or team, Change teams, Stop following and Delete league, the listings dialog's Remove,
   and a league's names and categories (mockup 51), then a fresh server render
   (swapFromServer), so the templates stay the one renderer. The league's header carries what the
   dialogs need as data attributes, which come back with that render. Clicks are delegated, since a
   swap rebuilds the nodes. The same swap also runs on a timer, so the page keeps up while it is
   open (see liveTick). */
(() => {
  const BOOT = readBootJson('sports-boot', { shipped: [], site: '' });
  // The league's own words (app/sports_words.py), on a league's page only.
  const WORDS = readBootJson('sports-words', { many: 'events', teamed: 'game' });
  // A league's page, or the Sports page of every league: its layout config, and which of the two
  // this is, read from the page itself (a league's header names its league).
  const PAGE = window.SPORTS_LEAGUE || null;
  const VIEW = PAGE || window.SPORTS_ALL || null;
  const ON_LEAGUE = Boolean(document.querySelector('#sp-head[data-league]'));
  // The tab Customize arranges, and whose count a swap brings back.
  const FIRST_TAB = ON_LEAGUE ? 'games' : 'events';

  const siteLink = (text = 'TheSportsDB', path = '') =>
    `<a href="${escHtml(BOOT.site + path)}" target="_blank" rel="noopener">${escHtml(text)}</a>`;

  // A Sports view swaps card by card, never a column whole, so a card Customize moved to the
  // other column keeps its place (outerHTML replaces a node where it stands).
  const REGIONS = ON_LEAGUE
    ? ['#sp-head', '#sp-notices', '#lp-all', '#lp-tiles', '#sp-stats', '#sp-games', '#sp-setsum', '#sp-autosum',
       '#sp-guidecheck', '#sp-providers', '#sp-about', '#sp-settings', '#sp-feed', '#sp-matching', '#sp-updates',
       '#sp-espn-updates']
    : ['#sp-head', '#sp-notices', '#lp-all', '#lp-tiles', '#sp-stats', '#sp-games', '#sp-soon', '#sp-quiet',
       '#sp-providers', '#sp-kept', '#sp-settings'];
  // The cards that read a games link's address (?games=, ?every=, ?scope=): the games, and what
  // counts them.
  const GAMES_REGIONS = ON_LEAGUE ? ['#sp-stats', '#sp-games', '#sp-autosum', '#sp-providers'] : ['#sp-stats', '#sp-games'];

  // Basic and Advanced on a league's Settings tab (design/standard.md 4.14).
  const drawTierBar = wireSettingsTier('sp-settings', 'sp-tierbar');

  // Swaps run one after another. A timed swap fetched before an action's must never land after
  // it and put back what the action just changed.
  let swapQueue = Promise.resolve();
  let swapsPending = 0;
  const swap = (regions = REGIONS) => {
    swapsPending += 1;
    // A swap redraws the rows, so what the page holds about them is put back on (a new category's mark).
    const run = swapQueue.then(() => swapFromServer(regions)).then(afterSwap).then(markNewCategories);
    swapQueue = run.catch(() => {}).finally(() => { swapsPending -= 1; });
    return run;
  };
  const refresh = () => swap().catch(() => window.location.reload());

  // What a league's dialogs act on: the league page's header carries it; the Sports page has none.
  const dialogOf = (el) => {
    const holder = el.closest('[data-dialog]') || (ON_LEAGUE ? document.getElementById('sp-head') : null);
    return holder && holder.dataset.dialog ? JSON.parse(holder.dataset.dialog) : null;
  };

  /* ---- The team picker (mockup 60, dev/changelog/1641) ---------------------------------------
     The confirm step of Add league or team, and the body of Change teams. `here` is what ChannelBin
     already holds for the league (the row's dialog data, or a lookup's `here`; null for a league it
     has never had); `found` is the team a lookup just found. With games here, their teams are a
     ticked list and picking makes no calls. Without any, each team is found with a search, one name
     at a time, since TheSportsDB's list of a league's teams answers the same English sides for every
     league on the free key (sports_data._teams_without_a_game()). What is ticked is the follow: Save
     replaces it. `onChange(state)` hears {ok, text} whenever the choice changes, so the dialog can
     disable its button, and `text` says why, as a warning while there is nothing to do. */
  function teamPicker({ league, here, found = null, bestMatch = false, onChange = () => {} }) {
    const el = document.createElement('div');
    // The league's own word for its events: what ChannelBin holds when it holds the league, else the
    // lookup's, read from the league's sport on the server (sports_words), never a default of games.
    const many = (here && here.many) || league.many || 'events';
    const stored = here && here.teams.length ? here.teams : null;
    const names = new Map();
    (stored || []).forEach((t) => names.set(t.id, t.name));
    Object.entries((here && here.chosen_names) || {}).forEach(([id, n]) => names.set(Number(id), n));
    if (found) names.set(found.team_id, found.team);
    const before = {
      followed: !!(here && here.followed), whole: !!(here && here.followed && here.whole),
      ids: new Set(here && here.followed && !here.whole ? here.chosen : []),
    };
    // Games here and no teams in them is a racing series: followed whole, nothing to pick.
    const noTeams = !!(here && here.has_schedule && !stored && !before.ids.size && !found);
    const chosen = new Set(before.ids);
    if (found) chosen.add(found.team_id);
    // A team followed or found with no upcoming game gets a row too, so every one sent can be unticked.
    const rows = stored ? [...stored, ...[...chosen].filter((id) => !stored.some((t) => t.id === id))
      .map((id) => ({ id, name: names.get(id) || String(id) }))].sort((a, b) => a.name.localeCompare(b.name)) : null;
    // A team found in a league followed whole starts on All games, which the sentence says it already covers.
    let mode = chosen.size && !(found && before.whole) ? 'teams' : 'all';
    let searching = false;
    let waitTimer = null;

    const nameOf = (id) => names.get(id) || String(id);
    const sortedNames = (ids) => [...ids].map(nameOf).sort((a, b) => a.localeCompare(b));

    function nowLine() {
      if (!here) return '';
      let text;
      if (!before.followed) text = `You do not follow ${here.name} now.`;
      else if (before.whole) text = `You follow all ${here.name} ${many} now.`;
      else text = `You follow ${joinLabels(sortedNames(before.ids))} now.`;
      return `<div class="sp-msg" id="sp-now">${escHtml(text)}</div>`;
    }

    function state() {
      const name = league.name;
      if (noTeams) {
        return before.followed
          ? { ok: false, text: `${name} has no teams, so it is followed whole. Nothing to change here.` }
          : { ok: true, text: `ChannelBin will follow all ${name} ${many}.` };
      }
      if (mode === 'teams' && !chosen.size) return { ok: false, text: `Pick at least one team, or choose All ${many}.` };
      const picked = sortedNames(chosen);
      if (!before.followed) {
        return { ok: true, text: mode === 'all' ? `ChannelBin will follow all ${name} ${many}.`
          : `ChannelBin will follow only ${joinLabels(picked)}.` };
      }
      if (before.whole) {
        if (mode === 'all') {
          return { ok: false, text: found
            ? `All ${many} already covers ${found.team}, so following it changes nothing. To follow only some teams, choose Only these teams.`
            : `Nothing changes: you follow all ${name} ${many} now.` };
        }
        return { ok: true, text: `You will follow only ${joinLabels(picked)}, and stop following ${name}'s other ${many}.` };
      }
      if (mode === 'all') return { ok: true, text: `You will follow all ${name} ${many}, not only ${joinLabels(sortedNames(before.ids))}.` };
      const added = sortedNames([...chosen].filter((id) => !before.ids.has(id)));
      const dropped = sortedNames([...before.ids].filter((id) => !chosen.has(id)));
      if (!added.length && !dropped.length) return { ok: false, text: 'Nothing changes: these are the teams you follow now.' };
      const parts = [added.length ? `adds ${joinLabels(added)}` : '', dropped.length ? `stops ${joinLabels(dropped)}` : ''].filter(Boolean);
      return { ok: true, text: `You will follow ${joinLabels(picked)}. This ${parts.join(' and ')}.` };
    }

    function tell() {
      const s = state();
      const line = el.querySelector('#sp-effect');
      if (line) {
        line.textContent = s.text;
        // Why the button is disabled stands out; what it would do reads as a plain line.
        line.className = s.ok ? 'sp-msg' : 'sp-msg notice notice-warn';
      }
      onChange(s);
    }

    const setMode = (m) => {
      mode = m;
      const r = el.querySelector(`input[name="sp-t"][value="${m}"]`);
      if (r) r.checked = true;
    };

    const listRows = (q) => rows.filter((t) => t.name.toLowerCase().includes(q.trim().toLowerCase()))
      .map((t) => `<label class="check-row"><input type="checkbox" value="${t.id}"${chosen.has(t.id) ? ' checked' : ''}> ${escHtml(t.name)}</label>`).join('')
      || `<div class="sp-msg">No team by that name in these ${escHtml(many)}.</div>`;

    const chipsHtml = () => (chosen.size
      ? [...chosen].sort((a, b) => nameOf(a).localeCompare(nameOf(b))).map((id) => `<span class="word-chip">${escHtml(nameOf(id))}<button type="button" data-remove="${id}" aria-label="Remove ${escHtml(nameOf(id))}">${icon('close')}</button></span>`).join('')
      : '<span class="form-hint">No teams yet. Search for one below.</span>');

    function teamsArea() {
      if (stored) {
        return `<input class="form-control sp-team-filter" id="sp-tf" type="text" placeholder="Filter teams" autocomplete="off">
          <div class="sp-teams" id="sp-tl">${listRows('')}</div>
          <span class="form-hint">These are the teams in the upcoming ${escHtml(league.name)} ${escHtml(many)} ChannelBin already has, so picking makes no calls.</span>`;
      }
      const why = here
        ? `There are no upcoming ${escHtml(league.name)} ${escHtml(many)} here to list teams from yet`
        : `ChannelBin does not have the ${escHtml(league.name)} schedule yet`;
      return `<div class="word-chips sp-chosen" id="sp-chips">${chipsHtml()}</div>
        <form class="word-add" id="sp-search"><input class="form-control" name="team" type="text" autocomplete="off" placeholder="Add another team" aria-label="Add another team of ${escHtml(league.name)}"><button class="btn btn-sm" type="submit">Search</button></form>
        <div id="sp-search-msg"></div>
        <span class="form-hint">${why}, so each team is found with a search on TheSportsDB, one name at a time. Once there are ${escHtml(many)}, Change teams lists every team playing.</span>`;
    }

    function bestMatchNote() {
      if (!found || !bestMatch) return '';
      const fix = stored ? 'untick it and tick the right one' : 'remove it and search again with more of the name, such as the city and nickname';
      return `<div class="sp-msg" id="sp-best">TheSportsDB gives only its best match for a name. If ${escHtml(found.team)} is not the team you meant, ${fix}.</div>`;
    }

    el.innerHTML = `${nowLine()}
      ${noTeams ? '' : `<div class="form-group sp-follow-group">
        <label class="sp-radio"><input type="radio" name="sp-t" value="all"${mode === 'all' ? ' checked' : ''}> All ${escHtml(many)} in the league</label>
        <label class="sp-radio"><input type="radio" name="sp-t" value="teams"${mode === 'teams' ? ' checked' : ''}> Only these teams</label>
        ${teamsArea()}
      </div>`}
      ${bestMatchNote()}
      <div class="sp-msg" id="sp-effect"></div>`;

    el.addEventListener('change', (e) => {
      if (e.target.name === 'sp-t') { mode = e.target.value; tell(); return; }
      if (e.target.type !== 'checkbox') return;
      const id = Number(e.target.value);
      if (e.target.checked) chosen.add(id); else chosen.delete(id);
      setMode('teams');
      tell();
    });
    el.addEventListener('input', (e) => {
      if (e.target.id === 'sp-tf') el.querySelector('#sp-tl').innerHTML = listRows(e.target.value);
    });
    el.addEventListener('click', (e) => {
      const x = e.target.closest('[data-remove]');
      if (!x) return;
      chosen.delete(Number(x.dataset.remove));
      el.querySelector('#sp-chips').innerHTML = chipsHtml();
      tell();
    });

    const searchMsg = (text, cls = '') => {
      const box = el.querySelector('#sp-search-msg');
      if (box) box.innerHTML = text ? `<div class="sp-msg${cls ? ` ${cls}` : ''}">${escHtml(text)}</div>` : '';
    };

    // One search at a time, through the lookup Add uses. An answer of "one call at a time" is waited
    // out where the search is, counted down, and the search sent again by itself.
    async function search(text) {
      const form = el.querySelector('#sp-search');
      const input = form.querySelector('input');
      const btn = form.querySelector('button');
      const lock = (on) => { searching = on; input.disabled = on; btn.disabled = on; };
      lock(true);
      searchMsg('Searching TheSportsDB...');
      let answer;
      try {
        answer = await jsonFetch('/api/sports/lookup', { method: 'POST', body: JSON.stringify({ text }) });
      } catch (err) {
        if (err.status === 409 && err.data && err.data.retry_after && el.isConnected) {
          let left = err.data.retry_after;
          const say = () => searchMsg(`ChannelBin makes one call at a time to TheSportsDB. Searching for "${text}" in ${counted(left, 'second')}.`, 'warn');
          say();
          waitTimer = setInterval(() => {
            left -= 1;
            if (!el.isConnected) { clearInterval(waitTimer); return; }
            if (left > 0) { say(); return; }
            clearInterval(waitTimer);
            search(text);
          }, 1000);
          return;
        }
        lock(false);
        searchMsg(err.message, 'bad');
        return;
      }
      lock(false);
      const t = answer.team;
      if (!t) {
        searchMsg(answer.choices ? `TheSportsDB found more than one team for "${text}". Type more of the name, such as the city and nickname.`
          : `"${text}" is a league, not a team. Type a team's name.`, 'bad');
        return;
      }
      if (t.league.tsdb_id !== league.tsdb_id) {
        searchMsg(`TheSportsDB's best match for "${text}" is ${t.team}, in the ${t.league.name}, not the ${league.name}. Type more of the name, such as the city and nickname.`, 'bad');
        return;
      }
      if (chosen.has(t.team_id)) { searchMsg(`${t.team} is already on the list.`, 'warn'); input.value = ''; return; }
      names.set(t.team_id, t.team);
      chosen.add(t.team_id);
      setMode('teams');
      el.querySelector('#sp-chips').innerHTML = chipsHtml();
      input.value = '';
      searchMsg(answer.best_match
        ? `Added ${t.team}, TheSportsDB's best match for "${text}". If it is not the one you meant, remove it and type more of the name.`
        : `Added ${t.team}.`);
      tell();
      input.focus();
    }

    el.addEventListener('submit', (e) => {
      e.preventDefault();
      const text = e.target.querySelector('input').value.trim();
      if (text && !searching) search(text);
    });

    setTimeout(tell, 0);
    return {
      el,
      teamIds: () => (mode === 'all' || noTeams ? [] : [...chosen].sort((a, b) => a - b)),
      picked: () => (mode === 'all' || noTeams ? null : sortedNames(chosen)),
      state,
      stop: () => clearInterval(waitTimer),
    };
  }

  // What a save says: what is followed now, and an IPTV player it cut (saidCut).
  const savedText = (name, many, picked) => (picked ? `${name}: following ${joinLabels(picked)}.` : `Following all ${name} ${many}.`);

  /* ---- Add league or team ------------------------------------------------------------------
     Three steps on one modal: the entry (Cancel, Search), the "which one" list (Back, Cancel) and
     the confirm, which is the team picker (Back, Cancel, Follow or Save). Back returns to the entry
     with the typed text kept. Each step rebuilds the body, so its listeners go on the elements it
     draws, never on the body. A league already followed is picked again from the list to change it. */
  const isShippedName = (text) => BOOT.shipped.some((l) => l.name.toLowerCase() === text.trim().toLowerCase());

  function listHtml(needle) {
    const q = needle.trim().toLowerCase();
    const rows = BOOT.shipped.filter((l) => !q || l.name.toLowerCase().includes(q) || l.sport.toLowerCase().includes(q));
    const picks = rows.map((l) => `<button type="button" class="sp-pick" data-pick="${l.tsdb_id}">
        <span>${escHtml(l.name)}</span><span class="meta">${escHtml(l.following || l.sport)}</span></button>`).join('');
    const hint = !q
      ? `<span class="form-hint sp-lookup">Not listed? Type a team name, a league's number, or paste a link to a league's or team's page on ${siteLink()}.</span>`
      : rows.length ? ''
        : '<span class="form-hint sp-lookup">Search finds a team and its league, or checks a league\'s number or a link to a league\'s or team\'s page.</span>';
    return `<div class="sp-pick-list">${picks}</div>${hint}`;
  }

  // Only a paid key or a changed API returns more than one row, so only then can some be defunct and the rest not.
  const skippedHtml = (answer) => ((answer.skipped || []).length
    ? `<div class="sp-msg">Left out, as defunct: ${escHtml(answer.skipped.join(', '))}.</div>` : '');

  function openAdd() {
    const body = document.createElement('div');
    let picker = null;
    const modal = buildModal({ title: 'Add league or team', body, footer: [{ label: 'Cancel' }],
      onClose: () => { if (picker) picker.stop(); } });
    const foot = modal.querySelector('.modal-foot');
    let typed = '';
    let busy = false;
    let onEntry = true;
    let posting = false;
    // Escape on a later step goes back to the entry, as on the other stepped panels (dev/changelog/1161).
    modal.escapeHandler = () => {
      if (posting) return;
      if (onEntry) modal.closeModal(); else showEntry();
    };

    // duplicated from static/js/util.js buildModal's footer buttons - those are built once, and this
    // dialog swaps its footer per step on the one modal.
    const button = (label, cls, onClick, iconName = null) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = cls;
      b.innerHTML = `${iconName ? icon(iconName) : ''}${escHtml(label)}`;
      b.addEventListener('click', onClick);
      return b;
    };
    const setFoot = (...buttons) => { foot.innerHTML = ''; foot.append(...buttons); };
    const cancelBtn = () => button('Cancel', 'btn', () => modal.closeModal());
    const backBtn = () => button('Back', 'btn', () => showEntry(), 'back');
    const setMsg = (text, cls = 'bad') => {
      const msg = body.querySelector('#sp-msg');
      if (!msg) return;
      msg.innerHTML = text ? `<div class="sp-msg ${cls}">${escHtml(text).replace('its page on TheSportsDB', `its page on ${siteLink()}`)}</div>` : '';
    };

    function showEntry() {
      if (picker) { picker.stop(); picker = null; }
      onEntry = true;
      body.innerHTML = `<div class="form-group sp-entry-group">
          <label for="sp-entry">League, team or link</label>
          <input id="sp-entry" class="form-control" type="text" autocomplete="off" placeholder="NFL, Boston Bruins, or a link">
        </div>
        <div id="sp-results"></div><div id="sp-msg"></div>`;
      const input = body.querySelector('#sp-entry');
      const results = body.querySelector('#sp-results');
      input.value = typed;
      const search = button('Search', 'btn btn-primary', () => {
        search.disabled = true;
        lookup({ text: input.value }).finally(sync);
      });
      function sync() {
        search.disabled = busy || !input.value.trim() || isShippedName(input.value);
      }
      input.addEventListener('input', () => {
        typed = input.value;
        setMsg('');
        results.innerHTML = listHtml(typed);
        sync();
      });
      input.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter') return;
        e.preventDefault();
        if (!search.disabled) search.click();
      });
      results.addEventListener('click', (e) => {
        const pick = e.target.closest('[data-pick]');
        if (pick) lookup({ tsdb_id: Number(pick.dataset.pick) });
      });
      results.innerHTML = listHtml(typed);
      setFoot(cancelBtn(), search);
      sync();
      setTimeout(() => input.focus(), 0);
    }

    function showChoices(answer) {
      onEntry = false;
      body.innerHTML = `<div class="sp-msg">Which one do you mean?</div>
        <div class="sp-pick-list">${answer.choices.map((c, i) => `<button type="button" class="sp-pick" data-choice="${i}"><span>${escHtml(c.team)}</span><span class="meta">${escHtml(c.league.name)}</span></button>`).join('')}</div>
        ${skippedHtml(answer)}`;
      body.querySelector('.sp-pick-list').addEventListener('click', (e) => {
        const b = e.target.closest('[data-choice]');
        if (!b) return;
        const c = answer.choices[Number(b.dataset.choice)];
        showConfirm(c.league, c, { here: c.here || null });
      });
      setFoot(backBtn(), cancelBtn());
    }

    function showConfirm(league, team, answer) {
      onEntry = false;
      if (picker) picker.stop();
      const here = answer.here || null;
      const back = backBtn();
      let msg2 = null;
      // While a follow is posting, Back (and Escape) must not swap the step out from under its answer.
      const go = button(here && here.followed ? 'Save' : 'Follow', 'btn btn-primary', async () => {
        go.disabled = true;
        back.disabled = true;
        posting = true;
        const picked = picker.picked();
        try {
          const data = await jsonFetch('/api/sports/leagues', {
            method: 'POST', body: JSON.stringify({ tsdb_id: league.tsdb_id, team_ids: picker.teamIds() }),
          });
          modal.closeModal();
          const said = here ? savedText(league.name, here.many, picked) : `Following ${league.name}. Getting its schedule.`;
          showToastAfterLoad(data && data.cut ? `${said} ${cutText(data.cut)}` : said, { type: data && data.cut ? 'warning' : 'success' });
          window.location.reload();
        } catch (err) {
          go.disabled = false;
          back.disabled = false;
          msg2.innerHTML = `<div class="sp-msg bad">${escHtml(err.message)}</div>`;
        } finally {
          posting = false;
        }
      });
      picker = teamPicker({ league, here, found: team, bestMatch: !!answer.best_match,
        onChange: (s) => { if (!posting) go.disabled = !s.ok; } });
      const leaguePage = `league/${league.tsdb_id}`;
      body.innerHTML = `<div class="sp-confirm-name">${escHtml(league.name)}</div>
        <div class="sp-confirm-sub">${[league.sport, league.season ? `${league.season} season` : null].filter(Boolean).map(escHtml).join(', ')}${league.sport || league.season ? ', ' : ''}${siteLink(`TheSportsDB league ${league.tsdb_id}`, leaguePage)}</div>`;
      body.appendChild(picker.el);
      body.insertAdjacentHTML('beforeend', `${skippedHtml(answer)}
        ${here ? '' : '<div class="sp-msg">Getting a new schedule can take up to an hour, because the calls are spread out. After that it costs a few calls a day.</div>'}
        <div id="sp-msg-2"></div>`);
      msg2 = body.querySelector('#sp-msg-2');
      setFoot(back, cancelBtn(), go);
    }

    // One lookup at a time: a second straight after the first would only be told to wait.
    async function lookup(payload) {
      if (busy) return;
      busy = true;
      setMsg('');
      let answer;
      try {
        answer = await jsonFetch('/api/sports/lookup', { method: 'POST', body: JSON.stringify(payload) });
      } catch (err) {
        setMsg(err.message, err.status === 409 ? 'warn' : 'bad');
        return;
      } finally {
        busy = false;
      }
      if (answer.league) showConfirm(answer.league, answer.team || null, answer);
      else showChoices(answer);
    }

    showEntry();
  }

  /* ---- Change teams ----------------------------------------------------------------------
     The team picker on its own. It shows for a league with games between teams, and for one
     followed by team before any of its games are here (sports_view._can_change_teams()). */
  function openTeams(d) {
    let save = null;
    const picker = teamPicker({ league: { name: d.name, tsdb_id: d.tsdb_id }, here: d,
      onChange: (s) => { if (save) save.disabled = !s.ok; } });
    const modal = buildModal({
      title: `${d.name}: teams`, body: picker.el,
      onClose: () => picker.stop(),
      footer: [{ label: 'Cancel' }, {
        label: 'Save', class: 'btn btn-primary',
        onClick: (close) => {
          const picked = picker.picked();
          save.disabled = true;
          jsonFetch(`/api/sports/leagues/${d.id}/following`, {
            method: 'PUT', body: JSON.stringify({ team_ids: picker.teamIds() }),
          }).then((data) => {
            close();
            if (!saidCut(data)?.cut) showToast(savedText(d.name, d.many, picked), { type: 'success' });
            return refresh();
          }).catch((err) => { save.disabled = false; showToast(err.message, { type: 'error' }); });
          return false;
        },
      }],
    });
    save = modal.querySelector('.modal-foot .btn-primary');
    save.disabled = !picker.state().ok;
  }

  /* ---- Stop following, follow again, delete ---------------------------------------------- */
  // d.one and d.many are the league's own noun (sports_view._dialog), so a race is never a game.
  const gamesWord = (d) => `${d.stored} upcoming ${d.stored === 1 ? d.one : d.many}`;

  // A person's act that stopped a sports channel being served ended the plays of it
  // (output_feed.stop_unserved_sports); say so, since the IPTV player just went dark.
  const cutText = (cut) => `${cut === 1 ? 'An IPTV player' : `${cut} IPTV players`} watching a sports channel `
    + `that is no longer on the IPTV output ${cut === 1 ? 'was' : 'were'} cut.`;
  const saidCut = (data) => {
    if (data && data.cut) showToast(cutText(data.cut), { type: 'warning' });
    return data;
  };

  async function stop(d) {
    const ok = await confirmModal({
      title: `Stop following ${d.name}?`,
      message: `ChannelBin stops checking TheSportsDB for ${d.name} ${d.many}.`,
      consequence: `${d.stored ? `It keeps the ${gamesWord(d)} it already has, and deletes each one ${d.keep_days} days after it's over. ` : ''}The league stays in this list so you can follow it again.`,
      confirmLabel: 'Stop following',
    });
    if (!ok) return;
    jsonFetch(`/api/sports/leagues/${d.id}/following`, { method: 'DELETE' }).then(saidCut).then(refresh)
      .catch((err) => showToast(err.message, { type: 'error' }));
  }

  function refollow(d) {
    jsonFetch(`/api/sports/leagues/${d.id}/following`, { method: 'PUT', body: JSON.stringify({ team_ids: [] }) })
      .then(() => { showToast(`Following ${d.name} again.`); return refresh(); })
      .catch((err) => showToast(err.message, { type: 'error' }));
  }

  async function del(d) {
    // A league an auto-record rule names cannot be removed (app/sports_data.py::delete_league), so
    // the page says so before anything is pressed rather than after (dev/changelog/1491).
    if (d.rules && d.rules.length) {
      const names = d.rules.map((n) => `"${n}"`).join(', ');
      showToast(`${d.name} cannot be deleted: ${d.rules.length === 1 ? 'the auto-record rule' : 'the auto-record rules'} `
        + `${names} ${d.rules.length === 1 ? 'names' : 'name'} it. Change ${d.rules.length === 1 ? 'it' : 'them'} `
        + 'to name something else first.', { type: 'error', durationMs: 10000 });
      return;
    }
    const ok = await confirmModal({
      title: `Delete ${d.name}?`,
      message: `This deletes ${d.name} from ChannelBin, with its stored ${d.many} and its team names.`,
      consequence: 'You can add the league again later, and its schedule will be fetched again.',
      confirmLabel: 'Delete league', danger: true,
    });
    if (!ok) return;
    jsonFetch(`/api/sports/leagues/${d.id}`, { method: 'DELETE' }).then((data) => {
      saidCut(data);
      const leave = () => { window.location.href = PAGE.listUrl; }; // nav-ok: the page this was on no longer exists
      // A cut play is said before the page goes, since the toast would go with it.
      if (PAGE) { if (data && data.cut) setTimeout(leave, 2500); else leave(); }
      else refresh();
    }).catch((err) => showToast(err.message, { type: 'error' }));
  }

  /* ---- Listings on your guide, Remove (app/sports_match.py, mockups 51 and 78) ------------- */
  const leagueId = () => Number((document.getElementById('sp-head') || {}).dataset.league);

  /* A matched channel, which is one provider stream (dev/changelog/1879): its name linking to its
     lead copy's channel page, then a pill per account carrying it, each opening that account's copy. */
  const copyPill = (cp) => {
    const tip = cp.rows > 1
      ? `${cp.rows} channels on ${cp.account.name} are this stream. This opens the first.`
      : `This channel on ${cp.account.name}.`;
    return `<span class="tip-plain" data-tip="${escHtml(tip)}">${accountPill({ ...cp.account, url: cp.url })}</span>`;
  };
  const channelHtml = (c) => `<a class="name-link" href="${escHtml(c.url)}">${escHtml(c.name)}</a> <span class="sp-copies">${c.copies.map(copyPill).join('')}</span>`;

  /* The Remove... tooltip: what taking a group or a channel off the game does, said once on the
     button (the stop-using dialog, avoid-channel.js, dev/changelog/1889). */
  const REMOVE_TIP = 'Remove from this game.\nAsks why, and how far it goes: this game, its league, its sport or every game. Its listings then count nowhere for those games: the league page\'s count, the live airing, the guide\'s time, Record and auto-record rules, the sports channel. Nothing is recorded, cancelled or deleted, and Undo puts it back. ChannelBin reads what the listing says. It cannot see what the channel shows.';

  /* Every channel id a row names, each account's copy: Remove asks about all of them. */
  const rowChannelIds = (c) => c.copies.map((cp) => cp.channel_id);

  /* One way a listing is worded, aired and started, with its channels behind a toggle. `key` finds
     it for its Remove (its section and its place there), `id` names it across a reload for the
     toggle, since a Remove moves listings between sections. */
  const LISTING_ROWS_FIRST = 50;   // a busy game's biggest group holds over a thousand channels (dev/changelog/2194)
  function groupHtml(grp, key, id, open, all) {
    const label = grp.sub ? `${grp.title}: ${grp.sub}` : grp.title;
    const act = `<button class="btn btn-sm btn-danger tip-plain" data-remove="group" data-group="${key}" data-tip="${escHtml(REMOVE_TIP)}">Remove&hellip;</button>`;
    const cut = open && !all && grp.channels.length > LISTING_ROWS_FIRST ? LISTING_ROWS_FIRST : grp.channels.length;
    const more = cut < grp.channels.length
      ? `<div class="sp-more"><span class="sp-faint">Showing the first ${nf(cut)} of ${nf(grp.channels.length)}.</span> <button class="btn btn-sm" data-showall="${escHtml(id)}">Show all ${nf(grp.channels.length)}</button></div>` : '';
    const chans = open ? `<div class="sp-chans">${grp.channels.slice(0, cut).map((c, ci) => {
      const btn = `<button class="btn btn-sm" data-remove="row" data-row="${key}:${ci}">Remove&hellip;</button>`;
      const also = c.also ? `<span class="sp-also">${escHtml(c.also)}</span>` : '';
      return `<div class="sp-chan"><span class="sp-cname">${channelHtml(c)}<span class="sp-cat">${escHtml(c.category)}</span>${also}</span><span class="sp-cact">${previewButton({ channelId: c.channel_id, name: c.name })}${btn}</span></div>`;
    }).join('')}${more}</div>` : '';
    return `<div class="sp-group${open ? ' open' : ''}">
      <div class="sp-ghead">
        <button class="sp-gtoggle" data-toggle="${escHtml(id)}" aria-expanded="${open}"><span class="sp-caret">${icon('expand')}</span><span class="t">${escHtml(label)}</span></button>
        <span class="sp-gmeta">${escHtml(grp.when)} <span class="badge ${grp.airing_label === 'Live' ? 'b-done' : 'b-abort'}">${escHtml(grp.airing_label)}</span></span>
      </div>
      <div class="sp-gline"><p class="sp-why"><strong>${counted(grp.channels.length, 'channel')}</strong>. ${escHtml(grp.reason)}</p><span class="sp-gact">${act}</span></div>
      ${chans}</div>`;
  }

  /* A removed row's answer as a line: why, how far, which copies, when and from where. A Wrong
     match made before answers were kept has none. */
  function answerLine(row, one) {
    const a = row.answer;
    if (!a) return `Marked a wrong match on ${row.marked_at}, before ChannelBin asked why. No reason kept.`;
    const far = a.scope === 'game' ? `This ${one}` : a.scope_label;
    const reach = a.reach === 'stream' ? 'every account\'s copy' : `only the copy on ${a.account}`;
    return `${a.reason_label}. ${far}, ${reach}. Set ${a.at} from ${a.from}.${a.note ? ` "${a.note}"` : ''}`;
  }

  /* The Removed section: the channels taken off this game, one row per stream and per answer,
     newest first, each with why and an Undo. */
  function removedHtml(rows, one) {
    if (!rows.length) return '';
    const html = rows.map((r, ri) => {
      const pill = r.answer ? `<span class="badge b-abort">${escHtml(r.answer.reason_label)}</span> ` : '<span class="badge b-sched">Wrong match</span> ';
      return `<div class="sp-chan sp-ename rejected"><span class="sp-cname">${channelHtml(r)}<span class="sp-cat">${escHtml(r.category)}</span><span class="sp-why">${pill}${escHtml(answerLine(r, one))}</span></span><span class="sp-cact">${previewButton({ channelId: r.channel_id, name: r.name })}<button class="btn btn-sm" data-undo="${ri}">Undo</button></span></div>`;
    }).join('');
    return `<section class="sp-kind"><h3 class="sp-h3">Removed <span class="cnt">${nf(rows.length)}</span></h3>
      <p class="sp-intro sp-faint">Channels you took off this ${escHtml(one)}, each with why and how far it goes. They count nowhere for this ${escHtml(one)}. Undo puts a channel back everywhere its answer reached, and says where first when that is more than this ${escHtml(one)}.</p>
      <div class="sp-enames">${html}</div></section>`;
  }

  /* The summary of a game's carrying channels.
     duplicated from templates/_game_summary.html - a dialog drawn in JS has no Jinja. */
  function summaryHtml(s) {
    if (!s) return '';
    const segs = s.segs.map(([cls, n]) => `<span class="stackbar-seg ${cls}" style="flex:${n}"></span>`).join('');
    const badge = s.badge ? `<span class="badge ${s.badge[0]}">${escHtml(s.badge[1])}</span>` : '';
    const health = s.health !== null && s.health !== undefined ? `<span class="badge ${healthBandCss(s.health)}">${icon('health-score')}${s.health}</span>` : '';
    return `<span class="gsum tip-plain" data-tip="${escHtml(s.tip)}"><span class="stackbar gsum-bar">${segs}</span><span class="gsum-text">${escHtml(s.text)}</span>${badge}${health}</span>`;
  }

  /* Event channels (design 6.8): no listing at the game's time, only a name that names it. The
     reason comes without its "Read from the channel's name" clause, which the intro says once. */
  function nameRowHtml(n, ni) {
    const act = `<button class="btn btn-sm" data-remove="name" data-name-row="${ni}">Remove&hellip;</button>`;
    const badge = n.badge ? ` <span class="badge ${n.badge[0]}">${escHtml(n.badge[1])}</span>` : '';
    return `<div class="sp-chan sp-ename"><span class="sp-cname">${channelHtml(n)}${badge}<span class="sp-cat">${escHtml(n.category)}</span><span class="sp-why">${escHtml(n.why)}</span></span><span class="sp-cact">${previewButton({ channelId: n.channel_id, name: n.name })}${act}</span></div>`;
  }

  function namesHtml(names, one) {
    const rows = names.map((n, ni) => (n.team ? '' : nameRowHtml(n, ni))).join('');
    if (!rows) return '';
    return `<section class="sp-kind"><h3 class="sp-h3">Event channels <span class="cnt">${nf(names.filter((n) => !n.team).length)}</span></h3>
      <p class="sp-intro sp-faint">Matched by channel name only: no listing at the ${escHtml(one)}'s time names it, but each channel's name does. They are almost always live, but ChannelBin cannot see exactly when it starts on them. Providers rename these channels as the day goes on, so the names are read again after every sync, and a channel whose name moves on to another ${escHtml(one)} drops off this list.</p>
      <div class="sp-enames">${rows}</div></section>`;
  }

  /* The channels named for one of the game's teams and no game (sports_match._match_team_channels()):
     `names` is every row of namesHtml()'s list, since a row's button finds it by its place there. */
  function teamChannelsHtml(names, one) {
    const rows = names.map((n, ni) => (n.team ? nameRowHtml(n, ni) : '')).join('');
    if (!rows) return '';
    return `<section class="sp-kind"><h3 class="sp-h3">Team channels <span class="cnt">${nf(names.filter((n) => n.team).length)}</span></h3>
      <p class="sp-intro sp-faint">Each of these is named for one of the teams and has no guide listings, so it may not have this ${escHtml(one)}. ChannelBin never records from one or plays one for a ${escHtml(one)} by itself. Preview one to see what is on it.</p>
      <div class="sp-enames">${rows}</div></section>`;
  }

  /* The listings a word or a length kept out (app/sports_match.py::skipped_listings, mockup 59,
     dev/changelog/1634), behind Show, which turns into Hide while they are open. */
  function skippedListingsHtml(data, open) {
    const rows = data.skipped || [];
    if (!rows.length) return '';
    const n = rows.length;
    const toggle = open
      ? '<button class="btn btn-sm sp-skip-show" data-skipped="hide" aria-expanded="true">Hide skipped listings</button>'
      : `<button class="btn btn-sm sp-skip-show" data-skipped="show" aria-expanded="false">Show ${counted(n, 'skipped listing')}</button>`;
    const list = open ? rows.map((r) => `<div class="sp-group sp-skipped">
        <div class="sp-ghead"><span class="sp-gtitle">${escHtml(r.sub ? `${r.title}: ${r.sub}` : r.title)}</span><span class="sp-gmeta">${escHtml(r.when)}</span></div>
        <p class="sp-why"><strong>${counted(r.channels, 'channel')}</strong>. ${escHtml(r.why)}</p></div>`).join('') : '';
    return `<section class="sp-kind"><h3 class="sp-h3">Skipped <span class="cnt">${nf(n)}</span></h3>
      <p class="sp-intro sp-faint">These listings name ${escHtml(data.league)}${data.matchup ? ' and both teams' : ` on this ${escHtml(data.one)}'s day`}, but ChannelBin does not count them as this ${escHtml(data.one)}, because of a word in them or their length. The words and the lengths are on the league page, under Matching your guide.</p>
      ${toggle}${list}</section>`;
  }

  /* The dialog behind a game's count (dev/changelog/1845): every channel whose guide listing names
     the game, each once, in a section per kind of listing (sports_view.listings_view()). The first
     section's number is the count the cell leads with, and the sections add up to every channel. */
  function openListings(eventId, name, namesOnly) {
    let data = null;
    let changed = false;
    let skippedOpen = false;
    const opened = new Set();
    const showAll = new Set();
    const modal = buildModal({
      title: namesOnly ? `${name}: event channels naming it` : `${name}: where it is in your guide`,
      panelClass: 'sp-listings-dialog',
      body: '<div class="sp-dialog-body"><p class="sp-intro">Loading&hellip;</p></div>',
      footer: [{ label: 'Close', class: 'btn' }],
      onClose: () => { if (changed) refresh(); },
    });
    const body = modal.querySelector('.sp-dialog-body');
    // A group's key: its section's kind and its place there, the same in the toggle, the Remove
    // and the lookup below.
    const groupsOf = (where) => data.sections.find((x) => x.kind === where).groups;
    const idOf = (where, g) => [where, g.start, g.title, g.sub, g.airing].join('|');
    const groupsHtml = (where, list) => list.map((g, gi) => {
      const id = idOf(where, g);
      return groupHtml(g, `${where}:${gi}`, id, opened.has(id), showAll.has(id));
    }).join('');
    // The guide listings taken off it, and the event channels: one Removed section.
    const removedRows = () => data.removed.rows.concat(data.names.filter((n) => n.wrong));
    const draw = () => {
      const foot = `<p class="sp-foot">Is it wrong on TheSportsDB itself, like its time or teams? <a href="${escHtml(data.tsdb_url)}" target="_blank" rel="noopener">Edit it on TheSportsDB ${icon('forward')}</a></p>`;
      const parts = [];
      if (data.left_off) parts.push(`<p class="sp-intro">${escHtml(data.left_off)}</p>`);
      if (data.every) {
        parts.push(`<p class="sp-intro">Every channel whose guide listing names this ${escHtml(data.one)}: <strong>${counted(data.every, 'channel')}</strong>, each counted once under the first of these it fits. Copies of one stream on several of your accounts are one channel, with a pill for each account.</p>`);
        data.sections.forEach((sec, i) => {
          if (i && !sec.count) return;
          // The summary sits on the section its channels come from: carrying, or aired for a game
          // nothing carries now (sports_view.listings_view()).
          const lead = data.summary && sec.kind === data.summary_kind && sec.count
            ? `<div class="sp-kind-sum">${summaryHtml(data.summary)}<button class="btn btn-sm" data-channels="${eventId}">Channel list ${icon('forward')}</button></div>` : '';
          parts.push(`<section class="sp-kind" data-kind="${sec.kind}"><h3 class="sp-h3">${escHtml(sec.title)} <span class="cnt">${nf(sec.count)}</span></h3>
            <p class="sp-intro sp-faint">${escHtml(sec.intro)}</p>${lead}
            ${groupsHtml(sec.kind, sec.groups)}</section>`);
        });
      } else if (!data.names.length && !removedRows().length) {
        parts.push('<p class="sp-intro">Nothing in your guide matches it now.</p>');
      }
      const names = data.names.filter((n) => !n.wrong);
      parts.push(namesHtml(names, data.one), teamChannelsHtml(names, data.one));
      parts.push(removedHtml(removedRows(), data.one));
      parts.push(skippedListingsHtml(data, skippedOpen), foot);
      body.innerHTML = parts.join('');
    };
    const load = () => jsonFetch(`/api/sports/events/${eventId}/listings`).then((d) => { data = d; draw(); })
      .catch((err) => { body.innerHTML = `<p class="sp-intro">${escHtml(err.message)}</p>`; });
    body.addEventListener('click', (e) => {
      if (e.target.closest('[data-skipped]')) { skippedOpen = !skippedOpen; draw(); return; }
      if (e.target.closest('[data-channels]')) { openGameChannels(eventId); return; }
      const all = e.target.closest('[data-showall]');
      if (all) { showAll.add(all.dataset.showall); draw(); return; }
      const toggle = e.target.closest('[data-toggle]');
      if (toggle) {
        const key = toggle.dataset.toggle;
        if (opened.has(key)) opened.delete(key); else opened.add(key);
        draw();
        return;
      }
      const undo = e.target.closest('[data-undo]');
      if (undo) { undoRemoved(removedRows()[Number(undo.dataset.undo)], undo); return; }
      const btn = e.target.closest('[data-remove]');
      if (!btn) return;
      let ids;
      let wording = '';
      if (btn.dataset.remove === 'group') {
        const [where, gi] = btn.dataset.group.split(':');
        const g = groupsOf(where)[Number(gi)];
        ids = g.channels.flatMap(rowChannelIds);
        wording = g.sub ? `${g.title}: ${g.sub}` : g.title;
      } else if (btn.dataset.remove === 'row') {
        const [where, gi, ci] = btn.dataset.row.split(':');
        ids = rowChannelIds(groupsOf(where)[Number(gi)].channels[Number(ci)]);
      } else {
        ids = rowChannelIds(data.names.filter((n) => !n.wrong)[Number(btn.dataset.nameRow)]);
      }
      removeFromGame({ eventId, channelIds: ids, wording, onDone: () => { changed = true; load(); } });
    });
    // An answer that reaches past this game says where before it is taken back. A Wrong match from
    // before answers were kept is undone listing by listing, as it was marked.
    async function undoRemoved(row, btn) {
      const a = row.answer;
      if (a && a.scope !== 'game') {
        const far = a.scope_label.charAt(0).toLowerCase() + a.scope_label.slice(1);
        const ok = await confirmModal({
          title: `Put "${row.name}" back in ${far}?`,
          message: `It was kept off ${far} because "${a.reason_label}". Undo takes that answer back, so its listings count again in every game it reached, not only this one.`,
          confirmLabel: 'Undo',
        });
        if (!ok) return;
      }
      btn.disabled = true;
      const req = a
        ? jsonFetch(`/api/channel-avoids/${a.id}/undo`, { method: 'POST' })
        : jsonFetch(`/api/sports/events/${eventId}/wrong`, { method: 'POST', body: JSON.stringify({ match_ids: row.match_ids, wrong: false }) });
      req.then(() => {
        changed = true;
        showToast(`"${row.name}" counts again. ChannelBin checks your guide again in a minute.`, { type: 'success' });
        return load();
      }).catch((err) => { btn.disabled = false; showToast(err.message, { type: 'error' }); });
    }
    load();
  }

  /* ---- Names for this league, and its categories ------------------------------------------- */
  const termsNow = () => JSON.parse((document.getElementById('sp-matching') || {}).dataset.terms || '[]');

  function saveTerms(terms) {
    return jsonFetch(`/api/sports/leagues/${leagueId()}/terms`, { method: 'PUT', body: JSON.stringify({ terms }) })
      .then(() => { showToast('Saved. ChannelBin checks your guide again in a minute.'); return refresh(); })
      .catch((err) => showToast(err.message, { type: 'error' }));
  }

  /* A team's added names (app/sports_match.py::set_team_names). The whole list for one team is
     sent each time, read from the page as the server last drew it. */
  const teamsNow = () => JSON.parse((document.getElementById('sp-matching') || {}).dataset.teams || '[]');

  function saveTeamNames(teamId, names) {
    return jsonFetch(`/api/sports/teams/${teamId}/names`, { method: 'PUT', body: JSON.stringify({ names }) })
      .then(() => { showToast('Saved. ChannelBin checks your guide again in a minute.'); return refresh(); })
      .catch((err) => showToast(err.message, { type: 'error' }));
  }

  function openTeamName() {
    const teams = teamsNow();
    const modal = buildModal({
      title: 'Add a name for a team',
      body: `<div class="sp-dialog-body">
        <p class="sp-intro">Type the team's name the way your guide or your provider's channel names spell it. It is read exactly like the names from TheSportsDB, and it stays when those are read again.</p>
        <div class="form-group"><label for="sp-tn-team">Team</label>
          <select class="form-control" id="sp-tn-team"><option value="">Pick a team</option>${teams.map((t) => `<option value="${t.id}">${escHtml(t.name)}</option>`).join('')}</select></div>
        <p class="sp-intro sp-faint" id="sp-tn-theirs" hidden></p>
        <div class="form-group"><label for="sp-tn-name">Name</label>
          <input class="form-control" id="sp-tn-name" maxlength="120" autocomplete="off"></div>
      </div>`,
      footer: [{ label: 'Cancel', class: 'btn' }, {
        label: 'Add', class: 'btn btn-primary',
        onClick: (close) => {
          const team = teams.find((t) => String(t.id) === modal.querySelector('#sp-tn-team').value);
          const value = modal.querySelector('#sp-tn-name').value.trim();
          if (!team) { showToast('Pick a team.', { type: 'error' }); return false; }
          if (!value) { showToast('Type a name.', { type: 'error' }); return false; }
          close();
          saveTeamNames(team.id, [...team.own, value]);
          return false;
        },
      }],
    });
    const theirs = modal.querySelector('#sp-tn-theirs');
    modal.querySelector('#sp-tn-team').addEventListener('change', (e) => {
      const team = teams.find((t) => String(t.id) === e.target.value);
      theirs.hidden = !team;
      if (team) {
        const have = [...team.theirs, ...team.own].map((n) => `"${n}"`).join(', ');
        theirs.textContent = `Read as ${have} now.`;
      }
    });
  }

  /* A category just added lands in name order, so every row under it moves down one, and one whose
     name says replay arrives with Replays only already on. A tap aimed at where a row used to be
     then lands on its neighbor (dev/changelog/1582). So the new rows are marked, the toast says
     what was switched on, and a Replays only tap is put back and asked for again from the add's
     answer until SETTLE_MS after the moved rows are drawn. The mark comes off after NEW_MS. */
  const SETTLE_MS = 2500;
  const NEW_MS = 60 * 1000;
  let settlingUntil = 0;
  let newCategories = [];
  let rowsMoving = false;

  function markNewCategories() {
    if (rowsMoving) { rowsMoving = false; settlingUntil = Date.now() + SETTLE_MS; }
    document.querySelectorAll('#sp-matching tr[data-cat]').forEach((row) => {
      const fresh = newCategories.includes(row.dataset.cat);
      row.classList.toggle('sp-cat-new', fresh);
      if (!fresh) row.querySelectorAll('.sp-cat-newbadge').forEach((b) => b.remove());
      if (fresh && !row.querySelector('.sp-cat-newbadge')) {
        row.querySelector('.row-name').insertAdjacentHTML('beforeend', ' <span class="badge b-sched sp-cat-newbadge">New</span>');
      }
    });
  }

  function saveCategories(change) {
    return jsonFetch(`/api/sports/leagues/${leagueId()}/categories`, { method: 'PUT', body: JSON.stringify(change) })
      .then((d) => {
        const added = d.added || [];
        if (added.length) {
          newCategories = added;
          rowsMoving = true;
          settlingUntil = Infinity;
          setTimeout(() => { if (newCategories === added) { newCategories = []; markNewCategories(); } }, NEW_MS);
          const on = d.replay_on || [];
          const what = added.length === 1 ? `Added "${added[0]}".` : `Added ${added.length} categories.`;
          const auto = on.length
            ? ` Replays only is on for ${on.map((n) => `"${n}"`).join(' and ')}, because the name says replay. Turn it off if it shows live ${WORDS.many}.`
            : '';
          showToast(`${what}${auto} The rows below ${added.length === 1 ? 'it' : 'them'} moved down.`, { type: on.length ? 'warning' : 'success', durationMs: 9000 });
        }
        return refresh();
      })
      .catch((err) => { showToast(err.message, { type: 'error' }); return refresh(); });
  }

  /* The Add categories dialog (app/sports_match.py::category_offer and category_catalog). The offer
     is the categories whose name holds one of the league's names, or a known guide name it lacks;
     the search under it asks for every category on every account the first time it is used. */
  const catWord = (n) => `${n} ${n === 1 ? 'channel' : 'channels'}`;

  // duplicated from templates/sports_league.html - the known-name notice of the Names card, drawn in a dialog.
  const hintHtml = (name) => `<div class="notice notice-hint">${icon('about')}<div>Guides often call this league <strong>${escHtml(name)}</strong>, and TheSportsDB does not list that name. Add it?</div><button class="btn btn-sm" data-add-name="${escHtml(name)}">Add</button></div>`;

  function offerRowHtml(c, d, picked) {
    const pills = c.accounts.map(([id, n]) => {
      const a = d.accounts[id];
      if (!a) return '';
      const tip = `${catWord(n)} on ${a.name}${a.provider ? ` (${a.provider})` : ''}.`;
      return `<span class="tip-plain" data-tip="${escHtml(tip)}">${accountPill({ ...a, url: null })}</span>`;
    }).join('');
    const notes = [];
    if (c.via) notes.push(`<span>Matches ${escHtml(c.via)}, a name this league does not have yet.</span><button type="button" class="btn btn-sm" data-add-name="${escHtml(c.via)}">Add name</button>`);
    if (c.tied) notes.push(`<span>${escHtml(d.tiedNote || 'Already added to this league.')}</span>`);
    else if (c.other) notes.push(`<span>Added to ${escHtml(c.other)}, so its listings already count as that league's.</span>`);
    return `<label class="sp-offer-row${c.tied ? ' tied' : ''}"><input type="checkbox" value="${escHtml(c.name)}"${c.tied ? ' disabled checked' : ''}${picked.has(c.name) ? ' checked' : ''}> <span class="sp-offer-main">${escHtml(c.name)}<span class="sp-offer-sub">${pills}${notes.join(' ')}</span></span><span class="sp-cat">${catWord(c.channels)}</span></label>`;
  }

  // What typing in a dialog's category search finds, over every category on the accounts.
  function offerHitsHtml(typed, d, picked) {
    const words = typed.toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return '<p class="sp-intro">Type part of a category\'s name.</p>';
    const hits = d.categories.filter((c) => words.every((w) => c.name.toLowerCase().includes(w)));
    const shown = hits.slice(0, 50);
    return hits.length
      ? `<div class="sp-offer">${shown.map((c) => offerRowHtml({ ...c, via: null }, d, picked)).join('')}</div>${hits.length > shown.length ? `<p class="sp-intro">${hits.length - shown.length} more. Type more of the name to narrow it down.</p>` : ''}`
      : '<p class="sp-intro">No category on your accounts has that in its name.</p>';
  }

  function openTie() {
    const picked = new Set();
    let everything = null;
    const modal = buildModal({
      title: 'Add categories',
      body: '<div class="sp-dialog-body"><p class="sp-intro">Loading&hellip;</p></div>',
      footer: [{ label: 'Cancel', class: 'btn' }, {
        label: 'Add', class: 'btn btn-primary',
        onClick: (close) => {
          if (!picked.size) { showToast('Tick at least one category.', { type: 'error' }); return false; }
          close();
          saveCategories({ add: Array.from(picked) });
          return false;
        },
      }],
    });
    const body = modal.querySelector('.sp-dialog-body');

    function drawHits() {
      const box = body.querySelector('.sp-hits');
      box.innerHTML = everything ? offerHitsHtml(body.querySelector('.sp-offer-search input').value, everything, picked) : '';
    }

    function load() {
      jsonFetch(`/api/sports/leagues/${leagueId()}/categories/offer`).then((d) => {
        const offer = d.categories.filter((c) => !c.tied);
        body.innerHTML = `${d.suggested.map(hintHtml).join('')}
          <p class="sp-intro">Categories on your accounts whose name has one of this league's names in it. A listing on a channel in a category you add counts as this league even when its title does not name it. ${/^[aeiou]/.test(WORDS.teamed) ? 'An' : 'A'} ${escHtml(WORDS.teamed)} still has to name both teams.</p>
          ${offer.length ? `<div class="sp-offer">${offer.map((c) => offerRowHtml(c, d, picked)).join('')}</div>`
    : '<p class="sp-intro">None of your categories has one of these names in it. Add a name above first if your provider spells the league differently.</p>'}
          <div class="sp-offer-search"><h3>Not listed? Search every category</h3>
            <input class="form-control" type="search" placeholder="Search all categories" aria-label="Search every category on your accounts" autocomplete="off">
            <div class="sp-hits"></div></div>`;
        const input = body.querySelector('.sp-offer-search input');
        const hits = body.querySelector('.sp-hits');
        const ensure = () => {
          if (everything || input.dataset.asked) return Promise.resolve();
          input.dataset.asked = '1';
          hits.innerHTML = '<p class="sp-intro">Loading&hellip;</p>';
          return jsonFetch(`/api/sports/leagues/${leagueId()}/categories/all`)
            .then((all) => { everything = all; drawHits(); })
            .catch((err) => { input.dataset.asked = ''; hits.innerHTML = `<p class="sp-intro">${escHtml(err.message)}</p>`; });
        };
        input.addEventListener('focus', ensure);
        input.addEventListener('input', () => ensure().then(() => { if (everything) drawHits(); }));
      }).catch((err) => { body.innerHTML = `<p class="sp-intro">${escHtml(err.message)}</p>`; });
    }

    body.addEventListener('change', (e) => {
      const box = e.target.closest('.sp-offer input');
      if (!box || box.disabled) return;
      if (box.checked) picked.add(box.value); else picked.delete(box.value);
      // A category can be in the offer and in the search results at once: both rows say the same.
      body.querySelectorAll('.sp-offer input:not(:disabled)').forEach((i) => { if (i.value === box.value) i.checked = box.checked; });
    });
    // The name goes in through the tab's own save; a new name brings categories in, so the offer is read again.
    body.addEventListener('click', (e) => {
      const add = e.target.closest('[data-add-name]');
      if (!add) return;
      e.preventDefault();
      add.disabled = true;
      saveTerms([...termsNow(), add.dataset.addName]).then(() => { everything = null; load(); });
    });
    load();
  }

  /* ---- The categories that count as PPV, event or team channels (app/event_categories.py) -----
     The Settings tab's table, read when the tab is first shown: every such category with what says
     so, and the ones a person removed under a chip of their own. No swap redraws the card. */
  const EVENT_WHY = { person: 'You added it', name: 'By its name', guide: 'Found by its guide' };
  const eventCats = document.getElementById('sp-event-cats');
  let eventCatData = null;
  let eventCatTable = null;
  let eventCatsAsked = false;

  const eventCatWhy = (c) => (c.removed ? 'You removed it' : EVENT_WHY[c.why]);
  const eventCatAccounts = (c) => c.accounts.map(([id, n]) => {
    const a = eventCatData.accounts[id];
    return `<span class="tip-plain" data-tip="${escHtml(`${catWord(n)} on ${a.name}${a.provider ? ` (${a.provider})` : ''}.`)}">${accountPill({ ...a, url: null })}</span>`;
  }).join(' ') || '<span class="text-muted small">On none of your accounts now</span>';

  function drawEventCats(data) {
    eventCatData = data;
    const rows = data.categories.filter((c) => c.counts || c.removed);
    if (eventCatTable) { eventCatTable.setRows(rows); return; }
    const box = eventCats.querySelector('.sp-event-table');
    box.innerHTML = '';
    eventCatTable = createPlainTable({
      el: box, rows, key: (c) => c.name, noun: 'category', many: 'categories', per: 25, tableClass: 'cards-under-900',
      search: { hint: 'Find a category', text: (c) => c.name },
      sort: { k: 'name', dir: 1 },
      toggles: [{ k: 'removed', label: 'Removed', test: (c, on) => c.removed === on, count: (c) => c.removed,
        tip: 'The categories you removed, each with Put back.' }],
      dims: [
        { k: 'why', label: 'Counts', values: Object.entries(EVENT_WHY).map(([v, label]) => ({ v, label })), match: (c, v) => c.why === v },
        { k: 'account', label: 'Account', values: () => Object.values(eventCatData.accounts).map((a) => ({ v: String(a.id), label: a.name })),
          match: (c, v) => c.accounts.some(([id]) => String(id) === v) },
      ],
      empty: '<div class="empty-state"><b>No category counts</b><span>Add one if your provider keeps PPV, event or team channels in it.</span></div>',
      cols: [
        { k: 'name', label: 'Category', cls: 'pc-main', sort: (c) => c.name,
          cell: (c) => `<div class="row-name">${escHtml(c.name)}</div><div class="row-sub pc-only">${catWord(c.channels)}. ${eventCatWhy(c)}.</div>` },
        { k: 'channels', label: 'Channels', cls: 'num', sort: (c) => c.channels, start: -1, up: 'fewest first', down: 'most first',
          cell: (c) => nf(c.channels) },
        { k: 'accounts', label: 'Accounts', cls: 'pc-chips',
          sort: (c) => (c.accounts.length ? c.accounts.map(([id]) => eventCatData.accounts[id].name).sort().join(', ') : null),
          cell: eventCatAccounts },
        { k: 'why', label: 'Why it counts', sort: eventCatWhy, cell: eventCatWhy,
          tip: 'Its name says so, more than half its channels list "Next Game", "No event" or "Tonight @" in the guide, or you added it. Your own answer comes first.' },
        { k: 'acts', label: '', cls: 'pc-menu row-menu',
          cell: (c) => `<button type="button" class="btn btn-sm" data-act="${c.removed ? 'event-cat-back' : 'event-cat-remove'}">${c.removed ? 'Put back' : 'Remove'}</button>` },
      ],
    });
  }

  function loadEventCats() {
    if (!eventCats || eventCatsAsked) return;
    eventCatsAsked = true;
    jsonFetch('/api/sports/event-categories').then(drawEventCats).catch((err) => {
      eventCatsAsked = false;
      eventCats.querySelector('.sp-event-table').innerHTML = `<p class="card-note">Could not read your categories: ${escHtml(err.message)} Open this tab again to retry.</p>`;
    });
  }

  function saveEventCats(names, counts, said) {
    return jsonFetch('/api/sports/event-categories', { method: 'PUT', body: JSON.stringify({ names, counts }) })
      .then((data) => {
        drawEventCats(data);
        const line = typeof said === 'function' ? said(data) : said;
        showToast(`${line} The health scores of its channels follow in a moment.`, { type: 'success', durationMs: 7000 });
        // The events beside it: which channels each may be taken from has changed.
        return refresh();
      })
      .catch((err) => showToast(err.message, { type: 'error' }));
  }

  function openAddEventCats() {
    if (!eventCatData) return;
    const picked = new Set();
    const modal = buildModal({
      title: 'Add categories',
      body: `<div class="sp-dialog-body"><p class="sp-intro">Add a category when its channels are set up for one event or one team and are dark the rest of the time. A category of the same name counts on every account that has it.</p>
        <input class="form-control" type="search" placeholder="Search all categories" aria-label="Search every category on your accounts" autocomplete="off">
        <div class="sp-hits"></div></div>`,
      footer: [{ label: 'Cancel', class: 'btn' }, {
        label: 'Add', class: 'btn btn-primary',
        onClick: (close) => {
          if (!picked.size) { showToast('Tick at least one category.', { type: 'error' }); return false; }
          close();
          const names = Array.from(picked);
          saveEventCats(names, true, names.length === 1 ? `Added "${names[0]}".` : `Added ${names.length} categories.`);
          return false;
        },
      }],
    });
    const body = modal.querySelector('.sp-dialog-body');
    const input = body.querySelector('input');
    const all = { ...eventCatData, tiedNote: 'Already counts.', categories: eventCatData.categories.map((c) => ({ ...c, tied: c.counts })) };
    const draw = () => { body.querySelector('.sp-hits').innerHTML = offerHitsHtml(input.value, all, picked); };
    input.addEventListener('input', draw);
    body.addEventListener('change', (e) => {
      const box = e.target.closest('.sp-offer input');
      if (!box || box.disabled) return;
      if (box.checked) picked.add(box.value); else picked.delete(box.value);
    });
    draw();
  }

  /* ---- The words and lengths that keep a listing out (mockup 59, dev/changelog/1634) ---------
     Each change saves at once; the swap then draws the list as the server holds it. */
  const skipsUrl = (what) => `/api/sports/leagues/${leagueId()}/${what}`;
  const skipSaved = () => { showToast('Saved. ChannelBin checks your guide again in a minute.', { type: 'success' }); return refresh(); };
  const skipFailed = (err) => { showToast(err.message, { type: 'error' }); return refresh(); };

  // The list the page shows: the server writes the change to that one.
  const skipKind = () => (document.getElementById('sp-skips') || {}).dataset.skipKind;
  function saveSkipWord(body) {
    return jsonFetch(skipsUrl('skip-words'), { method: 'PUT', body: JSON.stringify({ ...body, kind: skipKind() }) })
      .then(skipSaved).catch(skipFailed);
  }

  function restoreSkips() {
    confirmModal({
      title: 'Restore defaults',
      message: "Restore ChannelBin's default words and lengths for this league? Every word you added is taken off, every one you removed is put back, and the lengths go back to the defaults.",
      consequence: 'Listings may count again, or stop counting, at the next check of your guide.',
      confirmLabel: 'Restore defaults',
    }).then((ok) => {
      if (!ok) return;
      jsonFetch(skipsUrl('skip-words'), { method: 'DELETE' })
        .then(() => { showToast('Restored. ChannelBin checks your guide again in a minute.', { type: 'success' }); return refresh(); })
        .catch(skipFailed);
    });
  }

  document.addEventListener('submit', (e) => {
    const skip = e.target.closest('form[data-act="add-skip"]');
    if (skip) {
      e.preventDefault();
      const value = skip.querySelector('[name="word"]').value.trim();
      if (value) saveSkipWord({ add: value });
      return;
    }
    const form = e.target.closest('form[data-act="add-term"]');
    if (!form) return;
    e.preventDefault();
    const value = form.querySelector('[name="term"]').value.trim();
    if (!value) return;
    saveTerms([...termsNow(), value]);
  });

  /* A sports channel on the output feed: a team's (data-team is its id) or the league's numbered
     ones (0). The page is swapped from the server either way, so a refused switch goes back. */
  function saveFeedChannel(teamId, enabled) {
    return jsonFetch(`/api/sports/leagues/${leagueId()}/feed-channels`,
      { method: 'PUT', body: JSON.stringify({ team_id: teamId, enabled }) })
      .then(saidCut).then(refresh)
      .catch((err) => { showToast(err.message, { type: 'error' }); return refresh(); });
  }

  /* The league's Up next channel on the output feed (app/sports_up_next.py). */
  function saveUpNext(enabled) {
    return jsonFetch('/api/sports/up-next', { method: 'PUT', body: JSON.stringify({ league_id: leagueId(), enabled }) })
      .then(saidCut).then(refresh)
      .catch((err) => { showToast(err.message, { type: 'error' }); return refresh(); });
  }

  /* Whether ESPN is asked about this league (app/sports_espn.py, dev/changelog/2066). */
  function saveEspn(enabled) {
    return jsonFetch(`/api/sports/leagues/${leagueId()}/espn`, { method: 'PUT', body: JSON.stringify({ enabled }) })
      .then(() => { showToast('Saved.', { type: 'success' }); return refresh(); })
      .catch((err) => { showToast(err.message, { type: 'error' }); return refresh(); });
  }

  // Whether a game may be taken from a PPV, event or team channel, for every league.
  function saveEventChannels(enabled) {
    return jsonFetch('/api/sports/event-channels', { method: 'PUT', body: JSON.stringify({ enabled }) })
      .then(() => { showToast('Saved.', { type: 'success' }); return refresh(); })
      .catch((err) => { showToast(err.message, { type: 'error' }); return refresh(); });
  }

  /* ---- Game time settings (mockup 58, dev/changelog/1630) ---------------------------------
     Each control saves on change, like the IPTV Output page's settings; the swap then draws the
     rows the answer shows. On a league page an empty choice or box is the default again. */
  function saveGameTime(field) {
    const card = field.closest('[data-gt-url]');
    const value = field.type === 'number' && field.value !== '' ? Number(field.value) : field.value;
    jsonFetch(card.dataset.gtUrl, { method: 'PUT', body: JSON.stringify({ [field.dataset.gtField]: value }) })
      .then(() => { showToast('Saved.', { type: 'success' }); return refresh(); })
      .catch((err) => { showToast(err.message, { type: 'error' }); refresh(); });
  }

  document.addEventListener('change', (e) => {
    const gt = e.target.closest('[data-gt-url] [data-gt-field]');
    if (gt) { saveGameTime(gt); return; }
    const len = e.target.closest('input[data-skip-length]');
    if (len) {
      jsonFetch(skipsUrl('skip-minutes'), { method: 'PUT', body: JSON.stringify({ length: len.dataset.skipLength, minutes: len.value === '' ? null : Number(len.value) }) })
        .then(skipSaved).catch(skipFailed);
      return;
    }
    const sw = e.target.closest('input[data-act="replay"]');
    if (sw) {
      if (Date.now() < settlingUntil) {
        sw.checked = !sw.checked;
        showToast('The list just changed, so that tap was not saved. Check the row and tap again.', { type: 'warning' });
        return;
      }
      saveCategories({ replay: { [sw.dataset.name]: sw.checked } });
      return;
    }
    const feed = e.target.closest('input[data-act="feed-channel"]');
    if (feed) saveFeedChannel(Number(feed.dataset.team), feed.checked);
    const upNext = e.target.closest('input[data-act="up-next"]');
    if (upNext) saveUpNext(upNext.checked);
    const espn = e.target.closest('input[data-act="espn"]');
    if (espn) saveEspn(espn.checked);
    const eventChannels = e.target.closest('input[data-act="event-channels"]');
    if (eventChannels) saveEventChannels(eventChannels.checked);
  });

  /* ---- The rest of On your IPTV output (design/standard.md 4.8) ----------------------------
     The card shows its first team channels and a row that shows the rest (?feed_every=), found by
     team first (?feed_q=). The row is a link, so a new tab opens that list. A plain click, or the
     search, puts the address in the bar and swaps only that card's list through the one queue: the
     timed swap fetches the address, so it keeps the list. */
  const RESTS = { feed: '#sp-feed-list' };
  const REST_PARAM = { feed: 'feed_every' };
  const FILTER_MS = 250;
  let filterTimer = null;

  // After the list grows, bring the card's heading back when it has scrolled off the top, below the
  // phone's top bar.
  function toCardTop(sel) {
    const region = document.querySelector(sel);
    const head = region && region.closest('.card').querySelector('.card-head');
    if (!head) return;
    const bar = stickyBarBottom();
    const top = head.getBoundingClientRect().top;
    if (top < bar) window.scrollTo({ top: window.scrollY + top - bar - 8 });
  }

  document.addEventListener('click', (e) => {
    const link = e.target.closest('a[data-rest]');
    if (!link || wantsNewTab(e)) return;
    e.preventDefault();
    const kind = link.dataset.rest;
    const sel = RESTS[kind];
    // Only this card's list moves. The link was drawn with the other card as it was then, and
    // that card may have moved since without this one being redrawn.
    const url = new URL(window.location.href);
    const to = new URL(link.href).searchParams.get(REST_PARAM[kind]);
    if (to) url.searchParams.set(REST_PARAM[kind], to); else url.searchParams.delete(REST_PARAM[kind]);
    window.history.replaceState(null, '', url);
    swap([sel]).then(() => toCardTop(sel)).catch(() => window.location.reload());
  });

  function filterFeed() {
    clearTimeout(filterTimer);
    const input = document.getElementById('sp-feed-q');
    if (!input) return;
    const url = new URL(window.location.href);
    const q = input.value.trim();
    if (q) url.searchParams.set('feed_q', q); else url.searchParams.delete('feed_q');
    url.searchParams.delete('feed_every');
    window.history.replaceState(null, '', url);
    // The field now says what the address says, so it no longer holds the timed swap off (inUse).
    input.defaultValue = input.value;
    swap([RESTS.feed]).catch(() => window.location.reload());
  }

  const markFilter = (input) => {
    const wrap = document.getElementById('sp-feed-wrap');
    if (wrap) wrap.classList.toggle('has-text', input.value.length > 0);
  };

  document.addEventListener('input', (e) => {
    if (e.target.id !== 'sp-feed-q') return;
    markFilter(e.target);
    clearTimeout(filterTimer);
    filterTimer = setTimeout(filterFeed, FILTER_MS);
  });

  document.addEventListener('click', (e) => {
    if (!e.target.closest('#sp-feed-clear')) return;
    const input = document.getElementById('sp-feed-q');
    input.value = '';
    markFilter(input);
    filterFeed();
    input.focus();
  });

  /* ---- Record, and a game's recording (mockup 54, dev/changelog/1539) ----------------------
     The handlers are game-channels.js's (gameRecord() and the rest), shared with a game's health
     check page; every change ends in the page's own swap from the server. */
  window.onScheduleSaved = () => { refresh(); };

  /* ---- A league's games: the filter chips, Show the remaining, a day's folded games ---------
     A chip and Show the remaining are links (?scope=, ?games=, ?every=), so a new tab opens that
     list. A plain click puts the address in the bar and swaps, through the one queue, the cards
     that read it: the games, the big numbers (Your teams or All changes what they count) and the
     automatic checks' card (it reads the games shown). The timed swap fetches the address, so it
     keeps the list. A day opened by hand stays open across a swap. */
  const openDays = new Set();
  document.addEventListener('click', (e) => {
    const link = e.target.closest('a[data-games-link]');
    if (link && !wantsNewTab(e)) {
      e.preventDefault();
      window.history.replaceState(null, '', link.href);
      swap(GAMES_REGIONS)
        .then(() => toCardTop('#sp-games .ev-list, #sp-games .empty-state')).catch(() => window.location.reload());
      return;
    }
    const fold = e.target.closest('[data-openday]');
    if (fold) {
      openDays.add(fold.dataset.openday);
      const day = fold.closest('.ev-day');
      if (day) day.classList.remove('folded');
    }
  });
  const reopenDays = () => document.querySelectorAll('.ev-day.folded').forEach((d) => {
    if (openDays.has(d.dataset.day)) d.classList.remove('folded');
  });


  /* ---- The league picker (design/standard.md 4.24) -------------------------------------------
     Drawn in the person's order; the sort button reorders the tiles in place and keeps the order
     for every Sports view. */
  const picker = document.getElementById('sp-picker');
  const pickerSort = picker ? createSortMenu({
    btnEl: document.getElementById('lp-sort-btn'), menuEl: document.getElementById('lp-sort-menu'),
    keys: JSON.parse(picker.dataset.sortKeys), state: { k: picker.dataset.sortK, dir: Number(picker.dataset.sortDir) },
    onChange: (st) => {
      closeMenus();
      sortTiles();
      jsonFetch('/api/user-prefs/sports_league_sort', { method: 'POST', body: JSON.stringify({ value: st }) })
        .catch(() => showToast('Could not keep that order for next time.', { type: 'error' }));
    },
  }) : null;
  const TILE_NUMERIC = new Set(['count', 'status', 'updated']);
  function sortTiles() {
    const host = document.getElementById('lp-tiles');
    if (!host || !pickerSort) return;
    const { k, dir } = pickerSort.get();
    sortChildren(host, '.lp-tile', (el) => (TILE_NUMERIC.has(k) ? Number(el.dataset[k]) : el.dataset[k]), dir > 0 ? 'asc' : 'desc');
  }

  // What a swap blew away: the picker's order, the days opened by hand, the Settings tab's view
  // switch, the Customize strip on each card, the Kept off tab's filter, and each tab's count
  // (the strip is never swapped, so its click handling stays wired).
  function afterSwap(doc) {
    sortTiles();
    reopenDays();
    drawTierBar();
    drawKept();
    if (sectionLayout) sectionLayout.redraw();
    document.querySelectorAll('#sp-tabs [data-tab]').forEach((tab) => {
      const fresh = doc && doc.querySelector(`#sp-tabs [data-tab="${tab.dataset.tab}"]`);
      if (fresh) tab.innerHTML = fresh.innerHTML;
    });
  }

  /* ---- Kept off (dev/changelog/2021) ------------------------------------------------------
     Every answer the stop-using dialog keeps, drawn by the server. + Filter narrows the rows by
     why and by what each keeps the channel off, offering only the values the rows have, in the
     order the card names (data-filter, the server's list of the values its rows have). A swap
     redraws the card, so the bar is built again over it with the chips that were on. */
  const KEPT_DIMS = [['reason', 'Why'], ['kept', 'Kept off']];
  const keptRows = () => Array.from(document.querySelectorAll('#kept-table tbody tr'));
  let keptBar = null;

  function filterKept() {
    if (!keptBar) return;
    let shown = 0;
    keptRows().forEach((r) => {
      r.hidden = !keptBar.matches(r);
      if (!r.hidden) shown += 1;
    });
    const none = document.getElementById('kept-nomatch');
    if (none) none.hidden = shown > 0;
    const table = document.querySelector('#sp-kept .table-scroll');
    if (table) table.hidden = shown === 0;
  }

  function drawKept() {
    const card = document.getElementById('sp-kept');
    const chips = document.getElementById('kept-chips');
    if (!card || !chips) { keptBar = null; return; }
    // A swap that left the card in place (the events' own) keeps its bar: a second one over the
    // same chips would be a second updater of them.
    if (card.dataset.wired) { filterKept(); return; }
    card.dataset.wired = '1';
    const order = JSON.parse(card.dataset.filter || '{}');
    const dims = KEPT_DIMS.map(([k, label]) => ({
      k,
      label,
      values: () => {
        const have = new Set(keptRows().map((r) => r.dataset[k]));
        return (order[k] || []).filter((o) => have.has(o.v));
      },
      match: (row, v) => row.dataset[k] === v,
    }));
    const pairs = keptBar ? keptBar.entries() : [];
    keptBar = createFilterBar({
      chipsEl: chips, menuEl: document.getElementById('kept-fmenu'), dims, rows: keptRows,
      note: 'Choices inside one filter are an "or"; different filters are an "and".',
      onChange: filterKept,
    });
    keptBar.setFrom(pairs);
    keptBar.render();
    filterKept();
  }

  // Undo on a row: an answer through its own route, as the channel page's Kept off games card
  // takes one back (asking first when it reaches past one game); a -100 or a hide through
  // take-back, which sets back only the rows still holding what the dialog wrote.
  async function keptUndo(btn) {
    const d = btn.closest('tr').dataset;
    let req;
    if (d.kind === 'avoid') {
      if (d.wide === '1') {
        const kept = d.keptOff.charAt(0).toLowerCase() + d.keptOff.slice(1);
        const ok = await confirmModal({
          title: `Put "${d.name}" back in ${kept}?`,
          message: `It was kept off ${kept} because "${d.reasonLabel}". Undo takes that answer back, so its listings count again in every game it reached, not only one.`,
          confirmLabel: 'Undo',
        });
        if (!ok) return;
      }
      req = () => jsonFetch(`/api/channel-avoids/${d.avoidId}/undo`, { method: 'POST' })
        .then(() => 'Undone. ChannelBin checks your guide again in a minute.');
    } else if (d.kind === 'last' || d.kind === 'hide') {
      req = () => jsonFetch('/api/channel-avoids/take-back', {
        method: 'POST',
        body: JSON.stringify({ kind: d.kind, channel_ids: d.channelIds.split(',').map(Number) }),
      }).then((res) => res.message);
    } else {
      showToast(`Undo does not know a row of kind "${d.kind}".`, { type: 'error' });
      return;
    }
    btn.disabled = true;
    req().then((message) => { showToast(message); refresh(); })
      .catch((err) => { btn.disabled = false; showToast(err.message, { type: 'error' }); });
  }

  /* ---- Wiring ---------------------------------------------------------------------------- */
  // Customize this page arranges the first tab's cards (a league's Games, the Sports page's
  // Events), a desktop and a phone each their own, and a desktop's in two columns
  // (design/standard.md 4.4).
  const sectionLayout = VIEW ? initSectionLayout({
    config: { sections: VIEW.sections, sectionCols: VIEW.sectionCols, sectionPref: VIEW.sectionPref,
      sectionPrefPhone: VIEW.sectionPrefPhone },
    saveUrl: `/api/user-prefs/${VIEW.sectionsPrefKey}`,
    names: VIEW.sectionNames,
    perDevice: true,
    barBefore: document.getElementById('sp-layout'),
  }) : null;

  // The tabs (design/standard.md 4.5): each its own address (?tab=), the back button going to the
  // one before. A tab not on screen is hidden, never torn down.
  const tabStrip = document.getElementById('sp-tabs');
  if (tabStrip) {
    initTabs(tabStrip, {
      param: 'tab',
      goLinks: true,
      onSelect: (id) => {
        document.querySelectorAll('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; });
        // Customize arranges the first tab's cards, so it shows on that tab alone.
        const cust = document.getElementById('sp-customize');
        if (cust) cust.hidden = id !== FIRST_TAB;
        if (id !== FIRST_TAB && sectionLayout) sectionLayout.close();
        if (id === 'settings') loadEventCats();
      },
    });
  }
  if (eventCats && !eventCats.closest('[data-tab-panel]').hidden) loadEventCats();
  // A card's link to another tab chooses it through initTabs (goLinks, above), which has
  // already run by the time this does: it was added first. This is only what the page adds: a
  // link naming a block of the Settings list (data-set-focus) opens it lit a moment, and opens
  // Advanced for this visit, without keeping it, when the block is one Basic does not show.
  document.addEventListener('click', (e) => {
    const go = e.target.closest('[data-tab-go][data-set-focus]');
    if (!go || wantsNewTab(e) || !tabStrip || !tabStrip.tabsSelect) return;
    const block = document.getElementById(go.dataset.setFocus);
    const card = document.getElementById('sp-settings');
    if (!block || !card) return;
    if (block.dataset.tier === 'advanced' && card.dataset.view !== 'advanced') {
      card.dataset.view = 'advanced';
      drawTierBar();
    }
    block.classList.add('hi');
    if (block.scrollIntoView) block.scrollIntoView({ block: 'start', behavior: 'smooth' });
    setTimeout(() => block.classList.remove('hi'), 2400);
  });
  drawTierBar();
  drawKept();

  // A small card's row (Recording soon, Between seasons) opens what it names; its name is a link.
  bindNavClicks(document, (e) => {
    const row = e.target.closest('.side-row[data-href]');
    return row && !e.target.closest('a, button') ? row.dataset.href : null;
  });

  document.addEventListener('click', (e) => {
    if (e.target.closest('#sp-add, [data-act="add-league"]')) { openAdd(); return; }
    // A league's own plan for its check before a game (dev/changelog/1840): saved in one PUT to
    // the card's game-times address, then the card redrawn like any of its rows.
    const plan = e.target.closest('[data-gt-url] [data-check-plan]');
    if (plan) { openCheckPlan(plan.dataset.checkPlan, plan.closest('[data-gt-url]').dataset.gtUrl, refresh); return; }
    // A league's automatic health checks (mockup 80): league-auto-check.js's dialog, then the page
    // swapped like any other change.
    const ac = e.target.closest('#sp-autocheck [data-ac]');
    if (ac) {
      const card = ac.closest('#sp-autocheck');
      const team = ac.dataset.team ? Number(ac.dataset.team) : null;
      if (ac.dataset.ac === 'edit') openAutoCheck(card, team, false, refresh);
      else if (ac.dataset.ac === 'add') openAutoCheck(card, null, true, refresh);
      else if (ac.dataset.ac === 'remove') removeAutoCheckTeam(card, team, ac.dataset.name, refresh);
      return;
    }
    const act = e.target.closest('[data-act]');
    if (!act) {
      // A game the guide carries live opens Channel it would use from anywhere on its row, never
      // from a link, a button, a menu or selected text of its own (dev/changelog/2188).
      const row = e.target.closest('.ev-row.ev-opens');
      if (row && !e.target.closest('a, button, input, select, label, .menu, [data-menu]')
          && !hasSelectionIn(row)) {
        const opener = row.querySelector('.ev-on[data-act="channel-now"]');
        if (opener) channelNow(opener, e);
      }
      return;
    }
    closeMenus();
    const name = act.dataset.act;
    if (name === 'sections') { if (sectionLayout) sectionLayout.open(); return; }
    if (name === 'kept-undo') { keptUndo(act); return; }
    if (name === 'listings') { e.preventDefault(); openListings(Number(act.dataset.event), act.dataset.name, act.dataset.namesOnly === '1'); return; }
    if (name === 'live-now') { goLiveNow(act).then((changed) => { if (changed) refresh(); }); return; }
    if (name === 'channel-now') { channelNow(act, e); return; }
    if (name === 'game-check') { gameCheck(act, e); return; }
    if (name === 'make-collection') { makeCollection(act, e); return; }
    if (name === 'preview') { previewFrom(act); return; }
    if (name === 'remove-term') {
      const left = termsNow().filter((t) => t !== act.dataset.term);
      if (!left.length) { showToast('A league needs at least one name, or no listing could ever match it.', { type: 'error' }); return; }
      saveTerms(left);
      return;
    }
    if (name === 'accept-term') { saveTerms([...termsNow(), act.dataset.term]); return; }
    if (name === 'team-name') { openTeamName(); return; }
    if (name === 'remove-team-name') {
      const team = teamsNow().find((t) => String(t.id) === act.dataset.team);
      if (team) saveTeamNames(team.id, team.own.filter((n) => n !== act.dataset.term));
      return;
    }
    if (name === 'tie') { openTie(); return; }
    if (name === 'event-cats-add') { openAddEventCats(); return; }
    if (name === 'event-cat-remove' || name === 'event-cat-back') {
      const cat = act.closest('tr').dataset.key;
      const back = name === 'event-cat-back';
      act.disabled = true;
      // Put back takes the answer away, so its name and guide decide again, and they can say no.
      saveEventCats([cat], back ? null : false, back
        ? (data) => (data.categories.some((c) => c.name === cat && c.counts) ? `"${cat}" counts again.`
          : `"${cat}" is no longer marked as removed. Its name and guide don't say it is one now, so it doesn't count.`)
        : `Removed "${cat}".`).finally(() => { act.disabled = false; });
      return;
    }
    if (name === 'untie') { saveCategories({ remove: [act.dataset.name] }); return; }
    if (name === 'remove-skip') { saveSkipWord({ remove: act.dataset.word }); return; }
    if (name === 'restore-skips') { restoreSkips(); return; }
    if (name === 'add-term' || name === 'add-skip' || name === 'replay' || name === 'feed-channel') return;
    if (name === 'record') { gameRecord(act, refresh); return; }
    if (name === 'search-why') { showToast(act.dataset.why, { type: 'warning' }); return; }
    if (name === 'edit-rec') { gameEditRecording(act); return; }
    if (name === 'cancel-rec') { gameCancelRecording(act, refresh); return; }
    if (name === 'stop-rec') { gameStopRecording(act, refresh); return; }
    const d = dialogOf(act);
    if (!d) return;
    if (name === 'teams') openTeams(d);
    else if (name === 'stop') stop(d);
    else if (name === 'refollow') refollow(d);
    else if (name === 'delete') del(d);
  });

  /* ---- Keeping the page current ------------------------------------------------------------
     The worker calls TheSportsDB about once a minute while a schedule fills, and the guide match
     follows each refresh, so the status badge, the calls left, the games and Schedule updates
     all move while the page is open. Every LIVE_MS the regions an action swaps are swapped
     again from the server, so the templates stay the one renderer. A turn is skipped while the
     page is in use - a dialog or menu open, a text field holding something, text selected -
     because the swap would replace what the person is working on; the next turn catches up. A
     failed fetch (a restart, a dropped connection) skips a turn, where an action's reloads. */
  const LIVE_MS = 30 * 1000;
  const TEXT_FIELDS = 'input:not([type]), input[type="text"], input[type="search"], input[type="number"], textarea';

  const inUse = () => REGIONS.some((sel) => {
    const region = document.querySelector(sel);
    if (!region) return false;
    const field = document.activeElement;
    if (field && region.contains(field) && field.matches(TEXT_FIELDS)) return true;
    if (Array.from(region.querySelectorAll(TEXT_FIELDS)).some((f) => f.value !== f.defaultValue)) return true;
    return hasSelectionIn(region);
  });

  const liveTick = () => {
    if (document.hidden || swapsPending || overlayOpen() || inUse()) return;
    swap().catch((err) => console.warn('Sports page refresh failed; the next turn retries.', err));
  };
  setInterval(liveTick, LIVE_MS);
  // A hidden tab skips its turns, so it catches up the moment it is looked at again.
  document.addEventListener('visibilitychange', liveTick);
})();
