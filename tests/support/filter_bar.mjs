/* Drives the shared filter bar (static/js/filter-bar.js) in jsdom and prints what it
   observed as JSON. Called by tests/test_filter_bar_js.py, which owns every assertion -
   this file only reports, so a failure reads as "the bar did X" in Python rather than as
   a node exit code. Same shape as tests/support/logs_page.mjs.

   Why a real DOM rather than the pure-function harness tests/test_dropdown_js.py uses:
   half of what this component promises is about the DOM it shares with util.js. That a
   value pick does NOT dismiss the popover is a fact about util.js's document-level "a
   .menu-item click closes the menu" handler being stopped, and it cannot be observed
   without both files in one window. The shipped util.js is therefore evaluated here the
   way its <script src> in base.html would have been, not stubbed.

   jsdom computes no layout, so nothing about where the popover lands, whether the chips
   wrap at 375px, or the viewport clamp can be asked here - those need a browser.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const JS = ['util.js', 'filter-bar.js'].map(f => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
  <div class="toolbar">
    <div class="chips" id="chips">
      <div class="menu-wrap">
        <button class="chip" id="add" type="button" data-menu>+ Filter</button>
        <div class="menu pop-left" id="menu"></div>
      </div>
    </div>
  </div>
</body></html>`;

// Four rows over three dimensions, deliberately uneven: two accounts so the counts
// differ, one row carrying a label with markup in it so escaping is observable, and a
// dimension nobody offers.
// `tags` is multi-valued so "is" and "is not" in ONE dimension can disagree about a row.
const ROWS = [
  { name: 'a', status: 'PASS', account: '1', tags: ['x'] },
  { name: 'b', status: 'PASS', account: '2', tags: ['x', 'y'] },
  { name: 'c', status: 'FAIL', account: '2', tags: ['y'] },
  { name: 'd', status: 'WARN', account: '2', tags: [] },
];

function boot() {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

  const dom = new JSDOM(PAGE, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    url: 'http://localhost:5000/',
    virtualConsole: vc,
  });
  const w = dom.window;
  JS.forEach(src => w.eval(src));

  // Rows and the offered set are mutable so the pruning scenario can take a value away
  // underneath a bar that is already filtering on it.
  w.eval(`
    var ROWS = ${JSON.stringify(ROWS)};
    var accountOffered = true;
    var tagOffered = false;
    var changes = 0;
    var DIMS = [
      { k: 'status', label: 'Status',
        values: [{v:'PASS',label:'Pass'},{v:'FAIL',label:'Fail'},{v:'WARN',label:'<b>Warn</b>'}],
        match: (r, v) => r.status === v },
      { k: 'account', label: 'Account',
        values: () => [...new Set(ROWS.map(r => r.account))].sort().map(v => ({v, label: 'Account ' + v})),
        match: (r, v) => r.account === v,
        available: () => accountOffered },
      { k: 'never', label: 'Never offered', values: [{v:'x',label:'X'}],
        match: () => true, available: () => false },
      { k: 'tag', label: 'Tag', values: [{v:'x',label:'X'},{v:'y',label:'Y'}],
        match: (r, v) => r.tags.includes(v), available: () => tagOffered, multi: true },
    ];
    var bar = createFilterBar({
      chipsEl: document.getElementById('chips'),
      menuEl: document.getElementById('menu'),
      dims: DIMS,
      rows: () => ROWS,
      note: 'or within, and across',
      onChange: () => { changes++; },
    });
    function chipLabels() {
      return [...document.querySelectorAll('#chips .chip.active-filter')].map(c => c.textContent.trim());
    }
    function menuRows() {
      return [...document.querySelectorAll('#menu .menu-item')].map(b =>
        (b.querySelector('.fb-tick [data-icon="ok"]') ? '[ok]' : '') + b.textContent.trim());
    }
    function visible() { return ROWS.filter(r => bar.matches(r)).map(r => r.name); }
    function open() { document.getElementById('add').click(); }
    function isOpen() { return document.getElementById('menu').classList.contains('open'); }
    function clickDim(k) { document.querySelector('[data-fdim="' + k + '"]:not([data-fval])').click(); }
    function clickVal(k, v) {
      document.querySelector('[data-fdim="' + k + '"][data-fval="' + v + '"]').click();
    }
    // A chip's x removes it; its words open the filter (dev/changelog/2115).
    // A chip of one target (the bar before 2115) is clicked whole, so each test fails on what
    // the bar did rather than every one on a thrown querySelector.
    function chipPart(i, cls) {
      const c = document.querySelectorAll('#chips .chip.active-filter')[i];
      return c.querySelector(cls) || c;
    }
    function clickChip(i) { chipPart(i, '.fb-chip-x').click(); }
    function clickChipWords(i) { chipPart(i, '.fb-chip-edit').click(); }
    // Falls back to the API when the button is missing, so a bar without the control fails
    // the test that looks for the control (ops(), below) and every other is-not test on what
    // it does to the rows, rather than all of them on one thrown querySelector.
    function clickOp(k, v, op) {
      const b = document.querySelector('#menu [data-fdim="' + k + '"][data-fval="' + v + '"][data-fop="' + op + '"]');
      if (b) b.click(); else { bar.toggle(k, v, op); bar.apply(); }
    }
    // Per value on screen: which of its two operator buttons is lit, and the row's classes.
    function ops() {
      return [...document.querySelectorAll('#menu .fb-val-row')].map(r => ({
        v: r.querySelector('.fb-val').dataset.fval,
        is: !!r.querySelector('[data-fop="is"].on-inc'),
        not: !!r.querySelector('[data-fop="not"].on-exc'),
        row: r.querySelector('.fb-val').className,
      }));
    }
    function snap() {
      return { chips: chipLabels(), rows: visible(), count: bar.count(),
               menu: menuRows(), open: isOpen(), entries: bar.entries(),
               neg: [...document.querySelectorAll('#chips .chip.active-filter')].map(c => c.classList.contains('neg')),
               ops: ops() };
    }
  `);
  return { w, errors };
}

const out = {};
const { w, errors } = boot();
const run = (expr) => w.eval(expr);

// 1. Nothing is active at load, and the popover offers the dimensions - not the values.
out.initial = run('snap()');
out.initial_html = run('document.getElementById("menu").innerHTML');

// 2. Drilling in shows the values with a per-value count, and back returns to the list.
run('open(); clickDim("status")');
out.drilled = run('snap()');
out.drilled_html = run('document.getElementById("menu").innerHTML');
out.drilled_b_elements = run('document.querySelectorAll("#menu b").length');
run('document.querySelector("[data-fback]").click()');
out.after_back = run('snap()');

// 3. One value: a chip, a filtered list, and the popover still open.
run('clickDim("status"); clickVal("status", "FAIL")');
out.one_value = run('snap()');

// 4. A second value in the same dimension ORs with the first.
run('clickVal("status", "PASS")');
out.or_within = run('snap()');

// 5. A second dimension ANDs with the first.
run('document.querySelector("[data-fback]").click(); clickDim("account"); clickVal("account", "2")');
out.and_across = run('snap()');

// 6. Clicking a chip removes exactly that filter.
run('clickChip(0)');
out.chip_removed = run('snap()');

// 7. A value that stops existing takes its chip with it rather than filtering invisibly.
run('bar.clear(); bar.toggle("account", "1"); bar.render()');
out.before_prune = run('snap()');
run('ROWS = ROWS.filter(r => r.account !== "1"); bar.render()');
out.after_prune = run('snap()');

// 8. So does a whole dimension that stops being offered.
run('ROWS = ' + JSON.stringify(ROWS) + '; bar.clear(); bar.toggle("account", "1"); bar.render()');
out.before_unoffer = run('snap()');
run('accountOffered = false; bar.render()');
out.after_unoffer = run('snap()');

// 9. setFrom / entries round-trip, which is what a URL-persisted bar rides on.
run('accountOffered = true; bar.clear(); bar.setFrom([["status","FAIL"],["account","2"],["bogus","x"]]); bar.render()');
out.restored = run('snap()');

out.changes = run('changes');

/* ── "is not" (dev/changelog/1207) ─────────────────────────────────────── */
// 19. One value excluded from its own control in the popover.
run('bar.clear(); bar.render(); open(); clickDim("status"); clickOp("status", "FAIL", "not")');
out.not_one = run('snap()');
// 20. Pressing "is" on the same value switches it - one chip, never an include and an
//     exclude of one value at once.
run('clickOp("status", "FAIL", "is")');
out.not_switched = run('snap()');
// 21. Pressing the lit one again turns the value off.
run('clickOp("status", "FAIL", "is")');
out.not_off = run('snap()');
// 22. Tapping the row of an excluded value presses "is", as the channel search's row does.
run('clickOp("status", "FAIL", "not"); clickVal("status", "FAIL")');
out.not_row_off = run('snap()');
// 23. "is not" ANDs across dimensions like anything else.
run('clickOp("status", "FAIL", "not"); document.querySelector("[data-fback]").click(); '
  + 'clickDim("account"); clickVal("account", "2")');
