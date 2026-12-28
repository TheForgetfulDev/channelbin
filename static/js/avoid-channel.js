/* The stop-using dialog (app/channel_avoids.py, mockup 78, dev/changelog/1889): one dialog for a
   game's Remove... (the listings dialog, the game page), "Problem with this channel?" on
   Watching now and on a finished play (dev/changelog/2018), asking why, how far or how long, and which copies of
   the provider stream. Loaded by the pages that use it: Sports, a game's page, the dashboard and
   the IPTV Output page.

   removeFromGame({ eventId, channelIds, wording, onDone }), moveOffPlay({ id, client, name }) and
   stopUsingPast({ play, channel, client, name }) ask the server for the dialog's facts (the game,
   the channels as streams with every account's copy, the reasons), open it and send the answer.
   The server checks every answer again; this side only says what it will do before anything
   does. An answer the server could not keep leaves the dialog open with why, so nothing the
   person chose is lost; it closes once the answer is kept, whatever came of a move. */

function avoidOpt(v, label, on) {
  return `<option value="${escHtml(v)}"${on ? ' selected' : ''}>${escHtml(label)}</option>`;
}

/* "Every NHL game" inside a sentence: only the first letter drops, never a league's own casing. */
function avoidInline(label) {
  return label.charAt(0).toLowerCase() + label.slice(1);
}

