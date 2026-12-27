/* Drives the REAL IPTV Output page (static/js/iptv-output.js over the markup the app rendered)
   in jsdom and prints what it observed as JSON. Called by tests/test_iptv_output_page_js.py,
   which owns every assertion - this file only reports. Faked: fetch (every request recorded;
   a GET of the page answers the same render), the clipboard, setInterval (recorded, so the
   live refresh's turn is run by hand) and layout (jsdom_layout.mjs). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const JS = ['util.js', 'play-move.js', 'iptv-output.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const PASSWORD = 'p&w=1';
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { errors.push(e.message); });
const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                              url: 'http://localhost:5000/iptv-output', virtualConsole: vc });
const w = dom.window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
const intervals = [];
w.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
const copied = [];
Object.defineProperty(w.navigator, 'clipboard', { value: { writeText: (t) => { copied.push(t); return Promise.resolve(); } } });
const requests = [];
const REFUSE = new Set();
// What a login's Choose channels read answers (routes/iptv_output.py::login_channels): two
// categories, a row off the output, a picture-in-picture channel with its swapped copy.
let CHANNELS = { success: true, name: 'Kim', mode: 'only', picked: [2], rows: [
  { id: 2, name: 'Alpha', category: 'News', num: 1, off: '', swapped: false },
  { id: 4, name: 'Beta', category: 'News', num: 0, off: 'Taken off the output', swapped: false },
  { id: 3, name: 'Game feeds', category: 'Sports', num: 2, off: '', swapped: false },
  // A league's numbered channels, one choice whose id is the league's pick (dev/changelog/1842).
  { id: -7, name: 'Hockey 1 to Hockey 3', category: 'Sports', num: 3, off: '', swapped: false,
    league: '3 numbered sports channels. Picked as one, with any it adds later' },
  { id: 2000000002, name: 'PiP 1', category: 'ChannelBin', num: 3, off: '', swapped: true },
] };
// What a login's Choose accounts read answers (routes/iptv_output.py::login_accounts): one
// account the output plays from and one it leaves out, the login on the output's list.
const ACCOUNTS = { success: true, name: 'Kim', own: false, picked: [], accounts: [
  { id: 1, name: 'Acct', on_output: true },
  { id: 2, name: 'Other', on_output: false },
] };
// The messages sent to ChannelBin TVs (player_messages.history()).
const TV_SETTINGS = [
  { key: 'channel_view', group: 'Channel <view>', label: 'Channel view', about: '', kind: 'choice', default: 'guide', value: 'now_and_next',
    choices: [{ value: 'guide', label: 'TV guide' }, { value: 'now_and_next', label: 'Now and next' }] },
  { key: 'hours', group: 'Channel <view>', label: 'Hours', about: '', kind: 'choice', default: 2, value: 2,
    choices: [{ value: 2, label: '2' }, { value: 3, label: '3' }] },
  { key: 'guide_box_title', group: 'On each program', label: 'Title', about: 'The name', kind: 'switch', default: true, value: true },
  { key: 'guide_box_times', group: 'On each program', label: 'Times', about: '', kind: 'switch', default: false, value: false }];
let MESSAGES = [{ id: 7, text: 'Back <b>soon</b>', sent: '8:10 PM', shown: 'Shown until it is read', summary: 'read on 1 of 2 TVs',
  tvs: [{ name: 'Den', login: 'Kim', read: true, state: 'read 8:14 PM' }, { name: 'Attic', login: 'Kim', read: false, state: 'not read yet' }] }];
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = String(url).replace('http://localhost:5000', '');
  const body = opts.body ? JSON.parse(opts.body) : null;
  requests.push({ method, path, body });
  const json = (status, payload) => Promise.resolve({ ok: status < 400, status, statusText: 'x',
    json: () => Promise.resolve(payload), text: () => Promise.resolve(HTML) });
  if (/^\/api\/iptv-output\/logins\/\d+\/password$/.test(path)) return json(200, { success: true, password: PASSWORD });
  if (REFUSE.has(path)) return json(400, { error: 'Refused by the server.' });
  if (/^\/api\/iptv-output\/logins\/\d+\/channels$/.test(path)) return json(200, CHANNELS);
  if (method === 'GET' && path === '/api/iptv-output/messages') return json(200, { success: true, messages: MESSAGES });
  if (/^\/api\/iptv-output\/tvs\/\d+\/settings$/.test(path)) return json(200, method === 'GET' ? { success: true, name: 'Den', settings: TV_SETTINGS } : { success: true, name: 'Den', on_now: true });
  if (method === 'POST' && path === '/api/iptv-output/tvs') return json(200, { success: true, name: 'Attic' });
  if (method === 'POST' && path === '/api/iptv-output/messages') return json(200, { success: true, id: 9, tvs: 1 });
  if (/^\/api\/iptv-output\/logins\/\d+\/accounts$/.test(path)) return json(200, ACCOUNTS);
  if (method === 'POST' && path.startsWith('/api/iptv-output/rows/')) return json(200, { success: true, name: 'x', on: body.on, cut: body.on ? 0 : 1 });
  return json(200, { success: true });
};
JS.forEach((src) => w.eval(src));

const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(); };
const change = async (el) => { el.dispatchEvent(new w.Event('change', { bubbles: true })); await wait(); };
const flip = async (input) => { input.checked = !input.checked; await change(input); };
const modal = () => d.querySelector('.modal');
const modalButton = (label) => Array.from(modal().querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === label);
const since = (n) => requests.slice(n).map((r) => `${r.method} ${r.path}`);
const toasts = () => Array.from(d.querySelectorAll('.toast')).map((t) => t.textContent.trim());
const out = { errors, live_ms: intervals.map((i) => i.ms) };


/* Connection details */
let mark;
await click(d.querySelector('[data-tab="playlist"]'));
out.playlist_shown = !d.querySelector('[data-pane="playlist"]').hidden && d.querySelector('[data-pane="xtream"]').hidden;
const m3u = d.querySelector('[data-pane="playlist"] .of-conn');
out.m3u_masked = m3u.querySelector('.v').textContent;
await click(m3u.querySelector('[data-act="reveal"]'));
out.m3u_revealed = m3u.querySelector('.v').textContent;
await click(m3u.querySelector('[data-act="reveal"]'));
out.m3u_masked_again = m3u.querySelector('.v').textContent;
await click(m3u.querySelector('[data-act="copy"]'));
const pw = d.querySelector('[data-pane="xtream"] [data-secret-text]').closest('.of-conn');
await click(pw.querySelector('[data-act="reveal"]'));
out.xtream_revealed = pw.querySelector('.v').textContent;
await click(pw.querySelector('[data-act="reveal"]'));
out.xtream_masked_again = pw.querySelector('.v').textContent;
await click(d.querySelector('[data-pane="xtream"] [data-secret] '));
await click(d.querySelector('[data-pane="xtream"] [data-act="copy"]'));
out.copied = copied.slice();

