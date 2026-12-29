/* Drives the REAL Sports league page (static/js/sports.js over the markup the app rendered)
   in jsdom and prints what it observed as JSON: the listings dialog's closed groups, event channels, their
   channel and account links, and Remove (which opens avoid-channel.js's dialog, stubbed here),
   and the Matching card's names, categories and skip words (mockups 51, 59). Called by
   tests/test_sports_league_matches.py, which owns every assertion - this file only reports. Faked:
   fetch (answers per request) and swapFromServer. The page also carries the shared record dialog
   (#record-modal and #active-rec-modal, hidden, each with an id), so a dialog this drives is a .modal with no id. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/league.html`, 'utf8');
const LISTINGS = JSON.parse(fs.readFileSync(`${DIR}/listings.json`, 'utf8'));
const JS = ['util.js', 'live-preview.js', 'sports.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const ACCOUNTS = { 1: { id: 1, name: 'First login', color: '#3b82f6', url: '/accounts/1', provider: 'Pretend Provider' },
                   2: { id: 2, name: 'Second login', color: '#f59e0b', url: '/accounts/2', provider: null } };
const OFFER = { accounts: ACCOUNTS, suggested: ['NCAAF'], categories: [
  { name: 'PFL Sunday Ticket', channels: 12, tied: false, other: null, via: null, accounts: [[1, 9], [2, 3]] },
  { name: '|US| NCAAF', channels: 4, tied: false, other: null, via: 'NCAAF', accounts: [[1, 4]] },
  { name: 'PFL Package', channels: 3, tied: true, other: null, via: null, accounts: [[1, 3]] }] };
const CATALOG = { accounts: ACCOUNTS, suggested: [], categories: [
  ...OFFER.categories,
  { name: 'Locals', channels: 70, tied: false, other: 'Other League', accounts: [[2, 70]] },
  ...Array.from({ length: 60 }, (_, i) => ({ name: `Zed ${i}`, channels: 1, tied: false, other: null, accounts: [[1, 1]] }))] };
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => { if (!/navigation|reload/i.test(e.message)) errors.push(e.message); });
const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                              url: 'http://localhost:5000/sports/1', virtualConsole: vc });
const w = dom.window;
const d = w.document;
const requests = [];
let allCalls = 0;
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = String(url).replace('http://localhost:5000', '');
  const body = opts.body ? JSON.parse(opts.body) : null;
  requests.push({ method, path, body });
  let payload = { success: true };
  if (method === 'GET' && /\/listings$/.test(path)) payload = LISTINGS;
  if (method === 'GET' && /\/categories\/offer$/.test(path)) {
    payload = { success: true, ...OFFER };
  }
  if (method === 'GET' && /\/categories\/all$/.test(path)) {
    allCalls += 1;
    // The first ask fails, as a dropped connection would.
    if (allCalls === 1) return Promise.resolve({ ok: false, status: 500, json: () => Promise.resolve({ error: 'Could not read your categories.' }), text: () => Promise.resolve('') });
    payload = { success: true, ...CATALOG };
  }
  if (method === 'PUT' && /\/categories$/.test(path) && body.add) {
    // As the route answers an add: what was tied, and which arrived with Replays only on. The
    // row already on the page stands in for a new one, since the swap is stubbed.
    payload = { success: true, added: body.add.concat(['PFL Package']), replay_on: body.add };
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload), text: () => Promise.resolve(HTML) });
};
w.eval(JS[0]);
// sort-menu.js: the league picker's Sort button (dev/changelog/1971).
w.eval(fs.readFileSync(`${REPO}/static/js/sort-menu.js`, 'utf8'));
w.eval('window.SWAPS = 0; swapFromServer = function () { SWAPS += 1; return Promise.resolve(); };');
w.eval(JS[1]);   // live-preview.js: the dialogs' Preview buttons (dev/changelog/1645)
// game-channels.js's opener, which the league page loads: the carrying section's Channel list.
w.eval('window.CHANNEL_LISTS = []; window.openGameChannels = function (id) { CHANNEL_LISTS.push(id); };');
// game-channels.js's Channel it would use, which a game's Live on count and its row open (dev/changelog/2188).
w.eval('window.CHANNEL_NOWS = []; window.channelNow = function (el) { CHANNEL_NOWS.push(Number(el.dataset.event)); };');
// avoid-channel.js's opener, which the league page loads: what Remove... hands the stop-using dialog.
w.eval('window.REMOVES = []; window.removeFromGame = function (o) { REMOVES.push({ eventId: o.eventId, channelIds: o.channelIds, wording: o.wording }); };');
w.eval(JS[2]);

const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(); };
const out = { errors };
const groups = () => Array.from(d.querySelectorAll('.modal:not([id]) .sp-group'));
const sent = (fn) => requests.filter(fn).map((r) => ({ method: r.method, path: r.path, body: r.body }));

// A live game's count and its row open Channel it would use; its own controls do not (dev/changelog/2188).
const liveRow = d.querySelector('.ev-row.ev-opens');
out.live_count_act = d.querySelector('.ev-on').dataset.act;
await click(d.querySelector('.ev-on'));
await click(liveRow.querySelector('.row-name'));
await click(liveRow.querySelector('[data-menu]'));
w.closeMenus();
out.channel_nows = w.CHANNEL_NOWS.slice();
// The listings are the row menu's Listings on your guide.
await click(liveRow.querySelector('.menu-item[data-act="listings"]'));
await wait(30);
out.dialog_title = d.querySelector('.modal:not([id]) h2').textContent;
out.groups = groups().length;
out.closed = groups().every((g) => !g.classList.contains('open')) && d.querySelectorAll('.modal:not([id]) .sp-group .sp-chan').length === 0;
out.group_counts = groups().map((g) => g.querySelector('.sp-why strong').textContent);
out.group_buttons = groups().map((g) => {
  const b = g.querySelector('.sp-gact [data-remove]');
  return b ? { text: b.textContent.trim(), danger: b.classList.contains('btn-danger') } : null;
});
out.intro = d.querySelector('.modal:not([id]) .sp-dialog-body > .sp-intro').textContent.replace(/\s+/g, ' ');
out.remove_tip = groups()[0].querySelector('.sp-gact [data-remove]').dataset.tip;
// The sections (dev/changelog/1845): each heading with its count, and the carrying one's summary
// line and Channel list.
out.sections = Array.from(d.querySelectorAll('.modal:not([id]) section.sp-kind > .sp-h3')).map((h) => h.textContent.replace(/\s+/g, ' ').trim());
out.kinds = Array.from(d.querySelectorAll('.modal:not([id]) section.sp-kind[data-kind]')).map((s) => s.dataset.kind);
const carrying = d.querySelector('.modal:not([id]) section[data-kind="carrying"]');
out.carrying_summary = ((carrying && carrying.querySelector('.gsum .gsum-text')) || {}).textContent || null;
await click(carrying.querySelector('[data-channels]'));
out.channel_lists = w.CHANNEL_LISTS.slice();

// The Skipped section (mockup 59, dev/changelog/1634): behind Show, which turns into Hide.
const skipToggle = () => d.querySelector('.modal:not([id]) [data-skipped]');
const skippedRows = () => Array.from(d.querySelectorAll('.modal:not([id]) .sp-skipped'));
out.skipped_closed = { button: skipToggle().textContent.trim(), rows: skippedRows().length };
await click(skipToggle());
out.skipped_open = { button: skipToggle().textContent.trim(), expanded: skipToggle().getAttribute('aria-expanded'),
  rows: skippedRows().map((r) => ({ title: r.querySelector('.sp-gtitle').textContent, why: r.querySelector('.sp-why').textContent })) };
await click(skipToggle());
out.skipped_hidden = { button: skipToggle().textContent.trim(), rows: skippedRows().length };

await click(groups()[0].querySelector('[data-toggle]'));
out.opened_channels = groups()[0].querySelectorAll('.sp-chan').length;
out.opened_expanded = groups()[0].querySelector('[data-toggle]').getAttribute('aria-expanded');
const linked = (row) => {
  const a = row.querySelector('.sp-cname a.name-link');
  const pill = row.querySelector('.sp-cname a.ch-pill.acct-pill');
  return { name: a && a.textContent, href: a && a.getAttribute('href'),
    account: pill && pill.textContent, account_href: pill && pill.getAttribute('href') };
};
out.channel_links = Array.from(groups()[0].querySelectorAll('.sp-chan')).map(linked);
out.channel_buttons = Array.from(groups()[0].querySelectorAll('.sp-chan button[data-remove]')).map((b) => ({
  text: b.textContent.trim(), plain: b.className === 'btn btn-sm' }));
// Each channel's Preview (dev/changelog/1645): the channel id it would play, beside Remove.
out.channel_previews = Array.from(groups()[0].querySelectorAll('.sp-chan [data-act="preview"]'))
  .map((b) => ({ channel: b.dataset.channel, name: b.dataset.name }));
await click(groups()[0].querySelector('.sp-chan [data-remove]'));
await wait(30);
await click(groups()[0].querySelector('.sp-gact [data-remove]'));
await wait(30);
out.removes = w.REMOVES.slice();
out.still_open_after_reload = groups()[0].classList.contains('open');
// Event channels and team channels are the same rows in a section each (dev/changelog/2450).
const inSection = (title) => Array.from(d.querySelectorAll('.modal:not([id]) section.sp-kind'))
  .filter((s) => s.querySelector('.sp-h3').textContent.startsWith(title))
  .flatMap((s) => Array.from(s.querySelectorAll('.sp-ename')));
const enames = () => inSection('Event channels');
out.names = enames().map((r) => ({ text: r.querySelector('.sp-cname').firstChild.textContent.trim(),
  why: r.querySelector('.sp-why').textContent, badge: (r.querySelector('.badge') || {}).textContent || null,
  button: r.querySelector('button[data-remove]').textContent.trim(),
  preview: (r.querySelector('[data-act="preview"]') || { dataset: {} }).dataset.channel || null }));
out.name_links = enames().map(linked);
out.names_heading = enames().length ? enames()[0].closest('section').querySelector('.sp-h3').textContent : null;
const beforeName = w.REMOVES.length;
await click(enames()[0].querySelector('[data-remove]'));
await wait(30);
out.name_removes = w.REMOVES.slice(beforeName);
const teamRows = () => inSection('Team channels');
out.teams = teamRows().map((r) => ({ why: r.querySelector('.sp-why').textContent, badge: (r.querySelector('.badge') || {}).textContent || null,
  preview: (r.querySelector('[data-act="preview"]') || { dataset: {} }).dataset.channel || null, ...linked(r) }));
out.teams_intro = teamRows().length ? teamRows()[0].closest('section').querySelector('.sp-intro').textContent : null;
const beforeTeam = w.REMOVES.length;
await click(teamRows()[0].querySelector('[data-remove]'));
await wait(30);
out.team_removes = w.REMOVES.slice(beforeTeam);
await click(d.querySelector('.modal:not([id]) .modal-close'));
await wait(30);
out.swaps_after_close = w.SWAPS;

const before = w.SWAPS;
await click(d.querySelector('[data-act="remove-term"]'));
await wait(30);
const form = d.querySelector('form[data-act="add-term"]');
form.querySelector('[name="term"]').value = '  PFL on Two ';
form.dispatchEvent(new w.Event('submit', { bubbles: true, cancelable: true }));
await wait(30);
const accept = d.querySelector('[data-act="accept-term"]');
if (accept) await click(accept);
await wait(30);
out.term_puts = sent((r) => r.method === 'PUT' && /\/terms$/.test(r.path));
out.swaps_after_terms = w.SWAPS - before;

const sw = d.querySelector('input[data-act="replay"]');
sw.checked = !sw.checked;
sw.dispatchEvent(new w.Event('change', { bubbles: true }));
await wait(30);
await click(d.querySelector('[data-act="untie"]'));
await wait(30);
await click(d.querySelector('[data-act="tie"]'));
await wait(30);
out.offer = Array.from(d.querySelectorAll('.modal:not([id]) .sp-offer input')).map((i) => i.value);
const firstBox = d.querySelector('.modal:not([id]) .sp-offer input');
firstBox.checked = true;
firstBox.dispatchEvent(new w.Event('change', { bubbles: true }));
await click(Array.from(d.querySelectorAll('.modal:not([id]) .modal-foot button')).find((b) => b.textContent.trim() === 'Add'));
await wait(30);
out.category_puts = sent((r) => r.method === 'PUT' && /\/categories$/.test(r.path));
out.add_toast = d.getElementById('app-toast').textContent;
const marked = d.querySelector('tr[data-cat="PFL Package"]');
out.new_row = { marked: marked.classList.contains('sp-cat-new'), badge: (marked.querySelector('.sp-cat-newbadge') || {}).textContent || null };
// A tap that lands while the list is still settling is put back and not sent.
const late = d.querySelector('input[data-act="replay"]');
const was = late.checked;
late.checked = !was;
late.dispatchEvent(new w.Event('change', { bubbles: true }));
await wait(30);
out.settling = { restored: late.checked === was, toast: d.getElementById('app-toast').textContent,
  puts: sent((r) => r.method === 'PUT' && /\/categories$/.test(r.path)).length };

// The words and lengths (mockup 59, dev/changelog/1634): each change is one request, then a swap.
const beforeSkips = requests.length;
await click(d.querySelector('[data-act="remove-skip"][data-word="pre game"]'));
await wait(30);
const skipForm = d.querySelector('form[data-act="add-skip"]');
skipForm.querySelector('[name="word"]').value = '  Gameday ';
skipForm.dispatchEvent(new w.Event('submit', { bubbles: true, cancelable: true }));
await wait(30);
const len = d.querySelector('input[data-skip-length="game"]');
len.value = '75';
len.dispatchEvent(new w.Event('change', { bubbles: true }));
await wait(30);
len.value = '';
len.dispatchEvent(new w.Event('change', { bubbles: true }));
await wait(30);
await click(d.querySelector('[data-act="restore-skips"]'));
await wait(30);
out.restore_confirm = d.querySelector('.modal:not([id]) .modal-body').textContent.replace(/\s+/g, ' ').trim();
await click(Array.from(d.querySelectorAll('.modal:not([id]) .modal-foot button')).find((b) => b.textContent.trim() === 'Restore defaults'));
await wait(30);
out.skip_requests = requests.slice(beforeSkips).filter((r) => r.method !== 'GET').map((r) => ({ method: r.method, path: r.path, body: r.body }));

await click(d.querySelector('[data-act="remove-team-name"]'));
await wait(30);
await click(d.querySelector('[data-act="team-name"]'));
await wait(30);
const pick = d.querySelector('.modal:not([id]) #sp-tn-team');
out.team_options = Array.from(pick.options).map((o) => o.textContent);
pick.value = pick.options[1].value;
pick.dispatchEvent(new w.Event('change', { bubbles: true }));
out.team_theirs = d.querySelector('.modal:not([id]) #sp-tn-theirs').textContent;
d.querySelector('.modal:not([id]) #sp-tn-name').value = '  Harborview-on-Sea ';
await click(Array.from(d.querySelectorAll('.modal:not([id]) .modal-foot button')).find((b) => b.textContent.trim() === 'Add'));
await wait(30);
out.team_puts = sent((r) => r.method === 'PUT' && /\/teams\/\d+\/names$/.test(r.path));

// A group of over a thousand channels draws its first 50 and offers the rest (dev/changelog/2194).
const sample = LISTINGS.sections[0].groups[0];
LISTINGS.sections[0].groups.push({ ...sample, title: 'Big group', sub: '',
  channels: Array.from({ length: 120 }, (_, i) => ({ ...sample.channels[0], name: `Big ${i}`, channel_id: 9000 + i,
    copies: [{ ...sample.channels[0].copies[0], channel_id: 9000 + i }] })) });
await click(liveRow.querySelector('[data-menu]'));
await click(liveRow.querySelector('.menu-item[data-act="listings"]'));
await wait(30);
w.closeMenus();
const bigModal = Array.from(d.querySelectorAll('.modal:not([id])')).pop();
const bigGroup = Array.from(bigModal.querySelectorAll('.sp-group')).find((g) => g.querySelector('.sp-gtoggle .t').textContent.startsWith('Big group'));
await click(bigGroup.querySelector('[data-toggle]'));
const bigNow = () => Array.from(bigModal.querySelectorAll('.sp-group')).find((g) => g.querySelector('.sp-gtoggle .t').textContent.startsWith('Big group'));
out.big = { first: bigNow().querySelectorAll('.sp-chan').length, more: (bigNow().querySelector('.sp-more') || {}).textContent || null };
await click(bigNow().querySelector('[data-showall]'));
out.big.all = bigNow().querySelectorAll('.sp-chan').length;
out.big.more_after = Boolean(bigNow().querySelector('.sp-more'));
const removesBefore = w.REMOVES.length;
await click(bigNow().querySelectorAll('.sp-chan [data-remove]')[100]);
await wait(30);
out.big.remove_ids = w.REMOVES.slice(removesBefore).map((r) => r.channelIds);
await click(Array.from(bigModal.querySelectorAll('.modal-foot button')).find((b) => b.textContent.trim() === 'Close'));
await wait(30);

// The Add categories dialog again (dev/changelog/2190 to 2193): accounts on each row, the known name
// offered, and the search over every category.
await click(d.querySelector('[data-act="tie"]'));
await wait(30);
const dlg = () => d.querySelector('.modal:not([id])');
out.dialog = {
  notice: (dlg().querySelector('.notice-hint') || {}).textContent || null,
  rows: Array.from(dlg().querySelectorAll('.sp-offer-row')).map((r) => ({
    name: r.querySelector('.sp-offer-main').firstChild.textContent,
    pills: Array.from(r.querySelectorAll('.acct-pill-name')).map((e) => e.textContent),
    tips: Array.from(r.querySelectorAll('.tip-plain')).map((e) => e.dataset.tip),
    via: Boolean(r.querySelector('[data-add-name]')) })),
  search_asked: requests.some((r) => /\/categories\/all$/.test(r.path)),
};
const search = dlg().querySelector('.sp-offer-search input');
search.dispatchEvent(new w.Event('focus'));
await wait(30);
out.dialog.search_asked_on_focus = requests.some((r) => /\/categories\/all$/.test(r.path));
const hitsText = () => (dlg().querySelector('.sp-hits') || {}).textContent || '';
out.dialog.failed_says = hitsText();
search.value = 'l';
search.dispatchEvent(new w.Event('input', { bubbles: true }));
await wait(30);
out.dialog.retry_after_failure = allCalls;
const hitsFor = async (text) => {
  search.value = text;
  search.dispatchEvent(new w.Event('input', { bubbles: true }));
  await wait(30);
  return Array.from(dlg().querySelectorAll('.sp-hits .sp-offer-row')).map((r) => ({
    name: r.querySelector('.sp-offer-main').firstChild.textContent, disabled: r.querySelector('input').disabled,
    text: r.querySelector('.sp-offer-sub').textContent }));
};
out.search = { locals: await hitsFor('locals'), tied: await hitsFor('package'), many: (await hitsFor('zed')).length,
               more: (dlg().querySelector('.sp-hits .sp-intro') || {}).textContent || '', none: (await hitsFor('nothing like it')).length };
out.search.none_text = (dlg().querySelector('.sp-hits .sp-intro') || {}).textContent || '';
const localsBox = (await hitsFor('locals')) && dlg().querySelector('.sp-hits input');
localsBox.checked = true;
localsBox.dispatchEvent(new w.Event('change', { bubbles: true }));
await hitsFor('zed 1');
await hitsFor('locals');
out.search.kept_pick = dlg().querySelector('.sp-hits input').checked;
// The same category in the offer and in the results is ticked in both.
await hitsFor('sunday');
const offerBox = Array.from(dlg().querySelectorAll('.sp-offer-row input')).find((i) => i.value === 'PFL Sunday Ticket' && !i.closest('.sp-hits'));
const hitBox = dlg().querySelector('.sp-hits input');
hitBox.checked = true;
hitBox.dispatchEvent(new w.Event('change', { bubbles: true }));
out.search.offer_follows_hit = offerBox.checked;
const nameMark = requests.length;
await click(dlg().querySelector('.sp-offer-row [data-add-name="NCAAF"]'));
await wait(40);
out.add_name = { puts: requests.slice(nameMark).filter((r) => r.method === 'PUT').map((r) => r.body),
                 reloaded: requests.slice(nameMark).filter((r) => /\/categories\/offer$/.test(r.path)).length };

/* A card's link to another tab chooses it in place, through util.js initTabs' goLinks
   (dev/changelog/2272): the click is taken, the tab is chosen, the address names it. */
{
  const link = d.querySelector('[data-tab-go][data-set-focus]');
  w.scrollTo = () => {};     // jsdom has none; the jump goes to the top before the block
  const ev = new w.MouseEvent('click', { bubbles: true, cancelable: true });
  if (link) link.dispatchEvent(ev);
  await wait(20);
  out.tab_go = link ? { wanted: link.dataset.tabGo, prevented: ev.defaultPrevented,
    active: Array.from(d.querySelectorAll('#sp-tabs .tab.active')).map((t) => t.dataset.tab),
    search: w.location.search,
    lit: !!(d.getElementById(link.dataset.setFocus) || { classList: { contains: () => false } }).classList.contains('hi') } : null;
}
console.log(JSON.stringify(out));
// The page's live refresh keeps a timer running, so node would otherwise wait on it forever.
process.exit(0);
