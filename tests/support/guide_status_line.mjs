/* Drives the REAL /guide page and a REAL channel page in jsdom, one fresh page per case, and
   reports the count line static/js/guide.js writes for that case's real /api/guide/epg
   payload, as JSON. Called by tests/test_guide_status_line_js.py, which owns every assertion
   (dev/changelog/1436).

   argv: <fixture dir> <repo root>. The fixture dir holds guide.html, channel.html and
   cases.json: {name: {page, epg, text, len, filters, all}}: the search, a Filter Length value,
   Filter entries ([key, value] or [key, value, 'not']) and the keys asked for "all", applied
   after the first render (tests/test_guide_filter_js.py drives the last two,
   dev/changelog/2116). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const CASES = JSON.parse(fs.readFileSync(`${DIR}/cases.json`, 'utf8'));
const JS = ['util.js', 'filter-bar.js', 'guide.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

async function runCase(spec) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

  const fetchStub = (target) => {
    const payload = String(target).includes('/api/guide/epg') ? spec.epg : { success: true, results: [] };
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  };

  // Only the page's inline scripts run from the markup: its <script src> tags are not loaded,
  // so the two files under test are evaluated by hand below.
  const dom = new JSDOM(fs.readFileSync(`${DIR}/${spec.page}.html`, 'utf8'), {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: 'http://localhost:5000/',
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = fetchStub;
      // /guide's inline boot script calls this before guide.js is evaluated below; the real
      // one replaces this stub and is called by hand once it exists.
      w.fetchAndRender = function () {};
      Object.defineProperty(w, 'innerWidth', { value: 1440, configurable: true });
      w.matchMedia = (query) => ({
        media: query, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const { window } = dom;
  const doc = window.document;
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = () => {};
  // jsdom fires DOMContentLoaded after this constructor returns, so the scripts evaluated
  // here register for it and boot exactly as they do in a browser.
  // jsdom lays nothing out. The program area is 900px wide while its grid is shown and
  // measures nothing while the empty state hides it, as in a browser.
  const area = doc.getElementById('guide-program-area');
  Object.defineProperty(area, 'clientWidth', {
    configurable: true, get: () => (doc.getElementById('guide-wrap').hidden ? 0 : 900),
  });
  window.eval(JS.join('\n'));
  window.fetchAndRender();

  for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 0));

  const slots = doc.querySelectorAll('#guide-program-rows .guide-program.is-dummy').length;
  if (spec.text) doc.getElementById('guide-search').value = spec.text;
  const bar = window.guideFilterBar();
  if (spec.len) bar.toggle('len', spec.len);
  (spec.filters || []).forEach(([k, v, op]) => bar.toggle(k, v, op || 'is'));
  (spec.all || []).forEach((k) => bar.setMode(k, 'all'));
  if (spec.text || spec.len || spec.filters) window.renderGuide();
  // What each offered Filter dimension lists, and which listings stay lit (the dimmer's
  // opacity is the one every consumer agrees with).
  const values = {};
  window.eval('filterDimensions()').forEach((d) => {
    values[d.k] = (typeof d.values === 'function' ? d.values() : d.values).map((o) => o.label);
  });
  const lit = [...doc.querySelectorAll('#guide-program-rows .guide-program:not(.is-dummy)')]
    .filter((el) => el.style.opacity !== '0.06')
    .map((el) => (el.querySelector('.guide-program-title') || el).textContent.trim());

  const result = {
    errors,
    slots_drawn: slots,
    line: doc.getElementById('guide-sb-counts').textContent.replace(/\s+/g, ' ').trim(),
    empty_state: !doc.getElementById('guide-empty').hidden,
    readout: doc.getElementById('guide-readout-time').textContent.trim(),
    values,
    lit,
    searchall: (() => {
      const line = doc.getElementById('guide-searchall');
      return line ? { hidden: line.hidden, text: line.textContent.replace(/\s+/g, ' ').trim(),
        href: (line.querySelector('a') || {}).getAttribute ? line.querySelector('a').getAttribute('href') : null } : null;
    })(),
  };
  window.close();
  return result;
}

const out = {};
for (const [name, spec] of Object.entries(CASES)) out[name] = await runCase(spec);
console.log(JSON.stringify(out));
process.exit(0);