/* The Connect card shows one login at a time, and the picker at its top swaps which; the eye
   asks for the password of the login shown (dev/changelog/1781). */
const connPick = d.getElementById('of-conn-login');
const shownUsers = () => Array.from(d.querySelectorAll('#of-connect [data-pane="xtream"] [data-conn-login]'))
  .filter((el) => !el.hidden).map((el) => el.querySelector('[data-copy-value]').textContent);
out.conn_picker = connPick ? Array.from(connPick.options).map((o) => o.textContent) : null;
out.conn_shown_first = shownUsers();
connPick.value = connPick.options[1].value;
await change(connPick);
out.conn_shown_picked = shownUsers();
mark = requests.length;
await click(d.querySelector('#of-connect [data-pane="xtream"] [data-conn-login]:not([hidden]) [data-act="reveal"]'));
out.conn_reveal = { paths: requests.slice(mark).map((r) => r.path), picked: connPick.value };

/* Accounts */
mark = requests.length;
await flip(d.querySelector('#of-accounts input[data-act="account"]'));
await wait(40);
out.account_post = requests[mark] ? { path: requests[mark].path, body: requests[mark].body } : null;

/* Settings card: a number is saved as a number, through the Settings page's route. */
mark = requests.length;
const max = d.querySelector('[data-setting-path="integrations.output_feed.max_viewers"]');
max.value = '5';
// The next row is already being typed in when the save lands.
const idle = d.querySelector('[data-setting-path="integrations.output_feed.idle_seconds"]');
idle.value = '4';
await change(max);
await wait(40);
out.half_typed_survives_a_save = d.querySelector('[data-setting-path="integrations.output_feed.idle_seconds"]').value;
out.saved_field_shows_what_was_saved = d.querySelector('[data-setting-path="integrations.output_feed.max_viewers"]').value;
out.setting_post = requests[mark] ? { path: requests[mark].path, body: requests[mark].body } : null;
mark = requests.length;
const modeSel = d.querySelector('[data-setting-path="integrations.output_feed.mode"]');
modeSel.value = 'redirect';
await change(modeSel);
await wait(40);
out.mode_post = requests[mark] ? requests[mark].body : null;

