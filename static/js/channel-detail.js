// A channel's page (templates/channels/detail.html; design/standard.md, mockup 102,
// dev/changelog/2084 to 2086). Shared helpers (buildModal, fieldRow, escHtml, showToast,
// jsonFetch, initTabs) come from util.js and are never re-declared here.
(() => {
  'use strict';

  const C = window.CHANNEL_DETAIL;
  const byId = (id) => document.getElementById(id);

  function showActionError(msg) {
    const el = byId('cd-action-error');
    if (!el) return;
    el.textContent = msg;
    el.style.display = msg ? '' : 'none';
  }

  // ── Customize this page (design/standard.md 4.4): Overview's cards, a desktop and a phone
  //    each their own layout, a desktop's in two columns. The server drew the first paint with
  //    the same rules (#cd-layout-first), which this takes over from. The live refresh swaps
  //    whole cards and they keep their place (the layout is a stylesheet), so a swap only puts
  //    a card's tool strip back while someone is arranging.
  const LAY = readBootJson('cd-layout-data');
  const layoutHost = byId('cd-layout');
  let sectionLayout = null;
  if (LAY && layoutHost) {
    sectionLayout = initSectionLayout({
      config: { sections: LAY.sections, sectionCols: LAY.cols, sectionPref: LAY.pref,
        sectionPrefPhone: LAY.pref_phone },
      saveUrl: `/api/user-prefs/${LAY.key}`,
      names: LAY.names,
      perDevice: true,
      barBefore: layoutHost,
    });
    const first = byId('cd-layout-first');
    if (first) first.remove();
  }
  // Every card hidden is a state Customize can reach, so it gets a real answer.
  function allHidden() {
    const note = byId('cd-allhidden');
    if (!note || !layoutHost) return;
    const cards = [...layoutHost.querySelectorAll('[data-section]')];
    note.hidden = !cards.length || cards.some((c) => getComputedStyle(c).display !== 'none');
  }
  document.addEventListener('click', () => setTimeout(allHidden, 0));
  allHidden();

  // ── The Settings tab (design/standard.md 4.14, mockup 102): a Settings list, each setting
  //    saved as it changes, with a toast; a refused save puts the control back. The rows read
  //    one state object, which a save updates only once the server took it.
  const state = {
    profileId: C.defaultProfileId,
    adjustment: C.healthAdjustment,
    healthNote: C.healthNote,
    notes: C.notes,
    testEnabled: C.testEnabled,
    paceRealtime: C.paceRealtime,
    checks: (C.healthChecks || []).slice(),
  };
  const settingsCard = byId('cd-settings');
  let setView = settingsCard && settingsCard.dataset.view === 'advanced' ? 'advanced' : 'basic';

  const setBlock = (key, title, tier, rows, note = '') => `<div class="set-block" data-set-block="${key}" data-tier="${tier}">` +
    `<div class="band"><span class="band-name">${escHtml(title)}</span>${note ? `<span class="band-note">${escHtml(note)}</span>` : ''}` +
    `<span class="band-n"></span></div>${rows}</div>`;
  const paceOf = (v) => (v === null ? 'default' : (v ? 'on' : 'off'));

  const checksRow = () => settingRow({
    id: 'checks', tier: 'basic', label: 'Health checks',
    desc: state.checks.length
      ? `Tested by ${state.checks.map((n) => `<strong>${escHtml(n)}</strong>`).join(', ')}. A check's own page says which channels it tests.`
      : 'No health check tests this channel on a schedule, so a change at the provider would not be caught by itself.',
    control: '<button type="button" class="btn btn-sm" data-act="create-check">Create a check&hellip;</button>',
  });

  function renderSettingsTab() {
    const host = byId('cd-settings-body');
    if (!host) return;
    const profileOpts = ['<option value="">None</option>'].concat(C.profiles.map((p) =>
      `<option value="${p.id}"${p.id === state.profileId ? ' selected' : ''}>${escHtml(p.name)}</option>`)).join('');
    const paceOpts = [['default', `Default (${C.paceRealtimeDefault ? 'on' : 'off'})`], ['on', 'On'], ['off', 'Off']]
      .map(([v, l]) => `<option value="${v}"${v === paceOf(state.paceRealtime) ? ' selected' : ''}>${l}</option>`).join('');
    let h = settingsTierBar(setView, 0);
    h += setBlock('recording', 'Recording', 'basic',
      settingRow({
        id: 'profile', tier: 'basic', label: 'Default recording profile',
        desc: 'Picked first when you schedule this channel from the TV Guide; you can still change it for each recording.',
        def: 'None', changed: state.profileId != null,
        control: `<select id="cd-profile" aria-label="Default recording profile">${profileOpts}</select>`,
      }) +
      settingRow({
        id: 'pace', tier: 'advanced', label: 'Read at play speed',
        desc: 'Record no faster than the stream plays, the way a video player does. Most channels record the same ' +
          'either way; it helps a provider that answers every reconnect by sending its buffered video again. ' +
          'Default follows the setting in Settings. With Default and that setting off, a recording still switches ' +
          'this on by itself when the replay pattern shows up; Off stops that too.',
        def: 'Default', changed: state.paceRealtime !== null,
        control: `<select id="cd-pace" aria-label="Read at play speed">${paceOpts}</select>`,
      }));
    h += setBlock('health', 'Health', 'advanced',
      settingRow({
        id: 'adjust', tier: 'advanced', label: 'Manual score adjustment',
        desc: 'Moves the computed score up or down, from -100 to 100. The adjusted score is what ranks this channel ' +
          'against the others in its merged channel; at -100 it is tried last everywhere.',
        def: '0', changed: !!state.adjustment,
        control: `<input type="number" id="cd-adjust" min="-100" max="100" step="1" aria-label="Manual score adjustment" value="${state.adjustment}">`,
      }) +
      settingRow({
        id: 'adjust-note', tier: 'advanced', sub: true, label: 'Reason',
        desc: 'Why you adjusted it, shown under the score on Overview.',
        control: `<input type="text" id="cd-adjust-note" class="form-control" aria-label="Reason" value="${escHtml(state.healthNote || '')}">`,
      }), "This account's copy only");
    let testing = '';
    if (C.guideCheckJobId) {
      testing += settingRow({
        id: 'guide-check', tier: 'basic', label: 'Test with the guide check',
        desc: 'The automatic "TV Guide health check" tests one channel per guide row. Turn this off to leave this ' +
          'channel out of that run; it does not affect any health check you built yourself.',
        def: 'On', changed: !state.testEnabled,
        control: `<label class="switch"><input type="checkbox" id="cd-test-enabled" aria-label="Test with the guide check"${state.testEnabled ? ' checked' : ''}><span class="knob"></span></label>`,
      });
    }
    testing += checksRow();
    h += setBlock('testing', 'Testing', 'basic', testing);
    h += setBlock('notes', 'Notes', 'basic', settingRow({
      id: 'notes', tier: 'basic', full: true, label: 'Notes',
      desc: 'Your own words about this channel. They belong to the channel on every account that carries it, ' +
        'and put a note mark beside its name. Saved when you leave the box.' +
        `<textarea id="cd-notes" class="form-control cd-notes" rows="4" aria-label="Notes">${escHtml(state.notes || '')}</textarea>`,
    }));
    host.innerHTML = h;
    syncTierBar();
  }

  // Basic or Advanced: which rows show, each band's count, and the line under the switch.
  function syncTierBar() {
    if (!settingsCard) return;
    settingsCard.dataset.view = setView;
    // Every row but a sub-row is a setting here, the Notes box (a full-width row) included.
    const rowsOf = (el) => Array.from(el.querySelectorAll('.frow:not(.sub)'));
    const nAdv = rowsOf(settingsCard).filter((r) => r.dataset.tier === 'advanced').length;
    const note = settingsCard.querySelector('.set-note');
    if (note) note.outerHTML = settingsTierBar(setView, nAdv);
    settingsCard.querySelectorAll('.set-block').forEach((b) => {
      const all = rowsOf(b).length;
      const basic = rowsOf(b).filter((r) => r.dataset.tier !== 'advanced').length;
      const n = b.querySelector('.band-n');
      if (n) n.textContent = setView === 'advanced' || basic === all ? counted(all, 'setting') : `${basic} of ${all}`;
    });
  }

  function setTierView(view, keep) {
    setView = view === 'advanced' ? 'advanced' : 'basic';
    syncTierBar();
    if (!keep) return;
    jsonFetch(C.urls.settingsView, { method: 'POST', body: JSON.stringify({ value: setView }) })
      .catch(() => showToast('Could not keep that view for next time.', { type: 'error' }));
  }

  // The tab, scrolled to one row and lit up a moment (Kept off games' link to the score
  // adjustment). A row only Advanced shows opens Advanced for this visit, without keeping it.
  function focusSetting(id) {
    const row = document.querySelector(`#cd-settings [data-frow="${id}"]`);
    if (!row) return;
    const block = row.closest('.set-block');
    if (row.dataset.tier === 'advanced' && setView !== 'advanced') setTierView('advanced', false);
    if (block) {
      block.classList.add('hi');
      setTimeout(() => block.classList.remove('hi'), 2400);
    }
    if (row.scrollIntoView) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  const markChanged = (id, on) => {
    const row = document.querySelector(`#cd-settings [data-frow="${id}"]`);
    if (row) row.toggleAttribute('data-changed', !!on);
  };

  // What a save moves elsewhere on the page (the score and its adjustment line, the note mark,
  // the banner, the health checks it is in, the -100 line on Kept off games, the Settings card)
  // comes from a fresh render of this page, never patched by hand. It is the live refresh with
  // three more cards, so the signature it brings in never leaves the history behind, and it waits
  // like that refresh does: while a menu or a dialog is open, or while the refresh itself runs.
  // Several saves in a row swap once.
  const SAVE_CARDS = ['#cd-setsum', '#cd-inguide', '#cd-games'];
  let saveSwapTimer = null;
  function afterSave() {
    clearTimeout(saveSwapTimer);
    saveSwapTimer = setTimeout(function trySwap() {
      if (hcInFlight || refreshBusy()) { saveSwapTimer = setTimeout(trySwap, 500); return; }
      hcInFlight = true;
      refreshLive(SAVE_CARDS)
        .then(readChecks)
        .catch((err) => console.warn('Channel page refresh after a save failed; reload to see it.', err))
        .finally(() => { hcInFlight = false; });
    }, 50);
  }

  // Which health checks test it moves with the guide check switch; the Settings card carries
  // the server's answer, and the Testing band is redrawn from it.
  function readChecks() {
    const card = byId('cd-setsum');
    if (!card || !card.dataset.checks) return;
    let checks;
    try { checks = JSON.parse(card.dataset.checks); } catch (_) { return; }
    if (!Array.isArray(checks) || checks.join('\n') === state.checks.join('\n')) return;
    state.checks = checks;
    const row = document.querySelector('#cd-settings [data-frow="checks"]');
    if (row) row.outerHTML = checksRow();
  }

  // One save: its own request, a toast naming what was saved, the reason when it was not.
  function saveSetting(url, body, what) {
    return jsonFetch(url, { method: 'POST', body: JSON.stringify(body || {}) })
      .then((res) => { showToast(`${what} saved.`); afterSave(); return res; })
      .catch((e) => { showToast(e.message || `Could not save ${what.toLowerCase()}.`, { type: 'error' }); throw e; });
  }

  // The guide check's route flips rather than sets, so one save of it runs at a time: a second
  // change while the first is out would undo it.
  let guideCheckSaving = false;
  function onSettingsChange(e) {
    const t = e.target;
    if (t.id === 'cd-profile') {
      const picked = t.value === '' ? null : Number(t.value);
      saveSetting(C.urls.defaultProfile, { profile_id: picked }, 'Default recording profile')
        .then(() => { state.profileId = picked; markChanged('profile', picked != null); })
        .catch(() => { t.value = state.profileId == null ? '' : String(state.profileId); });
    } else if (t.id === 'cd-pace') {
      const picked = t.value === 'default' ? null : t.value === 'on';
      saveSetting(C.urls.paceRealtime, { pace_realtime: picked }, 'Read at play speed')
        .then(() => { state.paceRealtime = picked; markChanged('pace', picked !== null); })
        .catch(() => { t.value = paceOf(state.paceRealtime); });
    } else if (t.id === 'cd-adjust' || t.id === 'cd-adjust-note') {
      const adjInput = byId('cd-adjust');
      const noteInput = byId('cd-adjust-note');
      const typed = { adjust: adjInput.value, note: noteInput.value };
      const adjustment = Math.max(-100, Math.min(100, Math.round(Number(adjInput.value) || 0)));
      const note = noteInput.value.trim();
      if (adjustment === state.adjustment && note === (state.healthNote || '')) { adjInput.value = adjustment; return; }
      saveSetting(C.urls.healthAdjustment, { adjustment, note }, t.id === 'cd-adjust' ? 'Score adjustment' : 'Reason')
        .then((res) => {
          state.adjustment = res && typeof res.adjustment === 'number' ? res.adjustment : adjustment;
          state.healthNote = res && typeof res.note === 'string' ? res.note : note;
          // A box typed in while the save was out keeps what was typed; its own change saves it.
          if (adjInput.value === typed.adjust) adjInput.value = state.adjustment;
          if (noteInput.value === typed.note) noteInput.value = state.healthNote;
          markChanged('adjust', !!state.adjustment);
        })
        .catch(() => { adjInput.value = state.adjustment; noteInput.value = state.healthNote || ''; });
    } else if (t.id === 'cd-notes') {
      const notes = t.value;
      if (notes.trim() === (state.notes || '').trim()) return;
      saveSetting(C.urls.notes, { notes }, 'Notes')
        .then((res) => { state.notes = res && typeof res.notes === 'string' ? res.notes : notes; })
        .catch(() => { t.value = state.notes || ''; });
    } else if (t.id === 'cd-test-enabled') {
      if (guideCheckSaving || t.checked === state.testEnabled) { t.checked = state.testEnabled; return; }
      guideCheckSaving = true;
      t.disabled = true;
      saveSetting(`/api/channel-tests/on-demand/${C.guideCheckJobId}/channels/${C.channelId}/toggle`, {}, 'Test with the guide check')
        .then((res) => { state.testEnabled = res && 'disabled' in res ? !res.disabled : t.checked; markChanged('guide-check', !state.testEnabled); })
        .catch(() => {})
        .finally(() => { guideCheckSaving = false; t.disabled = false; t.checked = state.testEnabled; });
    }
  }

  if (settingsCard) {
    settingsCard.addEventListener('change', onSettingsChange);
    settingsCard.addEventListener('click', (e) => {
      const tier = e.target.closest('[data-tier-set]');
      if (tier) setTierView(tier.dataset.tierSet, true);
    });
  }
  // A link that opens the Settings tab at one row (Kept off games' "Change it in Settings"):
  // initTabs opens the tab, this lights the row once it shows.
  document.addEventListener('click', (e) => {
    const el = e.target.closest && e.target.closest('[data-set-focus]');
    if (el) setTimeout(() => focusSetting(el.dataset.setFocus), 0);
  });

  // ── Actions ───────────────────────────────────────────────────────────────

  // Add to Guide asks first when another row of this stream is already in the guide, then
  // posts the same form with `confirm`. Delegated: the phone's action bar is one of the
  // swapped live regions. The route re-checks a post without `confirm`.
  document.addEventListener('submit', (e) => {
    const form = e.target.closest('form[data-guide-add]');
    if (!form || form.dataset.guideConfirmed || !(C.guideConflicts || []).length) return;
    e.preventDefault();
    confirmDuplicateStream(C.channelName, guideRowNames(C.guideConflicts)).then((ok) => {
      if (!ok) return;
      const flag = document.createElement('input');
      flag.type = 'hidden';
      flag.name = 'confirm';
      flag.value = '1';
      form.appendChild(flag);
      form.dataset.guideConfirmed = '1';
      form.submit();
    });
  });

  function copyStreamUrl(btn) {
    const url = byId('stream-url-text').dataset.fullUrl;
    copyText(url)
      .then(() => {
        btn.textContent = 'Copied!';
        setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
      })
      .catch(e => showToast(e.message, { type: 'error' }));
  }

  /* The single Replace confirm (DESIGN-channel-successors.md section 9, mockup 66): which
     proposal, both scores, and the carry checkboxes - a piece the old channel has nothing for
     says "nothing set" and one the new channel already has says "kept its own", both
     disabled, so the dialog says per piece what will happen. The server re-checks the pairing
     and re-derives every piece on the accept. */
  function replaceChannel() {
    const R = C.replace;
    if (!R || !R.matches.length) return;
    let pick = R.matches.length === 1 ? R.matches[0] : null;
    const on = Object.fromEntries(R.carry.map((p) => [p.k, true]));
    const score = (s, n) => (s === null || s === undefined
      ? '<span class="text-muted">No score</span>'
      : `<span class="num hb-text ${healthBandCss(Math.round(s))}">${icon('health-score')}${Math.round(s)}</span> <span class="text-faint small">${escHtml(counted(n, 'observation'))}</span>`);
    const body = document.createElement('div');
    const draw = () => {
      const plan = pick ? pick.carry : [];
      const where = R.groups.length ? joinLabels(R.groups) : '';
      const place = [where, R.inGuide ? 'the TV Guide' : ''].filter(Boolean).join(' and ') || 'nothing yet';
      body.innerHTML = `
        ${R.matches.length > 1 ? `<p>${R.matches.length} channels carry this stream. Replace with:</p>
          <div class="cd-choose">${R.matches.map((m) => `<label><input type="radio" name="cd-replace" value="${m.id}"${pick && pick.id === m.id ? ' checked' : ''}> ${escHtml(m.name)} <span class="text-faint small">${escHtml(m.account)}</span></label>`).join('')}</div>` : ''}
        ${pick ? `<p><a href="/channels/${pick.id}">${escHtml(pick.name)}</a> on ${escHtml(pick.account)} takes this channel's place in ${escHtml(place)}, with the same Recording and Health check switches.</p>` : ''}
        <div class="cd-scores">
          <div><div class="text-faint small">This channel now</div>${score(R.score, R.samples)}</div>
          <div><div class="text-faint small">${pick ? escHtml(pick.name) : 'The new channel'} now</div>${pick ? score(pick.score, pick.samples) : '-'}</div>
        </div>
        <p class="text-faint small">With its health history brought over, the new channel's score is replayed from both channels' tests, recordings and IPTV output plays. Tests already pruned cannot be replayed, so it can come out a little different from this channel's.</p>
        <div class="carry-grid">${R.carry.map((p) => {
          const piece = plan.find((x) => x.k === p.k);
          const usable = piece && piece.state === 'carry';
          const NOTES = { carry: '', kept: ' <span class="val-warn small">kept its own</span>' };
          const note = !piece ? ' <span class="text-faint small">nothing set</span>' : NOTES[piece.state];
          return `<label class="tip-plain" data-tip="${escHtml(p.label)}.&#10;${escHtml(p.tip)}"><input type="checkbox" data-carry="${p.k}"${usable && on[p.k] ? ' checked' : ''}${usable ? '' : ' disabled'}> ${escHtml(p.label)}${note}</label>`;
        }).join('')}</div>
        <p class="text-faint small">This channel keeps its recordings and tests.</p>`;
    };
    draw();
    body.addEventListener('change', (e) => {
      if (e.target.name === 'cd-replace') {
        pick = R.matches.find((m) => String(m.id) === e.target.value) || null;
        draw();
      } else if (e.target.dataset.carry) {
        on[e.target.dataset.carry] = e.target.checked;
      }
    });
    buildModal({
      title: `Replace ${C.channelName}`,
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Replace', class: 'btn btn-primary', onClick: (close) => {
          if (!pick) { showToast('Choose the channel to replace it with first.', { type: 'error' }); return false; }
          const target = pick;
          jsonFetch(C.urls.replace, {
            method: 'POST',
            body: JSON.stringify({
              pairs: [{ old_id: C.channelId, new_id: target.id }],
              carry: R.carry.map((p) => p.k).filter((k) => on[k]),
              surface: 'channel_page',
            }),
          }).then((d) => {
            close();
            showToastAfterLoad(`Replaced: ${d.replaced[0].summary}.`);
            location.href = `/channels/${target.id}`;  // nav-ok: the new channel's page after the replacement
          }).catch((err) => showToast(err.message || 'The replacement did not go through.', { type: 'error', durationMs: 10000 }));
          return false;
        } },
      ],
    });
  }

  // The Count its history switch on a channel that took another's place (section 6).
  document.addEventListener('change', (e) => {
    const sw = e.target.closest('input[data-act="history"]');
    if (!sw) return;
    sw.disabled = true;
    jsonFetch(`${C.urls.replaceHealth}${sw.dataset.linkId}/health`, {
      method: 'POST', body: JSON.stringify({ on: sw.checked }),
    }).then(() => {
      showToastAfterLoad(sw.checked ? 'Its history counts again.' : 'Its history no longer counts.');
      location.reload();
    }).catch((err) => {
      sw.checked = !sw.checked;
      sw.disabled = false;
      showToast(err.message || 'The switch did not move.', { type: 'error' });
    });
  });

  /* Delete this one channel, through the SAME preview-then-delete pair the Browse tab's
     sweep uses (dev/changelog/772). No confirm() of our own: the shared modal fetches the
     preview first, so it enumerates what goes and what is kept, and builds no delete
     button at all when this channel turns out not to be deletable - which makes the
     refusal and its reason the dialog rather than an error after a click. */
  function deleteChannel() {
    if (!C.isMissing) return;
    openMissingModal({
      title: 'Delete Channel',
      scopeText: '',
      emptyText: `"${C.channelName}" cannot be deleted right now.`,
      previewUrl: `${C.urls.missingPreview}?channel_ids=${C.channelId}`,
      deleteUrl: C.urls.missingDelete,
      deleteBody: { channel_ids: [C.channelId] },
      // This page is about to describe a row that no longer exists, so it cannot be the
      // thing that reloads.
      onDone: () => { location.href = C.urls.channelsHub; },  // nav-ok: redirect after deleting the channel
    });
  }

  /* Hide, un-hide, or hand the answer back to the rules. The button carries the value it
     posts rather than the JS deriving it, so the three states stay named in one place - the
     template - instead of being re-derived here from a flag that would have to mean two
     things at once. No confirm: hiding destroys nothing and this page stays reachable by id,
     which is where the un-hide lives. The reload is what re-renders the state bar, the
     kebab label and the deferral sentence together. */
  function setHideOverride(el) {
    const override = JSON.parse(el.dataset.override || 'null');
    jsonFetch(C.urls.hide, { method: 'POST', body: JSON.stringify({ override }) })
      .then((data) => {
        const st = data.hide || {};
        /* The un-hide case names the EPG gap: hiding deleted this channel's guide data and
           un-hiding does not fetch it back. The reloaded page states it permanently too;
           this is so the answer arrives with the action rather than only after the reload. */
        const visibleAgain = st.epg_gap
          ? 'Channel is visible again. Its guide data returns at the next sync.'
          : 'Channel is visible again.';
        showToastAfterLoad(st.label || (override === true ? 'Channel hidden.' : visibleAgain));
        location.reload();
      })
      .catch((e) => showActionError(e.message || 'Could not change this channel.'));
  }

  // The test runs in a background thread. Nothing here waits for it: the live refresh
  // below is the page's one updater for a result, however the test was started. The
  // button stays disabled until a refresh replaces it.
  function testNow(btn) {
    btn.disabled = true;
    jsonFetch(C.urls.testNow, { method: 'POST' })
      .then(data => {
        showToast(data.message || 'Testing this channel now - this page updates itself when it finishes.');
      })
      .catch(e => {
        btn.disabled = false;
        showActionError(e.message || 'Could not start the test.');
      });
  }

  // One live frame, no test (dev/changelog/1160). The request blocks for the few seconds
  // the capture takes; the Health card then gets it through the same swap a test result
  // does, so the tile has one updater, and the frame opens in the lightbox as well.
  function captureScreenshot() {
    const btns = document.querySelectorAll('[data-act="screenshot"]');
    btns.forEach(b => { b.disabled = true; });
    showToast('Capturing a frame from the live stream…');
    jsonFetch(C.urls.screenshot, { method: 'POST' })
      .then(data => refreshLive()
        .catch(err => console.warn('Health card refresh after a screenshot failed.', err))
        .then(() => {
          showToast(data.source === 'preview'
            ? 'Screenshot saved, taken from the preview that is playing.'
            : 'Screenshot saved.');
          openLightbox(data.url, 'Screenshot');
        }))
      .catch(e => showActionError(e.message || 'Could not capture a screenshot.'))
      .finally(() => {
        document.querySelectorAll('[data-act="screenshot"]').forEach(b => { b.disabled = false; });
      });
  }

  // ── History's lists (dev/changelog/2103): Activity's chips and Show more, and Test history's
  //    and Recordings that scored it's headings and Show more, each a link swapping only its
  //    card. Activity and Test history are also LIVE_REGIONS below, swapped from location.href,
  //    which every one of these clicks updates - so a chip, an order and how many are shown
  //    survive the live refresh and each card keeps one updater.
  const SERVER_SORTED = ['#cd-tests', '#cd-recs'];
  ['#cd-timeline', ...SERVER_SORTED].forEach((sel) => {
    bindHistoryChips(sel, { after: () => bindServerSort(sel) });
  });

  // A server-sorted list's Sort button, for its cards, which have no headings: the order the
  // card was drawn in, and a pick swaps the card for the server's render of that order. A card
  // swapped in is a new card, so this runs again on it.
  function bindServerSort(sel) {
    const card = document.querySelector(sel);
    const btnEl = card && card.querySelector('.sort-btn');
    const st = card && readBootJson(`${card.id}-sort-boot`);
    if (!st || !btnEl || btnEl.dataset.sortBound) return;
    btnEl.dataset.sortBound = 'yes';
    createSortMenu({
      btnEl,
      menuEl: btnEl.nextElementSibling,
      keys: st.keys,
      state: { k: st.k, dir: st.dir },
      onChange: ({ k, dir }) => {
        closeMenus();
        const [sortArg, dirArg] = st.owns;
        const to = new URL(window.location.href);
        to.searchParams.set('tab', 'history');
        if (k === st.keys[0].k && dir === st.keys[0].start) {
          to.searchParams.delete(sortArg);
          to.searchParams.delete(dirArg);
        } else {
          to.searchParams.set(sortArg, k);
          to.searchParams.set(dirArg, dir > 0 ? 'asc' : 'desc');
        }
        swapHistoryCard(sel, to.href, () => bindServerSort(sel));
      },
    });
  }
  SERVER_SORTED.forEach(bindServerSort);

  // Accounts that carry it: every row is on the page, so its headings sort it where it is, by
  // account name to start with, which nothing on the page changes (design/standard.md 4.11).
  const carriersTbl = byId('cd-carriers-tbl');
  if (carriersTbl) {
    createTableSort({
      table: carriersTbl,
      btnEl: byId('cd-carriers-sort-btn'),
      menuEl: byId('cd-carriers-sort-menu'),
      keys: [
        { k: 'acct', label: 'Account', start: 1, up: 'A to Z', down: 'Z to A' },
        { k: 'listed', label: 'Listed as', start: 1, up: 'A to Z', down: 'Z to A' },
        { k: 'cat', label: 'Category', start: 1, up: 'A to Z', down: 'Z to A' },
        { k: 'score', label: 'Health', start: -1, up: 'lowest first', down: 'highest first' },
      ],
      state: { k: 'acct', dir: 1 },
    });
  }

  // ── Live refresh (dev/changelog/1158) ─────────────────────────────────────
  // Driven by base.html's /api/nav-status poll, which hands over
  // channel_tester.health_check_signature(). When it differs from the one #cd-banners was
  // rendered at - a test of this channel started or finished, from Test now, a group's check
  // or the nightly one alike - the header (both Test buttons), the banners, the big numbers
  // and the four cards a result lands in are swapped for a fresh render of this same URL, so
  // the History lists keep their chip, their order and how many they show.
  // The What's on card is never swapped: guide.js owns it. The section order and hidden
  // sections are a stylesheet keyed on [data-section], so swapping whole cards cannot
  // disturb them. The rollback confirms read the swapped #cd-health-state, never a
  // load-time copy, and open score breakdowns are re-opened by the entry they belong to.
  // The swap waits while a menu or a dialog is open (the preview is a dialog too), and the
  // next poll asks again.
  const LIVE_REGIONS = ['#cd-head-slot', '#cd-banners', '#cd-tiles', '#cd-health', '#cd-recent', '#cd-timeline', '#cd-tests'];
  let hcInFlight = false;
  const refreshBusy = overlayOpen;

  const healthState = () => readBootJson('cd-health-state', {});

  // `cards`: Overview cards to swap as well, which a fresh render may draw or leave out (Kept off
  // games only while an answer stands): one that went is removed, one that came is put in its
  // column, where the layout's stylesheet orders it.
  function refreshLive(cards = []) {
    const openBd = Array.from(document.querySelectorAll('#cd-timeline details[data-bd][open]'))
      .map(d => d.dataset.bd);
    return swapFromServer(LIVE_REGIONS.concat(cards)).then((doc) => {
      cards.forEach((sel) => {
        const here = document.querySelector(sel);
        const fresh = doc.querySelector(sel);
        if (here && !fresh) here.remove();
        const col = fresh && !here && fresh.closest('[data-layout-col]');
        const into = col && document.querySelector(`#cd-layout [data-layout-col="${col.dataset.layoutCol}"]`);
        if (into) into.append(document.importNode(fresh, true));
      });
      document.querySelectorAll('#cd-timeline details[data-bd]').forEach(d => {
        if (openBd.includes(d.dataset.bd)) d.open = true;
      });
      applyHistoryCount();
      afterSwap();
    });
  }

  // A swap redraws the header from the address and replaces whole cards: Customize is asked
  // again whether it shows, and a card being arranged gets its tool strip back.
  function afterSwap() {
    const active = tabStrip && tabStrip.querySelector('.tab.active[data-tab]');
    if (active) showCustomize(active.dataset.tab);
    SERVER_SORTED.forEach(bindServerSort);
    if (sectionLayout) sectionLayout.redraw();
    allHidden();
  }

  window.__applyHealthCheck = (hc) => {
    if (!hc || typeof hc.sig !== 'string') return;
    // Read on every poll, not only on a swap: the create-check dialog words its Run now
    // option from it, and the tester can go busy without this channel's regions moving.
    C.testerBusy = Boolean(hc.busy);
    const bar = byId('cd-banners');
    if (!bar || hcInFlight || refreshBusy() || hc.sig === bar.dataset.hcSig) return;
    hcInFlight = true;
    refreshLive()
      .catch((err) => console.warn('Channel page refresh failed; the next poll retries.', err))
      .finally(() => { hcInFlight = false; });
  };

  function openAddToGroupModal() {
    const body = document.createElement('div');
    body.innerHTML = '<p class="text-muted small">Loading merged channels&hellip;</p>';
    let groups = [];
    let picked = null;

    const draw = () => {
      const rows = groups.map(g =>
        `<label class="cd-grouprow"><input type="radio" name="cd-grp" value="${g.id}"` +
        `${picked === g.id ? ' checked' : ''}> ${escHtml(g.name)}` +
        `<span class="text-muted small">${g.member_count} channel${g.member_count === 1 ? '' : 's'}` +
        `${g.in_guide ? ' &middot; in guide' : ''}</span></label>`
      ).join('');
      body.innerHTML =
        '<p class="text-muted small">A merged channel appears in the TV Guide as one row and records ' +
        'the best-scoring channel, failing over to the next if the stream drops.</p>' +
        (rows || '<p class="text-muted small">You have no merged channels yet.</p>') +
        '<div class="gd-field full"><div class="gd-field-lbl">Or create a new merged channel</div>' +
        '<input type="text" id="cd-new-group" class="form-control" placeholder="New merged channel name" style="width:100%">' +
        '</div><div id="cd-grp-warnings" style="margin-top:0.75rem;"></div>';
    };

    body.addEventListener('change', (e) => {
      if (e.target.name === 'cd-grp') picked = Number(e.target.value);
    });

    const modal = buildModal({
      title: 'Add to merged channel',
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Add', class: 'btn btn-primary', onClick: (close) => { submit(close); return false; } },
      ],
    });

    /* The server answers an unforced add with `{success: false, ...warnings}` when it has
       something to say first, and nothing was added. Those render through the one shared
       builder with its Proceed anyway, never read as success (dev/docs/BUGS.md
       2026-10-02 @ 08:42:25 AM). */
    function submit(close, force) {
      const newName = (body.querySelector('#cd-new-group') || {}).value || '';
      const req = newName.trim()
        ? jsonFetch('/api/channel-groups', {
            method: 'POST',
            body: JSON.stringify({ name: newName.trim(), channel_ids: [C.channelId], force: !!force }),
          })
        : (picked
            ? jsonFetch(`/api/channel-groups/${picked}/members`, {
                method: 'POST', body: JSON.stringify({ channel_ids: [C.channelId], force: !!force }),
              })
            : null);
      if (!req) { showToast('Pick a merged channel or name a new one.', { type: 'error' }); return; }
      req.then((data) => {
        if (data && data.success === false) {
          const wrap = body.querySelector('#cd-grp-warnings');
          wrap.innerHTML = groupWarningsHtml(data, 'cd-grp-force');
          wrap.querySelector('#cd-grp-force').addEventListener('click', () => {
            wrap.innerHTML = '';
            submit(close, true);
          });
          return;
        }
        close();
        // The group held this channel through another account's row: nothing joined, so
        // there is nothing a reload would show.
        if (data && Array.isArray(data.added) && !data.added.length
            && (data.already || []).length) {
          showToast(`"${data.group_name}" already has this channel, through another IPTV account's copy of it. Nothing was added.`);
          return;
        }
        location.reload();
      }).catch(e => showToast(e.message || 'Could not add the channel.', { type: 'error' }));
    }

    jsonFetch('/api/channel-groups')
      .then(data => { groups = data.groups || []; draw(); })
      .catch(() => { body.innerHTML = '<p class="text-muted small">Could not load your merged channels.</p>'; });
    return modal;
  }

  // ── EPG key (DESIGN-epg-sources.md §6.1) ───────────────────────────────────
  // The key is this channel's id in one source's XMLTV file, kept through every sync. The
  // server decides what saving it does to the listings and says so in `message`.

  function saveEpgKey(sourceId, key) {
    return jsonFetch(C.urls.epgKey, {
      method: 'POST', body: JSON.stringify({ source_id: sourceId, key }),
    }).then(data => {
      showToast(data.message);
      if (data.changed) setTimeout(() => location.reload(), 1500);
    });
  }

  async function clearEpgKey(el) {
    // An ignored provider id (dev/changelog/1716) is undone by the same clear.
    const ignored = el.dataset.ignoredId;
    if (!(await confirmModal(ignored ? {
      title: 'Use the provider id',
      message: `This channel matches ${el.dataset.sourceName} on the provider id ${ignored} again.`,
      confirmLabel: 'Use provider id',
    } : {
      title: 'Clear EPG key',
      message: `Your EPG key for ${el.dataset.sourceName} is cleared.`,
      consequence: "This channel goes back to the provider's id for that source.",
      confirmLabel: 'Clear key',
    }))) return;
    saveEpgKey(Number(el.dataset.sourceId), '')
      .catch(e => showToast(e.message || 'Could not clear the key.', { type: 'error' }));
  }

  // Use this source / Clear override (DESIGN-epg-sources.md §6.2). No confirm: nothing is
  // deleted, and the other button undoes it.
  function setEpgOverride(el) {
    const sourceId = el.dataset.sourceId ? Number(el.dataset.sourceId) : null;
    el.disabled = true;
    jsonFetch(C.urls.epgOverride, {
      method: 'POST', body: JSON.stringify({ source_id: sourceId }),
    }).then(data => {
      showToast(data.message);
      if (data.changed) setTimeout(() => location.reload(), 1500);
      else el.disabled = false;
    }).catch(e => {
      el.disabled = false;
      showToast(e.message || 'Could not change the override.', { type: 'error' });
    });
  }

  // Set time offset / Clear time offset (dev/changelog/2289). `minutes` is how much later the
  // source's listings are moved, below zero for earlier.
  function saveEpgOffset(sourceId, minutes) {
    return jsonFetch(C.urls.epgOffset, {
      method: 'POST', body: JSON.stringify({ source_id: sourceId, minutes }),
    }).then(data => {
      showToast(data.message);
      if (data.changed) setTimeout(() => location.reload(), 1500);
    });
  }

  function clearEpgOffset(el) {
    el.disabled = true;
    saveEpgOffset(Number(el.dataset.sourceId), 0).catch(e => {
      el.disabled = false;
      showToast(e.message || 'Could not clear the offset.', { type: 'error' });
    });
  }

  function openEpgOffsetModal(el) {
    const sourceId = Number(el.dataset.sourceId);
    const body = document.createElement('div');
    body.innerHTML =
      `<p class="text-muted small">Moves every listing <strong>${escHtml(el.dataset.sourceName)}</strong> ` +
      'gives this channel, for a source whose times are wrong here. It applies now to the listings ' +
      'already held, and to every refresh after.</p>' +
      '<div id="cd-off-hint"></div>' +
      fieldRow({
        label: 'Move listings',
        control: '<select id="cd-off-dir" class="form-control" aria-label="Move listings"><option value="-1">Earlier</option><option value="1">Later</option></select>',
      }) +
      fieldRow({
        label: 'Hours',
        control: '<input type="number" id="cd-off-h" class="form-control" min="0" max="24" step="1" inputmode="numeric" aria-label="Hours">',
      }) +
      fieldRow({
        label: 'Minutes',
        control: '<input type="number" id="cd-off-m" class="form-control" min="0" max="59" step="1" inputmode="numeric" aria-label="Minutes">',
      }) +
      '<p class="text-muted small">Recordings you scheduled by hand keep their times. A recording made by an ' +
      'auto-record rule moves with the guide the next time the rule runs, unless you edited it.</p>';
    const hours = body.querySelector('#cd-off-h');
    const mins = body.querySelector('#cd-off-m');
    const dir = body.querySelector('#cd-off-dir');
    const fill = (minutes) => {
      hours.value = Math.floor(Math.abs(minutes) / 60);
      mins.value = Math.abs(minutes) % 60;
      dir.value = minutes > 0 ? '1' : '-1';
    };
    fill(Number(el.dataset.minutes) || 0);
    // Pointed out, never set: which of the two guides is right is the person's to say.
    jsonFetch(`${C.urls.epgOffset}?source_id=${sourceId}`).then(data => {
      const s = data.suggestion;
      if (!s) return;
      const hint = body.querySelector('#cd-off-hint');
      hint.innerHTML = `<p class="small">It runs the same schedule as <strong>${escHtml(s.against)}</strong>, ` +
        `${escHtml(s.gap_words)}. If ${escHtml(s.against)} is right, the offset is ${escHtml(s.words)}. ` +
        '<button type="button" class="btn btn-sm">Fill that in</button></p>';
      hint.querySelector('button').addEventListener('click', () => fill(s.minutes));
    }).catch(e => console.warn('Set time offset: no suggestion', e));

    buildModal({
      title: 'Set time offset',
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          if (!hours.reportValidity() || !mins.reportValidity()) return false;
          const minutes = (Number(hours.value) * 60 + Number(mins.value)) * Number(dir.value);
          saveEpgOffset(sourceId, minutes || 0)
            .then(close)
            .catch(e => showToast(e.message || 'Could not save the offset.', { type: 'error' }));
          return false;
        } },
      ],
    });
    hours.focus();
  }

  function openEpgKeyModal(el) {
    const sourceId = Number(el.dataset.sourceId);
    const body = document.createElement('div');
    body.innerHTML =
      `<p class="text-muted small">This channel's id in <strong>${escHtml(el.dataset.sourceName)}</strong>'s ` +
      "guide file. It is kept through every sync; Clear key goes back to the provider's id.</p>" +
      '<input type="text" id="cd-epg-key" class="form-control" maxlength="255" autocomplete="off">' +
      '<div class="gd-field full"><div class="gd-field-lbl">Find it in this source</div>' +
      '<input type="search" id="cd-epg-find" class="form-control" autocomplete="off" ' +
      'placeholder="Search ids and channel names"></div>' +
      '<div class="gs-lookup-results" id="cd-epg-results"></div>';
    const keyInput = body.querySelector('#cd-epg-key');
    const findInput = body.querySelector('#cd-epg-find');
    const results = body.querySelector('#cd-epg-results');
    keyInput.value = el.dataset.key || '';

    const describe = (r) => {
      const names = r.display_names.length ? escHtml(r.display_names.join(', ')) : '';
      // The sentence is the server's (epg_sources.directory_row_summary), the same one the
      // Listings cell and the review page print; only the sole title is rendered here.
      const listings = escHtml(r.summary)
        + (r.sole_title !== null ? `: <em>${escHtml(r.sole_title || '(untitled)')}</em>` : '');
      return `<code>${escHtml(r.xml_id)}</code> <span class="text-muted small">${names}` +
        `${names ? ' &middot; ' : ''}${listings}</span>`;
    };

    let seq = 0;
    let timer = null;
    const search = () => {
      const q = findInput.value.trim();
      const mine = ++seq;
      if (!q) { results.innerHTML = ''; return; }
      jsonFetch(`${C.urls.epgKeyLookup}?source_id=${sourceId}&q=${encodeURIComponent(q)}`)
        .then(data => {
          if (mine !== seq) return;   // a newer search already answered
          if (!data.refreshed) {
            results.innerHTML = "<p class=\"text-muted small\">This source has no successful refresh yet, so its channel list is empty.</p>";
          } else if (!data.results.length) {
            results.innerHTML = '<p class="text-muted small">Nothing in this source matches.</p>';
          } else {
            results.innerHTML = data.results.map(r =>
              `<button type="button" class="gs-lookup-item" data-xml-id="${escHtml(r.xml_id)}">${describe(r)}</button>`
            ).join('');
          }
        })
        .catch(e => { if (mine === seq) results.innerHTML = `<p class="text-muted small">${escHtml(e.message || 'Search failed.')}</p>`; });
    };
    findInput.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(search, 250); });
    results.addEventListener('click', (e) => {
      const item = e.target.closest('[data-xml-id]');
      if (!item) return;
      keyInput.value = item.dataset.xmlId;
      keyInput.focus();
    });

    buildModal({
      title: 'Set EPG key',
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          const key = keyInput.value.trim();
          if (!key) {
            showToast("Type a key, or use Clear key to go back to the provider's id.", { type: 'error' });
            return false;
          }
          saveEpgKey(sourceId, key)
            .then(close)
            .catch(e => showToast(e.message || 'Could not save the key.', { type: 'error' }));
          return false;
        } },
      ],
    });
    keyInput.focus();
  }

  function openCreateCheck() {
    openCreateCheckModal({
      channelIds: [C.channelId],
      modalTitle: 'Test this channel',
      defaultName: C.channelName,
      memberCount: 1,
      profiles: C.checkProfiles || [],
      profilesUrl: C.checkProfilesUrl,
      testerBusy: C.testerBusy,
      windowSettingsUrl: C.windowSettingsUrl,
      scheduleTemplateId: 'cc-schedule-fields',
      schedulePrefix: 'ccsched',
      // The page reloads to list the new check, so the toast goes with it.
      onCreated: (_action, data) => showToastAfterLoad(ccCreatedHtml(data), { html: true }),
      onDone: () => location.reload(),
    });
  }

  /* Roll the health score back by hand - a full reset, or one observation at a time.
     Both open a confirm naming exactly what will happen and what the score will become,
     because the server has already computed both (#cd-health-state, from the same replay
     that will run). Never a bare confirm(): the reset also clears the manual offset, and a
     dialog that does not say so is the "UI text describing backend behavior" defect. */
  function rollbackHealth(action) {
    const rb = healthState().healthRollback || {};
    if (!rb.available) {
      showToast('This channel has no observations left to unwind.', { type: 'error' });
      return;
    }
    const next = rb.next || {};
    const scoreWord = (v) => (v === null || v === undefined ? 'no score' : String(v));

    let title, confirmLabel, body;
    if (action === 'reset') {
      body = `<p>All ${rb.available} observation${rb.available === 1 ? '' : 's'} behind this `
           + `channel's health score will stop counting, and the score goes from `
           + `<strong>${scoreWord(rb.current_score)}</strong> to <strong>no score at all</strong> - `
           + 'as if the channel had never been tested.</p>';
      if (rb.manual_adjustment) {
        body += `<p><strong>The manual adjustment of ${rb.manual_adjustment > 0 ? '+' : ''}`
              + `${rb.manual_adjustment} will be cleared too</strong>, along with its note. `
              + 'A hand-set offset on a channel with no observations behind it is a number '
              + 'nothing can explain.</p>';
      }
      body += copiesNote(rb.copies, 'Some of these observations are');
      body += '<p>Nothing is deleted: every test, recording and screenshot stays on record and '
            + 'stays visible in the Activity Timeline, marked as no longer counted. The next '
            + 'health check or recording starts the score over from scratch.</p>';
      title = 'Reset health score';
      confirmLabel = 'Reset score';
    } else {
      body = `<p>The most recent observation - ${escHtml(next.label || 'the newest one')} - `
           + 'will stop counting toward this channel\'s health score.</p>'
           + `<p>The score goes from <strong>${scoreWord(rb.current_score)}</strong> to `
           + `<strong>${scoreWord(next.score_after)}</strong>, over `
           + `${next.observations_after} remaining observation`
           + `${next.observations_after === 1 ? '' : 's'}. `
           + `${rb.available - 1} further step-back${rb.available - 1 === 1 ? '' : 's'} `
           + 'would then be available.</p>'
           + copiesNote(next.copies, 'This observation is')
           + '<p>Nothing is deleted - the observation stays on the Activity Timeline, marked '
           + 'as no longer counted.</p>';
      /* Observations the stored score counted but nothing can replay - a health check old
         enough that retention has since deleted its row. Named rather than absorbed: their
         residual leaves with them, so the projected score above is honest only if the user
         knows what it was computed over. */
      if (rb.unledgered) {
        body += `<p class="text-muted small">${rb.unledgered} even older observation`
              + `${rb.unledgered === 1 ? '' : 's'} behind the current score can no longer be `
              + 'replayed - their test records have been deleted by retention - so their '
              + 'small remaining influence is dropped along with this step back.</p>';
      }
      title = 'Step back one observation';
      confirmLabel = 'Step back';
    }

    const el = document.createElement('div');
    el.innerHTML = body;
    buildModal({
      title,
      body: el,
      footer: [
        { label: 'Cancel', class: 'btn' },
        {
          label: confirmLabel,
          class: action === 'reset' ? 'btn btn-danger' : 'btn btn-primary',
          onClick: (close) => {
            jsonFetch(C.urls.healthRollback, {
              method: 'POST', body: JSON.stringify({ action }),
            }).then((data) => {
              close();
              /* The reload is what re-renders the score, the kebab's remaining count and
                 the timeline's excluded markers together - three regions one updater. */
              showToastAfterLoad((data.result || {}).detail || 'Health score updated.');
              location.reload();
            }).catch(e => showToast(e.message || 'Could not roll the score back.', { type: 'error' }));
            return false;
          },
        },
      ],
    });
  }

  /* A fact about the stream is counted on every account's copy of it, so taking one out of
     this channel's score takes it out of theirs too. `n` is how many other copies that is
     (app/health_recompute.py::_copies_moved), 0 when nothing shared is involved. */
  function copiesNote(n, lead) {
    if (!n) return '';
    return `<p>${lead} about the stream itself, which ${n === 1 ? 'one other account\'s copy' : `${n} other copies`} `
         + `of this channel count${n === 1 ? 's' : ''} too. `
         + `${n === 1 ? 'That copy\'s' : 'Their'} health score will be recalculated without `
         + `${lead.startsWith('Some') ? 'them' : 'it'}.</p>`;
  }

  /* Delete one health check from Test History. The row and its screenshot go for good, and
     the score is replayed without it (app/health_recompute.py::apply_test_deletion). The
     dialog's numbers come from the server's own preview of that replay, asked on click
     rather than rendered per row, since each one is a replay of the channel's whole ledger. */
  function deleteTest(el) {
    const base = `${C.urls.testBase}${encodeURIComponent(el.dataset.testId)}`;
    jsonFetch(`${base}/delete-preview`).then((data) => {
      const p = data.preview || {};
      const scoreWord = (v) => (v === null || v === undefined ? 'no score' : String(v));
      let body = `<p>${escHtml(p.label)} will be deleted from this channel's test history`
               + `${p.has_screenshot ? ', along with its screenshot' : ''}.</p>`;
      if (p.counted) {
        const move = p.score_before === p.score_after
          ? `stays at <strong>${scoreWord(p.score_after)}</strong>`
          : `goes from <strong>${scoreWord(p.score_before)}</strong> to `
            + `<strong>${scoreWord(p.score_after)}</strong>`;
        body += `<p>The health score ${move}, recalculated from the `
              + `${p.observations_after} observation${p.observations_after === 1 ? '' : 's'} `
              + 'that remain. This cannot be undone.</p>';
        body += copiesNote(p.copies, 'This health check is');
        /* Same shortfall the step-back dialog names: a replay cannot carry the residual of
           tests retention has already deleted, so it leaves with this one. */
        if (p.unledgered) {
          body += `<p class="text-muted small">${p.unledgered} older observation`
                + `${p.unledgered === 1 ? '' : 's'} behind the current score can no longer be `
                + 'replayed - their test records have been deleted by retention - so their '
                + 'small remaining influence is dropped too.</p>';
        }
      } else {
        body += '<p>It does not count toward the health score, so the score stays at '
              + `<strong>${scoreWord(p.score_before)}</strong>. This cannot be undone.</p>`;
      }
      const wrap = document.createElement('div');
      wrap.innerHTML = body;
      buildModal({
        title: 'Delete test',
        body: wrap,
        footer: [
          { label: 'Cancel', class: 'btn' },
          {
            label: 'Delete test',
            class: 'btn btn-danger',
            onClick: (close) => {
              jsonFetch(`${base}/delete`, { method: 'POST' }).then((res) => {
                close();
                /* The reload re-renders the score, Test History, the latest-test card and
                   the timeline together, as the rollback does. */
                showToastAfterLoad((res.result || {}).detail || 'Test deleted.');
                location.reload();
              }).catch(e => showToast(e.message || 'Could not delete the test.', { type: 'error' }));
              return false;
            },
          },
        ],
      });
    }).catch(e => showToast(e.message || 'Could not load the test.', { type: 'error' }));
  }

  // Kept off games: Undo takes one answer back (POST /api/channel-avoids/<id>/undo,
  // dev/changelog/1889). One that reaches past a single game says where first.
  async function undoAvoid(el) {
    const d = el.dataset;
    if (d.wide === '1') {
      const kept = d.kept.charAt(0).toLowerCase() + d.kept.slice(1);
      const ok = await confirmModal({
        title: `Put "${C.channelName}" back in ${kept}?`,
        message: `It was kept off ${kept} because "${d.reason}". Undo takes that answer back, so its listings count again in every game it reached, not only one.`,
        confirmLabel: 'Undo',
      });
      if (!ok) return;
    }
    el.disabled = true;
    jsonFetch(`/api/channel-avoids/${d.id}/undo`, { method: 'POST' })
      .then(() => {
        showToastAfterLoad('Undone. ChannelBin checks your guide again in a minute.');
        location.reload();
      })
      .catch((err) => { el.disabled = false; showToast(err.message, { type: 'error' }); });
  }

  function pageAction(act, el) {
    switch (act) {
      case 'sections': if (sectionLayout) { closeMenus(); sectionLayout.open(); } return;
      case 'copy-url': copyStreamUrl(el); return;
      case 'replace': replaceChannel(); return;
      case 'test-now': testNow(el); return;
      case 'preview': openLivePreview({ channelId: C.channelId, channelName: C.channelName }); return;
      case 'screenshot': captureScreenshot(); return;
      case 'add-group': openAddToGroupModal(); return;
      case 'create-check': openCreateCheck(); return;
      case 'epg-key-set': openEpgKeyModal(el); return;
      case 'epg-key-clear': clearEpgKey(el); return;
      case 'epg-override': setEpgOverride(el); return;
      case 'epg-offset-set': openEpgOffsetModal(el); return;
      case 'epg-offset-clear': clearEpgOffset(el); return;
      case 'delete-channel': deleteChannel(); return;
      case 'hide-channel': setHideOverride(el); return;
      case 'health-reset': rollbackHealth('reset'); return;
      case 'health-step-back': rollbackHealth('step_back'); return;
      case 'delete-test': deleteTest(el); return;
      case 'undo-avoid': undoAvoid(el); return;
      default: return;   // not one of this page's actions
    }
  }

  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-act]');
    // A switch's own change handler acts on it; preventing its click would stop it moving.
    if (!el || el.matches('input')) return;
    e.preventDefault();
    pageAction(el.dataset.act, el);
  });

  // ── The tabs (design/standard.md 4.5): each its own address (?tab=), the back button going
  //    to the one before; a big number or a chip carrying data-tab-go opens its tab. A tab not
  //    on screen is hidden, never torn down, so its state survives.
  const tabStrip = byId('cd-tabs');
  function showTab(id) {
    document.querySelectorAll('[data-tab-panel]').forEach(p => { p.hidden = p.dataset.tabPanel !== id; });
    // What's on's grid measures its room when it draws; one drawn while hidden measured 0, so
    // guide.js draws it again the first time Overview shows.
    if (id === 'overview') document.dispatchEvent(new CustomEvent('guide:shown'));
    showCustomize(id);
  }
  // Customize arranges Overview's cards, so it shows on that tab alone. The live refresh
  // redraws the header from the address, so it asks again after a swap.
  function showCustomize(id) {
    const cust = byId('cd-customize');
    if (cust) cust.hidden = id !== 'overview';
  }
  if (tabStrip) initTabs(tabStrip, { param: 'tab', onSelect: (id) => showTab(id), goLinks: true });

  // The History tab's count follows the Activity card, which the live refresh swaps.
  function applyHistoryCount() {
    const card = byId('cd-timeline');
    const tab = tabStrip && tabStrip.querySelector('.tab[data-tab="history"]');
    if (!card || !tab) return;
    const n = Number(card.dataset.count) || 0;
    let el = byId('cd-tab-n-history');
    if (!n) { if (el) el.remove(); return; }
    if (!el) {
      el = document.createElement('span');
      el.className = 'count';
      el.id = 'cd-tab-n-history';
      tab.append(' ', el);
    }
    el.textContent = n.toLocaleString();
  }

  renderSettingsTab();
})();
