/* The IPTV Output page (templates/iptv_output.html, design/standard.md; first built from mockup
   53, dev/changelog/1526). Its tabs are panels of one page, each its own address (?tab=).

   Every action posts, then the page's regions are swapped for the server's fresh render
   (swapFromServer), so the template stays the one renderer. What the swap would lose is held
   here and put back after it: the connection tab and the login it shows. Clicks are delegated, since a swap rebuilds the nodes. The live regions are swapped
   again on a timer so Watching now and Recent plays keep up while the page is open.

   No password is in the page. The eye and Copy ask the login's own gated read for it,
   /api/iptv-output/logins/<id>/password (dev/changelog/1760). Every login is a row, the owner's
   own included, and the Connect card shows the one picked at its top (dev/changelog/1781).

   Three sizes of swap. Turning the output on or off, the first login and the mode change which cards
   exist, so they take every panel. A switch or a stopped play takes the cards but not Settings,
   and a saved number takes only the state bar, so a number being typed in another settings
   row is never replaced by the save of the one before it. */
(() => {
  const ALL = ['#of-state', '#of-panels'];
  const CARDS = ['#of-state', '#of-stats', '#of-recent-short', '#of-watching', '#of-logins-short', '#of-tvs', '#of-accounts',
    '#of-connect', '#of-logins', '#of-pip', '#of-watching-all', '#of-recent'];
  const STATE_ONLY = ['#of-state'];
  // What moves on its own. The settings rows are left out of the timer, so a number being typed
  // is never replaced under the person.
  const LIVE = ['#of-state', '#of-stats', '#of-recent-short', '#of-watching', '#of-logins-short', '#of-tvs', '#of-accounts',
    '#of-logins', '#of-watching-all', '#of-recent'];
  const LIVE_MS = 15 * 1000;
  const FIELD_URL = '/api/settings/field';

  // `login` is the Connect card's pick, '' for the first login. `uploading`: an app update is on
  // its way up.
  const view = { tab: 'xtream', login: '', uploading: false };
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const players = (n) => `${n} IPTV player${n === 1 ? '' : 's'}`;
  const post = (url, body) => jsonFetch(url, { method: 'POST', body: JSON.stringify(body || {}) });
  const fail = (err) => showToast(err.message || 'That did not work.', { type: 'error' });

  /* ---- Held state, re-applied after every swap ------------------------------------------- */
  function applyTab() {
    $$('#of-connect [data-tab]').forEach((b) => {
      const on = b.dataset.tab === view.tab;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    $$('#of-connect [data-pane]').forEach((p) => { p.hidden = p.dataset.pane !== view.tab; });
  }

  function applyLogin() {
    const pick = $('#of-conn-login');
    const ids = $$('#of-connect [data-conn-login]').map((el) => el.dataset.connLogin);
    // A login deleted since it was picked: back to the first.
    if (!ids.includes(view.login)) view.login = ids[0] || '';
    if (pick) pick.value = view.login;
    $$('#of-connect [data-conn-login]').forEach((el) => { el.hidden = el.dataset.connLogin !== view.login; });
  }

  function applyUpload() {
    const btn = $('#of-tv-app [data-act="tv-app-upload"]');
    if (!btn) return;
    btn.disabled = view.uploading;
    btn.textContent = view.uploading ? 'Uploading' : 'Upload';
  }

  // Basic and Advanced on the Settings tab (design/standard.md 4.14).
  const drawTierBar = wireSettingsTier('of-settings', 'of-tierbar');

  // What a swap blew away besides the Connect card's pick: the Settings tab's Basic and Advanced
  // bar, the Customize strip on each card, and the tab strip's counts (the strip itself is never
  // swapped, so its wiring stays).
  function afterSwap(doc) {
    drawTierBar();
    if (sectionLayout) sectionLayout.redraw();
    if (!doc) return;
    $$('#of-tabs .tab').forEach((tab, i) => {
      const fresh = $$('#of-tabs .tab', doc)[i];
      if (fresh) tab.innerHTML = fresh.innerHTML;
    });
  }
  const applyView = (doc) => { applyTab(); applyLogin(); applyUpload(); afterSwap(doc); };

  /* ---- Swapping ---------------------------------------------------------------------------
     One after another: a timed swap fetched before an action's must never land after it and
     put back what the action just changed. */
  let swapQueue = Promise.resolve();
  let swapsPending = 0;
  const swap = (regions) => {
    swapsPending += 1;
    const run = swapQueue.then(() => swapFromServer(regions)).then(applyView);
    swapQueue = run.catch(() => {}).finally(() => { swapsPending -= 1; });
    return run;
  };
  const refresh = (regions = ALL) => swap(regions).catch(() => window.location.reload());

  const inUse = () => LIVE.some((sel) => {
    const region = $(sel);
    if (!region) return false;
    const field = document.activeElement;
    return (field && region.contains(field) && field.matches('select')) || hasSelectionIn(region);
  });
  const liveTick = () => {
    if (document.hidden || swapsPending || overlayOpen() || inUse()) return;
    const before = $('#of-state').dataset.state;
    swap(LIVE)
      // Turned on or off from somewhere else: the cards themselves differ, so take them all.
      .then(() => ($('#of-state').dataset.state === before ? null : swap(ALL)))
      .catch((err) => console.warn('IPTV Output refresh failed; the next turn retries.', err));
  };

  /* ---- The password, on request ---------------------------------------------------------- */
  const passwordOf = (id) => jsonFetch(`/api/iptv-output/logins/${id}/password`).then((d) => d.password || '');
  // The Connect card's rows are inside the login they belong to.
  const fetchPassword = (el) => passwordOf(el.closest('[data-conn-login]').dataset.connLogin);
  const fill = (template, password) => template.split('{password}').join(encodeURIComponent(password));

  async function copyRow(btn) {
    const row = btn.closest('.of-conn');
    let text;
    if (btn.dataset.secret === undefined) {
      text = $('[data-copy-value]', row).textContent;
    } else {
      const password = await fetchPassword(btn);
      // The Xtream password is typed as it is; inside an address it is percent-encoded.
      text = btn.dataset.secret === '{password}' ? password : fill(btn.dataset.secret, password);
    }
    await copyText(text);
    showToast(`${btn.dataset.label} copied.`);
  }

  async function revealAddress(btn) {
    const value = $('[data-secret-text]', btn.closest('.of-conn'));
    const shown = btn.dataset.shown === '1';
    const template = value.dataset.secretText;
    // What the server drew, kept so hiding puts back exactly that.
    if (value.dataset.masked === undefined) value.dataset.masked = value.textContent;
    if (shown) value.textContent = value.dataset.masked;
    // The Xtream password is shown as it is typed; inside an address it is percent-encoded.
    else if (template === '{password}') value.textContent = await fetchPassword(btn);
    else value.textContent = fill(template, await fetchPassword(btn));
    btn.dataset.shown = shown ? '' : '1';
    btn.innerHTML = icon(shown ? 'reveal' : 'conceal');
    btn.setAttribute('aria-label', `${shown ? 'Show' : 'Hide'} the password`);
  }

  /* ---- Actions ---------------------------------------------------------------------------- */
  async function setPower(to) {
    if (to === 'off') {
      const n = Number($('#of-state').dataset.watching) || 0;
      const ok = await confirmModal({
        title: 'Turn off the IPTV output?',
        message: 'No IPTV player can connect until it is turned on again.',
        consequence: n ? `${players(n)} watching right now ${n === 1 ? 'is' : 'are'} cut.` : '',
        confirmLabel: 'Turn off',
      });
      if (!ok) return;
    }
    await post(FIELD_URL, { path: 'integrations.output_feed.enabled', value: to === 'on' });
    await refresh();
    if (to === 'on') showToast('The IPTV output is on.');
    return true;
  }

  // The Settings tab's first row: the same as Turn on in the banner, and Turn off asks first.
  async function powerSwitch(input) {
    const to = input.checked ? 'on' : 'off';
    let done = false;
    try {
      done = await setPower(to);
    } catch (err) {
      fail(err);
    }
    if (!done) input.checked = !input.checked;
  }

  async function setAccount(input) {
    const name = input.dataset.name;
    const allow = input.checked;
    try {
      const d = await post(`/api/iptv-output/accounts/${input.dataset.id}`, { allow });
      await refresh(CARDS);
      if (allow) showToast(`The IPTV output may play from ${name} again.`);
      else {
        showToast(`The IPTV output no longer plays from ${name}.${d.cut ? ` ${players(d.cut)} playing from it ${d.cut === 1 ? 'was' : 'were'} cut.` : ''}`,
          { type: d.cut ? 'warning' : 'success' });
      }
    } catch (err) {
      input.checked = !allow;
      fail(err);
    }
  }

  async function setHeld(select) {
    const n = Number(select.value);
    const name = select.dataset.name;
    try {
      await post(`/api/iptv-output/accounts/${select.dataset.id}`, { held: n });
      await refresh(CARDS);
      showToast(n ? `Saved. Recordings now leave ${n} connection${n === 1 ? '' : 's'} of ${name} alone.`
        : `Saved. Recordings may use every connection of ${name}.`);
    } catch (err) {
      fail(err);
      refresh(CARDS);
    }
  }

  // The Settings card: each row saves its own key through the Settings page's own route,
  // which is the one validator of these keys.
  async function saveSetting(el) {
    const path = el.dataset.settingPath;
    const box = el.type === 'checkbox';
    let value = box ? el.checked : el.value;
    if (el.type === 'number') {
      value = Math.round(Number(el.value));
      if (!Number.isFinite(value) || el.value.trim() === '') { refresh(); return; }
      if (el.min !== '') value = Math.max(Number(el.min), value);
      if (el.max !== '') value = Math.min(Number(el.max), value);
    }
    const mode = path.endsWith('.mode');
    try {
      const d = await post(FIELD_URL, { path, value });
      if (!box) el.value = value;
      const row = el.closest('.frow');
      if (row && typeof d.changed_from_default === 'boolean') {
        if (d.changed_from_default) row.dataset.changed = 'true';
        else delete row.dataset.changed;
      }
      await refresh(mode ? ALL : STATE_ONLY);
      if (mode) {
        const said = {
          proxy: 'Saved. Plays now go through ChannelBin.',
          mixed: 'Saved. Merged channels and sports channels now go through ChannelBin, and the rest straight to your IPTV provider.',
          redirect: 'Saved. An IPTV player is now sent straight to your IPTV provider.',
        };
        if (!(value in said)) throw new Error(`Unknown feed mode "${value}"`);
        showToast(said[value]);
      } else showToast(`Saved. ${el.dataset.label}: ${box ? (value ? 'on' : 'off') : value}.`);
    } catch (err) {
      fail(err);
      if (box) el.checked = !value;
      refresh();   // the field goes back to what is stored
    }
  }

  // Stored as the version the page was handed, so a release with a new notice shows it again.
  async function hideAddressNotice(btn) {
    await jsonFetch(`/api/user-prefs/${btn.dataset.pref}`, {
      method: 'POST',
      body: JSON.stringify({ value: Number(btn.dataset.version) }),
    });
    refresh(CARDS);
  }

  /* ---- Picture-in-picture channels (static/js/pip-setup.js is the setup dialog) ---------- */
  const reloads = 'An IPTV player shows it the next time it reloads its channel list.';
  const cutNote = (n) => (n ? ` ${players(n)} watching it ${n === 1 ? 'was' : 'were'} cut.` : '');
  const changingNote = (n) => (n ? ` ${players(n)} watching it ${n === 1 ? 'sees' : 'see'} the change within a few seconds.` : '');
  const keptNote = (n) => (n ? ` ${players(n)} watching it ${n === 1 ? 'keeps' : 'keep'} the picture ${n === 1 ? 'it has' : 'they have'} until ${n === 1 ? 'it tunes' : 'they tune'} in again.` : '');

  async function pipSaved(d, creating) {
    await refresh(CARDS);
    if (creating) {
      showToast(d.num ? `${d.name} is on the output as channel ${d.num}${d.swapped_num ? `, and its swapped copy as ${d.swapped_num}` : ''}. ${reloads}`
        : `${d.name} is created. It is on the output once the IPTV output is turned on.`);
    } else {
      showToast(d.kept || d.changing ? `Saved.${changingNote(d.changing)}${keptNote(d.kept)}${cutNote(d.cut)}` : `Saved. ${d.name} shows it the next time a TV tunes in.${cutNote(d.cut)}`);
    }
  }

  const pipSetup = (tr) => guarded(openPipSetup)(tr ? JSON.parse(tr.dataset.spec) : null, { onSaved: guarded(pipSaved) });

  async function pipSwap(tr) {
    const d = await post(`/api/iptv-output/pip/${tr.dataset.pip}/swap`);
    await refresh(CARDS);
    showToast(`Swapped the two pictures of ${d.name}.${changingNote(d.changing)}${keptNote(d.kept)}`);
  }

  async function pipClear(tr) {
    const name = tr.dataset.name;
    const ok = await confirmModal({
      title: `Clear ${name}?`,
      message: `${name} stays on the output with nothing set up, and a TV on it gets a card saying so.`,
      confirmLabel: 'Clear',
    });
    if (!ok) return;
    const d = await post(`/api/iptv-output/pip/${tr.dataset.pip}/clear`);
    await refresh(CARDS);
    showToast(`${name} is cleared.${d.moved ? ` ${players(d.moved)} watching it ${d.moved === 1 ? 'is' : 'are'} being moved to its card.` : ''}${cutNote(d.cut)}`);
  }

  async function pipRemove(tr) {
    const name = tr.dataset.name;
    const twin = tr.querySelector('[data-act="pip-twin"]').checked;
    const n = Number(tr.dataset.watching) || 0;
    const ok = await confirmModal({
      title: `Remove ${name} from the output?`,
      message: `${name}${twin ? ' and its swapped copy leave' : ' leaves'} the channel list IPTV players get, and what it was set up to show is deleted.`,
      consequence: `A player still shows it until it reloads its channel list.${n ? ` ${players(n)} watching it right now ${n === 1 ? 'is' : 'are'} cut.` : ''}`,
      confirmLabel: 'Remove',
      danger: true,
    });
    if (!ok) return;
    const d = await jsonFetch(`/api/iptv-output/pip/${tr.dataset.pip}`, { method: 'DELETE' });
    await refresh(CARDS);
    showToast(`${name} is removed from the output.${cutNote(d.cut)}`);
  }

  async function pipTwin(input) {
    const tr = input.closest('tr');
    const on = input.checked;
    try {
      const d = await post(`/api/iptv-output/pip/${tr.dataset.pip}/swapped-copy`, { on });
      await refresh(CARDS);
      showToast(on ? (d.swapped_num ? `${tr.dataset.twin} is on the output as channel ${d.swapped_num}. ${reloads}` : `${tr.dataset.twin} is offered once ${tr.dataset.name} is on the output.`)
        : `${tr.dataset.twin} left the output.${cutNote(d.cut)}`);
    } catch (err) {
      input.checked = !on;
      fail(err);
    }
  }

  /* ---- Logins (dev/changelog/1760, 1781) ------------------------------------------------- */
  const loginPassword = (tr) => passwordOf(tr.dataset.login);
  // A username suggested from the name while the person has not typed one of their own: what
  // login_problem() takes, kept short for a remote.
  const suggestUser = (name) => name.toLowerCase().replace(/[^a-z0-9]+/g, '').slice(0, 20);
  const loginCutNote = (n) => (n ? ` ${n === 1 ? 'Its play was' : `Its ${n} plays were`} ended.` : '');

  function openLoginForm(tr) {
    const editing = Boolean(tr);
    const card = $('#of-logins');
    const min = Number(card.dataset.min);
    const max = Number(card.dataset.max);
    const checked = (on) => (on ? ' checked' : '');
    // A new login is a guest's, except the first one, which is the owner's (dev/changelog/2322).
    const guest = editing ? Boolean(tr.dataset.guest) : !card.dataset.first;
    const guestMove = editing ? tr.dataset.guestMove : 'set';
    const optionsOf = (list, now) => list.map((o) => `<option value="${o.code}"${o.code === now ? ' selected' : ''}>${escHtml(o.label)}</option>`).join('');
    const body = `<div class="of-login"><p>${editing
      ? 'A new username or password cuts any play on this login now, and its IPTV player is refused until the new one is typed into it.'
      : 'The server address goes into the IPTV player with this username and password. Short is easier to type with a remote, but a login used from outside your home network should be long: the password filled in here is.'}</p>
      <label for="of-l-name">Who it is for</label>
      <input class="form-control" id="of-l-name" value="${escHtml(editing ? tr.dataset.name : '')}" autocomplete="off" maxlength="100">
      <label for="of-l-user">Username</label>
      <input class="form-control" id="of-l-user" value="${escHtml(editing ? tr.dataset.user : '')}" autocomplete="off" maxlength="60">
      <label for="of-l-pass">Password</label>
      <input class="form-control" id="of-l-pass" autocomplete="off" maxlength="60" value="${editing ? '' : escHtml(card.dataset.password)}"${editing ? ' placeholder="Leave empty to keep the password it has"' : ''}>
      <label for="of-l-streams">Streams at once</label>
      <input class="form-control" id="of-l-streams" type="number" min="${min}" max="${max}" value="${editing ? tr.dataset.streams : 1}">
      <p class="card-note">Letters and numbers only keeps it easy to type on a TV. The password is kept as typed, so this page can show it back to you.</p></div>
      <label class="check-row"><input type="checkbox" id="of-l-direct"${checked(editing && tr.dataset.direct)}> <span>Plays straight from your IPTV provider at home
        <span class="text-muted">In redirect and mixed mode its IPTV player is sent to your provider's own stream, which hands it your provider login. Only for your own players. On the public port it always plays through ChannelBin.</span></span></label>
      <label class="check-row"><input type="checkbox" id="of-l-whole"${checked(editing && tr.dataset.whole)}> <span>Tell its IPTV player the whole reason a play is refused
        <span class="text-muted">The reason can name your pages, settings and folders. Off, its player is told only what kind of refusal it was, and the whole reason is still on the Activity tab. On the public port it is always told only the kind.</span></span></label>
      <label class="check-row"><input type="checkbox" id="of-l-record"${checked(editing && tr.dataset.record)}> <span>TVs on this login can record
        <span class="text-muted">A ChannelBin TV paired on this login can record a program or a game, and cancel a recording made from one of its TVs. A recording it makes counts as one of the login's streams while it records.</span></span></label>
      <label class="check-row"><input type="checkbox" id="of-l-watch"${checked(editing && tr.dataset.watch)}> <span>TVs on this login can watch recordings
        <span class="text-muted">A ChannelBin TV paired on this login lists and plays every recording here, not only those from its own channels.</span></span></label>
      <label class="check-row"><input type="checkbox" id="of-l-rewind"${checked(!editing || tr.dataset.rewind)}> <span>TVs on this login can pause and rewind live TV
        <span class="text-muted">Only while "Pause and rewind live TV" is on, on the Settings tab. A paused TV holds its connection until it plays again, which it does by itself after the minutes kept.</span></span></label>
      <div class="of-login">
        <label for="of-l-ask">Ask "Are you still watching?" after (hours)</label>
        <input class="form-control" id="of-l-ask" type="number" min="0" step="any" value="${editing ? Number((tr.dataset.askAfter / 60).toFixed(2)) : 4}">
        <p class="card-note">Counted from the last time someone at the ChannelBin TV changed the channel or said they were still watching. If nobody answers within 5 minutes the channel stops, so a TV left on does not hold a connection all night. 0 never asks. IPTV players like TiviMate are never asked.</p>
      </div>
      <label class="check-row"><input type="checkbox" id="of-l-guest"${checked(guest)}> <span>Guest
        <span class="text-muted">For someone other than you. You decide what the ChannelBin TVs paired on this login may change for everyone.</span></span></label>
      <div class="of-login" id="of-l-guest-more"${guest ? '' : ' hidden'}>
        <label for="of-l-guest-move">When something is wrong with a channel, its TVs can</label>
        <select class="form-control" id="of-l-guest-move">${optionsOf([
    { code: 'off', label: 'Do nothing' },
    { code: 'set', label: 'Switch channel, with the answer I pick' },
    { code: 'choose', label: 'Switch channel, and pick the answer' },
  ], guestMove)}</select>
        <div id="of-l-guest-answer"${guestMove === 'set' ? '' : ' hidden'}>
          <label for="of-l-guest-keep">Avoid the channel for</label>
          <select class="form-control" id="of-l-guest-keep">${optionsOf(JSON.parse(card.dataset.guestKeeps), editing ? tr.dataset.guestKeep : 'game')}</select>
          <p class="card-note">Saved for everyone, as if you had answered it yourself. Just this play saves nothing, and is also used when you pick a game answer and what is on is not a game.</p>
        </div>
        <p class="card-note" id="of-l-guest-wide"${guestMove === 'choose' ? '' : ' hidden'}>Their answers are saved for everyone: they can stop a channel being used for games, or hide it.</p>
      </div>`;
    const overlay = buildModal({
      title: editing ? `Change ${tr.dataset.name}'s login` : 'Add a login',
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: editing ? 'Save' : 'Add', class: 'btn btn-primary', onClick: (close) => {
          const data = {
            name: $('#of-l-name', overlay).value.trim(),
            username: $('#of-l-user', overlay).value.trim(),
            max_streams: Number($('#of-l-streams', overlay).value),
            provider_direct: $('#of-l-direct', overlay).checked,
            full_refusals: $('#of-l-whole', overlay).checked,
            can_record: $('#of-l-record', overlay).checked,
            can_watch_recordings: $('#of-l-watch', overlay).checked,
            can_rewind: $('#of-l-rewind', overlay).checked,
            // Left empty is not 0, which means never: null is refused with a sentence.
            ask_after_minutes: $('#of-l-ask', overlay).value === '' ? null : Math.round(Number($('#of-l-ask', overlay).value) * 60),
            is_guest: $('#of-l-guest', overlay).checked,
            guest_move: $('#of-l-guest-move', overlay).value,
            guest_move_keep: $('#of-l-guest-keep', overlay).value,
          };
          const password = $('#of-l-pass', overlay).value;
          if (password || !editing) data.password = password;
          const url = editing ? `/api/iptv-output/logins/${tr.dataset.login}` : '/api/iptv-output/logins';
          post(url, data).then((d) => {
            close();
            // The first login brings the other cards with it.
            return refresh(d.first ? ALL : CARDS).then(() => showToast(editing
              ? `Saved.${loginCutNote(d.ended)}`
              : d.first ? `Login added for ${data.name}. Turn the output on when you are ready.`
                : `Login added for ${data.name}. Copy the details to send from its menu.`));
          }).catch(fail);
          return false;
        } },
      ],
    });
    $('#of-l-guest', overlay).addEventListener('change', (e) => { $('#of-l-guest-more', overlay).hidden = !e.target.checked; });
    $('#of-l-guest-move', overlay).addEventListener('change', (e) => {
      $('#of-l-guest-answer', overlay).hidden = e.target.value !== 'set';
      $('#of-l-guest-wide', overlay).hidden = e.target.value !== 'choose';
    });
    if (!editing) {
      const name = $('#of-l-name', overlay);
      const user = $('#of-l-user', overlay);
      name.addEventListener('input', () => { if (!user.dataset.typed) user.value = suggestUser(name.value); });
      user.addEventListener('input', () => { user.dataset.typed = '1'; });
    }
  }

  async function setLoginOn(input) {
    const tr = input.closest('[data-login]');
    const on = input.checked;
    try {
      const d = await post(`/api/iptv-output/logins/${tr.dataset.login}`, { enabled: on });
      await refresh(CARDS);
      showToast(on ? `${tr.dataset.name} can log in again.` : `${tr.dataset.name} can no longer log in.${loginCutNote(d.ended)}`,
        { type: !on && d.ended ? 'warning' : 'success' });
    } catch (err) {
      input.checked = !on;
      fail(err);
    }
  }

  async function deleteLogin(tr) {
    const n = Number(tr.dataset.playing) || 0;
    const last = $$('#of-logins tr[data-login]').length === 1;
    const ok = await confirmModal({
      title: `Delete ${tr.dataset.name}'s login?`,
      message: `The username ${tr.dataset.user} stops working, and its IPTV player is refused the next time it asks for anything.`,
      consequence: `Its plays on the Activity tab stay.${tr.dataset.arranged ? ' The names, categories and orders arranged for it alone go.' : ''}${n ? ` ${players(n)} watching on it right now ${n === 1 ? 'is' : 'are'} cut.` : ''}${last ?' It is the last login, so the IPTV output is turned off too.' : ''} To stop it for a while instead, turn it off.`,
      confirmLabel: 'Delete',
      danger: true,
    });
    if (!ok) return;
    const d = await jsonFetch(`/api/iptv-output/logins/${tr.dataset.login}`, { method: 'DELETE' });
    // The last login takes the other cards with it, as the first one brings them.
    await refresh(d.last ? ALL : CARDS);
    showToast(`${tr.dataset.name}'s login is deleted.${loginCutNote(d.ended)}${d.turned_off
      ? ' It was the last login, so the IPTV output is turned off until you add one and turn it on.' : ''}`);
  }

  async function revealLogin(btn) {
    const tr = btn.closest('[data-login]');
    const value = $('[data-secret-text]', btn.closest('.of-pw'));
    const shown = btn.dataset.shown === '1';
    if (value.dataset.masked === undefined) value.dataset.masked = value.textContent;
    value.textContent = shown ? value.dataset.masked : await loginPassword(tr);
    btn.dataset.shown = shown ? '' : '1';
    btn.innerHTML = icon(shown ? 'reveal' : 'conceal');
    btn.setAttribute('aria-label', `${shown ? 'Show' : 'Hide'} the password`);
  }

  async function copyLogin(tr) {
    const password = await loginPassword(tr);
    const server = $('#of-logins').dataset.server;
    await copyText(`Server address: ${server}\nUsername: ${tr.dataset.user}\nPassword: ${password}\n`
      + 'Add it in your IPTV player as an Xtream Codes account.');
    showToast(`The details for ${tr.dataset.name} are copied. They hold the password, so send them only to that person.`);
  }

  /* ---- A login's channels (dev/changelog/1764) ------------------------------------------- */
  async function chooseChannels(tr) {
    const d = await jsonFetch(`/api/iptv-output/logins/${tr.dataset.login}/channels`);
    const picked = new Set(d.picked);
    // Grouped by category in the output's own order, which is the order a player lists them.
    const byCat = new Map();
    d.rows.forEach((r) => {
      if (!byCat.has(r.category)) byCat.set(r.category, []);
      byCat.get(r.category).push(r);
    });
    // A search matches the category too, since a provider's category names its channels.
    const rowHtml = (r) => `<label class="check-row" data-hay="${escHtml(`${r.name} ${r.sent_as || ''} ${r.category}`.toLowerCase())}">`
      + `<input type="checkbox" value="${r.id}"${picked.has(r.id) ? ' checked' : ''}> <span>${escHtml(r.name)}`
      + `${r.sent_as ? ` <span class="text-muted">sent as ${escHtml(r.sent_as)}</span>` : ''}`
      + `${r.swapped ? ' <span class="text-muted">and its swapped copy</span>' : ''}`
      // A league's numbered channels are one choice, its id the league's pick (dev/changelog/1842).
      + `${r.league ? ` <span class="text-muted">${escHtml(r.league)}</span>` : ''}`
      + `${r.off ? ` <span class="text-warning">${escHtml(r.off)}</span>` : ''}</span></label>`;
    const list = Array.from(byCat, ([cat, rows]) => `<div data-lu-cat><div class="of-lu-head">${escHtml(cat)}</div>`
      + `${rows.map(rowHtml).join('')}</div>`).join('');
    // Not inside .of-login, whose block labels would undo .check-row's line.
    // The mode's radio values are the server's own words for it (output_feed.LINEUP_*).
    const checked = (mode) => (d.mode === mode ? ' checked' : '');
    const body = `<div>
      <label class="fp-radio"><input type="radio" name="of-lu-mode" value="all"${checked('all')}> Everything on the output
        <span class="text-muted">Every channel you offer, and any you add to the output later.</span></label>
      <label class="fp-radio"><input type="radio" name="of-lu-mode" value="only"${checked('only')}> Only the channels I pick
        <span class="text-muted">A channel added to the output later is not added here, except a numbered channel of a league you picked, or a channel that joins the channel collection of a category you picked. A picture-in-picture channel shows its two pictures whatever channels they come from.</span></label>
      <label class="fp-radio"><input type="radio" name="of-lu-mode" value="except"${checked('except')}> Everything except the channels I pick
        <span class="text-muted">A channel added to the output later is included. A picture-in-picture channel you pick here takes its swapped copy with it.</span></label>
      <div class="of-lu-pick"${d.mode === 'all' ? ' hidden' : ''}>
        <div class="of-lu-tools"><input class="search" type="search" placeholder="Search channels" aria-label="Search channels">
          <button class="btn btn-sm" type="button" data-lu="all">Pick all shown</button><button class="btn btn-sm" type="button" data-lu="none">Clear all shown</button>
          <span class="of-lu-n"></span></div>
        <div class="of-lu-list">${list || '<p class="card-note">The output has no channels yet.</p>'}</div>
      </div>
      <p class="card-note">Their IPTV player shows the change the next time it loads its channel list. A play of a channel you take out is cut now.</p></div>`;
    const overlay = buildModal({
      title: `Channels for ${tr.dataset.name}`,
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          const mode = $('input[name="of-lu-mode"]:checked', overlay).value;
          const ids = boxes().filter((b) => b.checked).map((b) => Number(b.value));
          if (mode !== 'all' && !ids.length) {
            showToast(mode === 'except' ? 'Pick at least one channel to leave out, or choose Everything on the output.'
              : 'Pick at least one channel, or turn the login off.', { type: 'error' });
            return false;
          }
          const body = { lineup: mode === 'only' ? ids : null, lineup_except: mode === 'except' ? ids : null };
          const said = {
            all: 'gets every channel on the output.',
            only: 'gets the channels you picked.',
            except: 'gets every channel on the output except the ones you picked.',
          };
          post(`/api/iptv-output/logins/${tr.dataset.login}`, body).then((res) => {
            close();
            // No count here: the card counts what the player lists, which a picture-in-picture
            // pick (two channels) and a pick off the output make differ from the ticks.
            return refresh(CARDS).then(() => showToast(`${tr.dataset.name} ${said[mode]}${loginCutNote(res.ended)}`));
          }).catch(fail);
          return false;
        } },
      ],
    });
    const boxes = () => $$('.of-lu-list input[type="checkbox"]', overlay);
    const shown = () => boxes().filter((b) => !b.closest('label').hidden);
    const count = () => {
      const n = boxes().filter((b) => b.checked).length;
      $('.of-lu-n', overlay).textContent = `${n} picked`;
    };
    $$('input[name="of-lu-mode"]', overlay).forEach((r) => r.addEventListener('change', () => {
      $('.of-lu-pick', overlay).hidden = r.value === 'all';
    }));
    $('.of-lu-tools .search', overlay).addEventListener('input', (e) => {
      const q = e.target.value.trim().toLowerCase();
      $$('[data-lu-cat]', overlay).forEach((cat) => {
        let any = false;
        $$('label[data-hay]', cat).forEach((label) => {
          label.hidden = Boolean(q) && !label.dataset.hay.includes(q);
          any = any || !label.hidden;
        });
        cat.hidden = !any;
      });
    });
    $$('[data-lu]', overlay).forEach((btn) => btn.addEventListener('click', () => {
      shown().forEach((b) => { b.checked = btn.dataset.lu === 'all'; });
      count();
    }));
    $('.of-lu-list', overlay).addEventListener('change', count);
    count();
  }

  /* ---- A login's accounts (dev/changelog/1765) ------------------------------------------- */
  async function chooseAccounts(tr) {
    const d = await jsonFetch(`/api/iptv-output/logins/${tr.dataset.login}/accounts`);
    const picked = new Set(d.picked);
    const rowHtml = (a) => `<label class="check-row"><input type="checkbox" value="${a.id}"${picked.has(a.id) ? ' checked' : ''}> `
      + `<span>${escHtml(a.name)}${a.on_output ? '' : ' <span class="text-muted">Not one of the output\'s accounts</span>'}</span></label>`;
    const body = `<div>
      <label class="fp-radio"><input type="radio" name="of-la-mode" value="output"${d.own ? '' : ' checked'}> The IPTV output's accounts
        <span class="text-muted">The ones switched on under Accounts it plays from, on the Overview, and whatever that list becomes later.</span></label>
      <label class="fp-radio"><input type="radio" name="of-la-mode" value="pick"${d.own ? ' checked' : ''}> Only the accounts I pick
        <span class="text-muted">These take the place of the output's list for this login, so one the output leaves out can be picked here. Its IPTV player does not list picture-in-picture channels: their pictures are shared by everyone watching and come from the output's accounts.</span></label>
      <div class="of-la-pick"${d.own ? '' : ' hidden'}>${d.accounts.map(rowHtml).join('') || '<p class="card-note">There are no accounts yet.</p>'}</div>
      <p class="card-note">Their IPTV player shows the change the next time it loads its channel list. A play from an account you take out is cut now. A recording still takes a connection from any of these plays when it needs one.</p></div>`;
    const overlay = buildModal({
      title: `Accounts for ${tr.dataset.name}`,
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          const output = $('input[name="of-la-mode"]:checked', overlay).value === 'output';
          const ids = $$('.of-la-pick input[type="checkbox"]', overlay).filter((b) => b.checked).map((b) => Number(b.value));
          if (!output && !ids.length) {
            showToast("Pick at least one account, or use the IPTV output's accounts.", { type: 'error' });
            return false;
          }
          post(`/api/iptv-output/logins/${tr.dataset.login}`, { accounts: output ? null : ids }).then((res) => {
            close();
            return refresh(CARDS).then(() => showToast(`${output ? `${tr.dataset.name} plays from the IPTV output's accounts.`
              : `${tr.dataset.name} plays only from the accounts you picked.`}${loginCutNote(res.ended)}`));
          }).catch(fail);
          return false;
        } },
      ],
    });
    $$('input[name="of-la-mode"]', overlay).forEach((r) => r.addEventListener('change', () => {
      $('.of-la-pick', overlay).hidden = r.value === 'output';
    }));
  }

  async function clearLockout(btn) {
    const address = btn.dataset.address;
    const d = await post('/api/iptv-output/lockouts/clear', { address });
    await refresh(CARDS);
    showToast(d.cleared
      ? `${address} can try again now. A player still holding a wrong password is locked out again after a few more tries.`
      : `${address} was not locked out any more.`);
  }

  /* ---- TVs paired through the player API (dev/changelog/2292) ----------------------------- */
  async function setTvApi(input) {
    const on = input.checked;
    const n = $$('#of-tvs [data-tv]').reduce((sum, row) => sum + (Number(row.dataset.playing) || 0), 0);
    if (!on && n) {
      const ok = await confirmModal({
        title: 'Stop letting ChannelBin TV apps connect?',
        message: 'Every paired TV is refused until this is turned on again. They stay paired.',
        consequence: `${n === 1 ? 'The play' : `${n} plays`} on a paired TV right now ${n === 1 ? 'is' : 'are'} cut.`,
        confirmLabel: 'Turn off',
        danger: true,
      });
      if (!ok) { input.checked = true; return; }
    }
    try {
      await post(FIELD_URL, { path: 'integrations.player_api.enabled', value: on });
      await refresh(CARDS);
      showToast(on ? 'ChannelBin TV apps can connect. Add a TV with the code it shows.' : 'ChannelBin TV apps can no longer connect.');
    } catch (err) {
      input.checked = !on;
      fail(err);
    }
  }

  // `code` is filled in when the page was opened from the QR code a TV shows.
  function openTvForm(code = '') {
    const card = $('#of-tvs');
    const logins = JSON.parse(card.dataset.logins || '[]');
    const body = `<div class="of-login"><p>Open the ChannelBin TV app on the TV and type this server's address into it. It shows a code, which lasts 10 minutes and works once.</p>
      <label for="of-tv-code">The code on the TV</label>
      <input class="form-control" id="of-tv-code" value="${escHtml(code)}" autocomplete="off" autocapitalize="characters" maxlength="12">
      <label for="of-tv-name">A name for the TV</label>
      <input class="form-control" id="of-tv-name" placeholder="Living room" autocomplete="off" maxlength="${Number(card.dataset.nameMax)}">
      <label for="of-tv-login">It watches as</label>
      <select class="form-control" id="of-tv-login">${logins.map((l) => `<option value="${l.id}">${escHtml(l.name)}</option>`).join('')}</select>
      <p class="card-note">The TV gets that login's channels, accounts and stream limit. Several TVs can share a login.</p>
      <div id="of-tv-copy" hidden><label for="of-tv-from">Start with the settings of</label>
      <select class="form-control" id="of-tv-from"></select>
      <p class="card-note">How the channels are shown and what the TV guide says. After that each TV keeps its own.</p></div></div>`;
    const overlay = buildModal({
      title: 'Add a TV',
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Add', class: 'btn btn-primary', onClick: (close) => {
          const data = {
            code: $('#of-tv-code', overlay).value.trim(),
            name: $('#of-tv-name', overlay).value.trim(),
            login_id: Number($('#of-tv-login', overlay).value),
          };
          const from = $('#of-tv-from', overlay).value;
          if (from) data.settings_from = Number(from);
          post('/api/iptv-output/tvs', data).then((d) => {
            close();
            return refresh(CARDS).then(() => showToast(`${d.name} is paired. It connects by itself in a few seconds.`));
          }).catch(fail);
          return false;
        } },
      ],
    });
    // Only a TV on the login picked can be copied, and only one that has said what it shows.
    const offerCopies = () => {
      const login = $('#of-tv-login', overlay).value;
      const from = $$('#of-tvs [data-tv]').filter((r) => r.dataset.hasSettings && r.dataset.loginId === login);
      $('#of-tv-from', overlay).innerHTML = '<option value="">Its own</option>'
        + from.map((r) => `<option value="${r.dataset.tv}">${escHtml(r.dataset.name)}</option>`).join('');
      $('#of-tv-copy', overlay).hidden = !from.length;
    };
    $('#of-tv-login', overlay).addEventListener('change', offerCopies);
    offerCopies();
    $(code ? '#of-tv-name' : '#of-tv-code', overlay).focus();
  }

  function renameTv(row) {
    const card = $('#of-tvs');
    const overlay = buildModal({
      title: `Rename ${row.dataset.name}`,
      body: `<div class="of-login"><label for="of-tv-rename">Name</label>
        <input class="form-control" id="of-tv-rename" value="${escHtml(row.dataset.name)}" autocomplete="off" maxlength="${Number(card.dataset.nameMax)}">
        <p class="card-note">A play already running keeps the old name until it ends.</p></div>`,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          post(`/api/iptv-output/tvs/${row.dataset.tv}`, { name: $('#of-tv-rename', overlay).value.trim() }).then((d) => {
            close();
            return refresh(CARDS).then(() => showToast(`Renamed to ${d.name}.`));
          }).catch(fail);
          return false;
        } },
      ],
    });
  }

  // What the TV is set to show, in the words of the app on it (dev/changelog/2380). Only what is
  // changed here is sent: someone at the TV may be changing something else.
  async function tvSettings(row) {
    const url = `/api/iptv-output/tvs/${row.dataset.tv}/settings`;
    const { name, settings } = await jsonFetch(url);
    const control = (s, i) => (s.kind === 'switch'
      ? `<label class="switch"><input type="checkbox" data-setting="${i}"${s.value ? ' checked' : ''} aria-label="${escHtml(s.label)}"><span class="knob"></span></label>`
      : `<select data-setting="${i}" aria-label="${escHtml(s.label)}">${s.choices.map((c, n) => `<option value="${n}"${c.value === s.value ? ' selected' : ''}>${escHtml(c.label)}</option>`).join('')}</select>`);
    const groups = new Map();
    settings.forEach((s, i) => {
      if (!groups.has(s.group)) groups.set(s.group, []);
      groups.get(s.group).push(fieldRow({ label: escHtml(s.label), meta: escHtml(s.about), control: control(s, i) }));
    });
    const body = Array.from(groups, ([group, rows]) => `<div class="gd-fset">${group ? `<div class="gd-fset-head">${escHtml(group)}</div>` : ''}${rows.join('')}</div>`).join('');
    const overlay = buildModal({
      title: `TV settings: ${name}`,
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          const values = {};
          $$('[data-setting]', overlay).forEach((el) => {
            const s = settings[Number(el.dataset.setting)];
            const now = s.kind === 'switch' ? el.checked : s.choices[Number(el.value)].value;
            if (now !== s.value) values[s.key] = now;
          });
          if (!Object.keys(values).length) { close(); return true; }
          post(url, { values }).then((d) => {
            close();
            showToast(d.on_now ? `Saved. ${d.name} shows it in a few seconds.` : `Saved. ${d.name} shows it when ChannelBin TV is next opened there.`);
          }).catch(fail);
          return false;
        } },
      ],
    });
    const first = $('[data-setting]', overlay);
    if (first) first.focus();
  }

  async function removeTv(row) {
    const n = Number(row.dataset.playing) || 0;
    const ok = await confirmModal({
      title: `Remove ${row.dataset.name}?`,
      message: 'The app on that TV is refused from now on, until the TV is paired again with a new code. Its settings go with it: to start a new TV with them, add that one first.',
      consequence: n ? 'What it is playing right now is cut.' : '',
      confirmLabel: 'Remove',
      danger: true,
    });
    if (!ok) return;
    const d = await jsonFetch(`/api/iptv-output/tvs/${row.dataset.tv}`, { method: 'DELETE' });
    await refresh(CARDS);
    showToast(`${d.name} was removed.${d.ended ? ' Its play was ended.' : ''}`);
  }

  /* ---- Messages to the people watching (dev/changelog/2325) ------------------------------ */
  function openMessageForm() {
    const form = JSON.parse($('#of-tv-messages').dataset.form);
    const tvs = (n) => `${n} TV${n === 1 ? '' : 's'}`;
    let sending = false;
    const all = form.logins.reduce((sum, l) => sum + l.tvs, 0);
    const body = `<div class="of-login"><p>It shows over whatever is on, and stays until someone presses OK. Every TV shows it, even when someone has pressed OK on another.</p>
      <label for="of-msg-text">Message</label>
      <textarea class="form-control" id="of-msg-text" rows="3" maxlength="${form.max}" placeholder="Restarting in 5 minutes"></textarea></div>
      <label class="check-row"><input type="checkbox" id="of-msg-all" checked> <span>Everyone <span class="text-muted">${tvs(all)}</span></span></label>
      <div class="of-la-pick" id="of-msg-logins" hidden>${form.logins.map((l) => `<label class="check-row"><input type="checkbox" value="${l.id}"> <span>${escHtml(l.name)} <span class="text-muted">${tvs(l.tvs)}</span></span></label>`).join('')}</div>
      <div class="of-login"><label for="of-msg-keep">If a TV is off</label>
      <select class="form-control" id="of-msg-keep">${form.keeps.map((k) => `<option value="${k.code}">${escHtml(k.label)}</option>`).join('')}</select>
      <p class="card-note">A message only for TVs that are on now is taken down after an hour if nobody presses OK. One you keep also reaches a TV that is off: it shows when ChannelBin TV is next opened there.</p></div>`;
    const overlay = buildModal({
      title: 'Send a message',
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Send', class: 'btn btn-primary', onClick: (close) => {
          const text = $('#of-msg-text', overlay).value.trim();
          const everyone = $('#of-msg-all', overlay).checked;
          const picked = $$('#of-msg-logins input:checked', overlay).map((b) => Number(b.value));
          if (!text) { showToast('Write a message first.', { type: 'warning' }); return false; }
          if (!everyone && !picked.length) { showToast('Pick at least one login to send it to.', { type: 'warning' }); return false; }
          // A second press would send it twice.
          if (sending) return false;
          sending = true;
          post('/api/iptv-output/messages', {
            text, login_ids: everyone ? null : picked, keep: $('#of-msg-keep', overlay).value,
          }).then((d) => {
            close();
            const where = d.too_old < d.tvs ? `${d.too_old} of them` : d.tvs === 1 ? 'it' : 'all of them';
            const old = d.too_old ? ` The app on ${where} is too old to show it until it updates.` : '';
            return refresh(CARDS).then(() => showToast(`Sent to ${tvs(d.tvs)}.${old}`));
          }).catch(fail).finally(() => { sending = false; });
          return false;
        } },
      ],
    });
    $('#of-msg-all', overlay).addEventListener('change', (e) => { $('#of-msg-logins', overlay).hidden = e.target.checked; });
    $('#of-msg-text', overlay).focus();
  }

  async function openMessages() {
    const draw = async (into) => {
      const { messages } = await jsonFetch('/api/iptv-output/messages');
      into.innerHTML = messages.length ? messages.map((m) => `<div class="band-row side-row of-msg-row" data-message="${m.id}">
        <div class="row-lead"></div>
        <div class="row-main"><div class="row-name of-msg-text">${escHtml(m.text)}</div>
          <div class="row-sub">Sent ${escHtml(m.sent)}${m.shown ? ` · ${escHtml(m.shown)}` : ''}</div>
          ${m.tvs.length ? m.tvs.map((t) => `<div class="row-sub">${escHtml(t.name)} (${escHtml(t.login)}): ${escHtml(t.state)}</div>`).join('') : `<div class="row-sub">${escHtml(m.summary)}</div>`}</div>
        <div class="row-acts"><button class="btn btn-sm" data-msg-delete>Delete</button></div>
      </div>`).join('') : '<p class="card-note">No message has been sent.</p>';
    };
    const list = document.createElement('div');
    list.className = 'band-list';
    await draw(list);
    list.addEventListener('click', guarded(async (e) => {
      const btn = e.target.closest('[data-msg-delete]');
      if (!btn) return;
      const ok = await confirmModal({
        title: 'Delete this message?',
        message: 'It comes off any TV still showing it, and a TV that has not shown it yet never will.',
        confirmLabel: 'Delete',
        danger: true,
      });
      if (!ok) return;
      await jsonFetch(`/api/iptv-output/messages/${btn.closest('[data-message]').dataset.message}`, { method: 'DELETE' });
      await draw(list);
      await refresh(CARDS);
    }));
    buildModal({ title: 'Messages', body: list, footer: [{ label: 'Close', class: 'btn' }] });
  }

  // The picker is made for each upload and never sits in the card, which the timer rebuilds.
  function uploadTvApp() {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.apk,application/vnd.android.package-archive';
    input.addEventListener('change', guarded(async () => {
      const file = input.files[0];
      if (!file) return;
      const form = new FormData();
      form.append('app', file);
      view.uploading = true;
      applyUpload();
      try {
        const d = await jsonFetch('/api/iptv-output/tv-app', { method: 'POST', body: form });
        showToast(`ChannelBin TV ${d.version} is here. A TV that can update itself does when its app is next opened.`);
      } finally {
        view.uploading = false;
        await refresh(CARDS);
      }
    }));
    input.click();
  }

  async function removeTvApp() {
    const ok = await confirmModal({
      title: 'Remove the app update?',
      message: 'TVs keep the version they have and stop being offered this one.',
      confirmLabel: 'Remove',
      danger: true,
    });
    if (!ok) return;
    await jsonFetch('/api/iptv-output/tv-app', { method: 'DELETE' });
    await refresh(CARDS);
    showToast('The app update was removed.');
  }

  const guarded = (fn) => (...args) => Promise.resolve(fn(...args)).catch(fail);

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-act]');
    if (!t || t.tagName === 'INPUT' || t.tagName === 'SELECT') return;
    const act = t.dataset.act;
    if (act === 'copy') guarded(copyRow)(t);
    else if (act === 'reveal') guarded(revealAddress)(t);
    else if (act === 'power') guarded(setPower)(t.dataset.to);
    else if (act === 'sections') { if (sectionLayout) sectionLayout.open(); }
    else if (act === 'stop') stopPlay(t).then((asked) => { if (asked) refresh(CARDS); });
    else if (act === 'move-play') movePlay(t).then((asked) => { if (asked) refresh(CARDS); });
    else if (act === 'stop-using') stopUsingPast({ play: t.dataset.play, channel: t.dataset.channel, client: t.dataset.client, name: t.dataset.name });
    else if (act === 'preview') previewFrom(t);
    else if (act === 'tab') { view.tab = t.dataset.tab; applyTab(); }
    else if (act === 'hide-address-notice') guarded(hideAddressNotice)(t);
    else if (act === 'pip-add') pipSetup(null);
    else if (act === 'pip-setup') pipSetup(t.closest('tr'));
    else if (act === 'pip-swap') guarded(pipSwap)(t.closest('tr'));
    else if (act === 'pip-clear') guarded(pipClear)(t.closest('tr'));
    else if (act === 'pip-remove') guarded(pipRemove)(t.closest('tr'));
    else if (act === 'login-add') openLoginForm(null);
    else if (act === 'login-edit') openLoginForm(t.closest('[data-login]'));
    else if (act === 'login-delete') guarded(deleteLogin)(t.closest('[data-login]'));
    else if (act === 'login-reveal') guarded(revealLogin)(t);
    else if (act === 'login-copy') guarded(copyLogin)(t.closest('[data-login]'));
    else if (act === 'login-channels') guarded(chooseChannels)(t.closest('[data-login]'));
    else if (act === 'login-accounts') guarded(chooseAccounts)(t.closest('[data-login]'));
    else if (act === 'lockout-clear') guarded(clearLockout)(t);
    else if (act === 'tv-add') openTvForm();
    else if (act === 'tv-settings') guarded(tvSettings)(t.closest('[data-tv]'));
    else if (act === 'tv-rename') renameTv(t.closest('[data-tv]'));
    else if (act === 'tv-app-upload') uploadTvApp();
    else if (act === 'tv-message') openMessageForm();
    else if (act === 'tv-messages') guarded(openMessages)();
    else if (act === 'tv-app-remove') guarded(removeTvApp)();
    else if (act === 'tv-remove') guarded(removeTv)(t.closest('[data-tv]'));
  });
  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t.dataset.act === 'power-switch') powerSwitch(t);
    else if (t.dataset.act === 'account') setAccount(t);
    else if (t.dataset.act === 'held') setHeld(t);
    else if (t.dataset.act === 'pip-twin') pipTwin(t);
    else if (t.dataset.act === 'login-on') setLoginOn(t);
    else if (t.dataset.act === 'tv-api') guarded(setTvApi)(t);
    else if (t.dataset.act === 'conn-login') { view.login = t.value; applyLogin(); }
    else if (t.dataset.settingPath) saveSetting(t);
  });

  // Recent plays' chips and pager are links, so a new-tab click works. A plain click puts the
  // link in the address bar and swaps only that card, through the same queue as every other
  // swap: the card has one updater, and a timed swap can never land after it with the old
  // filter. (bindHistoryChips swaps outside any queue, which is why it is not used here.)
  document.addEventListener('click', (e) => {
    const link = e.target.closest('#of-recent a[data-hist], #of-recent a[data-hist-more]');
    if (!link || wantsNewTab(e)) return;
    e.preventDefault();
    window.history.replaceState(null, '', link.href);
    swap(['#of-recent']).catch(() => window.location.reload());
  });

  /* ---- The tabs and Customize this page (design/standard.md 4.4, 4.5) --------------------- */
  const VIEW = readBootJson('of-layout-boot', null);
  const FIRST_TAB = 'overview';
  const sectionLayout = VIEW ? initSectionLayout({
    config: { sections: VIEW.sections, sectionCols: VIEW.sectionCols, sectionPref: VIEW.sectionPref,
      sectionPrefPhone: VIEW.sectionPrefPhone },
    saveUrl: `/api/user-prefs/${VIEW.sectionsPrefKey}`,
    names: VIEW.sectionNames,
    perDevice: true,
    barBefore: document.getElementById('of-customize-slot'),
  }) : null;
  const tabStrip = document.getElementById('of-tabs');
  // goLinks: a card's link to another tab (a card's foot, the header's On chip) chooses it in
  // place.
  initTabs(tabStrip, {
    param: 'tab',
    goLinks: true,
    onSelect: (id) => {
      $$('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; });
      // Customize arranges the Overview's cards, so it shows on that tab alone.
      const cust = document.getElementById('of-customize');
      if (cust) cust.hidden = id !== FIRST_TAB;
      if (id !== FIRST_TAB && sectionLayout) sectionLayout.close();
    },
  });
  // A big number opens what it counts.
  bindNavClicks(document, (e) => {
    const tile = e.target.closest('.mtile[data-href]');
    return tile ? tile.dataset.href : null;
  });

  setInterval(liveTick, LIVE_MS);
  document.addEventListener('visibilitychange', liveTick);
  applyView();

  // Opened from the QR code a TV shows (`?pair=<code>`): the Add a TV dialog with the code in it.
  const pairCode = new URLSearchParams(window.location.search).get('pair');
  if (pairCode) {
    const here = new URL(window.location.href);
    here.searchParams.delete('pair');
    window.history.replaceState(null, '', here);
    if ($('#of-tvs [data-act="tv-add"]')) openTvForm(pairCode);
    else showToast('A TV can be added once "Let ChannelBin TV apps connect" is on, on the TVs card, and the IPTV output has a login.', { type: 'warning' });
  }
})();
