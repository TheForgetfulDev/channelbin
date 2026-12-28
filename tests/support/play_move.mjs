/* Drives static/js/play-move.js::movePlay() and avoid-channel.js::stopUsingPast() in jsdom and prints what it observed as JSON. Called
   by tests/test_play_move_js.py, which owns every assertion - this file only reports. The
   shipped util.js, avoid-channel.js (the stop-using dialog, dev/changelog/1889) and play-move.js
   are evaluated as the pages' <script src> tags would; only fetch is stood in for: the dialog's
   options (one answer for a live and a finished play alike), then each post answered from a
   queue the run sets.

   argv: <repo root> <JSON {move, past, game}: channel_avoids.keep_options()'s lists>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, KEEPS_JSON] = process.argv;
const KEEPS = JSON.parse(KEEPS_JSON);
const JS = ['util.js', 'avoid-channel.js', 'play-move.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
  <button id="stop" data-act="stop" data-id="s/1" data-client="10.0.0.9" data-name="Game feeds"
          data-others="[&quot;mia&quot;, &quot;10.0.0.7&quot;]">Stop</button>
  <button id="stop-twice" data-act="stop" data-id="s/1" data-client="10.0.0.9" data-name="Game feeds"
          data-others="[&quot;10.0.0.7&quot;, &quot;10.0.0.7&quot;]">Stop</button>
  <button id="stop-alone" data-act="stop" data-id="s/1" data-client="10.0.0.9" data-name="Game feeds">Stop</button>
  <button id="stop-recording" data-act="stop" data-id="s/1" data-client="10.0.0.9" data-name="Game feeds"
          data-others="[&quot;mia&quot;]" data-recording="The game">Stop</button>
  <button id="move" data-act="move-play" data-id="s/1" data-client="10.0.0.9"
          data-name="Game feeds" data-channel="Feed a">Problem with this channel?</button>
</body></html>`;

// A group's play with no game, on one stream carried by two accounts.
const OPTIONS = {
  success: true, game: null, game_note: 'The game it played is no longer stored.',
  streams: [{ channel_id: 11, name: 'Feed a', copies: [
    { account: { id: 1, name: 'Account One', color: null }, channel_ids: [11], held: false },
    { account: { id: 2, name: 'Account Two', color: null }, channel_ids: [12], held: false }] }],
  play_account: { id: 1, name: 'Account One' },
  reasons: [{ code: 'wrong_show', label: 'Not what it should show', sub: 'It is on, but not what this play is for.', reach: 'stream' },
    { code: 'picture', label: 'Poor picture or keeps dropping', sub: 'This can be the account.', reach: 'one' }],
  keep_default: 'play', keeps: KEEPS.move,
};
// The same play carrying a game: the server says to start on this game (dev/changelog/2296).
const GAME_OPTIONS = {
  ...OPTIONS, game_note: '',
  game: { name: 'Bruins at Leafs', one: 'game', league: 'NHL', league_one: 'game', sport: 'Ice Hockey', leagues: ['NHL'] },
  reasons: [{ code: 'wrong_game', label: 'Not this game', sub: 'The listing names this game.', reach: 'stream' },
    { code: 'picture', label: 'Poor picture or keeps dropping', sub: 'This can be the account.', reach: 'one' }],
  keep_default: 'game', keeps: KEEPS.game,
};
// Two more on its connection, one with nowhere else to go.
const SHARED_OPTIONS = { ...OPTIONS, others: [{ who: 'mia', name: 'Game feeds', stays: false },
  { who: '10.0.0.7', name: 'Feed a', stays: true }] };
const PAST_OPTIONS = { ...OPTIONS, keeps: KEEPS.past };
let options = OPTIONS;

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(PAGE, {
  runScripts: 'dangerously', pretendToBeVisual: true,
  url: 'http://localhost:5000/', virtualConsole: vc,
});
const w = dom.window;
const d = w.document;
const posts = [];
const gets = [];
const answers = [];
w.fetch = async (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  if (method === 'GET') {
    gets.push(url);
    return { ok: true, status: 200, statusText: '200', json: async () => options };
  }
  posts.push({ call: `${method} ${url}`, body: opts.body ? JSON.parse(opts.body) : null });
  const [status, body] = answers.shift();
  return { ok: status < 400, status, statusText: String(status), json: async () => body };
};
JS.forEach((src) => w.eval(src));

const toasts = () => Array.from(d.querySelectorAll('.toast')).map((t) => ({
  text: t.textContent.trim(), cls: t.className,
}));
const modal = () => d.querySelector('.modal');
const tick = async () => { for (let i = 0; i < 4; i += 1) await new Promise((r) => setTimeout(r, 0)); };

/* Opens the dialog through `open` (movePlay, or stopUsingPast for a finished play), reads what it
   shows, picks a reason (and a "Keep it off" answer when `keep` is given), presses the confirm
   button or Cancel, and reports whether the dialog stayed open and what its foot said then. A
   dialog left open is cancelled after that, so the run always ends. */