function openAvoidDialog(ctx) {
  // 'move': a live play, 'past': a finished one (nothing is playing), 'remove': a game's channels.
  const move = ctx.mode === 'move';
  const past = ctx.mode === 'past';
  const play = move || past;
  const streams = ctx.streams;
  const many = streams.length > 1;
  const first = streams[0];
  const game = ctx.game;
  const multiCopy = streams.some((s) => s.copies.length > 1);
  const reasons = ctx.reasons;
  const reasonOf = (code) => reasons.find((r) => r.code === code);
  // The answers for how far, with their words, are the server's (channel_avoids.keep_options()),
  // so a TV's panel offers the same list (dev/changelog/2302).
  const { keeps } = ctx;
  const keepOf = (code) => keeps.find((k) => k.code === code);
  const accounts = [];
  streams.forEach((s) => s.copies.forEach((cp) => { if (!accounts.some((a) => a.id === cp.account.id)) accounts.push(cp.account); }));
  // A live play starts on the server's keep_default (this game when it has one,
  // dev/changelog/2296); every other answer stays in the list.
  const startScope = keepOf(ctx.keepDefault) ? ctx.keepDefault : keeps[0].code;
  // Who else is on the play's provider connection: the owner's move takes them along unless the
  // switch is turned off. It is on each time the dialog opens (DESIGN-shared-connection.md 6).
  const others = ctx.others || [];
  const st = { everyone: true, like: true, reason: '', scope: startScope, reach: null, reachTouched: false, account: play ? ctx.playAccount.id : accounts[0].id, note: '' };
  const one = game ? game.one : 'game';
  const what = many ? counted(streams.length, 'channel') : `"${first.name}"`;
  const thisGame = !play ? ` It also stops counting for ${game.name}.` : '';
  // The channels like it go after this game's others (app/channel_likeness.py). Offered with a game
  // and the setting on, and on each time the dialog opens.
  // Both answers are said, so the summary is as tall either way and the switch does not move.
  const likeSaid = () => (!ctx.likeOffered ? ''
    : st.like ? ` Channels like ${many ? 'them' : 'it'} are tried after this ${one}'s others${st.scope === 'play' ? ', for this play' : ''}.`
      : ` Channels like ${many ? 'them' : 'it'} keep their usual place${st.scope === 'play' ? ' for this play' : ` in this ${one}`}.`);
  const held = () => copiesChosen().some((cp) => cp.held);

  const intro = move
    ? `Tell ChannelBin what is wrong with "${first.name}" and it switches the player at ${ctx.client} to the next best channel showing the same thing.${ctx.recording ? ` It is watching from a recording, which stays on "${first.name}".` : ''}`
    : past
      ? `The IPTV player at ${ctx.client} played ${ctx.playName} on "${first.name}". Nothing is playing now, so nothing moves: say what was wrong, and what ChannelBin should avoid "${first.name}" for.${ctx.gameNote ? ` ${ctx.gameNote}` : ''}`
      : `${many ? `The ${counted(streams.length, 'channel')}${ctx.wording ? ` listing it as "${ctx.wording}"` : ''}` : `"${first.name}"`} ${many ? 'stop' : 'stops'} counting for ${game.name}. Say why, and how far that should go.`;

  const body = document.createElement('div');
  const modal = buildModal({
    title: play ? `Problem with "${first.name}"?` : `Remove ${what} from this ${one}`,
    body,
    footer: [{ label: 'Cancel', class: 'btn' },
      { label: move ? 'Move to another channel' : past ? 'Save' : 'Remove', class: play ? 'btn btn-primary' : 'btn btn-danger', onClick: (close) => submit(close) }],
    footNote: true,
  });

  const reachShown = () => multiCopy && st.scope !== 'play';
  const reachMeta = () => {
    const pills = streams.length === 1 ? ` <span class="av-pills">${first.copies.map((cp) => accountPill(cp.account)).join('')}</span>` : '';
    return st.reach === 'stream'
      ? `${many ? 'Some of these channels are' : `"${escHtml(first.name)}" is`} one provider stream on several of your accounts${pills}: the same picture and listings on each. Right for anything about what it shows: the game, the language, the broadcast.`
      : 'The other accounts\' copies are left as they are. Right when the trouble may be the account or its host, like a picture that keeps dropping.';
  };
  function copiesChosen() {
    const out = [];
    streams.forEach((s) => s.copies.forEach((cp) => {
      if (st.reach === 'stream' || !reachShown() || cp.account.id === st.account) out.push(cp);
    }));
    return out;
  }
  const blocked = () => {
    if (!st.reason) return 'Pick a reason first.';
    if (st.reason === 'other' && !st.note.trim()) return 'Write a reminder for Something else.';
    return '';
  };
  function summary() {
    if (!st.reason) return 'Pick a reason, and what happens is said here before anything does.';
    return `${choiceSaid()}${likeSaid()}`;
  }
  function choiceSaid() {
    const acct = accounts.find((a) => a.id === st.account);
    const on = !reachShown() ? '' : st.reach === 'one' ? ` on ${acct ? acct.name : 'one account'} only`
      : many ? ' on every account\'s copy of each' : ` on ${joinLabels(first.copies.map((cp) => cp.account.name))}`;
    const r = reasonOf(st.reason).label;
    const lead = move ? `The play moves off "${first.name}" now.` : '';
    if (st.scope === 'play') return `${lead} Nothing else changes: "${first.name}" is still used everywhere else.`.trim();
    if (st.scope === 'last') return `${lead} ${what}${on} ${many ? 'get' : 'gets'} a score adjustment of -100, noted as "${r}".${thisGame} Change it back in Settings on the channel's page.`.trim();
    if (st.scope === 'hide') {
      const stays = held() ? ' While a copy is in the TV Guide or a merged channel it stays visible, and no game is taken from it meanwhile.' : '';
      return `${lead} ${what}${on} ${many ? 'are' : 'is'} hidden, noted as "${r}", and listed with your hidden channels.${stays} Un-hide channel on its page brings it back to search and the pickers, and Undo under Kept off games puts it back in games.`.trim();
    }
    return `${lead} ${what}${on} ${many ? 'stop' : 'stops'} counting for ${avoidInline(keepOf(st.scope).label)}, kept as "${r}". Undo it from the channel's page, or from Removed in any ${one} it reached.`.trim();
  }
  function alongField() {
    const n = others.length;
    const goes = others.filter((o) => !o.stays);
    const stays = others.filter((o) => o.stays);
    // Both answers are drawn in one place and the other one is hidden, so the row is as tall
    // either way and the switch does not move under the pointer.
    const list = (on, lines) => `<ul${on ? '' : ' aria-hidden="true"'}>${lines.map((t) => `<li>${escHtml(t)}</li>`).join('')}</ul>`;
    const both = list(st.everyone, [...goes.map((o) => `${o.who} moves too, to the next best channel for ${o.name}.`),
        ...stays.map((o) => `${o.who} stays: ${o.name} has no other channel to move to.`)])
      + list(!st.everyone, [...goes, ...stays].map((o) => `${o.who} stays on this channel.`));
    return fieldRow({ label: 'Move the others too',
      meta: `${n === 1 ? '1 other person is' : `${n} other people are`} ${ctx.recording ? 'watching this recording' : 'on this connection'}.<div class="av-along">${both}</div>`,
      control: `<label class="switch"><input type="checkbox" data-av="everyone" aria-label="Move the others too"${st.everyone ? ' checked' : ''}><span class="knob"></span></label>` });
  }
  const draw = () => {
    if (!st.reachTouched) st.reach = st.reason ? reasonOf(st.reason).reach : (play ? 'one' : 'stream');
    const r = st.reason ? reasonOf(st.reason) : null;
    const reachCtl = play
      ? `<select data-av="reach">${avoidOpt('stream', 'Every account\'s copy', st.reach === 'stream')}${avoidOpt('one', `Only on ${ctx.playAccount.name}`, st.reach === 'one')}</select>`
      : `<select data-av="reach">${avoidOpt('stream', many ? 'Every account\'s copy of each' : 'Every account\'s copy', st.reach === 'stream')}${accounts.map((a) => avoidOpt(`one:${a.id}`, `Only on ${a.name}`, st.reach === 'one' && st.account === a.id)).join('')}</select>`;
    const needNote = st.reason === 'other';
    body.innerHTML = `<div class="notice notice-info">${escHtml(intro)}</div>
      <fieldset class="gd-fset"><div class="gd-fset-head">${play ? 'What\'s wrong?' : 'Why'}</div>
        ${fieldRow({ label: 'Reason', meta: r ? escHtml(r.sub) : 'Kept with the answer, so the channel\'s page can say why later.', wide: true,
    control: `<select data-av="reason">${avoidOpt('', 'Pick a reason', !st.reason)}${reasons.map((x) => avoidOpt(x.code, x.label, st.reason === x.code)).join('')}</select>` })}
        ${fieldRow({ label: 'Reminder', meta: needNote ? 'A note for yourself on why. Something else needs one.' : 'A note for yourself on why. Optional.', stack: true,
    control: `<textarea class="form-control" data-av="note" rows="2" maxlength="500" placeholder="${needNote ? 'What is wrong with it?' : 'For example: Polish commentary'}">${escHtml(st.note)}</textarea>` })}
      </fieldset>
      <fieldset class="gd-fset"><div class="gd-fset-head">${play ? 'What to do about it' : 'How far'}</div>
        ${fieldRow({ label: play ? 'Avoid this channel for' : 'Keep it off', meta: escHtml(keepOf(st.scope).sub), wide: true,
    control: `<select data-av="scope">${keeps.map((k) => avoidOpt(k.code, k.label, st.scope === k.code)).join('')}</select>` })}
        ${reachShown() ? fieldRow({ label: 'Which copies', meta: reachMeta(), wide: true, control: reachCtl }) : ''}
        ${ctx.likeOffered ? fieldRow({ label: `Skip channels like ${many ? 'them' : 'it'}`,
    meta: `The same channel in another quality or from another feed. For this ${st.scope === 'play' ? 'play' : escHtml(one)} only, they are tried after its other channels, and still used when nothing else is left.`,
    control: `<label class="switch"><input type="checkbox" data-av="like" aria-label="Skip channels like ${many ? 'them' : 'it'}"${st.like ? ' checked' : ''}><span class="knob"></span></label>` }) : ''}
        ${others.length ? alongField() : ''}
        ${fieldRow({ full: true, label: 'What this will do', meta: `<span data-av-what>${escHtml(summary())}</span>` })}
      </fieldset>`;
    modal.footNote.textContent = blocked();
  };
  body.addEventListener('change', (e) => {
    const k = e.target.dataset.av;
    if (!k || k === 'note') return;
    const v = e.target.value;
    if (k === 'everyone') st.everyone = e.target.checked;
    if (k === 'like') st.like = e.target.checked;
    if (k === 'reason') st.reason = v;
    if (k === 'scope') st.scope = v;
    if (k === 'reach') {
      st.reachTouched = true;
      if (v.startsWith('one')) {
        st.reach = 'one';
        if (v.includes(':')) st.account = Number(v.split(':')[1]);
      } else {
        st.reach = 'stream';
      }
    }
    draw();
    // Drawn again: the keyboard stays on the switch it just flipped.
    if (k === 'everyone' || k === 'like') body.querySelector(`[data-av="${k}"]`).focus();
  });
  body.addEventListener('input', (e) => {
    if (e.target.dataset.av !== 'note') return;
    st.note = e.target.value;
    body.querySelector('[data-av-what]').textContent = summary();
    modal.footNote.textContent = blocked();
  });
  let sending = false;
  function submit(close) {
    const why = blocked();
    if (why) { showToast(why, { type: 'error' }); return false; }
    if (sending) return false;
    sending = true;
    const ids = [];
    copiesChosen().forEach((cp) => cp.channel_ids.forEach((i) => ids.push(i)));
    const answer = { keep: st.scope, reach: st.reach, reason: st.reason, note: st.note.trim(), channel_ids: ids };
    if (others.length) answer.others = st.everyone;
    if (ctx.likeOffered) answer.like = st.like;
    const said = summary();
    // An answer the server did not keep keeps the dialog open, with why beside its buttons.
    ctx.send(answer, said)
      .then(() => close())
      .catch((err) => {
        sending = false;
        modal.footNote.textContent = err.message;
        showToast(err.message, { type: 'error' });
      });
    return false;
  }
  draw();
  return modal;
}