out.not_and = run('snap()');
// 24. Clicking an "is not" chip removes it.
run('clickChip(0)');
out.not_chip_removed = run('snap()');
// 25. "is" and "is not" in ONE dimension, over a field a row can carry two values of.
run('bar.clear(); tagOffered = true; bar.setFrom([["tag", "x"], ["tag", "y", "not"]]); bar.render()');
out.not_mixed = run('snap()');
// 26. Old two-element pairs read as "is"; anything but 'not' in the third place does too.
run('tagOffered = false; bar.clear(); '
  + 'bar.setFrom([["status", "FAIL"], ["status", "PASS", "not"], ["account", "1", "bogus"]]); bar.render()');
out.not_restored = run('snap()');
out.not_changes = run('changes');

/* The two-target chip and any / all (dev/changelog/2115). */
// 27. A chip's words open its filter's values in the popover and remove nothing.
run('tagOffered = false; bar.clear(); bar.render(); closeMenus(); bar.setFrom([["status", "FAIL"], ["account", "2"]]); bar.render()');
run('clickChipWords(1)');
out.chip_words = run('snap()');
out.chip_words_menu_dim = run('[...new Set([...document.querySelectorAll("#menu [data-fval]")].map(b => b.dataset.fdim))]');
out.chip_words_changes = run('changes');
// 28. A dimension row in the list says it opens more; the popover is the bar's own width class.
run('closeMenus(); open()');
out.dim_more = run('[...document.querySelectorAll("#menu .menu-item.fb-dim")].map(b => !!b.querySelector(".fb-more [data-icon]"))');
out.menu_class = run('document.getElementById("menu").classList.contains("fb-menu")');
// 29. Two "is" values of a multi dimension are one chip, "or" by default.
run('closeMenus(); bar.clear(); tagOffered = true; bar.render(); bar.toggle("tag", "x"); bar.toggle("tag", "y"); bar.apply()');
out.multi_any = run('snap()');
// 30. Its words open its values with the any / all choice over them; "all" makes it "and".
run('clickChipWords(0)');
out.multi_mode_html = run('document.querySelector("#menu .fb-mode") ? document.querySelector("#menu .fb-mode").textContent.replace(/\\s+/g, " ").trim() : null');
run('(document.querySelector(\'#menu [data-fmode="all"]\') || { click() {} }).click()');
out.multi_all = run('snap()');
out.multi_all_mode = run('bar.modeOf ? bar.modeOf("tag") : null');
// 31. An "is not" beside them keeps its own chip.
run('bar.toggle("status", "WARN", "not"); bar.apply()');
out.multi_with_not = run('snap()');
// 32. The merged chip's x removes every value it names, and nothing else.
run('clickChip(1)');
out.multi_removed = run('snap()');
// 32b. Picked again after its chip went, the tags start at "any" again.
run('bar.toggle("tag", "x"); bar.toggle("tag", "y"); bar.apply()');
out.multi_again = run('snap()');
// 32c. A chip's words place the popover under the chip, with the baseline util.js's
// scroll-close compares against.
run('closeMenus(); clickChipWords(1)');
out.chip_words_trigger = run('(() => { const m = document.getElementById("menu"); return { trigger: !!m._menuTrigger && m._menuTrigger.classList.contains("fb-chip"), top: typeof m._menuTriggerTop }; })()');
// 33. A dimension that is not multi offers no any / all.
run('closeMenus(); open(); clickDim("status")');
out.single_mode = run('!!document.querySelector("#menu .fb-mode")');
out.errors = errors;