async function run(answer, confirm, { likeOff = false, reason = 'picture', keep = null, alone = false, open = () => w.movePlay(d.getElementById('move')) } = {}) {
  if (answer) answers.push(answer);
  const before = posts.length;
  const p = open();
  await tick();
  const ov = modal();
  const text = (sel) => ((ov.querySelector(sel) || {}).textContent || '').replace(/\s+/g, ' ').trim();
  const everyone = () => ov.querySelector('[data-av="everyone"]');
  const shown = ov ? {
    title: text('.modal-head h2'),
    intro: text('.notice'),
    everyone: everyone() ? everyone().checked : null,
    others: everyone() ? everyone().closest('.gd-field').textContent.replace(/\s+/g, ' ') : '',
    along: Array.from(ov.querySelectorAll('.av-along ul:not([aria-hidden]) li')).map((o) => o.textContent),
    keep: ov.querySelector('select[data-av="scope"]').value,
    keeps: Array.from(ov.querySelectorAll('select[data-av="scope"] option')).map((o) => o.value),
    labels: Array.from(ov.querySelectorAll('select[data-av="scope"] option')).map((o) => o.textContent),
    what: text('[data-av-what]'),
    note: text('.modal-foot-note'),
    confirm: Array.from(ov.querySelectorAll('.modal-foot .btn')).pop().textContent,
  } : null;
  if (confirm) {
    const sel = ov.querySelector('select[data-av="reason"]');
    sel.value = reason;
    sel.dispatchEvent(new w.Event('change', { bubbles: true }));
    if (keep) {
      const scope = ov.querySelector('select[data-av="scope"]');
      scope.value = keep;
      scope.dispatchEvent(new w.Event('change', { bubbles: true }));
    }
  }
  const like = () => ov.querySelector('[data-av="like"]');
  const likeSeen = like() ? { on: like().checked, row: like().closest('.gd-field').textContent.replace(/\s+/g, ' ').trim(),
    what: text('[data-av-what]') } : null;
  if (likeOff) {
    const rows = () => Array.from(ov.querySelectorAll('.gd-field')).map((x) => x.textContent.replace(/\s+/g, ' ').trim());
    const before2 = rows();
    like().checked = false;
    like().dispatchEvent(new w.Event('change', { bubbles: true }));
    const after2 = rows();
    likeSeen.off = { what: text('[data-av-what]'), focused: d.activeElement === like(), on: like().checked,
      changed: before2.length === after2.length ? before2.filter((x, n) => x !== after2[n]).length : -1 };
  }
  let alongOff = null;
  if (alone) {
    everyone().checked = false;
    everyone().dispatchEvent(new w.Event('change', { bubbles: true }));
    alongOff = { lines: Array.from(ov.querySelectorAll('.av-along ul:not([aria-hidden]) li')).map((o) => o.textContent),
      focused: d.activeElement === everyone() };
  }
  const btns = Array.from(ov.querySelectorAll('.modal-foot .btn'));
  (confirm ? btns[btns.length - 1] : btns[0]).click();
  await tick();
  const stayed = Boolean(modal());
  const footAfter = stayed ? text('.modal-foot-note') : null;
  if (stayed) {
    modal().querySelectorAll('.modal-foot .btn')[0].click();
    await tick();
  }
  const result = await p;
  await tick();
  const out = { shown, likeSeen, alongOff, result, stayed, footAfter, posts: posts.slice(before), toasts: toasts() };
  d.querySelectorAll('.toast').forEach((t) => t.remove());
  while (modal()) modal().remove();
  return out;
}

const past = () => w.stopUsingPast({ play: '7', channel: '11', client: '10.0.0.9', name: 'Game feeds' });
const out = {};
out.cancelled = await run(null, false);
out.moved = await run([200, { success: true, moved: true, message: 'Moved to "Feed b".', warning: false }], true);
out.keptNotMoved = await run([200, { success: true, moved: false, warning: true,
  message: '"Feed a" is hidden, and listed with your hidden channels. It could not move: No other channel.' }],
true, { keep: 'hide' });
out.unsaved = await run([503, { error: 'What you chose could not be saved, so nothing changed.' }], true, { keep: 'hide' });
out.refused = await run([409, { error: 'No other channel can play it right now.' }], true);
options = PAST_OPTIONS;
out.past = await run([200, { success: true, message: '"Feed a" is hidden, and listed with your hidden channels.' }],
  true, { keep: 'hide', open: past });
out.pastRefused = await run([404, { error: 'The channel it played is no longer stored.' }], true, { keep: 'last', open: past });
options = SHARED_OPTIONS;
const went = [200, { success: true, moved: true, message: 'Moved to "Feed b".', warning: false }];
out.everyone = await run(went, true);
out.alone = await run(went, true, { alone: true });
out.everyoneAgain = await run(null, false);
const stopText = async (id) => {
  const p = w.stopPlay(d.getElementById(id));
  await tick();
  const said = modal().textContent.replace(/\s+/g, ' ');
  modal().querySelectorAll('.modal-foot .btn')[0].click();
  await p;
  while (modal()) modal().remove();
  return said;
};
out.stopShared = await stopText('stop');
out.stopTwice = await stopText('stop-twice');
out.stopAlone = await stopText('stop-alone');
out.stopRecording = await stopText('stop-recording');
options = { ...SHARED_OPTIONS, recording: true };
out.recording = await run(null, false);
options = GAME_OPTIONS;
out.game = await run([200, { success: true, moved: true, message: 'Moved to "Feed b".', warning: false }], true);
options = { ...GAME_OPTIONS, like_offered: true };
out.like = await run(went, true);
out.likeOff = await run(went, true, { likeOff: true });
out.likePlay = await run(went, true, { keep: 'play' });
options = OPTIONS;
out.gets = gets;
out.errors = errors;
process.stdout.write(JSON.stringify(out));