/* Recent plays: a chip is a link, swapped through the page's one queue. */
mark = requests.length;
await click(d.querySelector('#of-recent a[data-hist="refused"]'));
await wait(40);
out.chip_fetch = since(mark);
out.chip_address = w.location.pathname + w.location.search;
w.history.replaceState(null, '', '/iptv-output');

/* Stop this play */
mark = requests.length;
await click(d.querySelector('[data-act="stop"]'));
out.stop_asks = modal() ? modal().querySelector('.modal-head h2').textContent.trim() : '';
await click(modalButton('Stop'));
await wait(40);
out.stop_posts = since(mark);

/* Choose channels (dev/changelog/1764): the list comes from the login's own read, a search
   narrows it, "Pick all shown" picks only what the search left, and Save posts feed ids. */
const luBoxes = () => Array.from(modal().querySelectorAll('.of-lu-list input[type="checkbox"]'));
const luTicked = () => luBoxes().filter((b) => b.checked).map((b) => Number(b.value));
const luSearch = (text) => {
  const box = modal().querySelector('.of-lu-tools .search');
  box.value = text;
  box.dispatchEvent(new w.Event('input', { bubbles: true }));
};
const luOpen = async () => {
  // Asked again each time: a save swaps the card for the server's render.
  await click(d.querySelector('#of-logins tr[data-login] [data-act="login-channels"]'));
  await wait(40);
};
mark = requests.length;
await luOpen();
out.lu_fetch = since(mark);
out.lu_initial = {
  title: modal().querySelector('.modal-head h2').textContent.trim(),
  wide: !modal().querySelector('.modal-panel').classList.contains('modal-narrow'),
  picked: luTicked(),
  pick_shown: !modal().querySelector('.of-lu-pick').hidden,
  n: modal().querySelector('.of-lu-n').textContent,
  heads: Array.from(modal().querySelectorAll('.of-lu-head')).map((h) => h.textContent),
  notes: Array.from(modal().querySelectorAll('.of-lu-list .check-row')).map((l) => l.textContent.replace(/\s+/g, ' ').trim()),
};
luSearch('news');
out.lu_searched_category = luBoxes().filter((b) => !b.closest('label').hidden).map((b) => Number(b.value));
luSearch('ga');
out.lu_searched = luBoxes().filter((b) => !b.closest('label').hidden).map((b) => Number(b.value));
out.lu_heads_shown = Array.from(modal().querySelectorAll('[data-lu-cat]')).filter((c) => !c.hidden).map((c) => c.querySelector('.of-lu-head').textContent);
await click(modal().querySelector('[data-lu="all"]'));
out.lu_after_pick_all = { picked: luTicked(), n: modal().querySelector('.of-lu-n').textContent };
luSearch('');
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.lu_post = requests.slice(mark).filter((r) => r.method === 'POST').map((r) => ({ path: r.path, body: r.body }));
out.lu_closed = !modal();
// Nothing picked is refused before anything is sent.
await luOpen();
await click(modal().querySelector('[data-lu="none"]'));
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.lu_empty = { posts: requests.slice(mark).filter((r) => r.method === 'POST').length, open: Boolean(modal()),
                 toast: toasts().some((t) => t.includes('Pick at least one channel')) };
