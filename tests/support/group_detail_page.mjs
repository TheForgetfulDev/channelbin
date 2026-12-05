/* Drives the REAL group page (/channel-groups/<id>) in jsdom and prints what it observed as
   JSON. Called by tests/test_group_detail_page_js.py, which owns every assertion - this file
   only reports.

   Real: the page markup and its detail-rows payload are what the Flask app answered for two
   seeded groups (one with a recurring check, one whose check is stuck RUNNING), and the
   scripts are the shipped files the page loads, in its order, up to group-detail.js. Faked:
   the network. guide.js and the scripts after it are not loaded - the What's on card is its
   own region and none of the dialogs under test reach it.

   argv: <fixture dir> <repo root>. The fixture dir holds meta.json and, per page in
   sched/stuck, <page>.html and <page>-rows.json. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const read = (f) => fs.readFileSync(`${DIR}/${f}`, 'utf8');
const META = JSON.parse(read('meta.json'));

function boot(page) {
  const html = read(`${page}.html`);
  const rows = JSON.parse(read(`${page}-rows.json`));
  const srcs = [...html.matchAll(/<script src="\/static\/js\/([\w.-]+\.js)"/g)].map((m) => m[1]);
  const js = srcs.slice(0, srcs.indexOf('group-detail.js') + 1)
    .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
  const errors = [];
  const calls = [];
  // One-shot answers a scenario queues: {match, status, body}.
  const queued = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(html, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: `http://localhost:5000${META[page].path}`,
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (target, opts = {}) => {
        const url = String(target);
        const method = (opts.method || 'GET').toUpperCase();
        calls.push({ url, method, body: opts.body ? JSON.parse(opts.body) : null });
        let status = 200;
        let body = { success: true };
        const q = queued.findIndex((a) => url.includes(a.match) && method !== 'GET');
        if (q >= 0) {
          ({ status, body } = queued[q]);
          queued.splice(q, 1);
        } else if (url.includes('/detail-rows')) body = rows;
        else if (url.endsWith('/members/remove')) {
          body = { success: true, removed: calls[calls.length - 1].body.channel_ids, transferred: [],
            transfer_skipped: [], left_guide: false, cancelled_recordings: 0 };
        }
        return Promise.resolve({
          ok: status < 400, status, statusText: '',
          headers: { get: () => 'application/json' },
          json: () => Promise.resolve(body),
          text: () => Promise.resolve(JSON.stringify(body)),
        });
      };
      w.matchMedia = (query) => ({
        media: query, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const w = dom.window;
  w.scrollTo = () => {};
  w.HTMLElement.prototype.scrollIntoView = () => {};
  w.eval(js.join('\n;\n'));
  return { w, d: w.document, errors, calls, queued };
}

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };

async function run(page, scenarios) {
  const s = boot(page);
  const { w, d } = s;
  await settle();
  const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
  const top = () => Array.from(d.querySelectorAll('.modal-panel')).pop() || null;
  const dialog = () => {
    const m = top();
    if (!m) return null;
    const btns = Array.from(m.querySelectorAll('.modal-foot .btn'));
    return {
      title: m.querySelector('.modal-head h2').textContent.trim(),
      body: m.querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
      buttons: btns.map((b) => b.textContent.trim()),
    };
  };
  const confirm = async () => { const m = top(); click(Array.from(m.querySelectorAll('.modal-foot .btn')).pop()); await settle(); };
  const out = { errors: s.errors.slice() };
  const ctx = { ...s, click, dialog, confirm, settle, top };
  for (const [name, fn] of Object.entries(scenarios)) {
    const before = s.calls.length;
    const errsBefore = s.errors.length;
    const obs = {};
    try {
      await fn(ctx, obs);
    } catch (e) {
      obs.threw = String(e && e.stack || e);
    }
    obs.posts = s.calls.slice(before).filter((c) => c.method !== 'GET').map((c) => ({ url: c.url, method: c.method, body: c.body }));
    obs.errors = s.errors.slice(errsBefore);
    // Close anything left open so the next scenario starts from the bare page.
    d.querySelectorAll('.modal').forEach((m) => (m.closeModal ? m.closeModal() : m.remove()));
    await settle();
    out[name] = obs;
  }
  return out;
}

const pageAct = (act) => async (c, obs) => {
  c.click(c.d.querySelector(`[data-act="${act}"]`));
  await c.settle();
  obs.dialog = c.dialog();
  if (obs.dialog) await c.confirm();
};

const select = (c, ids) => {
  ids.forEach((id) => {
    const box = c.d.querySelector(`input[data-sel="${id}"]`);
    box.checked = true;
    box.dispatchEvent(new c.w.Event('change', { bubbles: true }));
  });
};

const [A, B, C] = META.sched.channel_ids;
const result = {};
result.sched = await run('sched', {
  // Alpha East's latest finished test is another check's, Bravo West's is this check's own.
  sources: async (c, obs) => {
    const status = (id) => {
      const tr = c.d.querySelector(`#gd-tbody tr[data-cid="${id}"]`);
      return tr ? Array.from(tr.querySelectorAll('.gd-sub')).map((e) => ({
        text: e.textContent.trim(), tip: e.getAttribute('data-tip') || '',
        cell: (e.closest('td') || {}).className || '' })) : null;
    };
    obs.alpha = status(A);
    obs.bravo = status(B);
    obs.legend = c.d.getElementById('gd-sum-legend').textContent.replace(/\s+/g, ' ').trim();
    obs.bar_tip = c.d.getElementById('gd-sum-track').getAttribute('data-tip') || '';
  },
  skip_next: pageAct('skip-next'),
  unschedule: pageAct('unschedule'),
  remove_one: async (c, obs) => {
    c.click(c.d.querySelector(`[data-rowmenu="${A}"]`));
    await c.settle();
    const item = c.d.querySelector('.gd-rowmenu [data-rowact="remove"]');
    obs.menu_label = item ? item.textContent.trim() : null;
    c.click(item);
    await c.settle();
    obs.dialog = c.dialog();
    if (obs.dialog) await c.confirm();
  },
  remove_selected: async (c, obs) => {
    const btn = c.d.getElementById('gd-bulk-remove');
    obs.disabled_before = btn ? btn.disabled : null;
    select(c, [B, C]);
    obs.disabled_after = btn ? btn.disabled : null;
    c.click(btn);
    await c.settle();
    obs.dialog = c.dialog();
    if (obs.dialog) await c.confirm();
    obs.still_selected = Array.from(c.d.querySelectorAll('input[data-sel]:checked')).map((b) => Number(b.dataset.sel));
  },
  remove_last_recording: async (c, obs) => {
    c.queued.push({
      match: '/members/remove', status: 409,
      body: {
        error: 'confirm', confirm_required: {
          losing: [{ channel_id: B, channel_name: 'Bravo West' }, { channel_id: C, channel_name: 'Charlie HD' }],
          group_name: META.sched.group_name, in_guide: true, scheduled_count: 1,
        },
      },
    });
    select(c, [B, C]);
    c.click(c.d.getElementById('gd-bulk-remove'));
    await c.settle();
    obs.first = c.dialog();
    await c.confirm();
    obs.second = c.dialog();
    if (obs.second) await c.confirm();
  },
  remove_while_recording: async (c, obs) => {
    c.queued.push({
      match: '/members/remove', status: 409,
      body: { error: 'recording', recording_in_progress: { recording_id: 9, name: 'Sharks at Islanders', until: '10:00 PM' } },
    });
    select(c, [B]);
    c.click(c.d.getElementById('gd-bulk-remove'));
    await c.settle();
    await c.confirm();
    obs.dialog = c.dialog();
  },
});
result.stuck = await run('stuck', { force_cancel: pageAct('force-cancel') });
process.stdout.write(JSON.stringify(result));
process.exit(0);
