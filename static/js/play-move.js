/* Watching now's two actions on a play, the one handler of each for Home and the IPTV Output
   page, loaded by those two pages only. The element carries the play (data-id), the player
   (data-client) and what it asked for (data-name). Each resolves true when the action was asked
   for, whatever came of it, so the page redraws its Watching now either way. */

/* "Problem with this channel?" (app/output_feed.py::move_by_hand, dev/changelog/1675). The
   stop-using dialog (avoid-channel.js, dev/changelog/1889) asks why and how long to keep it off
   the channel it leaves. A refused move leaves the play as it was, an ended one is gone. */
function movePlay(el) {
  const d = el.dataset;
  return moveOffPlay({ id: d.id, client: d.client, name: d.name });
}

/* "Stop this play", after a confirm. A refusal is said in a toast; the play's row says the rest
   once the card is redrawn. */
async function stopPlay(el) {
  const d = el.dataset;
  // Who else is on its provider connection: it stays open for them.
  const others = JSON.parse(d.others || '[]');
  const stops = `The IPTV player at ${d.client} stops playing ${d.name}`;
  const ok = await confirmModal({
    title: 'Stop this play?',
    message: d.recording ? `${stops}. The recording it is watching carries on.` : others.length
      ? `${stops}. ${joinLabels(others)} ${new Set(others).size === 1 ? 'keeps' : 'keep'} watching, so the connection stays in use.`
      : `${stops} and its connection is free again.`,
    consequence: 'Nothing stops the player from tuning in again. To keep it off a channel, hide the channel.',
    confirmLabel: 'Stop',
    danger: true,
  });
  if (!ok) return false;
  try {
    await jsonFetch(`/api/iptv-output/plays/${encodeURIComponent(d.id)}/stop`, { method: 'POST', body: '{}' });
  } catch (err) {
    showToast(err.message || 'That did not work.', { type: 'error' });
  }
  return true;
}

/* A play's chain of channels (dev/changelog/2017): every channel it was on, with its account,
   login and host, how long, why it left and what the move into it passed over. The page draws it
   in a <template> beside the button, so a swapped region carries its own; this opens it in the
   one dialog. Wired here once for Home and the IPTV Output page alike. */
function openPlayChain(el) {
  const tpl = document.querySelector(`template[data-chain-for="${CSS.escape(el.dataset.chain)}"]`);
  if (!tpl) return;
  buildModal({ title: `Where ${el.dataset.title} played from`, body: tpl.content.cloneNode(true),
               tile: ['play', 'green'] });
}

document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-act="play-chain"]');
  if (!el) return;
  e.preventDefault();
  openPlayChain(el);
});