// Everything hides the list and posts null.
const all = modal().querySelector('input[name="of-lu-mode"][value="all"]');
all.checked = true;
await change(all);
out.lu_everything_hides_list = modal().querySelector('.of-lu-pick').hidden;
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.lu_everything_post = requests.slice(mark).filter((r) => r.method === 'POST').map((r) => r.body);
// Everything except (dev/changelog/1787): a login read in that mode opens on it with its
// left-out channels ticked; Save posts them as lineup_except, nothing ticked is refused.
CHANNELS = { ...CHANNELS, mode: 'except', picked: [4] };
await luOpen();
const checkedMode = () => modal().querySelector('input[name="of-lu-mode"]:checked').value;
out.lu_except_initial = { mode: checkedMode(), picked: luTicked(),
                          pick_shown: !modal().querySelector('.of-lu-pick').hidden };
await click(modal().querySelector('[data-lu="none"]'));
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.lu_except_empty = { posts: requests.slice(mark).filter((r) => r.method === 'POST').length,
                        toast: toasts().some((t) => t.includes('Pick at least one channel to leave out')) };
luBoxes().find((b) => b.value === '3').checked = true;
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.lu_except_post = requests.slice(mark).filter((r) => r.method === 'POST').map((r) => r.body);
// From Everything, the except choice shows the list again.
CHANNELS = { ...CHANNELS, mode: 'all', picked: [] };
await luOpen();
out.lu_all_initial = { mode: checkedMode(), pick_shown: !modal().querySelector('.of-lu-pick').hidden };
const except = modal().querySelector('input[name="of-lu-mode"][value="except"]');
except.checked = true;
await change(except);
out.lu_except_shows_list = !modal().querySelector('.of-lu-pick').hidden;
await click(modalButton('Cancel'));
await wait(20);

/* Choose accounts (dev/changelog/1765): the login's own read, the list hidden while it plays
   from the output's accounts, nothing picked refused, Save posts account ids or null. */
const laOpen = async () => {
  await click(d.querySelector('#of-logins tr[data-login] [data-act="login-accounts"]'));
  await wait(40);
};
mark = requests.length;
await laOpen();
out.la_fetch = since(mark);
out.la_initial = {
  title: modal().querySelector('.modal-head h2').textContent.trim(),
  wide: !modal().querySelector('.modal-panel').classList.contains('modal-narrow'),
  list_hidden: modal().querySelector('.of-la-pick').hidden,
  rows: Array.from(modal().querySelectorAll('.of-la-pick .check-row')).map((l) => l.textContent.replace(/\s+/g, ' ').trim()),
};
const pick = modal().querySelector('input[name="of-la-mode"][value="pick"]');
pick.checked = true;
await change(pick);
out.la_list_shown = !modal().querySelector('.of-la-pick').hidden;
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.la_empty = { posts: requests.slice(mark).filter((r) => r.method === 'POST').length, open: Boolean(modal()),
                 toast: toasts().some((t) => t.includes('Pick at least one account')) };
modal().querySelector('.of-la-pick input[value="2"]').checked = true;
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.la_post = requests.slice(mark).filter((r) => r.method === 'POST').map((r) => ({ path: r.path, body: r.body }));
out.la_closed = !modal();
await laOpen();
mark = requests.length;
await click(modalButton('Save'));
await wait(40);
out.la_output_post = requests.slice(mark).filter((r) => r.method === 'POST').map((r) => r.body);

