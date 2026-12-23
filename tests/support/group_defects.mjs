/* Drives two group surfaces in jsdom and prints what it observed as JSON. Called by
   tests/test_group_defects_js.py, which owns every assertion - this file only reports.

   1. The REAL /channel-groups page: "Test now" in a group's kebab, for a check scheduled once
      and for one on a recurrence (dev/changelog/1929).
   2. The create flow (static/js/group-create-flow.js) with the formats request answered and
      with it failing (dev/changelog/1932).

   Faked: the network. argv: <fixture dir> <repo root>. The fixture dir holds groups.html and
   meta.json ({once: {job_id}, recur: {job_id}}). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const META = JSON.parse(fs.readFileSync(`${DIR}/meta.json`, 'utf8'));
const js = (f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8');
const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };

function boot(html, scripts, answer) {
  const errors = [];
  const calls = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(html, {
    runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/channel-groups',
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (target, opts = {}) => {
        const url = String(target);
        const method = (opts.method || 'GET').toUpperCase();
        calls.push({ url, method, body: opts.body ? JSON.parse(opts.body) : null });
        const { status = 200, body = { success: true } } = (answer && answer(url, method)) || {};
        return Promise.resolve({
          ok: status < 400, status, statusText: '', headers: { get: () => 'application/json' },
          json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)),
        });
      };
      w.matchMedia = (q) => ({
        media: q, matches: false, onchange: null, addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const w = dom.window;
  w.scrollTo = () => {};
  w.HTMLElement.prototype.scrollIntoView = () => {};
  scripts.forEach((f) => w.eval(js(f)));
  const d = w.document;
  const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true }));
  const dialog = () => {
    const m = Array.from(d.querySelectorAll('.modal-panel')).pop();
    return m ? {
      title: m.querySelector('.modal-head h2').textContent.trim(),
      body: m.querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
      buttons: Array.from(m.querySelectorAll('.modal-foot .btn')).map((b) => b.textContent.trim()),
    } : null;
  };
  const press = (label) => {
    const m = Array.from(d.querySelectorAll('.modal-panel')).pop();
    click(Array.from(m.querySelectorAll('.modal-foot .btn')).find((b) => b.textContent.trim() === label));
  };
  const posts = () => calls.filter((c) => c.method !== 'GET');
  return { w, d, click, dialog, press, posts, errors };
}

const out = {};
try {
  const PAGE = fs.readFileSync(`${DIR}/groups.html`, 'utf8');
  const LIST = ['util.js', 'format-plan.js', 'create-group-modal.js', 'clone-modal.js',
    'group-delete.js', 'filter-bar.js', 'sort-menu.js', 'groups.js'];
  const testNow = async (jobId, label) => {
    const p = boot(PAGE, LIST);
    const btn = p.d.querySelector(`[data-act="run-check"][data-job="${jobId}"]`);
    p.click(btn);
    await settle();
    const asked = p.dialog();
    if (asked && label) { p.press(label); await settle(); }
    return { asked, posts: p.posts(), errors: p.errors };
  };
  out.recur = await testNow(META.recur.job_id, null);
  out.once_keep = await testNow(META.once.job_id, 'Run and keep it');
  out.once_drop = await testNow(META.once.job_id, 'Run and drop the schedule');
  out.once_cancel = await testNow(META.once.job_id, 'Cancel');

  // The create flow, past its intro, adding to a group in the guide with a locked format.
  const SHELL = '<!doctype html><html><head><meta name="csrf-token" content="t">'
    + '<meta name="display-tz" content="America/New_York"></head><body></body></html>';
  const GROUPS = { groups: [{ id: 5, name: 'Locked', member_count: 2, in_guide: true,
    format_strategy: 'manual', format_resolution: '1920x1080', format_fps: 60, delete_at: null }] };
  const flow = async (formatsAnswer) => {
    const p = boot(SHELL, ['util.js', 'group-modal.js', 'group-create-flow.js'], (url) => {
      if (url.includes('/api/channel-tests/formats')) return formatsAnswer;
      if (url.endsWith('/api/channel-groups')) return { body: GROUPS };
      return null;
    });
    p.w.openGroupCreateFlow({
      channels: [{ channel_id: 1, channel_name: 'Alpha' }, { channel_id: 2, channel_name: 'Bravo' }],
      introSeenVersion: 99, checkOpts: {}, groupDetailUrlBase: '/channel-groups/',
    });
    await settle();
    const sel = p.d.querySelector('#cg-mode');
    sel.value = '5';
    sel.dispatchEvent(new p.w.Event('change', { bubbles: true }));
    await settle();
    return {
      picked: p.d.querySelector('#cg-picked-host').textContent.replace(/\s+/g, ' ').trim(),
      meta: Array.from(p.d.querySelectorAll('#cg-picked-host .cg-picked-meta')).map((e) => e.textContent.trim()),
      notice: p.d.querySelector('#cg-notices').textContent.replace(/\s+/g, ' ').trim(),
      errors: p.errors,
    };
  };
  out.formats_ok = await flow({ body: { success: true, formats: { 1: { resolution: '1920x1080', fps: 60 } } } });
  out.formats_failed = await flow({ status: 500, body: { error: 'boom' } });

  // The whole flow for a new one, its intro first, then the last screen for each thing the
  // health check screen can have done (that screen is stood in for: it is check-modal.js's).
  const made = async (formatsAnswer, action, data) => {
    const p = boot(SHELL, ['util.js', 'group-modal.js', 'group-create-flow.js'], (url) => {
      if (url.includes('/api/channel-tests/formats')) return formatsAnswer;
      if (url.endsWith('/api/channel-groups')) return { body: { groups: [] } };
      return null;
    });
    let check = null;
    p.w.openCreateCheckModal = (o) => { check = o; return null; };
    let finished = 0;
    p.w.openGroupCreateFlow({
      channels: [{ channel_id: 1, channel_name: 'Alpha' }, { channel_id: 2, channel_name: 'Bravo' }],
      introSeenVersion: 1, checkOpts: {}, groupDetailUrlBase: '/channel-groups/', onDone: () => { finished += 1; },
    });
    await settle();
    const intro = p.dialog();
    p.press('Continue');
    await settle();
    const name = p.dialog();
    p.d.querySelector('#cg-name').value = 'Alpha feeds';
    p.d.querySelector('#cg-name').dispatchEvent(new p.w.Event('input', { bubbles: true }));
    p.press('Continue');
    await settle();
    check.onCreated(action, { group_id: 40, group_name: 'Alpha feeds', channel_count: 2, ...data });
    await settle();
    const last = p.dialog();
    const link = p.d.querySelector('.modal-panel .notice-ok a')?.getAttribute('href') || null;
    return { intro, name, last, link, errors: p.errors };
  };
  const KNOWN = { body: { success: true, formats: { 1: { resolution: '1920x1080', fps: 60 } } } };
  out.made_running = await made(KNOWN, 'start', {});
  out.made_unmeasured = await made({ body: { success: true, formats: {} } }, 'queue', {});
} catch (e) {
  out.threw = `threw: ${e.stack || e.message}`;
}
process.stdout.write(JSON.stringify(out), () => process.exit(0));
