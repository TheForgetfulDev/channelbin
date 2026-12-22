/* Drives the REAL /guide page in jsdom and reports, as JSON, what the person was told when a
   request the guide makes failed. Called by tests/test_guide_failures_js.py, which owns every
   assertion - this file only reports.

   Why it exists: a failed grid fetch was logged to the console only (an empty guide with
   nothing said for up to five minutes), and a failed layout save, saved-search save and
   saved-search delete were swallowed by an empty .catch (dev/changelog/2174).

   Real: the page the Flask route rendered, util.js and guide.js as shipped. Faked: the network
   (each scenario sets which endpoint fails) and nothing else; showToast is wrapped to record
   what was said, and still draws it.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/page.html`, 'utf8');
const JS = ['util.js', 'guide.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

function boot(failing) {
  const errors = [];
  const toasts = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  // The guide logs a failed fetch on purpose; only unexpected console errors count.
  vc.on('error', (...a) => { if (!/EPG fetch failed/.test(a.join(' '))) errors.push(`console.error: ${a.join(' ')}`); });

  const server = { failing: new Set(failing) };
  const answer = (ok, body) => Promise.resolve({
    ok, status: ok ? 200 : 500, statusText: ok ? 'OK' : 'Server Error',
    headers: { get: () => 'application/json' },
    json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)),
  });
  const fetchStub = (target) => {
    const href = String(target);
    const kind = href.includes('/api/guide/epg') ? 'epg'
      : href.includes('/api/user-prefs/') ? 'prefs'
      : href.includes('/api/guide/saved-searches') ? 'searches' : 'other';
    if (server.failing.has(kind)) return answer(false, { error: `${kind} failed` });
    return answer(true, kind === 'epg' ? { channels: [] } : kind === 'searches' ? { results: [], id: 1, query: 'abc' } : {});
  };

  const dom = new JSDOM(PAGE, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: 'http://localhost:5000/guide',
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = fetchStub;
      w.fetchAndRender = function () {};
      Object.defineProperty(w, 'innerWidth', { value: 1280, configurable: true });
      w.matchMedia = (query) => ({
        media: query, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const { window } = dom;
  const { document } = window;
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = () => {};
  fakeLayout(window);
  window.eval(JS.join('\n'));
  const realToast = window.showToast;
  window.showToast = (message, opts = {}) => {
    toasts.push({ message, type: opts.type || 'success' });
    return realToast(message, opts);
  };
  document.dispatchEvent(new window.Event('DOMContentLoaded', { bubbles: true, cancelable: true }));
  return {
    window, server, errors, toasts,
    settle: (ms = 60) => new Promise((r) => setTimeout(r, ms)),
  };
}

const out = {};
const record = async (name, fn) => {
  try {
    out[name] = await fn();
  } catch (e) {
    out[name] = { error: `${e.message}\n${e.stack}` };
  }
};

await record('grid_fails_at_load', async () => {
  const c = boot(['epg']);
  await c.settle();
  const first = c.toasts.length;
  c.window.fetchAndRender(); await c.settle();
  c.window.fetchAndRender(); await c.settle();
  return { errors: c.errors, first, afterTwoMoreFailures: c.toasts.length, toasts: c.toasts };
});

await record('grid_fails_again_after_a_good_load', async () => {
  const c = boot(['epg']);
  await c.settle();
  c.server.failing.delete('epg');
  c.window.fetchAndRender(); await c.settle();
  const afterGood = c.toasts.length;
  c.server.failing.add('epg');
  c.window.fetchAndRender(); await c.settle();
  return { errors: c.errors, afterGood, afterNextFailure: c.toasts.length };
});

await record('grid_loads', async () => {
  const c = boot([]);
  await c.settle();
  return { errors: c.errors, toasts: c.toasts };
});

await record('layout_save_fails', async () => {
  const c = boot(['prefs']);
  await c.settle();
  c.toasts.length = 0;
  c.window.saveLayout(); await c.settle();
  return { errors: c.errors, toasts: c.toasts };
});

await record('layout_saves', async () => {
  const c = boot([]);
  await c.settle();
  c.window.saveLayout(); await c.settle();
  return { errors: c.errors, toasts: c.toasts };
});

await record('saved_search_fails', async () => {
  const c = boot(['searches']);
  await c.settle();
  c.window.saveSearch('abc', null, null); await c.settle();
  c.window.deleteSavedSearch(5, null); await c.settle();
  return { errors: c.errors, toasts: c.toasts };
});

await record('saved_search_works', async () => {
  const c = boot([]);
  await c.settle();
  let saved = 0; let deleted = 0;
  c.window.saveSearch('abc', null, () => { saved += 1; }); await c.settle();
  c.window.deleteSavedSearch(1, () => { deleted += 1; }); await c.settle();
  return { errors: c.errors, toasts: c.toasts, saved, deleted };
});

console.log(JSON.stringify(out));
process.exit(0);
