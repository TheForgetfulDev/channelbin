/* Move to a channel collection (DESIGN-collections.md 7.3, dev/changelog/2266): a merged channel
   nothing records from becomes a collection whole, and one that records can move the channels
   with Recording off to a new one. Asked from the merged channel's page, its banner or its menu.

   What the dialog says comes from GET .../collection, read when it opens, so it describes the
   merged channel as it is now and not as the page was drawn. The server asks every question again
   on the click and its refusal is shown in the dialog, which stays open with the name typed.
   Depends on util.js (buildModal, escHtml, counted, jsonFetch, showToast, showToastAfterLoad).

   opts: groupName; url - the .../collection address; nameMax; onError(message). */
async function openMoveToCollection(opts) {
  let p;
  try {
    p = await jsonFetch(opts.url);
  } catch (err) {
    opts.onError(err.message || 'What would move could not be read.');
    return null;
  }
  const whole = p.kind === 'all';
  const n = counted(p.moving, 'channel');
  const row = (k, v) => `<div class="srow wide"><span class="sk">${k}</span><span class="sv">${v}</span></div>`;
  const quoted = (names) => names.map((x) => `"${escHtml(x)}"`).join(', ');
  const rows = [];
  if (whole) {
    rows.push(row('Moves', `${n}, each with its Health check switch${p.check_off ? ` (${p.check_off} off)` : ''}, and the health check with its schedule and results`));
    rows.push(row('Goes away', 'The Recording switches (all off), the format setting, adding it to the TV Guide, and its Activity timeline. A channel collection has a History of its own, which starts with this move'));
    if (p.delete_at) rows.push(row('Delete date', `It is still deleted ${fmtDateTz(new Date(p.delete_at), { dateStyle: 'medium', timeStyle: 'short' })}, as a channel collection`));
    if (p.delete_passed) rows.push(row('Delete date', 'Its delete date has passed, so it does not go along. The channel collection stays until you delete it'));
    if (p.no_account) rows.push(row('Does not move', `${counted(p.no_account, 'channel')} that no account has any more`));
    if (p.in_collections.length) rows.push(row('Leaves', `${p.in_collections.length === 1 ? 'The channel collection' : 'The channel collections'} ${quoted(p.in_collections)}, where it is one entry today`));
  } else {
    rows.push(row('Moves', `${n} with Recording off, each with ${p.moving === 1 ? 'its' : 'their'} results so far`));
    rows.push(row('Stays', `${counted(p.staying, 'channel')}, the TV Guide row, the format and every recording`));
    if (p.kept_for_listings) rows.push(row('Also stays', `${escHtml(p.kept_for_listings)}. Its Recording is off, but you chose it to fill the TV Guide row's listings`));
    rows.push(row('Health checks', 'The collection gets a check of its own on the same schedule. This one goes on testing what stays'));
    rows.push(row('Switches', 'No Recording or Health check switch is changed on a channel that stays'));
  }
  if (p.auto_rules.length) {
    const one = p.auto_rules.length === 1;
    rows.push(row('Auto-record', `${one ? 'The rule' : 'The rules'} ${quoted(p.auto_rules)} ${one ? 'names' : 'name'} this merged channel. ${whole
      ? `${one ? 'It stops' : 'They stop'} scheduling until ${one ? 'its search is' : 'their searches are'} changed`
      : `${one ? 'It' : 'They'} will no longer find the channels that move`}`));
  }
  const body = `<p class="card-note">${whole
    ? `<strong>${escHtml(opts.groupName)}</strong> becomes a channel collection: a set of channels to check, or to send to IPTV players. Nothing records from it.`
    : `${n} of this merged channel's ${p.moving + p.staying} ${p.moving === 1 ? 'has' : 'have'} Recording off, so ${p.moving === 1 ? 'it is' : 'they are'} here only to be tested. ${p.moving === 1 ? 'It moves' : 'They move'} to a new channel collection.`}</p>`
    + `<div class="form-group"><label for="mv-name">The channel collection's name</label>`
    + `<input class="form-control" id="mv-name" maxlength="${opts.nameMax || 255}" value="${escHtml(p.name)}"></div>`
    + `<div class="statlist prose">${rows.join('')}</div>`
    + `<div class="notice notice-warn" id="mv-err" role="alert"${p.blocked ? '' : ' hidden'}>${escHtml(p.blocked || '')}</div>`;
  const modal = buildModal({
    title: whole ? 'Move to a channel collection' : `Move ${n} to a channel collection`,
    body,
    footer: [
      { label: 'Cancel', class: 'btn' },
      { label: whole ? 'Move it' : (p.moving === 1 ? 'Move it' : 'Move them'), class: 'btn btn-primary', onClick: () => { go(); return false; } },
    ],
  });
  const btn = modal.querySelector('.modal-foot .btn-primary');
  const errEl = modal.querySelector('#mv-err');
  const say = (msg) => { errEl.textContent = msg; errEl.hidden = !msg; };
  btn.disabled = !!p.blocked;
  function go() {
    const name = modal.querySelector('#mv-name').value.trim();
    if (!name) { say('Give the channel collection a name.'); return; }
    say('');
    btn.disabled = true;
    jsonFetch(opts.url, { method: 'POST', body: JSON.stringify({ kind: p.kind, name }) }).then((res) => {
      const r = res.refresh || {};
      showToastAfterLoad(`${counted(res.channels, 'channel')} moved to ${res.name}.`
        + (r.queued ? ` The page fills in when ${r.waiting_for} finishes.` : ''), { durationMs: 8000 });
      location.href = res.url;  // nav-ok: the move ends on the collection's own page
    }).catch((err) => { btn.disabled = false; say(err.message || 'It could not be moved.'); });
  }
  return modal;
}