/* ── Saved filters (opts.saved, dev/changelog/1156) ──────────────────────
   A second page with the saved half switched on. The network is a stub whose answer the
   scenario sets, and every POST body is kept so the stored list can be asserted on. */
const SAVED_PAGE = PAGE.replace('</div>\n  </div>', `</div>
      <div class="menu-wrap">
        <button class="chip" id="saved-chip" type="button" data-menu>Saved</button>
        <div class="menu pop-left" id="saved-menu"></div>
      </div>
    </div>
  </div>`);

function bootSaved(list) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(SAVED_PAGE, {
    runScripts: 'dangerously', pretendToBeVisual: true,
    url: 'http://localhost:5000/', virtualConsole: vc,
  });
  const w = dom.window;
  w.eval(`
    var POSTS = [];
    var FAIL = false;
    var TOASTS = [];
    window.fetch = (url, opts) => {
      POSTS.push({ url: String(url), body: JSON.parse(opts.body) });
      if (FAIL) return Promise.reject(new TypeError('network down'));
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ success: true }) });
    };
  `);
  JS.forEach(src => w.eval(src));
  w.eval(`
    var realToast = showToast;
    showToast = (msg, o) => { TOASTS.push([(o && o.type) || 'success', msg]); };
    var ROWS = ${JSON.stringify(ROWS)};
    var DIMS = [
      { k: 'status', label: 'Status',
        values: () => [...new Set(ROWS.map(r => r.status))].sort().map(v => ({v, label: v})),
        match: (r, v) => r.status === v },
      { k: 'account', label: 'Account',
        values: () => [...new Set(ROWS.map(r => r.account))].sort().map(v => ({v, label: 'Account ' + v})),
        match: (r, v) => r.account === v },
    ];
    var bar = createFilterBar({
      chipsEl: document.getElementById('chips'),
      menuEl: document.getElementById('menu'),
      dims: DIMS, rows: () => ROWS, onChange: () => {},
      saved: { chipEl: document.getElementById('saved-chip'),
               menuEl: document.getElementById('saved-menu'),
               list: ${JSON.stringify(list)}, prefUrl: '/api/user-prefs/test_saved' },
    });
    var click = (el) => el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    function openSaved() { click(document.getElementById('saved-chip')); }
    function named() {
      return [...document.querySelectorAll('#saved-menu .fb-saved-load')].map(b => b.textContent.trim());
    }
    function typeName(n) {
      const box = document.querySelector('#saved-menu [data-fsname]');
      box.value = n;
      box.dispatchEvent(new Event('input', { bubbles: true }));
    }
    function save() { click(document.querySelector('#saved-menu [data-fssave]')); }
    function snapS() {
      return {
        chips: [...document.querySelectorAll('#chips .chip.active-filter')].map(c => c.textContent.trim()),
        rows: ROWS.filter(r => bar.matches(r)).map(r => r.name),
        chip: document.getElementById('saved-chip').textContent.replace(/\\s+/g, ' ').trim(),
        saved: named(),
        open: document.getElementById('saved-menu').classList.contains('open'),
        err: (document.querySelector('#saved-menu .fb-saved-err') || {}).textContent || '',
        posts: POSTS.length,
        lastPost: POSTS.length ? POSTS[POSTS.length - 1] : null,
        toasts: TOASTS.slice(),
      };
    }
  `);
  return { w, errors };
}
const tick = () => new Promise(r => setTimeout(r, 20));
const saved = {};

