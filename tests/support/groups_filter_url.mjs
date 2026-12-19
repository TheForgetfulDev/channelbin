/* Drives the REAL /channel-groups page in jsdom to watch its filter bar ride the URL, and
   prints what it observed as JSON. Called by tests/test_groups_filter_url_js.py, which owns
   every assertion - this file only reports. Same shape as tests/support/health_check_pages.mjs.

   The Groups tab is the one list page that persists the shared bar's chips to the query
   string: `f=<k>:<v>` for "is" and `x=<k>:<v>` for "is not" (dev/changelog/1207). Neither half
   is reachable from Python - the server renders the same empty chip row whatever the URL.

   argv: <fixture dir> <repo root>. The fixture dir holds groups.html. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const PAGE = fs.readFileSync(`${DIR}/groups.html`, 'utf8');
const JS = ['util.js', 'format-plan.js', 'create-group-modal.js', 'clone-modal.js',
  'group-delete.js', 'filter-bar.js', 'sort-menu.js', 'groups.js'];

function boot(query, phone = false) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => { if (!/navigation/i.test(e.message)) errors.push(`jsdomError: ${e.message}`); });
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(PAGE, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: `http://localhost:5000/channel-groups${query}`,
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = () => Promise.resolve({
        ok: true, status: 200, headers: { get: () => 'application/json' },
        json: () => Promise.resolve({ success: true }), text: () => Promise.resolve('{}'),
      });
      w.matchMedia = (q) => ({
        media: q, matches: phone && /max-width/.test(q), onchange: null, addEventListener() {}, removeEventListener() {},
        addListener() {}, removeListener() {}, dispatchEvent() { return false; },
      });
    },
  });
  const { window } = dom;
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = () => {};
  JS.forEach((f) => window.eval(fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8')));
  const d = window.document;
  const click = (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));
  const snap = () => ({
    // In the order the list draws them, band by band.
    shown: [...d.querySelectorAll('.band-row[data-group]')].filter((r) => !r.hidden)
      .map((r) => r.dataset.name),
    sections: [...d.querySelectorAll('#grp-lists [data-section]')].filter((s) => !s.hidden)
      .map((s) => `${s.dataset.section}: ${s.querySelector('.band-n').textContent}`),
    quick: [...d.querySelectorAll('#grp-quick .chip.active')].map((c) => c.dataset.quick),
    sortWords: d.getElementById('grp-sort-btn').getAttribute('aria-label'),
    count: d.getElementById('grp-count').textContent,
    noResults: !d.getElementById('grp-no-results').hidden,
    chips: [...d.querySelectorAll('#filter-chips .chip.active-filter')]
      .map((c) => c.textContent.replace(/\s+/g, ' ').trim()),
    search: decodeURIComponent(window.location.search),
    errors,
  });
  return { window, d, click, snap };
}

const out = {};
try {
  // 1. A URL from before "is not" existed: the f= half alone.
  out.is_url = boot('?f=guide:in').snap();
  // 2. The x= half reads as "is not".
  out.not_url = boot('?x=guide:in').snap();
  // 3. Choosing "is not" in the popover writes x=, and removing its chip takes it away.
  const p = boot('');
  p.click(p.d.querySelector('#filter-chips [data-menu]'));
  p.click(p.d.querySelector('#filter-menu [data-fdim="guide"]:not([data-fval])'));
  p.click(p.d.querySelector('#filter-menu [data-fdim="guide"][data-fval="in"][data-fop="not"]'));
  out.picked = p.snap();
  p.click(p.d.querySelector('#filter-chips .chip.active-filter .fb-chip-x'));
  out.removed = p.snap();
  // 4. A quick chip, from the URL and by a click on a big number; it rides the URL too.
  out.quick_url = boot('?quick=check').snap();
  const q = boot('');
  q.click(q.d.querySelector('#grp-stats [data-quick="guide"]'));
  out.quick_tile = q.snap();
  // 5. The sort: the old list's `sort=groups:<k>:<dir>` still reads, and the menu reverses
  //    the key in use when it is picked again.
  out.old_sort = boot('?sort=groups:name:-1').snap();
  out.old_members_sort = boot('?sort=groups:members:1').snap();
  const so = boot('');
  so.click(so.d.querySelector('#grp-sort-menu [data-sort-key="name"]'));
  out.reversed = so.snap();
  // 6. The search finds a group by a channel in it, and a search matching nothing says so.
  const se = boot('');
  const box = se.d.getElementById('grp-search');
  box.value = 'beta feed';
  box.dispatchEvent(new se.window.Event('input', { bubbles: true }));
  out.by_channel = se.snap();
  box.value = 'nothing like this';
  box.dispatchEvent(new se.window.Event('input', { bubbles: true }));
  out.no_match = se.snap();
  // 7. On a phone a row's menu is the bottom sheet, copied from the row's own menu, and the
  //    dropdown never opens beside it.
  const ph = boot('', true);
  ph.click(ph.d.querySelector('.band-row[data-name="pair"] .row-menu [data-menu]'));
  const sheet = ph.d.querySelector('.acct-sheet');
  out.phone_sheet = {
    sheet: Boolean(sheet),
    title: sheet ? sheet.closest('.modal-panel').querySelector('h2, h3, .modal-title').textContent.trim() : null,
    items: sheet ? [...sheet.querySelectorAll('.sheet-act')].map((a) => a.textContent.trim()) : [],
    dropdownOpen: Boolean(ph.d.querySelector('.menu.open')),
    errors: ph.snap().errors,
  };
} catch (e) {
  out.threw = `threw: ${e.message}`;
}
process.stdout.write(JSON.stringify(out), () => process.exit(0));