/* Change a login: prefilled but never with its password, which an empty field keeps, and its two
   home-only switches shown as they are and sent as they are left (dev/changelog/1781). */
mark = requests.length;
const loginRow = d.querySelector('#of-logins tr[data-login][data-user="tv"]');
await click(loginRow.querySelector('[data-act="login-edit"]'));
out.login_prefill = { user: d.getElementById('of-l-user').value, pass: d.getElementById('of-l-pass').value,
  ask: d.getElementById('of-l-ask').value,
  direct: d.getElementById('of-l-direct').checked, whole: d.getElementById('of-l-whole').checked };
d.getElementById('of-l-direct').checked = false;
const guestShown = () => ['of-l-guest-more', 'of-l-guest-answer', 'of-l-guest-wide'].map((id) => !d.getElementById(id).hidden);
out.guest_steps = [guestShown()];
const setField = (id, value) => { const el = d.getElementById(id); if (el.type === 'checkbox') el.checked = value; else el.value = value;
  el.dispatchEvent(new w.Event('change', { bubbles: true })); out.guest_steps.push(guestShown()); };
setField('of-l-guest', true);
setField('of-l-guest-move', 'choose');
setField('of-l-guest-move', 'off');
setField('of-l-guest-move', 'set');
setField('of-l-guest-keep', 'last');
d.getElementById('of-l-ask').value = '1.5';
await click(modalButton('Save'));
await wait(40);
const loginPost = requests.slice(mark).find((r) => r.method === 'POST');
out.login_post = loginPost ? { path: loginPost.path, body: loginPost.body, row: loginRow.dataset.login } : null;

/* Messages to ChannelBin TVs (dev/changelog/2325): the form sends to everyone or to the logins
   ticked, and refuses an empty message or no login itself; the list escapes what was written and
   deletes after asking. */
{
  const field = (id) => d.getElementById(id);
  const openForm = () => click(d.querySelector('[data-act="tv-message"]'));
  const send = async (n = requests.length) => { await click(modalButton('Send')); await wait(40);
    return requests.slice(n).filter((r) => r.method === 'POST').map((r) => ({ path: r.path, body: r.body })); };
  await openForm();
  out.msg_empty = await send();
  field('of-msg-text').value = ' Back at 9 ';
  out.msg_logins_hidden = [field('of-msg-logins').hidden];
  const before = requests.length;
  modalButton('Send').click(); // pressed twice, sent once
  out.msg_everyone = await send(before);
  out.msg_closed = !modal();
  await openForm();
  field('of-msg-text').value = 'Kim only';
  await flip(field('of-msg-all'));
  out.msg_logins_hidden.push(field('of-msg-logins').hidden);
  out.msg_none_picked = await send();
  modal().querySelector('#of-msg-logins input').checked = true;
  field('of-msg-keep').value = 'day';
  out.msg_picked = await send();
  await click(d.querySelector('[data-act="tv-messages"]'));
  await wait(40);
  const row = modal().querySelector('[data-message="7"]');
  out.msg_list = { text: row.querySelector('.row-name').textContent, bold: Boolean(row.querySelector('b')),
    subs: Array.from(row.querySelectorAll('.row-sub')).map((s) => s.textContent) };
  await click(row.querySelector('[data-msg-delete]'));
  const asked = Array.from(d.querySelectorAll('.modal')).pop();
  out.msg_delete_asks = asked.querySelector('.modal-head h2').textContent.trim();
  MESSAGES = [];
  mark = requests.length;
  await click(Array.from(asked.querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === 'Delete'));
  await wait(40);
  out.msg_deleted = since(mark).filter((r) => r.startsWith('DELETE'));
  out.msg_list_after = modal().querySelector('.modal-body').textContent.trim();
  await click(modalButton('Close'));
}