// 10. No saved list: the chip reads plain, the popover says nothing is saved. Each block
//     records a throw rather than dying, so a broken bar fails its own assertions instead
//     of taking every other class in the module down with the harness.
try {
  const { w, errors } = bootSaved([]);
  w.eval('openSaved()');
  saved.empty = w.eval('snapS()');
  saved.empty.menu = w.eval('document.getElementById("saved-menu").textContent');

  // 11. Save refuses an empty name and an empty selection, and writes nothing.
  w.eval('typeName("Failures"); save()');
  saved.save_nothing = w.eval('snapS()');
  w.eval('bar.toggle("status", "FAIL"); bar.apply(); openSaved(); typeName(""); save()');
  saved.save_unnamed = w.eval('snapS()');

  // 12. Save names the chips on screen and writes the whole list back.
  w.eval('typeName("Failures"); save()');
  await tick();
  saved.saved = w.eval('snapS()');

  // 13. Changing the chips marks it edited; saving under the same name overwrites.
  w.eval('bar.toggle("status", "WARN"); bar.apply()');
  saved.edited = w.eval('snapS()');
  w.eval('openSaved(); save()');
  await tick();
  saved.overwritten = w.eval('snapS()');

  // 14. A second one, then loading the first puts its chips back and closes the popover.
  w.eval('bar.clear(); bar.toggle("account", "1"); bar.apply(); openSaved(); typeName("Account one"); save()');
  await tick();
  w.eval('document.body.click(); openSaved()');
  w.eval('click(document.querySelector("#saved-menu [data-fsload=\'0\']"))');
  saved.loaded = w.eval('snapS()');

  // 15. Set default marks exactly one; setting another moves it; clear leaves none.
  w.eval('openSaved(); click(document.querySelector("#saved-menu [data-fsdef=\'1\']"))');
  await tick();
  saved.default_one = w.eval('snapS()');
  saved.default_one.stillOpen = w.eval('document.getElementById("saved-menu").classList.contains("open")');
  w.eval('click(document.querySelector("#saved-menu [data-fsdef=\'0\']"))');
  await tick();
  saved.default_moved = w.eval('snapS()');
  w.eval('click(document.querySelector("#saved-menu [data-fsdef=\'0\']"))');
  await tick();
  saved.default_cleared = w.eval('snapS()');

  // 16. A failed write is undone on screen, and the popover says so.
  w.eval('FAIL = true; click(document.querySelector("#saved-menu [data-fsdel=\'1\']"))');
  saved.delete_pending = w.eval('snapS()');
  await tick();
  saved.delete_failed = w.eval('snapS()');

  // 17. A good delete removes it, and the chip stops naming a filter that is gone.
  w.eval('FAIL = false; click(document.querySelector("#saved-menu [data-fsdel=\'0\']"))');
  await tick();
  saved.deleted = w.eval('snapS()');
  saved.errors_a = errors;
} catch (e) { saved.errors_a = [`threw: ${e.message}`]; }