/* Remove... on a game: the listings dialog's rows and groups, and the game page's rows. */
async function removeFromGame({ eventId, channelIds, wording = '', onDone = null }) {
  let opts;
  try {
    opts = await jsonFetch(`/api/sports/events/${eventId}/remove-options?channel_ids=${channelIds.join(',')}`);
  } catch (err) {
    showToast(err.message, { type: 'error' });
    return;
  }
  openAvoidDialog({
    mode: 'remove', streams: opts.streams, game: opts.game, reasons: opts.reasons, keeps: opts.keeps, likeOffered: opts.like_offered, wording,
    send: (answer, said) => jsonFetch(`/api/sports/events/${eventId}/remove`, { method: 'POST', body: JSON.stringify(answer) })
      .then((res) => {
        const stays = (res.deferred || []).length
          ? ` ${joinLabels(res.deferred.map((n) => `"${n}"`))} ${res.deferred.length === 1 ? 'stays' : 'stay'} visible while in the TV Guide or a merged channel.` : '';
        showToast(`${said}${stays}`, { type: 'success' });
        if (onDone) onDone(res);
      }),
  });
}

/* Watching now's "Problem with this channel?", on the dashboard and the IPTV Output page. The server
   keeps the answer before it asks the play to move (dev/changelog/2018): kept, the dialog closes
   and the toast says what was kept and what came of the move, a warning when the play did not
   move. Not kept, the dialog stays open with why. Just this play keeps nothing, so a refused move
   closes it with the reason, as it always has. Resolves true when anything was done, so the page
   redraws its plays. */
