/* Drives the REAL page of a channel collection (static/js/channel-collection.js with
   filter-bar.js, column-picker.js, sort-menu.js and schedule-fields.js over the markup the app
   rendered) in jsdom and prints what it observed as JSON. Called by
   tests/test_channel_collection_js.py, which owns every assertion - this file only reports.
   Faked: fetch (every request recorded; a GET of the page answers the same render) and layout
   (jsdom_layout.mjs). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const URL_ = fs.readFileSync(`${DIR}/url.txt`, 'utf8').trim();
const JS = ['util.js', 'filter-bar.js', 'column-picker.js', 'sort-menu.js', 'channel-table.js', 'schedule-fields.js', 'check-live.js', 'channel-collection.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

// duplicated from tests/support/iptv_output_dynamic_page.mjs - that harness runs its own
// scenario top to bottom, so its page opener cannot be imported without running it
function open(html = HTML) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { errors.push(e.message); });
  const dom = new JSDOM(html, { runScripts: 'outside-only', pretendToBeVisual: true,
                                url: `http://localhost:5000${URL_}`, virtualConsole: vc });
  const w = dom.window;
  fakeLayout(w);
  w.scrollTo = () => {};
  w.matchMedia = () => ({ matches: false, media: '(max-width: 960px)', addEventListener() {}, removeEventListener() {} });
  const requests = [];
  const state = { answer: {}, status: {} };
  w.fetch = (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const path = String(url).replace('http://localhost:5000', '');
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ method, path, body });
    return Promise.resolve({ ok: true, status: 200, statusText: 'x',
      json: () => Promise.resolve({ success: true, ...(path === '/api/channel-tests/status' ? state.status : state.answer) }),
      text: () => Promise.resolve(html) });
  };
  w.previewFrom = (el) => { requests.push({ method: 'PREVIEW', path: `channel:${el.dataset.channel}`, body: null }); };
  JS.forEach((src) => w.eval(src));
  return { w, d: w.document, errors, requests, state };
}

const out = {};
const { w, d, errors, requests, state } = open();
out.errors = errors;
const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await wait(40); };
const tr = (name) => Array.from(d.querySelectorAll('#cl-tbody tr')).find((r) => r.querySelector('.gd-c-name').textContent.includes(name));
const posts = (n) => requests.slice(n).filter((r) => r.method !== 'GET').map((r) => ({ method: r.method, path: r.path, body: r.body }));
const toast = () => (d.getElementById('app-toast') || { textContent: '' }).textContent.trim();
const menu = (name) => Array.from(tr(name).querySelectorAll('.menu .menu-item')).map((b) => b.textContent.trim());
const foot = (label) => Array.from(d.querySelectorAll('.modal .modal-foot .btn')).find((b) => b.textContent.trim() === label);
const modalText = () => (d.querySelector('.modal') ? d.querySelector('.modal').textContent.replace(/\s+/g, ' ').trim() : '');
const names = () => Array.from(d.querySelectorAll('#cl-tbody tr .gd-c-name a')).map((a) => a.textContent.trim());

out.heads = Array.from(d.querySelectorAll('#cl-thead th')).map((th) => th.textContent.trim());
out.names = names();
out.statuses = Object.fromEntries(Array.from(d.querySelectorAll('#cl-tbody tr')).map((r) =>
  [r.querySelector('.gd-c-name a').textContent.trim(), r.querySelector('td:nth-child(3) .badge').textContent.trim()]));
// The Failure reason and Shot cells, found by their column's place in the heading.
{
  const at = (label) => out.heads.indexOf(label);
  out.facts = Object.fromEntries(Array.from(d.querySelectorAll('#cl-tbody tr')).map((r) => {
    const why = r.children[at('Failure reason')];
    const pic = r.children[at('Shot')];
    const img = pic.querySelector('img');
    return [r.querySelector('.gd-c-name a').textContent.trim(), {
      reason: why.textContent.trim(), reason_tip: (why.querySelector('[data-tip]') || { dataset: {} }).dataset.tip || '',
      shot: img ? img.dataset.shot : null, shot_age: (pic.querySelector('.gd-sub') || { textContent: 'No age' }).textContent }];
  }));
  await click(tr('News').children[at('Shot')].querySelector('img'));
  out.shot_opened = d.querySelector('#app-lightbox.show img').getAttribute('src');
  await click(d.getElementById('app-lightbox'));
}
out.dimmed = Array.from(d.querySelectorAll('#cl-tbody tr.row-off .gd-c-name a')).map((a) => a.textContent.trim());
out.switches = Object.fromEntries(Array.from(d.querySelectorAll('#cl-tbody [data-act="member-hc"]')).map((b) =>
  [b.closest('tr').querySelector('.gd-c-name a').textContent.trim(), `${b.checked ? 'on' : 'off'}${b.disabled ? ', locked' : ''}`]));
out.by_hand = Array.from(d.querySelectorAll('#cl-tbody tr')).filter((r) => r.querySelector('.gd-flags')).map((r) => r.querySelector('.gd-c-name a').textContent.trim());
out.count = d.getElementById('cl-count').textContent.trim();
out.menu_in = menu('Cinema');
out.menu_left_out = menu('Action');
out.tabs = Array.from(d.querySelectorAll('#cl-tabs .tab')).map((t) => t.textContent.replace(/\s+/g, ' ').trim());
out.panels_shown = Array.from(d.querySelectorAll('[data-tab-panel]')).filter((p) => !p.hidden).map((p) => p.dataset.tabPanel);

// The Health check switch (D11): one post to the member's own route.
let n = requests.length;
const box = tr('Cinema').querySelector('[data-act="member-hc"]');
box.checked = false;
box.dispatchEvent(new w.Event('change', { bubbles: true }));
await wait(40);
out.switch_off = posts(n);
out.switch_off_toast = toast();

n = requests.length;
await click(tr('Cinema').querySelector('[data-act="member-out"]'));
out.leave_out = posts(n);
out.leave_out_toast = toast();

n = requests.length;
await click(tr('Action').querySelector('[data-act="member-in"]'));
out.put_back = posts(n);

n = requests.length;
await click(tr('Cinema').querySelector('[data-act="preview"]'));
out.preview = posts(n);

// Find, then Sort by name the other way.
const q = d.getElementById('cl-q');
q.value = 'dra';
q.dispatchEvent(new w.Event('input', { bubbles: true }));
out.found = names();
out.found_count = d.getElementById('cl-count').textContent.trim();
q.value = '';
q.dispatchEvent(new w.Event('input', { bubbles: true }));
await click(d.querySelector('#cl-thead th[data-k="name"]'));
out.by_name = names();
await click(d.querySelector('#cl-thead th[data-k="name"]'));
out.by_name_reversed = names();
await click(d.querySelector('#cl-thead th[data-k="reason"]'));
out.by_reason = names();

// Tick channels, then Test selected (dev/changelog/2444). Its own page, so nothing above sees it.
{
  const p = open();
  const $ = (id) => p.d.getElementById(id);
  const rows = () => Array.from(p.d.querySelectorAll('#cl-tbody tr'));
  const name = (r) => r.querySelector('.gd-name-link').textContent.trim();
  const box = (n2) => rows().find((r) => name(r) === n2).querySelector('[data-act="pick"]');
  const change = (el, on) => { el.checked = on; el.dispatchEvent(new p.w.Event('change', { bubbles: true })); };
  const find = (v) => { $('cl-q').value = v; $('cl-q').dispatchEvent(new p.w.Event('input', { bubbles: true })); };
  const tap = async (el) => { el.dispatchEvent(new p.w.MouseEvent('click', { bubbles: true })); await wait(150); };
  const bar_ = () => ({ hidden: $('cl-bulk').hidden, words: $('cl-picked').textContent, all: $('cl-pick-all').textContent, off: $('cl-test-picked').disabled });
  const pick = out.pick = { boxes: rows().filter((r) => r.querySelector('[data-act="pick"]')).map(name), start: bar_().hidden };
  change(box('Cinema'), true);
  pick.one = bar_();
  pick.some = $('cl-pick-head').indeterminate;
  find('news');
  pick.filtered_away = bar_();
  await tap($('cl-pick-all'));
  pick.all_that_match = bar_();
  pick.boxed = box('News').checked;
  let from = p.requests.length;
  p.state.answer = { channels_to_test: 1 };
  await tap($('cl-test-picked'));
  pick.sent = p.requests.slice(from).filter((r) => r.method === 'POST').map((r) => ({ path: r.path, body: r.body }));
  pick.said = p.d.getElementById('app-toast').textContent.trim();
  pick.after = bar_().hidden;
  find('');
  change($('cl-pick-head'), true);
  pick.head = bar_();
  await tap(p.d.querySelector('[data-act="pick-none"]'));
  pick.none = [bar_().hidden, rows().some((r) => (r.querySelector('[data-act="pick"]') || {}).checked)];
  // The tester is busy: nothing is let go until the run is taken.
  change(box('Cinema'), true);
  const fetch_ = p.w.fetch;
  p.w.fetch = (url, o = {}) => (String(url).endsWith('/test-selected') && !JSON.parse(o.body).wait
    ? Promise.resolve({ ok: false, status: 409, statusText: 'x', json: () => Promise.resolve({ error: 'Busy', can_wait: true }) }) : fetch_(url, o));
  p.state.answer = { waiting: true, message: 'It waits in line.' };
  await tap($('cl-test-picked'));
  pick.busy = bar_().words;
  from = p.requests.length;
  await tap(Array.from(p.d.querySelectorAll('.modal .btn')).find((b) => b.textContent.trim() === 'Wait and run it after'));
  pick.waited = p.requests.slice(from).filter((r) => r.method === 'POST').map((r) => r.body);
  pick.waited_after = bar_().hidden;
  pick.errors = p.errors;
}

// A tab is chosen in place.
await click(d.querySelector('#cl-tabs .tab[data-tab="settings"]'));
out.panels_after_tab = Array.from(d.querySelectorAll('[data-tab-panel]')).filter((p) => !p.hidden).map((p) => p.dataset.tabPanel);

n = requests.length;
state.answer = { queued: false, joined: 2, left: 1, no_longer_match: 0, error: '' };
await click(d.querySelector('[data-act="refresh"]'));
out.run_now = posts(n);
out.run_now_toast = toast();

// The health check: Test now, then its schedule set to None.
out.check_card = d.getElementById('cl-check').textContent.replace(/\s+/g, ' ').trim();
n = requests.length;
state.answer = {};
await click(d.querySelector('#cl-check [data-act="check-start"]'));
out.check_started = posts(n);
n = requests.length;
await click(d.querySelector('[data-act="check-schedule"]'));
out.schedule_modes = Array.from(d.querySelectorAll('#clsched-mode option')).map((o) => `${o.textContent}${o.selected ? '*' : ''}`);
d.getElementById('clsched-mode').value = 'manual';
await click(foot('Save'));
out.unscheduled = posts(n);

// Rename asks in a dialog and posts the name.
n = requests.length;
state.answer = { name: 'Movies' };
await click(d.querySelector('#cl-head [data-act="rename"]'));
out.rename_dialog = modalText();
d.getElementById('cl-rename').value = 'Movies';
await click(foot('Save'));
out.renamed = posts(n);
if (d.querySelector('.modal')) await click(foot('Cancel'));

n = requests.length;
await click(d.querySelector('[data-act="search-clear"]'));
out.clear_text = modalText();
await click(foot('Cancel'));
out.clear_cancelled = posts(n);

// Put on the IPTV output: asked first, then the page goes to the new category.
n = requests.length;
state.answer = { name: 'Films', url: '/iptv-output/arrange/9' };
await click(d.querySelector('#cl-used [data-act="on-output"]'));
out.on_output_text = modalText();
await click(foot('Put it on'));
out.on_output = posts(n);

n = requests.length;
state.answer = { name: 'Films' };
await click(d.querySelector('#cl-head [data-act="delete"]'));
out.delete_text = modalText();
const confirm = foot('Delete');
if (confirm) await click(confirm);
out.deleted = posts(n);

// The same collection once it is on the IPTV output as a category (dev/changelog/2262).
if (fs.existsSync(`${DIR}/on.html`)) {
  const on = open(fs.readFileSync(`${DIR}/on.html`, 'utf8'));
  const tap = async (el) => { el.dispatchEvent(new on.w.MouseEvent('click', { bubbles: true })); await wait(40); };
  const text = () => (on.d.querySelector('.modal') ? on.d.querySelector('.modal').textContent.replace(/\s+/g, ' ').trim() : '');
  const btn = (label) => Array.from(on.d.querySelectorAll('.modal .modal-foot .btn')).find((b) => b.textContent.trim() === label);
  const sent = (k) => on.requests.slice(k).filter((r) => r.method !== 'GET').map((r) => ({ method: r.method, path: r.path, body: r.body }));
  out.on_errors = on.errors;
  out.used_card = on.d.getElementById('cl-used').textContent.replace(/\s+/g, ' ').trim();
  let k = on.requests.length;
  await tap(on.d.querySelector('#cl-used [data-act="off-output"]'));
  out.off_output_text = text();
  await tap(btn('Take it off'));
  out.off_output = sent(k);
  k = on.requests.length;
  await tap(on.d.querySelector('#cl-head [data-act="delete"]'));
  out.on_delete_text = text();
  const yes = btn('Delete');
  if (yes) await tap(yes);
  out.on_deleted = sent(k);
}

// The same collection off the output again and in a category of the owner's own.
if (fs.existsSync(`${DIR}/inside.html`)) {
  const page = open(fs.readFileSync(`${DIR}/inside.html`, 'utf8'));
  const tap = async (el) => { el.dispatchEvent(new page.w.MouseEvent('click', { bubbles: true })); await wait(40); };
  await tap(page.d.querySelector('#cl-head [data-act="delete"]'));
  out.inside_delete_text = page.d.querySelector('.modal').textContent.replace(/\s+/g, ' ').trim();
  const k = page.requests.length;
  await tap(Array.from(page.d.querySelectorAll('.modal .modal-foot .btn')).find((b) => b.textContent.trim() === 'Delete'));
  out.inside_deleted = page.requests.slice(k).filter((r) => r.method !== 'GET').map((r) => ({ method: r.method, path: r.path, body: r.body }));
}

// A run of its check starts under the open page, tests on two accounts, and ends
// (static/js/check-live.js, dev/changelog/2442). The page asks at once after Test now.
{
  const run = open();
  const $ = (id) => run.d.getElementById(id);
  const text = (el) => el.textContent.replace(/\s+/g, ' ').trim();
  // Parsing the page again takes longer than a fixed wait allows: done once no request has
  // followed another for a few turns.
  const quiet = async () => { for (let n = -1, calm = 0; calm < 4; await wait(30)) { calm = run.requests.length === n ? calm + 1 : 0; n = run.requests.length; } };
  const tap = async (el) => { el.dispatchEvent(new run.w.MouseEvent('click', { bubbles: true })); await quiet(); };
  const shown = () => [$('gd-hero'), $('gd-log-card')].map((el) => el.style.display !== 'none');
  const job = JSON.parse($('cl-boot').textContent).check.job_id;
  const ago = (s) => new Date(Date.now() - s * 1000).toISOString().replace('Z', '');
  const line = (id, name, more) => ({ account_id: id, name, color: '#112233', kind: 'other', title: '', sub: '', result: '', result_cls: '', ...more });
  const status = (seq, msg, started) => ({
    is_running: true, current_job_id: job, current_phase: 'testing', tests: [], completed_channels: 1, total_channels: 2,
    eta_seconds: 60, run_started_at: started, logs: [{ seq, msg, level: 'INFO', ts: ago(5), account_id: 1, account: 'One' }],
    live: { heading: 'Testing on 1 of 2 accounts', lines: [
      line(1, 'One', { kind: 'testing', title: 'Cinema', started_at: ago(9), live_bytes: 2048, drop_count: 0, screenshot_url: '/s/a.jpg' }),
      line(2, 'Two', { kind: 'cannot', title: 'Not testing', sub: 'It is blocked right now' })] },
  });
  const seen = out.run = { idle: shown() };
  run.state.status = { ...status(1, 'Other', ago(9)), current_job_id: job + 1 };
  await tap(run.d.querySelector('#cl-head [data-act="check-start"]'));
  seen.another_check = shown();
  run.state.status = status(2, 'First run', ago(20));
  let k = run.requests.length;
  await tap(run.d.querySelector('#cl-head [data-act="check-start"]'));
  seen.running = shown();
  seen.heading = text($('gd-hero-phase'));
  seen.done = text($('gd-hs-progress'));
  seen.lines = Array.from(run.d.querySelectorAll('#gd-accs tr')).map((r) => text(r.querySelector('.gd-la-what')));
  seen.log = text($('gd-test-log'));
  // The head is read once after the press and once more because its render says no run is on.
  seen.page_reads = run.requests.slice(k).filter((r) => r.method === 'GET' && r.path === URL_).length;
  await tap(run.d.querySelector('#gd-accs [data-shot]'));
  seen.picture = !!run.d.querySelector('.lightbox img, #lightbox img, [class*="lightbox"] img');
  // The table marks the channels under test: by the row's own id, or by the stream when the test
  // is on another account's copy. A menu left open is not closed by it.
  const rows = JSON.parse($('cl-boot').textContent).items;
  const item = (name) => rows.find((r) => r.name === name);
  const marked = () => Array.from(run.d.querySelectorAll('#cl-tbody tr')).filter((r) => r.querySelector('[data-cell="checked"] .b-running'))
    .map((r) => `${text(r.querySelector('.gd-name-link'))}${r.querySelector('.pc-chips .b-running') ? '' : ', not on a phone'}`);
  const poll = async (tests, is_running = true) => {
    run.state.status = is_running ? { is_running, current_job_id: job + 1, run_started_at: ago(3), logs: [], tests } : { is_running };
    k = run.requests.length;
    await tap(run.d.querySelector('#cl-head [data-act="check-start"]'));
    return marked();
  };
  seen.marked_none = marked();
  seen.marked_id = await poll([{ channel_id: item('Cinema').channel, stream: null }]);
  seen.marked_stream = await poll([{ channel_id: 99999, stream: item('News').stream }]);
  seen.marked_after = await poll([], false);
  seen.reads_after = run.requests.slice(k).filter((r) => r.method === 'GET' && r.path === URL_).length;
  run.state.status = status(2, 'First run', ago(20));
  k = run.requests.length;
  await tap(run.d.querySelector('#gd-hero [data-act="stop"]'));
  seen.stopped = run.requests.slice(k).filter((r) => r.method !== 'GET').map((r) => r.path);
  run.state.status = { is_running: false };
  await tap(run.d.querySelector('#cl-head [data-act="check-start"]'));
  seen.ended = shown();
  run.state.status = status(3, 'Second run', ago(1));
  await tap(run.d.querySelector('#cl-head [data-act="check-start"]'));
  seen.second_log = text($('gd-test-log'));
  seen.errors = run.errors;
}

process.stdout.write(JSON.stringify(out), () => process.exit(0));
