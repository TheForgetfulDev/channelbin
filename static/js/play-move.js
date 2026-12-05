/* Watching now's "Move to another channel" (app/output_feed.py::move_by_hand, dev/changelog/1675):
   the one handler for the dashboard and the IPTV Output page, loaded by those two pages only. The
   element carries the play (data-id), the player (data-client) and what it asked for (data-name).
   The stop-using dialog (avoid-channel.js, dev/changelog/1889) asks why and how long to keep it off
   the channel it leaves. Resolves true when the move was asked for, whatever came of it - a
   refused move leaves the play as it was, an ended one is gone - so the page redraws its Watching
   now either way. */
function movePlay(el) {
  const d = el.dataset;
  return moveOffPlay({ id: d.id, client: d.client, name: d.name });
}