async function moveOffPlay({ id, client, name }) {
  let opts;
  try {
    opts = await jsonFetch(`/api/iptv-output/plays/${encodeURIComponent(id)}/move-options`);
  } catch (err) {
    showToast(err.message, { type: 'error' });
    return true;
  }
  return new Promise((resolve) => {
    let asked = false;
    const modal = openAvoidDialog({
      mode: 'move', streams: opts.streams, game: opts.game, reasons: opts.reasons, keeps: opts.keeps, client, playName: name,
      playAccount: opts.play_account, keepDefault: opts.keep_default, likeOffered: opts.like_offered, others: opts.others, recording: opts.recording,
      send: (answer) => jsonFetch(`/api/iptv-output/plays/${encodeURIComponent(id)}/move`,
        { method: 'POST', body: JSON.stringify({ ...answer, channel_id: opts.streams[0].channel_id }) })
        .then((r) => {
          asked = true;
          showToast(r.message, { type: r.warning ? 'warning' : 'success' });
        })
        .catch((err) => {
          if (answer.keep !== 'play') throw err;
          // Just this play: nothing was kept, the play is as it was or gone. The page redraws and
          // the dialog closes with the reason said.
          asked = true;
          showToast(err.message, { type: 'error' });
        }),
    });
    // Every way the dialog closes (Cancel, Escape, the backdrop, a sent answer) takes it out of the page.
    const watch = new MutationObserver(() => { if (!modal.isConnected) { watch.disconnect(); resolve(asked); } });
    watch.observe(document.body, { childList: true });
  });
}

/* "Problem with ...?" for a channel a finished play was on, from Recent plays and the Activity tab
   (dev/changelog/2018): the same dialog with nothing to move. `play` is the stored play's id,
   `channel` the channel's. */
async function stopUsingPast({ play, channel, client, name }) {
  let opts;
  try {
    opts = await jsonFetch(`/api/iptv-output/history/${play}/stop-options?channel_id=${channel}`);
  } catch (err) {
    showToast(err.message, { type: 'error' });
    return;
  }
  openAvoidDialog({
    mode: 'past', streams: opts.streams, game: opts.game, gameNote: opts.game_note, reasons: opts.reasons, keeps: opts.keeps,
    client, playName: name, playAccount: opts.play_account, likeOffered: opts.like_offered,
    send: (answer) => jsonFetch(`/api/iptv-output/history/${play}/stop`,
      { method: 'POST', body: JSON.stringify({ ...answer, channel_id: Number(channel) }) })
      .then((r) => showToast(r.message, { type: 'success' })),
  });
}