// 18. The default is applied as the bar is built; a value nothing carries is dropped and
//     named, and malformed records and a second default are ignored.
try {
  const { w, errors } = bootSaved([
    'junk', { name: '' , filters: [] }, { name: 'No filters key' },
    { name: 'Pass on 2', filters: [['status', 'PASS'], ['account', '2'], ['status', 'GONE']], is_default: true },
    { name: 'Second default', filters: [['status', 'FAIL']], is_default: true },
  ]);
  w.eval('openSaved()');
  saved.boot_default = w.eval('snapS()');
  saved.boot_default.badges = w.eval('[...document.querySelectorAll("#saved-menu .badge")].length');
  saved.errors_b = errors;
} catch (e) { saved.errors_b = [`threw: ${e.message}`]; }

// 27. "is not" saves in the third-element shape, and flipping it marks the filter edited.
try {
  const { w, errors } = bootSaved([]);
  w.eval('bar.toggle("status", "FAIL", "not"); bar.apply(); openSaved(); typeName("No fails"); save()');
  await tick();
  saved.not_saved = w.eval('snapS()');
  w.eval('bar.toggle("status", "FAIL", "is"); bar.apply()');
  saved.not_flipped = w.eval('snapS()');
  saved.errors_c = errors;
} catch (e) { saved.errors_c = [`threw: ${e.message}`]; }

// 28. A record written before "is not" existed loads as "is"; a pair with an operator the
//     bar does not know is dropped rather than guessed at.
try {
  const { w, errors } = bootSaved([
    { name: 'Old', filters: [['status', 'FAIL']], is_default: true },
    { name: 'Bad op', filters: [['status', 'PASS', 'maybe']] },
  ]);
  saved.old_shape = w.eval('snapS()');
  w.eval('openSaved(); click(document.querySelector("#saved-menu [data-fsload=\'1\']"))');
  saved.bad_op = w.eval('snapS()');
  saved.errors_d = errors;
} catch (e) { saved.errors_d = [`threw: ${e.message}`]; }

// 29. An excluded value nothing carries any more is named with its operator when dropped.
try {
  const { w, errors } = bootSaved([
    { name: 'No gone', filters: [['status', 'GONE', 'not'], ['account', '2']], is_default: true },
  ]);
  saved.not_dropped = w.eval('snapS()');
  saved.errors_e = errors;
} catch (e) { saved.errors_e = [`threw: ${e.message}`]; }
out.saved = saved;
process.stdout.write(JSON.stringify(out));