/* A TV's settings (dev/changelog/2380): drawn from what its app said, and Save sends only what was
   changed. Add a TV offers the settings of the TVs on the login picked. */
{
  const posted = (n) => requests.slice(n).filter((r) => r.method === 'POST').map((r) => r.body);
  const open = async () => { await click(d.querySelector('[data-act="tv-settings"]')); await wait(40); return modal(); };
  const got = {};
  let box = await open();
  const field = (i) => box.querySelector(`[data-setting="${i}"]`);
  got.heads = Array.from(box.querySelectorAll('.gd-fset-head')).map((h) => h.textContent);
  got.focused = d.activeElement === field(0);
  got.drawn = [field(0).selectedOptions[0].textContent, field(2).checked, field(3).checked];
  let n = requests.length;
  await click(modalButton('Save'));
  await wait(40);
  got.unchanged = posted(n);
  got.closed_unchanged = !modal();
  box = await open();
  field(1).value = '1';
  field(3).checked = true;
  n = requests.length;
  await click(modalButton('Save'));
  await wait(40);
  got.sent = posted(n).map((b) => b.values);
  out.tv_settings = got;

  const copy = { den: Number(d.querySelector('#of-tvs [data-tv]').dataset.tv) };
  const add = async (from) => {
    await click(d.querySelector('[data-act="tv-add"]'));
    const login = d.getElementById('of-tv-login');
    const kim = Array.from(login.options).find((o) => o.textContent.includes('Kim')).value;
    const owner = Array.from(login.options).find((o) => o.value !== kim).value;
    const pick = async (v) => { login.value = v; login.dispatchEvent(new w.Event('change', { bubbles: true })); return d.getElementById('of-tv-copy').hidden; };
    copy.hidden_owner = await pick(owner);
    copy.hidden_kim = await pick(kim);
    copy.choices = Array.from(d.getElementById('of-tv-from').options).map((o) => o.textContent);
    d.getElementById('of-tv-from').value = from;
    const at = requests.length;
    await click(modalButton('Add'));
    await wait(40);
    return posted(at)[0];
  };
  copy.own = await add('');
  copy.copied = await add(String(copy.den));
  out.tv_copy = copy;
}

/* The live refresh swaps only what moves, and waits while a dialog is open. */
mark = requests.length;
intervals[0].fn();
await wait(40);
out.tick_fetches = since(mark);
// Turned off from the Settings tab's first row, which asks first, as Turn off always has.
await flip(d.querySelector('[data-act="power-switch"]'));
out.power_asks = modal() ? modal().querySelector('.modal-body').textContent.trim() : '';
mark = requests.length;
intervals[0].fn();
await wait(40);
out.tick_under_dialog = since(mark);
await click(modalButton('Turn off'));
await wait(40);
out.power_post = requests.slice(mark).find((r) => r.method === 'POST') || null;

/* Hide on the address notice stores the version the page was handed, under the pref it names,
   then swaps the cards so the template draws the hidden state. */
mark = requests.length;
const hideBtn = d.querySelector('[data-act="hide-address-notice"]');
out.hide_offered = hideBtn ? { pref: hideBtn.dataset.pref, version: hideBtn.dataset.version } : null;
if (hideBtn) await click(hideBtn);
await wait(40);
out.hide_requests = requests.slice(mark).map((r) => ({ method: r.method, path: r.path, body: r.body }));

/* Customize this page opens its bar over the Overview's cards (design/standard.md 4.4). */
await click(d.querySelector('#of-customize'));
out.customize_bar = !!d.querySelector('.customize-bar');

/* A card's link to another tab chooses it in place, through util.js initTabs' goLinks
   (dev/changelog/2272): the click is taken, the tab is chosen, the address names it. */
{
  const link = d.querySelector('.card-foot-link[data-tab-go]');
  const ev = new w.MouseEvent('click', { bubbles: true, cancelable: true });
  if (link) link.dispatchEvent(ev);
  await wait();
  out.tab_go = link ? { wanted: link.dataset.tabGo, prevented: ev.defaultPrevented,
    active: Array.from(d.querySelectorAll('#of-tabs .tab.active')).map((t) => t.dataset.tab),
    search: w.location.search } : null;
}

console.log(JSON.stringify(out));
