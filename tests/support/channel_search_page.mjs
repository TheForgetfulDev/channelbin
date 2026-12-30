/* Drives the REAL /channels page in jsdom and prints what it observed as JSON.
   Called by tests/test_channel_search_page_js.py, which owns every assertion - this
   file only reports, so a failure reads as "the page did X" in Python rather than as a
   node exit code.

   Why it exists: the page's whole behaviour is client side, and the server-rendered
   markup IS the "nothing active" state, so a page whose JS never ran looks exactly like
   an empty one to curl and to the JSON endpoint tests. That is not hypothetical - the
   module's config global was unreachable for three whole steps of the build and nothing
   went red (dev/docs/BUGS.md 2026-07-30 05:15 PM).

   What is real here and what is not: the markup is the page the Flask route actually
   rendered, the catalog and the search responses are what the real endpoints answered
   over seeded rows, and util.js + channel-search.js are the shipped files, evaluated
   into the window the way their <script src> would have. Only the network is faked, and
   every mutating request is RECORDED rather than sent. jsdom computes no layout, so
   nothing geometric can be asked here - the frozen Channel column width and the three
   shared modals (<script src> jsdom does not fetch) need a browser.

   argv: <fixture dir> <repo root>. The fixture dir holds page.html, catalog.json and
   three real search responses: rows.json, rows_dup.json (nothing hidden, so a whole
   duplicate cluster is present) and rows_paged.json (asked for one row a page, so the
   pager has a Next). */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const read = (f) => fs.readFileSync(`${DIR}/${f}`, 'utf8');
const PAGE = read('page.html');
const CATALOG = JSON.parse(read('catalog.json'));
const ROWS = JSON.parse(read('rows.json'));
const ROWS_DUP = JSON.parse(read('rows_dup.json'));
const ROWS_PAGED = JSON.parse(read('rows_paged.json'));
/* The airing grain's fixture, reassembled from the three requests the page really makes.
   Its row response declines the total and the rail - with `past` off every aggregate reads
   the whole `epg_entries` table, so the server hands back the rows and nothing else
   (dev/changelog/681) - and the page then fills both in from their own endpoints. Merging
   them here is what lets a scenario about the airing grain's RENDERING start from the
   settled state instead of from the one intermediate frame. `declined` is cleared for the
   same reason: a scenario that wants a decline asks for one with `declineWhy`. */
const ROWS_AIRINGS = Object.assign(
  JSON.parse(read('rows_airings.json')),
  JSON.parse(read('airings_counts.json')),
  JSON.parse(read('airings_facets.json')),
  { declined: [], declined_reason: '' });
const ROWS_ACCTFACETS = JSON.parse(read('rows_acctfacets.json'));
const ROWS_CATFACETS = JSON.parse(read('rows_catfacets.json'));
// One ordinary channel and one a lineup names that no account has a row for, from a corpus
// of its own (a lineup changes what every other fixture's search leaves out).
const ROWS_UNCARRIED = JSON.parse(read('rows_uncarried.json'));
// The rail's real answer with One row per channel on: which facets it left out, and why.
const FACETS_FIRSTONLY = JSON.parse(read('airings_facets_firstonly.json'));

const JS = ['util.js', 'sort-menu.js', 'auto-rule-modal.js', 'channel-search.js'].map(
  (f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

/* One booted page. `rows` picks which search response every /api/channels/search
   request is answered with; `saved` seeds the saved-search list the route would have
   rendered into the config object; `width` is the viewport the page believes it is in,
   which is what selects the desktop table or the phone cards.

   `hold` is a GRAIN NAME, and it parks every /api/channels/search response for that
   grain until c.release() (or c.rejectHeld()) is called. Nothing about the page's
   in-flight state is otherwise reachable here: the stub answers synchronously, so the
   loading state would be up and down again inside one microtask.

   `holdCounts` parks the airing grain's trailing GET /api/channels/search/counts request
   (dev/changelog/598) alone - separate from `hold`, which also catches the ROW request
   for a grain and would leave rows never landing at all. This is what makes "rows are up,
   counts are still pending" an observable state rather than something that only ever
   exists for one microtask.

   `declineWhy` makes every response decline its numbers and give that string as the
   reason, which is what the server does when the aggregates would cost seconds - the index
   is unusable, or it cannot answer the search at all (dev/changelog/676, 681). The page
   must render the server's sentence rather than one of its own. */
// How many of the channels put in category 7 the server says were turned off there before.
let c7Off = 0;
function boot({ rows = ROWS, saved = null, url = 'http://localhost:5000/channels',
                width = 1280, hold = null, holdCounts = false, declineWhy = null,
                pinnedWidth = null, catalog = CATALOG, uncounted = null,
                ruleCtx = undefined, ruleAnswers = null, listRoom = null,
                rebuildAnswer = null, listingsTotal = 0, airings = ROWS_AIRINGS } = {}) {
  const held = [];
  // Mutable, so a scenario can boot normally and start parking only once it is about
  // to do the thing it cares about - the grain flip needs channel rows on screen first.
  let holdGrain = hold;
  let holdCountsFlag = holdCounts;
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));

  const sent = [];
  const fetchStub = (target, opts = {}) => {
    const href = String(target);
    const method = (opts.method || 'GET').toUpperCase();
    let body = null;
    try { body = opts.body ? JSON.parse(opts.body) : null; } catch (e) { body = opts.body; }
    /* The SIGNAL is recorded per request, because "was the superseded one cancelled" is
       not answerable from the URL list - two identical requests differ only in whether
       one of them was called off (dev/changelog/417). */
    const entry = { url: href, method, body, signal: opts.signal || null, aborted: false };
    sent.push(entry);
    let payload = { success: true };
    let status = 200;
    let park = false;
    if (href.includes('/api/channel-collections') && method === 'GET') {
      payload = { success: true, collections: [
        { id: 5, name: 'Films', channels: 2, by_search: false, url: '/channel-collections/5' }] };
    } else if (href.endsWith('/api/channel-collections') && method === 'POST') {
      // What the route answers for a new collection, with its category when the caller
      // asked for the IPTV output too (app/routes/channel_collections.py).
      payload = { success: true, id: 9, name: body.name, url: '/channel-collections/9',
                  refresh: { joined: 3 }, added: { added: (body.channel_ids || []).length } };
      if (body.on_output) payload.category = { id: 4, name: body.name, url: '/iptv-output/categories/4' };
    } else if (href.endsWith('/arrange/categories') && method === 'GET') {
      payload = { success: true, categories: [
        { id: 3, name: 'Late', hidden: true, url: '/iptv-output/arrange/3' },
        { id: 7, name: 'Sports', hidden: false, url: '/iptv-output/arrange/7' }] };
    } else if (href.includes('/arrange/categories') && method === 'POST') {
      // A new category made with its channels, or channels added to one (routes/iptv_output.py).
      payload = { success: true, category: body.name || 'Sports', added: 1, already: 0, skipped: 0, off: href.includes('/7/') ? c7Off : 0 };
      if (body.name) Object.assign(payload, { id: 12, name: body.name, url: '/iptv-output/arrange/12' });
    } else if (href.includes('/api/settings/search-index/rebuild') && rebuildAnswer) {
      ({ status, payload } = rebuildAnswer);
    } else if (href.includes('/api/auto-rules') && method === 'PUT' && ruleAnswers && ruleAnswers.length) {
      // A scenario's own answers to Save to rule, in order - the 409 that names the
      // recordings a new search no longer matches, then the save (dev/changelog/1203).
      ({ status, payload } = ruleAnswers.shift());
    } else if (href.includes('/api/auto-rules')) {
      // The rule errand's two writes: Create rule (POST) and Save to rule (PUT). Answered
      // the way the routes answer a save, with the check's outcome and the rule's page.
      payload = { success: true, url: '/rules/7',
                  evaluation: { queued: false, rule_id: 7, scheduled: 1, skipped: {},
                                already_scheduled: 0, retracked: 0, error: null,
                                problems: null, abandoned: false,
                                guide_reach: '2026-10-16T23:00:00' } };
    } else if (href.includes('/record-context')) {
      const air = (airings.rows || [])[0] || {};
      payload = {
        success: true,
        program: { id: air.id, title: air.title, start_time: air.start_time,
                   stop_time: air.stop_time, stream_url: 'http://example.test/live/u/p/1',
                   suggested_name: air.suggested_name, channel_id: (air.channel || {}).id,
                   group_id: null, has_recording: false, description: '' },
        channel: { id: (air.channel || {}).id, default_profile_id: null },
      };
    } else if (href.includes('/api/guide/channels/remove')) {
      // Echoed back rather than left as the bare `{success: true}` default, so the toast
      // the page raises is the one it would raise against the real route.
      payload = { success: true, removed: (body || {}).channel_ids || [] };
    } else if (href.includes('/api/channels/search/counts')) {
      // The trailing request fetchRows() no longer waits on for the airing grain
      // (dev/changelog/598) - total/pages/standing_hidden alone, echoed from the same
      // fixture the bundled endpoint would have used, so the two are never allowed to
      // disagree in a scenario. Checked BEFORE the generic `/api/channels/search` branch
      // below, since this URL is also a substring match for that one.
      const qs = new URLSearchParams(href.split('?')[1] || '');
      const empty = (qs.get('q') || '').startsWith('zzz-');
      const base = qs.get('grain') === 'airings' ? airings : rows;
      // The Programs notice asks for the Channels search its button opens.
      const listings = qs.getAll('f.listings').length > 0;
      /* `channels_matched` rides with them, and it is null/0 wherever the total is: the two
         come off one query on the server, so no scenario may show one arriving without the
         other (dev/changelog/1080). */
      payload = declineWhy
        ? { success: true, total: null, pages: null, standing_hidden: null,
            channels_matched: null, declined: ['counts'], declined_reason: declineWhy }
        : empty
          && !listings
          ? { success: true, total: 0, pages: 1, standing_hidden: {}, channels_matched: 0 }
          : listings
          ? { success: true, total: listingsTotal, pages: 1, standing_hidden: {}, channels_matched: null }
          : { success: true, total: base.total, pages: base.pages,
              standing_hidden: base.standing_hidden,
              channels_matched: base.channels_matched };
      park = holdCountsFlag;
    } else if (href.includes('/api/channels/search/facets')) {
      /* The rail's own endpoint (dev/changelog/676). It used to be the row endpoint with
         `facets=<dims>&counts=0` on it, which ran the whole page query and threw the rows
         away. Checked BEFORE the generic `/api/channels/search` branch below for the same
         reason `/counts` is: this URL is a substring match for that one too. */
      const qs = new URLSearchParams(href.split('?')[1] || '');
      const base = qs.get('grain') === 'airings' ? airings : rows;
      const asked = qs.getAll('facets').filter(Boolean);
      const facets = {};
      asked.forEach((k) => {
        if ((base.facets || {})[k] && !(uncounted || {})[k]) facets[k] = base.facets[k];
      });
      payload = declineWhy
        ? { success: true, facets: {}, facets_counted: [], uncounted: {}, declined: ['facets'],
            declined_reason: declineWhy }
        : { success: true, facets, facets_counted: Object.keys(facets).sort(),
            uncounted: uncounted || {}, declined: [], declined_reason: '' };
    } else if (href.includes('/catalog')) payload = catalog;
    else if (href.includes('/api/channels/search')) {
      // Echo the request back as `query_string`, the way the engine does. Replaying one
      // frozen string instead would make every address-bar observation meaningless.
      const qs = new URLSearchParams(href.split('?')[1] || '');
      // The engine re-renders `query_string` from its own SearchState, so a parameter that
      // describes the REQUEST rather than the search never comes back. Dropped here for the
      // same reason - `sid`/`seq` are the page's own request bookkeeping
      // (dev/changelog/678), and echoing them would put a dead page load's id into a shared
      // link.
      qs.delete('facets');
      qs.delete('counts');
      qs.delete('sid');
      qs.delete('seq');
      // A `zzz-` query is the scenarios' spelling of "this matches nothing" - a search
      // whose results are the SAME rows cannot show whether a selection survived it.
      const empty = (qs.get('q') || '').startsWith('zzz-');
      // Answered per GRAIN, because the page asks ONE endpoint for both and a stub that
      // always returned channel rows would let an airing scenario pass against them.
      const base = qs.get('grain') === 'airings' ? airings : rows;
      // The airing grain's row request asks to skip the breakdown (`counts=0`,
      // dev/changelog/598) - echoed here as a real `null`, matching what the real
      // endpoint sends back, so a scenario cannot accidentally pass against a total it
      // was never actually given synchronously.
      const skippedCounts = href.includes('counts=0');
      payload = Object.assign({}, base,
        empty ? { rows: [], total: 0, pages: 1, channels_matched: 0, page: Number(qs.get('page')) || 1 } : {},
        skippedCounts
          ? { total: null, pages: null, standing_hidden: null, channels_matched: null }
          : {},
        // Rows first, always: the row endpoint drops the numbers itself when they would be
        // expensive and reports which ones (dev/changelog/676, 681). Rows are untouched.
        declineWhy
          ? { total: null, pages: null, standing_hidden: null, channels_matched: null,
              // The server echoes the page asked for, so a Next past the last one is seen.
              page: Number(qs.get('page')) || base.page,
              facets: {},
              facets_counted: [], declined: ['counts', 'facets'],
              declined_reason: declineWhy }
          : {},
        { query_string: qs.toString() });
      // The channel grain is the one the URL leaves unspelled, so `hold: 'channels'`
      // has to match a request that carries no grain at all.
      park = holdGrain !== null && (qs.get('grain') || 'channels') === holdGrain;
    }
    const answer = () => ({
      ok: status < 400, status,
      headers: { get: () => 'application/json' },
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
    /* A parked request behaves like a real in-flight one: aborting it REJECTS with an
       AbortError rather than leaving the promise pending forever. Without that the
       page's abort catch path is never entered here, and "an abort raises no toast"
       would assert over code that never ran. */
    const armAbort = (reject) => {
      const sig = opts.signal;
      if (!sig) return;
      const onAbort = () => {
        entry.aborted = true;
        if (reject) reject(sig.reason || new Error('AbortError'));
      };
      if (sig.aborted) onAbort();
      else sig.addEventListener('abort', onAbort);
    };
    if (!park) { armAbort(null); return Promise.resolve(answer()); }
    return new Promise((resolve, reject) => {
      armAbort(reject);
      held.push({ resolve, reject, answer });
    });
  };

  const dom = new JSDOM(PAGE, {
    runScripts: 'dangerously',       // inline scripts run; external src= are not fetched
    pretendToBeVisual: true,
    url,
    virtualConsole: vc,
    beforeParse(w) {
      w.fetch = fetchStub;
      /* jsdom implements NO matchMedia at all, and the page's one spelling of the
         960px breakpoint is matchMedia - so this stub is the only thing that makes
         375 drivable here. It answers from `width` rather than always false, which
         is what a bare jsdom would do and would silently test the desktop
         arrangement twice. Layout is still not computed: this decides which
         RENDERING runs, never how anything measures. */
      w.matchMedia = (query) => {
        const max = /max-width:\s*(\d+)px/.exec(query);
        const min = /min-width:\s*(\d+)px/.exec(query);
        const matches = (max ? width <= Number(max[1]) : true)
          && (min ? width >= Number(min[1]) : true);
        return {
          media: query, matches, onchange: null,
          addEventListener() {}, removeEventListener() {},
          addListener() {}, removeListener() {}, dispatchEvent() { return false; },
        };
      };
      Object.defineProperty(w, 'innerWidth', { value: width, configurable: true });
      /* jsdom computes no layout, so scrollWidth is 0 on every element and
         freezeNameCol() declines to freeze a meaningless number - which is the right
         production behavior and also why the pinned column was untestable here. A
         scenario that is ABOUT the freeze hands in the one measurement it needs, and
         only that one: everything else keeps answering 0, so nothing else in the page
         starts believing it has a layout engine. See BUGS.md 2026-08-20 09:12, where
         the freeze was measuring the resolved track instead of the cell and pinned the
         column at its own min-width forever. */
      if (pinnedWidth !== null) {
        Object.defineProperty(w.Element.prototype, 'scrollWidth', {
          configurable: true,
          get() { return this.classList.contains('a-namecell') ? pinnedWidth : 0; },
        });
      }
      /* The one other measurement a scenario may hand in: how wide the list's box is,
         which fitColumns() compares against the columns' floors to tuck the rightmost
         away for room (dev/changelog/1346). Only #ch-list answers; everything else keeps
         answering 0, as above. */
      if (listRoom !== null) {
        Object.defineProperty(w.Element.prototype, 'clientWidth', {
          configurable: true,
          get() { return this.id === 'ch-list' ? listRoom : 0; },
        });
      }
    },
  });
  const { window } = dom;
  const { document } = window;
  window.scrollTo = () => {};
  const toasts = [];
  if (saved) window.CHANNEL_SEARCH_CONFIG.savedSearches = saved;
  // The route's resolution of the `rule` action context (routes/channels.py::_rule_context),
  // which page.html - rendered with no context - carries as null.
  if (ruleCtx !== undefined) window.CHANNEL_SEARCH_CONFIG.ruleCtx = ruleCtx;
  JS.forEach((src) => window.eval(src));
  // showToast is util.js's, and it is what the page uses to say out loud that it did
  // something the user did not ask for. Wrapped after load so the real one still runs.
  const realToast = window.showToast;
  window.showToast = (msg, opts) => { toasts.push(String(msg)); return realToast(msg, opts); };

  const ctx = {
    window, document, sent, toasts, errors,
    $: (s) => document.querySelector(s),
    $$: (s) => Array.from(document.querySelectorAll(s)),
    click: (el) => el.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true })),
    change: (el) => el.dispatchEvent(new window.Event('change', { bubbles: true })),
    type: (el, v) => { el.value = v; el.dispatchEvent(new window.Event('input', { bubbles: true })); },
    focus: (el) => el.dispatchEvent(new window.FocusEvent('focus', { bubbles: false })),
    wait: (ms) => new Promise((r) => setTimeout(r, ms)),
    /* The rows fetch is debounced 250ms (DEBOUNCE_MS in static/js/channel-search.js) and
       the facet fetch follows it. Wait out the real debounce - never shorten it, several
       scenarios below are ABOUT debounce generations - then poll for the request list to
       stop moving instead of sleeping a flat 450ms. The stub answers synchronously, so
       both requests land within a microtask of the timer firing and the remaining ~180ms
       was pure slack, 57 settles over. 450ms stays as a hard cap, so a scenario that
       really does take that long (anything with parked requests) behaves exactly as it
       did before. The cap never skips the first look: with scenarios sharing one event
       loop the 265ms timer can itself fire past the cap, and returning before any poll
       would let a request the debounce queued behind it go unseen. */
    settle: async () => {
      const CAP = 450;
      const t0 = Date.now();
      await new Promise((r) => setTimeout(r, 265));
      let last = -1;
      while (last === -1 || Date.now() - t0 < CAP) {
        if (sent.length === last && held.length === 0) return;
        last = sent.length;
        await new Promise((r) => setTimeout(r, 10));
      }
    },
    /* Poll for a state the page reaches on its own timer, instead of sleeping to just
       past when that timer should have fired. A flat sleep sized to a deadline has only
       its own slack for margin, and on a 2-core box running three shards, real timers
       lose that much routinely - the sleep-based version of the slow-results observation
       below left 50ms and went red under load while passing standalone
       (dev/changelog/724). The cap is what keeps "reached it late" distinguishable from
       "never reached it"; the returned ms (or -1 on timeout) is what says which. */
    waitUntil: async (pred, cap = 4000) => {
      const t0 = Date.now();
      while (Date.now() - t0 < cap) {
        if (pred()) return Date.now() - t0;
        await new Promise((r) => setTimeout(r, 10));
      }
      return -1;
    },
    lastSearch: () => {
      // /counts and /facets excluded the same way /catalog is - each is a different,
      // narrower request (dev/changelog/598, 675), and callers of this helper want the ROW
      // request. Matching on `search?` rather than `search` is what separates them: the two
      // aggregate URLs have a path segment where the row endpoint has its query string.
      const hit = sent.filter((s) => s.method === 'GET'
        && s.url.includes('/api/channels/search?') && !s.url.includes('/catalog')).pop();
      return hit ? new window.URLSearchParams(hit.url.split('?')[1] || '') : null;
    },
    posts: () => sent.filter((s) => s.method === 'POST'),
    bar: () => document.querySelector('#cs-q'),
    // Everything parked by `hold`, answered at once. Returns how many there were, so a
    // scenario asserting "the request really was in flight" has something to check.
    release: () => { const n = held.length; held.splice(0).forEach((h) => h.resolve(h.answer())); return n; },
    rejectHeld: (msg = 'Search failed.') => {
      const n = held.length;
      held.splice(0).forEach((h) => h.reject(new Error(msg)));
      return n;
    },
    held: () => held.length,
    setHold: (g) => { holdGrain = g; },
    setHoldCounts: (v) => { holdCountsFlag = v; },
    // The results area, read the way a person reads it: is the spinner up, are there
    // rows, and does the empty state have the floor.
    loading: () => document.querySelector('#all-loading').style.display !== 'none',
    rowCount: () => document.querySelectorAll('#ch-list .arow, #ch-list .acard').length,
    emptyShown: () => document.querySelector('#all-empty').style.display !== 'none',
  };
  ctx.params = () => {
    const p = ctx.lastSearch();
    return p ? Object.fromEntries([...new Set([...p.keys()])].map((k) => [k, p.getAll(k)])) : {};
  };
  return ctx;
}

const out = {};

/* ── The standing options after the inversion (dev/changelog/778) ──────
   Six of the eight are keyed `show*` and REMOVE rows while their key is absent, so three
   things that used to be one statement are now three different ones: which toggle is lit,
   which option is hiding, and what the disclosure line reports. Every one of them is
   observed here, because a page that got the direction wrong still renders and still
   answers - it just answers the opposite question. */
async function standingInversionScenario() {
  const c = boot();
  await c.settle();
  const obs = {};
  /* Two options turned OFF before anything is read, so the lit half and the hiding half
     cannot be the same SIZE (2 lit, 4 hiding). A badge counting the wrong half would read
     identically on an even split - the assertion this scenario exists for could not tell
     them apart (dev/changelog/860). `showmembers` and `showuntested` are the ones to move: each
     is on by default and joins the hiding half here, so the disclosure line read below
     has a folded-into-groups entry and a never-tested entry to show. */
  for (const key of ['showmembers', 'showuntested']) {
    const seed = c.$(`#standcard .st-tog[data-standing="${key}"]`);
    if (seed) { c.click(seed); await c.settle(); }
  }

  obs.disclosure_entries = c.$$('#cs-count .hid').map((el) => el.textContent.trim());
  obs.disclosure_keys = c.$$('#cs-count .hid').map((el) => el.dataset.standingShow);
  // Lit vs. carrying a count. For a `show*` option these are opposites: it hides while it
  // is unlit, and only a hiding option has anything to count.
  obs.all_toggles = c.$$('#standcard .st-tog').map((el) => el.dataset.standing);
  obs.lit_toggles = c.$$('#standcard .st-tog.on').map((el) => el.dataset.standing);
  obs.toggles_with_a_count = c.$$('#standcard .st-tog')
    .filter((el) => el.querySelector('.st-n')).map((el) => el.dataset.standing);
  obs.card_title = (c.$('#standcard h4 > span:first-child') || {}).textContent || '';
  obs.card_badge = (c.$('#standcard h4 .scnt') || {}).textContent || '';

  // Clicking a disclosure entry opens Filters at that option, picked out, and changes
  // nothing (dev/changelog/2196); the option's own toggle there puts the rows back. The
  // entry only ever renders for an option that is hiding, which for a `show*` key is the
  // state where the key is already absent - so deleting it would be a no-op.
  obs.standing_before_disclosure_click = (c.params().standing || []).slice().sort();
  const entry = c.$('#cs-count .hid');
  if (entry) {
    const key = entry.dataset.standingShow;
    obs.clicked_disclosure_key = key;
    obs.disclosure_tip = entry.getAttribute('data-tip') || '';
    c.click(entry);
    await c.settle();
    obs.standing_after_disclosure_click = (c.params().standing || []).slice().sort();
    obs.disclosure_opened_panel = !!c.$('#side-panel:not([hidden]) #rail');
    obs.disclosure_picked_out = c.$$('#rail .st-tog.st-picked').map((el) => el.dataset.standing);
    const tog = c.$(`#rail .st-tog[data-standing="${key}"]`);
    if (tog) { c.click(tog); await c.settle(); }
    obs.standing_after_toggle = (c.params().standing || []).slice().sort();
  }
  // At phone width the same click opens the Filters sheet, at the option.
  const p = boot({ width: 375 });
  await p.settle();
  const pentry = p.$('#cs-count .hid');
  obs.phone_has_disclosure = !!pentry;
  if (pentry) {
    p.click(pentry);
    await p.wait(20);
    obs.phone_disclosure_sheet = !!p.$('.cs-sheet');
    obs.phone_disclosure_picked_out = p.$$('.cs-sheet .st-tog.st-picked').map((el) => el.dataset.standing);
  }
  obs.errors = c.errors.concat(p.errors);
  return obs;
}

/* ── 1. Boot: what a first paint looks like once the JS has run ─────────── */
async function bootScenario() {
  const c = boot();
  await c.settle();
  const heads = c.$$('#ahead > div');
  return {
    errors: c.errors,
    config_is_a_window_property: !!c.window.CHANNEL_SEARCH_CONFIG,
    fetched_catalog: c.sent.some((s) => s.url.includes('/catalog')),
    // Rows are fetched with facets= (count nothing); the rail follows behind on its own
    // endpoint (dev/changelog/676). `search?` matches the ROW endpoint only - `/counts` and
    // `/facets` put a path segment where the row URL puts its query string.
    rows_request: (c.sent.find((s) => s.url.includes('/api/channels/search?')
      && !s.url.includes('/catalog')) || {}).url || '',
    search_request_count: c.sent.filter((s) => s.url.includes('/api/channels/search?')
      && !s.url.includes('/catalog')).length,
    facet_dims_requested: (() => {
      const withFacets = c.sent.filter((s) => s.url.includes('/api/channels/search/facets?'));
      if (!withFacets.length) return [];
      return new URLSearchParams(withFacets.pop().url.split('?')[1]).getAll('facets');
    })(),
    row_count: c.$$('#ch-list .arow').length,
    rail_facets: c.$$('#rail .fac').map((el) => el.dataset.fac),
    rail_has_standing_card: !!c.$('#standcard'),
    rail_uncounted_glyphs: c.$$('#rail .pcount.uncounted').map((el) => el.textContent.trim()),
    rail_zero_counts: c.$$('#rail .pcount.zero').length,
    well_html: c.$('#wellbody').innerHTML,
    words_join_html: (c.$('#wjoin-left') || {}).innerHTML || '',
    column_items: c.$$('#cols-list .col-item').map((el) => el.dataset.col),
    hidden_columns: c.$$('#cols-list input[type=checkbox]')
      .filter((b) => !b.checked).map((b) => b.dataset.col),
    header_labels: heads.map((d) => d.textContent.trim()),
    sortable_headers: c.$$('#ahead [data-sort]').map((h) => h.dataset.sort),
    address_bar: c.window.location.search,
    selection_bar_shown: c.$('#sel-bar').classList.contains('show'),
  };
}

/* ── 2a. One way into the filters (dev/changelog/2196, 2197) ──────────────
   + Filter and Filters open the same thing: the side panel on a desktop, the Filters sheet on
   a phone. The search box menu's one Add a filter goes there too. The menu is driven on
   MOUSEDOWN and hides itself there, so in a browser the click that follows lands outside it,
   on whatever is under the pointer - the page - and util.js's document closer used to shut
   the + Filter popover that mousedown had just opened. The click is dispatched on the body
   here for that reason. */
async function filtersEntryScenario() {
  const c = boot();
  await c.settle();
  const obs = {};
  const panelOpen = () => !!c.$('#side-panel:not([hidden]) .side-panel-body > #rail');

  c.focus(c.bar());
  obs.empty_box_items = c.$$('#sugg [data-si]').map((el) => el.textContent.replace(/\s+/g, ' ').trim());
  obs.empty_box_groups = c.$$('#sugg .sugg-main .sgroup').map((el) => el.textContent.trim());
  const item = c.$('#sugg [data-si="0"]');
  if (item) {
    item.dispatchEvent(new c.window.MouseEvent('mousedown', { bubbles: true, cancelable: true }));
    c.click(c.document.body);
    await c.wait(20);
  }
  obs.menu_item_opens_panel = panelOpen();
  obs.menu_closed = !c.$('#sugg').classList.contains('show');
  obs.popover_open = c.$('#fb-pop').classList.contains('open');

  c.click(c.$('#filters-btn'));
  await c.wait(20);
  obs.filters_btn_toggles_closed = !panelOpen();
  c.click(c.$('#addf2'));
  await c.wait(20);
  obs.pill_opens_panel = panelOpen();
  obs.pill_opens_popover = c.$('#fb-pop').classList.contains('open');
  c.click(c.$('#addf2'));
  await c.wait(20);
  obs.pill_toggles_closed = !panelOpen();
  c.click(c.$('#filters-btn'));
  await c.wait(20);
  obs.filters_btn_opens_panel = panelOpen();

  const p = boot({ width: 375 });
  await p.settle();
  p.click(p.$('#filters-btn'));
  await p.wait(20);
  obs.phone_filters_btn_sheet = (p.$('.cs-sheet .modal-head h2') || {}).textContent || '';
  const sheetClose = p.$('.cs-sheet .modal-close');
  if (sheetClose) { p.click(sheetClose); await p.wait(20); }
  p.click(p.$('#addf2'));
  await p.wait(20);
  obs.phone_pill_sheet = (p.$('.cs-sheet .modal-head h2') || {}).textContent || '';
  obs.errors = c.errors.concat(p.errors);
  return obs;
}

/* ── 2. The search box: chips, scope, suggestions, the + Filter popover ─── */
async function boxScenario() {
  const c = boot();
  await c.settle();
  const obs = {};

  obs.placeholder_default = c.bar().placeholder;
  c.type(c.bar(), 'espn wembley');
  await c.settle();
  obs.text_chip_html = c.$('#wellbody').innerHTML;
  obs.text_sent = c.params().q || [];

  c.focus(c.bar());
  const sugg = c.$('#sugg');
  obs.sugg_open = sugg.classList.contains('show');
  obs.sugg_html = sugg.innerHTML;
  obs.sugg_field_switches = c.$$('#sugg input[data-field]').map((el) => el.dataset.field);
  obs.sugg_disabled_switches = c.$$('#sugg input[data-field][disabled]').length;

  /* Ticking scope fields on: the request must carry the registry's order, not the order
     they were clicked in. Description FIRST and then the title, which is the reverse of
     registry order - clicking them the other way round would pass whether or not anything
     re-ordered. Re-queried between clicks because setField re-renders the whole menu. */
  const desc = c.$('#sugg input[data-field="epg-desc"]');
  desc.checked = true;
  c.change(desc);
  await c.settle();
  const title = c.$('#sugg input[data-field="epg-title"]');
  title.checked = true;
  c.change(title);
  await c.settle();
  obs.fields_after_tick = c.params().in || [];
  obs.placeholder_three_fields = c.bar().placeholder;

  // ...and turning every one of them off must leave something searched, out loud.
  for (const key of ['epg-desc', 'epg-title', 'name']) {
    const box = c.$(`#sugg input[data-field="${key}"]`);
    if (box) { box.checked = false; c.change(box); await c.wait(20); }
  }
  await c.settle();
  obs.fields_after_all_off = c.params().in || [];
  obs.toasts_after_all_off = c.toasts.slice();

  // + Filter opens what Filters opens: the side panel, every visible dimension in it
  // (dev/changelog/2196).
  c.click(c.$('#fb-add'));
  await c.wait(30);
  obs.add_opens_panel = !!c.$('#side-panel:not([hidden]) .side-panel-body > #rail');
  obs.add_opens_popover = c.$('#fb-pop').classList.contains('open');
  obs.panel_dims = c.$$('#rail [data-fac]').map((el) => el.dataset.fac);
  const firstValue = c.$('#rail [data-fac="cat"] .prow[data-key]');
  if (firstValue) {
    obs.picked_value = firstValue.dataset.value;
    c.click(firstValue);
    await c.settle();
  }
  obs.filters_after_pick = c.params()['f.cat'] || [];
  obs.well_after_pick = c.$('#wellbody').innerHTML;
  const panelClose = c.$('#side-panel .modal-close');
  if (panelClose) { c.click(panelClose); await c.wait(20); }

  // A chip's own value opens the small editor in place. Every branch of its handler rewrites
  // the panel, which detaches the node that was clicked - so without its own stopPropagation
  // the document closer shuts it on every pick (dev/docs/BUGS.md 2026-07-30 05:15 PM).
  const ed = c.$('#wellbody [data-edit="cat"]');
  if (ed) { c.click(ed); await c.wait(30); }
  obs.popover_open_after_open = c.$('#fb-pop').classList.contains('open');
  const back = c.$('#fb-pop-body [data-back]');
  if (back) { c.click(back); await c.wait(30); }
  obs.popover_dims = c.$$('#fb-pop-body [data-dim]').map((el) => el.dataset.dim);
  const catDim = c.$('#fb-pop-body [data-dim="cat"]');
  if (catDim) { c.click(catDim); await c.wait(30); }
  obs.popover_open_after_drilling_in = c.$('#fb-pop').classList.contains('open');
  obs.popover_offers_values = !!c.$('#fb-pop-body .prow[data-key]');
  c.click(c.document.body);
  await c.wait(20);

  // Removing the chip takes the filter out again.
  const rm = c.$(`#wellbody [data-rm="cat"]`) || c.$('#wellbody .cx');
  if (rm) { c.click(rm); await c.settle(); }
  obs.filters_after_chip_removed = c.params()['f.cat'] || [];

  // any-word, then Clear all. The control is the joined [data-menu] button's popover
  // since dev/changelog/811 - the segmented copy that used to sit on this line is gone,
  // and the only other live one is inside the Searching-in sheet at phone width.
  c.click(c.$('#wjoin-left [data-menu]'));
  await c.wait(20);
  const any = c.$('#wjoin-left [data-wjoin="any"]');
  if (any) { c.click(any); await c.settle(); }
  obs.match_after_any = c.params().match || [];
  c.click(c.$('#cs-clear'));
  await c.settle();
  obs.after_clear_all = c.params();
  obs.errors = c.errors;
  return obs;
}

/* A "Filter by" suggestion must never offer a value that would return 0 results
   (dev/docs/BUGS.md 2026-08-12): buildSuggestions() scans the full dimension vocabulary
   for a label match with no regard for the facet counts already on hand, so a value
   genuinely absent from the loaded facets - Beta has zero channels, so its account id is
   absent from `facets.acct` entirely, not merely uncounted - was still being offered.
   Boots with a fixture whose `acct` facet is real and counted (`facets_counted` includes
   `acct`) so `countOf()` returns a genuine 0 for Beta and a genuine 4 for Alpha, rather
   than the null "not counted yet" state every other scenario's empty-facets fixture
   produces. */
async function suggestionFacetScenario() {
  const c = boot({ rows: ROWS_ACCTFACETS });
  await c.settle();
  const obs = {};

  c.focus(c.bar());
  c.type(c.bar(), 'beta');
  obs.sugg_html_zero_count = c.$('#sugg').innerHTML;

  c.type(c.bar(), '');
  c.type(c.bar(), 'alpha');
  obs.sugg_html_nonzero_count = c.$('#sugg').innerHTML;

  obs.errors = c.errors;
  return obs;
}

/* A provider category nothing in the search counts is folded out of the lists a person picks
   from, behind a line that says how many and brings them back (dev/changelog/1949). Radio
   reads 0 by default, its one channel kept out by a standing option; two names the catalog
   lists and no channel carries stand in for a category whose every channel is hidden. */
const EMPTY_CATS = ['Zero Land', 'Zero Two'];
async function emptyCategoryScenario() {
  const catalog = Object.assign({}, CATALOG,
    { categories: CATALOG.categories.concat(EMPTY_CATS).sort() });
  const listed = (sel) => c.$$(`${sel} .prow[data-key="cat"]`).map((el) => el.dataset.value);
  const note = (sel) => {
    const btn = c.$(`${sel} [data-empty="cat"]`);
    return btn ? btn.parentNode.textContent.replace(/\s+/g, ' ').trim() : '';
  };
  // A control that is not there is an observation, not a crash: the module's other scenarios
  // still report.
  const clickIf = (el) => { if (el) c.click(el); };
  const obs = {};

  let c = boot({ rows: ROWS_CATFACETS, catalog });
  await c.settle();
  obs.counted = c.sent.some((s) => s.url.includes('/api/channels/search/facets')
    && new URLSearchParams(s.url.split('?')[1]).getAll('facets').includes('cat'));
  obs.rail_values = listed('#rail');
  obs.rail_note = note('#rail');
  clickIf(c.$('#rail [data-empty="cat"]'));
  await c.wait(20);
  obs.rail_values_shown = listed('#rail');
  obs.rail_note_shown = note('#rail');
  // Excluding one that reads 0, then folding again: a value in the filter stays listed.
  clickIf(c.$('#rail .tri button[data-key="cat"][data-value="Zero Land"][data-dir="exc"]'));
  await c.settle();
  obs.filter_after_exclude = c.params()['x.cat'] || [];
  clickIf(c.$('#rail [data-empty="cat"]'));
  await c.wait(20);
  obs.rail_values_folded_with_one_excluded = listed('#rail');
  obs.rail_note_folded_with_one_excluded = note('#rail');
  obs.errors = c.errors.slice();

  // The editor a chip's value opens answers the same way.
  c = boot({ rows: ROWS_CATFACETS, catalog, url: 'http://localhost:5000/channels?f.cat=Docs' });
  await c.settle();
  clickIf(c.$('#wellbody [data-edit="cat"]'));
  await c.wait(30);
  obs.pop_values = listed('#fb-pop-body');
  obs.pop_note = note('#fb-pop-body');
  clickIf(c.$('#fb-pop-body [data-empty="cat"]'));
  await c.wait(30);
  obs.pop_values_shown = listed('#fb-pop-body');
  obs.pop_open_after_show = c.$('#fb-pop').classList.contains('open');
  obs.errors = obs.errors.concat(c.errors);

  // And the phone's Filters sheet.
  c = boot({ rows: ROWS_CATFACETS, catalog, width: 375 });
  await c.settle();
  clickIf(c.$('#addf2'));
  await c.wait(20);
  clickIf(c.$('.cs-sheet [data-fdim="cat"]'));
  await c.wait(20);
  obs.sheet_values = listed('.cs-sheet');
  obs.sheet_note = note('.cs-sheet');
  clickIf(c.$('.cs-sheet [data-empty="cat"]'));
  await c.wait(20);
  obs.sheet_values_shown = listed('.cs-sheet');
  obs.errors = obs.errors.concat(c.errors);

  // Not counted is not zero: with the category facet uncounted every value is listed.
  c = boot({ catalog });
  await c.settle();
  obs.uncounted_values = listed('#rail');
  obs.uncounted_note = note('#rail');
  obs.errors = obs.errors.concat(c.errors);
  obs.empty_cats = EMPTY_CATS;
  return obs;
}

/* The count beside the typed text is the LAST FINISHED search's total, so between a
   keystroke and its answer it described the previous search - every channel, beside the
   first letter typed (dev/docs/BUGS.md 2026-10-26). It may only show once the search for
   exactly that text has answered. Observes the frame before the answer, so it runs ALONE. */
async function suggestionCountScenario() {
  const c = boot();
  await c.settle();
  const obs = {};
  const textHint = () => {
    const item = c.$$('#sugg .sitem').find((el) => {
      const t = el.querySelector('.stxt');
      return t && t.textContent.trim() === 'zzz-nothing';
    });
    if (!item) return 'no text row';
    const h = item.querySelector('.shint');
    return h ? h.textContent.trim() : '';
  };
  obs.total_before = c.$('#all-head-count').textContent.trim();
  c.focus(c.bar());
  c.type(c.bar(), 'zzz-nothing');
  obs.hint_before_answer = textHint();
  await c.settle();
  c.type(c.bar(), 'zzz-nothing');
  obs.hint_after_answer = textHint();
  obs.errors = c.errors;
  return obs;
}

/* ── 3. The table: columns, sorting, selection, row actions ─────────────── */
async function tableScenario() {
  const c = boot({ rows: ROWS_DUP });
  await c.settle();
  const obs = {};
  const heads = () => c.$$('#ahead > div').map((d) => d.textContent.trim());
  const boxFor = (key) => c.$(`#cols-list input[data-col="${key}"]`);

  obs.header_before = heads();
  const cat = boxFor('category');
  cat.checked = true;
  c.change(cat);
  await c.wait(40);
  obs.header_after_showing_category = heads();
  obs.row_cell_count = c.$$('#ch-list .arow')[0].children.length;
  obs.head_cell_count = c.$$('#ahead > div').length;
  obs.visible_column_count = c.$$('#cols-list input[type=checkbox]').filter((b) => b.checked).length;
  const colPost = c.posts().filter((p) => p.url.includes('/api/user-prefs/')).pop();
  obs.column_pref_url = colPost ? colPost.url : '';
  obs.column_pref_value = colPost ? colPost.body.value : null;

  // Sorting, and the guard: hiding the column a sort runs on.
  const catHead = c.$$('#ahead [data-sort]').find((h) => h.dataset.sort === 'category');
  obs.category_is_sortable = !!catHead;
  if (catHead) { c.click(catHead); await c.settle(); }
  obs.sort_after_click = c.params().sort || [];
  c.toasts.length = 0;
  cat.checked = false;
  c.change(cat);
  await c.settle();
  obs.sort_after_hiding_the_column = c.params().sort || [];
  obs.page_after_hiding_the_column = c.params().page || [];
  obs.toasts_after_hiding_the_column = c.toasts.slice();

  // The four columns the engine cannot sort on must render unsorted.
  for (const key of ['groups', 'tags']) { const b = boxFor(key); if (b && !b.checked) { b.checked = true; c.change(b); } }
  await c.wait(40);
  obs.sortable_headers = c.$$('#ahead [data-sort]').map((h) => h.dataset.sort);
  obs.catalog_sorts = CATALOG.sorts;

  // Selection: a Map that survives a search, and says so.
  const rowBoxes = () => c.$$('#ch-list input[type=checkbox]');
  const first = rowBoxes()[0];
  first.checked = true;
  c.change(first);
  await c.wait(20);
  obs.bar_shown_at_one = c.$('#sel-bar').classList.contains('show');
  obs.buttons_at_one = ['#sel-group', '#sel-add', '#sel-hide'].map((s) => c.$(s).textContent.trim());
  c.click(c.$('#sel-all-btn'));
  await c.wait(20);
  obs.page_row_count = rowBoxes().length;
  obs.all_rows_ticked = rowBoxes().every((b) => b.checked);
  obs.header_tick_reflects_page = c.$('#all-select-all').checked;
  obs.buttons_after_select_all = c.$('#sel-group').textContent.trim();
  c.type(c.bar(), 'zzz-matches-nothing');
  await c.settle();
  obs.buttons_after_a_new_search = c.$('#sel-group').textContent.trim();
  obs.selection_note = c.$('#sel-note').textContent.trim();
  c.click(c.$('#desel-all-btn'));
  await c.wait(20);
  obs.bar_after_deselect = c.$('#sel-bar').classList.contains('show');
  obs.note_after_deselect = c.$('#sel-note').textContent.trim();
  c.type(c.bar(), '');
  await c.settle();


  /* The third guide state (dev/changelog/759). `discovery` is a member of the in-guide
     group "Fox" with no guide row of its own, so it is the row whose every control used
     to say "+ Add to Guide" while the "In your guide" filter matched it. */
  const rowFor = (name) => c.$$('#ch-list .arow')
    .find((r) => (r.querySelector('.a-name') || {}).textContent === name);
  const viaRow = rowFor('Discovery Channel');
  obs.guide_via_row_found = !!viaRow;
  if (viaRow) {
    // A desktop row draws its badges as small marks after the name (dev/changelog/2003):
    // a mark's words are its aria-label, the start of its tooltip.
    const words = (m) => (m.getAttribute('aria-label') || '').trim();
    obs.guide_via_badges = Array.from(viaRow.querySelectorAll('.cs-mark'))
      .map(words).filter((t) => t.startsWith('In guide via'));
    // WHERE it renders is the assertion, not just that it renders: every cell except the
    // name cell is `overflow: hidden; white-space: nowrap` over a track sized without
    // regard to a group's name, so a badge there would be clipped and jsdom would never see it.
    obs.guide_via_in_name_cell = !!viaRow.querySelector('.a-namecell .cs-mark');
    obs.guide_via_outside_name_cell = Array.from(
      viaRow.querySelectorAll('.acell:not(.a-namecell) .cs-mark'))
      .some((m) => words(m).startsWith('In guide via'));
    // It is a LINK to the group it names, not to the channel the row is about
    // (dev/changelog/860): a badge whose whole content is a group's name is an address.
    const badge = Array.from(viaRow.querySelectorAll('.a-namecell a.cs-mark'))
      .find((a) => words(a).startsWith('In guide via'));
    obs.guide_via_href = badge ? badge.getAttribute('href') : '';
    obs.guide_via_tip = badge ? (badge.getAttribute('data-tip') || '') : '';
  }
  const plainRow = rowFor('Test Card');
  obs.plain_row_badges = plainRow
    ? Array.from(plainRow.querySelectorAll('.cs-mark')).map((m) => (m.getAttribute('aria-label') || '').trim()) : null;

  /* The Account cell's name is a link to the account, for the same reason. It is looked up
     on the row rather than in the header, because the cell is what has to carry it. */
  const firstRow = c.$$('#ch-list .arow:not(.is-group)')[0];
  const acctLink = firstRow
    ? firstRow.querySelector('.acell:not(.a-namecell) a[href^="/accounts/"]') : null;
  obs.account_cell_href = acctLink ? acctLink.getAttribute('href') : '';

  // A row opens its channel from the row itself (its id), never from the logo, which a
  // click beside the tick box kept landing on (dev/changelog/2198).
  obs.open_channel_targets = c.$$('#ch-list .arow:not(.is-group)[data-id]').length;
  obs.logo_open_targets = c.$$('#ch-list .a-logocell[data-act]').length;
  obs.errors = c.errors;
  return obs;
}

/* ── 3a. Marks, logos, the filters panel and Sort (dev/changelog/2003) ──────
   A desktop row draws its badges as small marks after the name, three and then "+N"; its
   lead is the channel's logo on its light tile; the rail opens in the side panel from the
   well's Filters button and goes back hidden when it closes; and Sort names the order and
   changes it. The first row is given six facts and a logo, the second neither. */
async function restyleScenario() {
  const obs = {};
  const base = JSON.parse(JSON.stringify(ROWS));
  const chans = base.rows.filter((r) => r.kind === 'channel');
  const [r0, r1] = chans;
  Object.assign(r0, {
    in_guide: true, notes: 'Backup feed for the late game',
    lifecycle: 'new', lifecycle_date: '2026-12-10', hidden: false, hidden_deferred: true,
    not_normalized: false, why: null, logo_url: '/api/channels/1/logo?v=0000abcd', initials: 'ABC',
    guide_via: [{ id: 41, name: 'Fox' }],
    stream: { carried: true, matched_as: null, categories: ['Sports', 'Sky'],
              also: [{ name: 'Other name', account: { id: 2, name: 'Beta', color: '#58a6ff' } }],
              carriers: [
                { id: r0.id, name: r0.name, category: 'Sports', hidden: false, missing: false,
                  account: { id: 1, name: 'Alpha', color: '#bc8cff' } },
                { id: 999999, name: 'Other name', category: 'Sky', hidden: false, missing: true,
                  account: { id: 2, name: 'Beta', color: '#58a6ff' } }] },
  });
  Object.assign(r1, { logo_url: '', initials: 'ZZ' });
  const c = boot({ rows: base });
  await c.settle();
  const rowEl = (id) => c.$(`#ch-list .arow[data-id="${id}"]`);
  const a = rowEl(r0.id);
  const b = rowEl(r1.id);
  obs.marks = a ? Array.from(a.querySelectorAll('.a-namecell .cs-mark:not(.cs-mark-more)'))
    .map((m) => m.getAttribute('aria-label')) : null;
  const more = a ? a.querySelector('.a-namecell .cs-mark-more') : null;
  obs.more_text = more ? more.textContent.trim() : '';
  obs.more_label = more ? more.getAttribute('aria-label') : '';
  obs.more_tip = more ? more.getAttribute('data-tip') : '';
  obs.chips_in_desktop_name_cells = c.$$('#ch-list .arow .a-namecell .badge').length;
  const also = a ? Array.from(a.querySelectorAll('.cs-mark'))
    .find((m) => (m.getAttribute('aria-label') || '').startsWith('Also listed')) : null;
  obs.also_tip = also ? also.getAttribute('data-tip') : '';
  // The Account and Category cells of a provider channel: a pill per account, a chip per category.
  obs.account_pills = a ? Array.from(a.querySelectorAll('a[href*="/accounts/"]'))
    .map((el) => el.textContent.trim()) : null;
  obs.account_pill_tips = a ? Array.from(a.querySelectorAll('a[href*="/accounts/"]'))
    .map((el) => el.getAttribute('data-tip')) : null;
  const acctMore = a ? Array.from(a.querySelectorAll('.acell .cs-mark-more'))
    .find((el) => (el.getAttribute('aria-label') || '').includes('more account')) : null;
  obs.account_more_text = acctMore ? acctMore.textContent.trim() : '';
  obs.account_more_tip = acctMore ? acctMore.getAttribute('data-tip') : '';
  const pcard = boot({ rows: base, width: 375 });
  await pcard.settle();
  const pc = pcard.$(`#ch-list .ccard[data-id="${r0.id}"]`);
  obs.card_account_pills = pc ? Array.from(pc.querySelectorAll('a[href*="/accounts/"]'))
    .map((el) => el.textContent.trim()) : null;
  // Found under another account's name: a line under the name says which. A page of its own, so the
  // Category column it turns on is not on the page the Sort menu is read from below.
  const hit = JSON.parse(JSON.stringify(base));
  const h0 = hit.rows.filter((r) => r.kind === 'channel')[0];
  h0.stream.matched_as = h0.stream.also[0];
  // A channel whose own row has no category and whose other account files it under one.
  const h1 = hit.rows.filter((r) => r.kind === 'channel')[1];
  Object.assign(h1, { category: '', stream: { carried: true, matched_as: null, also: [],
    categories: ['Solo'], carriers: [
      { id: h1.id, name: h1.name, category: '', hidden: false, missing: false,
        account: { id: 1, name: 'Alpha', color: '#bc8cff' } },
      { id: 999997, name: h1.name, category: 'Solo', hidden: false, missing: false,
        account: { id: 2, name: 'Beta', color: '#58a6ff' } }] } });
  const m = boot({ rows: hit });
  await m.settle();
  const catBox = m.$('#cols-list input[data-col="category"]');
  if (catBox && !catBox.checked) { m.click(catBox); await m.settle(); }
  const hitRow = m.$(`#ch-list .arow[data-id="${h0.id}"]`);
  obs.category_chips = hitRow ? Array.from(hitRow.querySelectorAll('.acell .badge.b-neutral'))
    .map((el) => el.textContent.trim()) : null;
  const plainRow = m.$(`#ch-list .arow[data-id="${r1.id}"]`);
  obs.plain_row_category_chips = plainRow ? plainRow.querySelectorAll('.acell .badge.b-neutral').length : -1;
  obs.other_accounts_only_category = plainRow
    ? Array.from(plainRow.querySelectorAll('.acell')).some((el) => el.textContent.trim() === 'Solo') : null;
  obs.matched_as_marks = hitRow ? Array.from(hitRow.querySelectorAll('.a-namecell .cs-mark:not(.cs-mark-more)'))
    .map((el) => el.getAttribute('aria-label')) : null;
  const hitLine = hitRow ? hitRow.querySelector('.a-namecell.has-also > .cs-also') : null;
  obs.matched_as_line = hitLine ? hitLine.textContent.trim() : '';
  obs.matched_as_tip = hitLine ? hitLine.getAttribute('data-tip') : '';
  obs.restyle_extra_errors = m.errors;
  const logo = a ? a.querySelector('.a-logo .logo-tile img') : null;
  obs.logo_src = logo ? logo.getAttribute('src') : '';
  const none = b ? b.querySelector('.a-logo .logo-tile.none') : null;
  obs.no_logo_initials = none ? none.textContent.trim() : '';

  // The filters: hidden in the page until the well's button opens the side panel.
  const rail = c.$('#rail');
  obs.rail_hidden_at_load = rail.hidden;
  obs.rail_home_at_load = rail.parentNode.className;
  obs.rail_built_while_closed = c.$$('#rail .fac').length;
  const btn = c.$('#filters-btn');
  obs.filters_btn = !!btn;
  if (btn) {
    c.click(btn);
    obs.rail_in_panel = !!c.$('#side-panel .side-panel-body > #rail');
    obs.panel_title = (c.$('#side-panel h2') || {}).textContent || '';
    obs.rail_shown_in_panel = !c.$('#rail').hidden;
    obs.btn_expanded = (c.$('#filters-btn') || {}).getAttribute
      ? c.$('#filters-btn').getAttribute('aria-expanded') : '';
    const inc = c.$('#side-panel .tri button[data-dir="inc"]');
    obs.inc_key = inc ? inc.dataset.key : '';
    if (inc) { c.click(inc); await c.settle(); }
    obs.params_after_pick = Object.keys(c.params()).filter((k) => k.startsWith('f.'));
    obs.rail_still_in_panel_after_pick = !!c.$('#side-panel .side-panel-body > #rail');
    c.click(c.$('#side-panel .modal-close'));
    obs.rail_home_after_close = c.$('#rail').parentNode.className;
    obs.rail_hidden_after_close = c.$('#rail').hidden;
    obs.panel_hidden_after_close = c.$('#side-panel').hidden;
  }

  // Sort: the order in words, its keys the sortable headings', and a pick re-sorts.
  obs.sort_btn_text = (c.$('#sort-btn') || {}).textContent || '';
  obs.sort_keys = c.$$('#sort-menu [data-sort-key]').map((el) => el.dataset.sortKey);
  obs.sortable_heads = c.$$('#ahead [data-sort]').map((el) => el.dataset.sort);
  const pick = c.$('#sort-menu [data-sort-key="health"]');
  if (pick) { c.click(pick); await c.settle(); }
  obs.sort_after_menu = c.params().sort || [];
  obs.sort_btn_after_menu = (c.$('#sort-btn') || {}).textContent || '';
  const pick2 = c.$('#sort-menu [data-sort-key="health"]');
  if (pick2) { c.click(pick2); await c.settle(); }
  obs.sort_after_repick = c.params().sort || [];
  const head = c.$('#ahead [data-sort="account"]');
  if (head) { c.click(head); await c.settle(); }
  obs.sort_after_heading = c.params().sort || [];
  obs.sort_btn_after_heading = (c.$('#sort-btn') || {}).textContent || '';
  obs.errors = c.errors;

  // A phone: the same button opens the Filters sheet, and there is no panel.
  const p = boot({ width: 375 });
  await p.settle();
  const pbtn = p.$('#filters-btn');
  if (pbtn) p.click(pbtn);
  obs.phone_sheet = !!p.$('.cs-sheet');
  obs.phone_panel = !!p.$('#side-panel:not([hidden])');
  obs.errors = obs.errors.concat(p.errors);
  return obs;
}

/* ── 3a2. Marks on a phone card, and the grain pills' words (dev/changelog/2004) ──
   A card draws the same marks as a desktop row, every one of them on its own line; the
   airing card keeps its recording state as a word. A grain pill's "Search " is a span a
   portrait phone's CSS drops. */
async function phoneMarksScenario() {
  const obs = {};
  const base = JSON.parse(JSON.stringify(ROWS));
  const r0 = base.rows.filter((r) => r.kind === 'channel')[0];
  Object.assign(r0, {
    in_guide: true, notes: 'Backup feed for the late game',
    lifecycle: 'new', lifecycle_date: '2026-12-10', hidden: false, hidden_deferred: true,
    not_normalized: false, why: null, guide_via: [{ id: 41, name: 'Fox' }],
    stream: { carried: true, matched_as: null, categories: ['Sports', 'Sky'],
              also: [{ name: 'Other name', account: { id: 2, name: 'Beta', color: '#58a6ff' } }],
              carriers: [
                { id: r0.id, name: r0.name, category: 'Sports', hidden: false, missing: false,
                  account: { id: 1, name: 'Alpha', color: '#bc8cff' } },
                { id: 999999, name: 'Other name', category: 'Sky', hidden: false, missing: true,
                  account: { id: 2, name: 'Beta', color: '#58a6ff' } }] },
  });
  const c = boot({ rows: base, width: 375 });
  await c.settle();
  const card = c.$(`#ch-list .ccard[data-id="${r0.id}"]`);
  obs.card_marks = card ? Array.from(card.querySelectorAll('.cc-badges .cs-mark'))
    .map((m) => m.getAttribute('aria-label')) : null;
  obs.card_word_chips = card ? card.querySelectorAll('.cc-badges .badge').length : -1;
  obs.pill_verbs = c.$$('#grainslot-panel .grainpill .gp-verb').map((el) => el.textContent);
  obs.pill_words = c.$$('#grainslot-panel .grainpill').map((b) => b.textContent.trim());
  obs.errors = c.errors;

  const air = JSON.parse(JSON.stringify(ROWS_AIRINGS));
  const a0 = air.rows[0];
  Object.assign(a0, {
    record_state: 'scheduled',
    group: { id: 7, name: 'NFL feeds', member_count: 3, recording_member_count: 3,
             format_label: '1080p', in_guide: false, logo_url: '', initials: 'NF' },
  });
  // A plain showing whose channel has four facts: its Channel row shows all four too.
  const a1 = air.rows.find((r, i) => i > 0 && !r.group);
  if (a1) {
    Object.assign(a1.channel, {
      in_guide: true, guide_via: [{ id: 41, name: 'Fox' }], lifecycle: 'new', lifecycle_date: '2026-12-10',
      stream: { carriers: [], also: [{ name: 'Other copy', account: { name: 'Beta' } }],
                categories: [], carried: true, matched_as: null },
    });
  }
  const a = boot({ url: 'http://localhost:5000/channels?grain=airings', airings: air, width: 375 });
  await a.settle();
  const acard = a.$(`#ch-list .acard[data-air="${a0.id}"]`);
  obs.acard_marks = acard ? Array.from(acard.querySelectorAll('.cc-badges .cs-mark'))
    .map((m) => m.getAttribute('aria-label')) : null;
  obs.acard_words = acard ? Array.from(acard.querySelectorAll('.cc-badges .badge'))
    .map((b) => b.textContent.trim()) : null;
  const a1card = a1 ? a.$(`#ch-list .acard[data-air="${a1.id}"]`) : null;
  obs.chan_row_marks = a1card ? Array.from(a1card.querySelectorAll('.cc-rows .cs-mark'))
    .map((m) => m.getAttribute('aria-label')) : null;
  obs.errors = obs.errors.concat(a.errors);
  return obs;
}

/* ── 3a3. What a search marks, and the other name it matched (dev/changelog/2470) ──
   The typed text is marked only in the fields being searched, and a row found under another
   of its names says that name on a line of its own with the text marked there. */
async function searchedMarksScenario() {
  const obs = { errors: [] };
  const marksIn = (el) => (el ? Array.from(el.querySelectorAll('mark')).map((m) => m.textContent) : null);
  const base = JSON.parse(JSON.stringify(ROWS));
  const r0 = base.rows.filter((r) => r.kind === 'channel')[0];
  const other = { name: 'NBC <Philadelphia>', account: null, lineup: 'Curated' };
  Object.assign(r0, { name: 'ALABAMA', category: 'NBC Network', epg_channel_id: 'nbc.us', why: null,
    stream: { carried: true, matched_as: other, also: [other], categories: ['NBC Network', 'FOX Network'],
              lineup_categories: { 'NBC Network': 'Curated', 'FOX Network': 'Curated' }, carriers: [] } });
  const view = async (query, width) => {
    const c = boot({ rows: base, width, url: `http://localhost:5000/channels?${query}` });
    await c.settle();
    if (width > 960) {
      const box = c.$('#cols-list input[data-col="category"]');
      if (box && !box.checked) { c.click(box); await c.settle(); }
    } else {
      c.click(c.$('#cols-btn'));
      await c.wait(20);
      const field = c.$('.cs-sheet [data-cardfield="category"]');
      if (field && !field.checked) { field.checked = true; c.change(field); }
    }
    const el = c.$(`#ch-list ${width > 960 ? '.arow' : '.ccard'}[data-id="${r0.id}"]`);
    const line = el ? el.querySelector('.cs-also') : null;
    const cats = el ? Array.from(el.querySelectorAll('.badge.b-neutral')).filter((b) => b.textContent.includes('Network')) : [];
    obs.errors = obs.errors.concat(c.errors);
    return { line: line ? line.textContent.trim() : '', line_marks: marksIn(line),
             cats: cats.length, cat_marks: cats.flatMap(marksIn),
             also_icons: el ? Array.from(el.querySelectorAll('.cs-mark'))
               .filter((m) => (m.getAttribute('aria-label') || '').startsWith('Also listed')).length : -1 };
  };
  obs.desktop = await view('q=nbc', 1280);
  obs.phone = await view('q=nbc', 375);
  obs.with_category = await view('q=nbc&in=name&in=cat', 1280);
  obs.category_only = await view('q=nbc&in=cat', 1280);

  // A showing: the line is in the Channel row, and the badge line keeps the mark only on a
  // card without that row.
  const air = JSON.parse(JSON.stringify(ROWS_AIRINGS));
  const a1 = air.rows.find((r) => !r.group);
  a1.title = 'NBC Nightly News';
  Object.assign(a1.channel, { name: 'ALABAMA', stream: r0.stream });
  const showing = async (query, width) => {
    const c = boot({ airings: air, width, url: `http://localhost:5000/channels?grain=airings&${query}` });
    await c.settle();
    const el = c.$(`#ch-list ${width > 960 ? '.arow' : '.acard'}[data-air="${a1.id}"]`);
    obs.errors = obs.errors.concat(c.errors);
    return { lines: el ? Array.from(el.querySelectorAll('.cs-also')).map((l) => l.textContent.trim()) : null,
             title_marks: marksIn(el && el.querySelector(width > 960 ? '.a-ptitle' : '.ac-title')),
             badge_icons: el ? Array.from(el.querySelectorAll('.cc-badges .cs-mark'))
               .filter((m) => (m.getAttribute('aria-label') || '').startsWith('Also listed')).length : -1 };
  };
  obs.air_desktop = await showing('q=nbc', 1280);
  obs.air_phone = await showing('q=nbc', 375);
  obs.air_name_only = await showing('q=nbc&in=name', 1280);
  return obs;
}

/* ── 3b. The pinned name column's frozen width ───────────────────────────
   The header and every row are separate grid containers, so this column is measured
   once and written into #col-css as ONE px value they all share. What it measures is
   the CELL's content extent - not the track the cell currently sits in, which reports
   the column's own min-width and so can never notice that the content outgrew it
   (BUGS.md 2026-08-20 09:12). */
async function nameColScenario() {
  const obs = {};
  const thirdTrack = (c) => {
    const css = (c.$('#col-css') || {}).textContent || '';
    const m = /grid-template-columns:\s*\S+\s+\S+\s+(\S+)/.exec(css);
    return m ? m[1] : '';
  };
  // Nothing to measure: production behavior under a layout-less DOM, and the state
  // every other scenario in this file runs in.
  const unmeasured = boot({ rows: ROWS_DUP });
  await unmeasured.settle();
  obs.track_unmeasured = thirdTrack(unmeasured);
  // A cell wider than the column's min-width: the column has to follow the content.
  const measured = boot({ rows: ROWS_DUP, pinnedWidth: 310 });
  await measured.settle();
  obs.track_measured = thirdTrack(measured);
  // Past the cap, which exists so this column cannot push the table into a horizontal
  // scroll (dev/changelog/414). The cap wins; the cell is clipped instead.
  const huge = boot({ rows: ROWS_DUP, pinnedWidth: 900 });
  await huge.settle();
  obs.track_clamped = thirdTrack(huge);
  obs.errors = unmeasured.errors.concat(measured.errors, huge.errors);
  return obs;
}

/* ── 3b. Columns tucked away for room (dev/changelog/1346) ─────────────────── */
async function tuckedScenario() {
  const obs = {};
  const headLabels = (p) => p.$$('#ahead > div').map((d) => d.textContent.trim());
  const cellsPerRow = (p) => p.$$('#ch-list .arow').map((r) => r.children.length);
  const colsBtn = (p) => ({
    text: p.$('#cols-btn').textContent.replace(/\s+/g, ' ').trim(),
    tip: p.$('#cols-btn').getAttribute('data-tip') || '',
  });
  const picker = (p) => p.$$('#cols-list .col-item').map((el) => ({
    col: el.dataset.col, checked: el.querySelector('input').checked,
    tucked: !!el.querySelector('.col-tucked'),
  }));

  // Room for everything: nothing is tucked and the button says only "Columns".
  const wide = boot({ listRoom: 1400 });
  await wide.settle();
  obs.wide_head = headLabels(wide);
  obs.wide_btn = colsBtn(wide);
  obs.wide_cells = cellsPerRow(wide);

  // The airing grain in the room the facet rail leaves at 1440px: the floors of its five
  // default columns, the lead tracks, the pinned column and the Record track come to about
  // 1,000px, so the rightmost columns go until they fit, and the Record button stays.
  const narrow = boot({ url: 'http://localhost:5000/channels?grain=airings', listRoom: 870 });
  await narrow.settle();
  obs.narrow_head = headLabels(narrow);
  obs.narrow_btn = colsBtn(narrow);
  obs.narrow_cells = cellsPerRow(narrow);
  obs.narrow_picker = picker(narrow);
  obs.narrow_record_buttons = narrow.$$('#ch-list .arow .a-act button').length;
  obs.narrow_rows = narrow.$$('#ch-list .arow').length;
  obs.narrow_track = narrow.$('#col-css').textContent;

  // Less room still, sorted by Channel: Groups, Description and then Health go, and the
  // Channel column the list is sorted by stays although it is the next to the right.
  const sorted = boot({ url: 'http://localhost:5000/channels?grain=airings&sort=channel', listRoom: 700 });
  await sorted.settle();
  obs.sorted_head = headLabels(sorted);
  obs.sorted_btn = colsBtn(sorted);

  // The least room a desktop gives: 961px wide with the facet rail open leaves about 400px.
  // Every column goes, the sort column (When, the default) last of all, and the button says
  // the list is still sorted by it.
  const floor = boot({ url: 'http://localhost:5000/channels?grain=airings', listRoom: 400 });
  await floor.settle();
  obs.floor_head = headLabels(floor);
  obs.floor_btn = colsBtn(floor);
  obs.floor_record_buttons = floor.$$('#ch-list .arow .a-act button').length;

  // A phone has cards, not columns: nothing is tucked there however narrow.
  const phone = boot({ url: 'http://localhost:5000/channels?grain=airings', width: 375, listRoom: 340 });
  await phone.settle();
  obs.phone_btn = colsBtn(phone);
  obs.phone_cards = phone.$$('#ch-list .ccard, #ch-list .acard').length;

  obs.errors = wide.errors.concat(narrow.errors, sorted.errors, floor.errors, phone.errors);
  return obs;
}

/* ── 4. Saved searches, and the action context ──────────────────────────── */
async function savedScenario() {
  const saved = [
    { name: 'Needs a check',
      params: 'in=name&in=epg-title&f.health=poor&f.health=untested&sort=category',
      is_default: false },
    // The case the "a saved search carries the standing options" rule exists for: you
    // cannot clean up hidden duplicates while a standing option is hiding them. `showhidden`
    // is therefore PRESENT - since the inversion (dev/changelog/778) the key means show, and
    // a bare `standing=` would hide the very rows this search exists to clean up.
    // per_page=1 is in it so the pager has a Next to click: the pager renders only when
    // there are more matches than one page holds, and this corpus is seven rows.
    { name: 'Duplicate cleanup',
      params: 'in=name&f.other=dupurl&standing=showhidden'
              + '&standing=shownoepg&standing=showuntested&sort=category&per_page=1',
      is_default: true },
  ];
  const c = boot({ rows: ROWS_PAGED, saved });
  await c.settle();
  const obs = {};

  c.click(c.$('#sf-btn'));
  await c.wait(30);
  obs.listed_names = c.$$('#sf-pop-body .prow .pv').map((el) => el.textContent.replace(/\s+/g, ' ').trim());
  obs.default_badges = c.$$('#sf-pop-body .prow .badge').length;
  obs.default_button_labels = c.$$('#sf-pop-body [data-default]').map((b) => b.textContent.trim());

  c.click(c.$('#sf-pop-body [data-load="1"]'));
  await c.settle();
  obs.loaded_filters = c.params()['f.other'] || [];
  obs.loaded_standing = c.params().standing || [];
  obs.panel_open_after_load = c.$('#sf-pop').classList.contains('open');
  obs.current_name_after_load = c.$('#sf-current').textContent.trim();
  obs.dirty_after_load = c.$('#sf-dirty').style.display;

  c.type(c.bar(), 'espn');
  await c.settle();
  obs.dirty_after_editing = c.$('#sf-dirty').style.display;
  obs.name_after_editing = c.$('#sf-current').textContent.trim();
  c.type(c.bar(), '');
  await c.settle();
  obs.dirty_after_undoing_the_edit = c.$('#sf-dirty').style.display;

  const next = c.$$('#pager [data-pg]').find((b) => b.dataset.pg === 'next');
  obs.pager_has_next = !!(next && !next.disabled);
  if (next && !next.disabled) {
    c.click(next);
    await c.settle();
    obs.dirty_after_paging = c.$('#sf-dirty').style.display;
    obs.page_after_paging = c.params().page || [];
  }

  c.click(c.$('#sf-btn'));
  await c.wait(30);
  obs.name_box_prefill = c.$('#sf-newname').value;
  c.type(c.$('#sf-newname'), 'My new search');
  let n = c.posts().length;
  c.click(c.$('#sf-pop-body [data-save]'));
  await c.wait(60);
  const savePost = c.posts().slice(n)[0] || {};
  obs.save_post_url = savePost.url || '';
  obs.saved_names = (savePost.body ? savePost.body.value : []).map((s) => s.name);
  const savedParams = new c.window.URLSearchParams(
    ((savePost.body ? savePost.body.value : []).slice(-1)[0] || {}).params || '');
  obs.saved_record_standing = savedParams.getAll('standing');
  obs.saved_record_filters = savedParams.getAll('f.other');
  obs.saved_record_has_facets = savedParams.has('facets');
  obs.saved_record_has_page = savedParams.has('page');
  obs.panel_open_after_save = c.$('#sf-pop').classList.contains('open');
  obs.current_name_after_save = c.$('#sf-current').textContent.trim();

  n = c.posts().length;
  c.click(c.$('#sf-pop-body [data-default="2"]'));
  await c.wait(30);
  obs.defaults_after_set = ((c.posts().slice(n)[0] || {}).body.value || []).map((s) => !!s.is_default);
  n = c.posts().length;
  c.click(c.$('#sf-pop-body [data-default="2"]'));
  await c.wait(30);
  obs.defaults_after_clear = ((c.posts().slice(n)[0] || {}).body.value || []).map((s) => !!s.is_default);

  n = c.posts().length;
  c.click(c.$('#sf-pop-body [data-del="0"]'));
  await c.wait(30);
  obs.names_after_delete = ((c.posts().slice(n)[0] || {}).body.value || []).map((s) => s.name);
  obs.panel_open_after_delete = c.$('#sf-pop').classList.contains('open');

  c.click(c.$('#cs-clear'));
  await c.settle();
  obs.current_name_after_clear_all = c.$('#sf-current').textContent.trim();
  obs.dirty_after_clear_all = c.$('#sf-dirty').style.display;
  obs.errors = c.errors;
  return obs;
}

/* ── Rows per page (dev/changelog/1043) ─────────────────────────────────
   The Settings default reaches the page through the catalog's `opening_page_size`, never
   through the engine's own meaning of a missing `per_page`; a URL that names a size wins;
   the dropdown changes this search only and starts it again from page 1. */
async function pageSizeScenario() {
  const obs = {};
  const at250 = Object.assign({}, CATALOG, { opening_page_size: 250 });
  const sizeOf = (c) => (c.params().per_page || [])[0];
  const menu = (c) => c.$('#pager #pg-size');

  let c = boot();
  await c.settle();
  obs.stock_request_size = sizeOf(c);
  obs.errors = c.errors.slice();

  c = boot({ catalog: at250 });
  await c.settle();
  obs.configured_request_size = sizeOf(c);
  obs.errors.push(...c.errors);

  c = boot({ catalog: at250, url: 'http://localhost:5000/channels?per_page=1', rows: ROWS_PAGED });
  await c.settle();
  obs.url_request_size = sizeOf(c);
  obs.url_menu_value = menu(c) ? menu(c).value : null;
  obs.url_menu_options = menu(c) ? Array.from(menu(c).options).map((o) => o.value) : [];
  const next = c.$$('#pager [data-pg]').find((b) => b.dataset.pg === 'next');
  if (next) { c.click(next); await c.settle(); }
  obs.page_before_change = (c.params().page || [])[0];
  const n = c.posts().length;
  if (menu(c)) {
    menu(c).value = '250';
    c.change(menu(c));
    await c.settle();
  }
  obs.changed_request_size = sizeOf(c);
  obs.page_after_change = (c.params().page || [])[0];
  obs.posts_on_change = c.posts().length - n;
  obs.errors.push(...c.errors);

  // 180 matches at 250 a page: no page turns, but 100 would page, so the menu stays.
  const fits = Object.assign({}, ROWS, { total: 180, pages: 1 });
  c = boot({ rows: fits, url: 'http://localhost:5000/channels?per_page=250' });
  await c.settle();
  obs.fits_has_turns = c.$$('#pager [data-pg]').length > 0;
  obs.fits_has_menu = !!menu(c);
  obs.errors.push(...c.errors);

  // Everything fits in the smallest size: nothing to page and nothing to choose.
  c = boot();
  await c.settle();
  obs.small_pager_html = c.$('#pager').innerHTML.trim();
  obs.errors.push(...c.errors);
  return obs;
}

/* ── 5. The action context: an errand, never a filter ───────────────────── */
async function contextScenario() {
  const group = (CATALOG.groups || [])[0] || { id: 1, name: 'Group' };
  const c = boot({ url: `http://localhost:5000/channels?add_to_group=${group.id}` });
  await c.settle();
  const obs = {
    group_name_from_catalog: group.name,
    group_id_from_catalog: String(group.id),
    context_shown: c.$('#sel-ctx').style.display !== 'none',
    context_label: c.$('#sel-ctx-lbl').textContent.trim(),
    bar_shown_at_zero_selected: c.$('#sel-bar').classList.contains('show'),
    // The context is not a filter: it never becomes a chip and never narrows the search.
    well_html: c.$('#wellbody').innerHTML,
    add_to_group_in_search_request: (c.params().add_to_group || []),
    search_params: Object.keys(c.params()),
  };
  c.click(c.$('#sel-ctx-x'));
  await c.settle();
  obs.context_after_dismiss = c.$('#sel-ctx').style.display !== 'none';
  obs.address_bar_after_dismiss = c.window.location.search;
  obs.errors = c.errors;
  return obs;
}

/* ── 5a. The rule errand (dev/changelog/1189) ───────────────────────────────────
   The third action context. `rule=new` is the Rules page's + New rule: a bar saying what to
   do, and the results bar's Create rule as the primary button. `rule=<id>` is a rule's Edit
   search: the bar names the rule, offers Save to rule, and nothing on the page offers to
   create a second rule. Both are the SERVER's resolution - a URL naming a rule the server
   did not resolve is dropped. Navigation at the end of an errand is not implemented in
   jsdom, so it is observed as the error jsdom raises plus the toast left for the next page. */
async function ruleErrandScenario() {
  const AIR = 'http://localhost:5000/channels?grain=airings';
  const view = (c) => ({
    bar_shown: c.$('#rule-bar').style.display !== 'none',
    label: c.$('#rule-lbl').textContent.replace(/\s+/g, ' ').trim(),
    save_shown: c.$('#rule-save').style.display !== 'none',
    mkrule_shown: c.$('#sel-mkrule').style.display !== 'none',
    mkrule_primary: c.$('#sel-mkrule').classList.contains('btn-primary'),
    rule_in_request: (c.params().rule || []),
    address_bar: c.window.location.search,
    dismiss_tip: c.$('#rule-x').dataset.tip || '',
  });
  // The Saved searches panel, opened the way a person opens it.
  const savedMenuOffersCreate = (c) => {
    c.click(c.$('#sf-btn'));
    return /data-mkrule/.test(c.$('#sf-pop-body').innerHTML);
  };
  const obs = {};

  let c = boot({ url: AIR });
  await c.settle();
  obs.plain = Object.assign(view(c), { errors: c.errors });
  obs.plain.saved_menu_offers_create = savedMenuOffersCreate(c);

  c = boot({ url: 'http://localhost:5000/channels' });
  await c.settle();
  obs.channel_grain = Object.assign(view(c), { errors: c.errors });

  c = boot({ url: `${AIR}&rule=new`, ruleCtx: { mode: 'new', value: 'new' } });
  await c.settle();
  obs.new_mode = Object.assign(view(c), { errors: c.errors.slice() });
  c.click(c.$('#sel-mkrule'));
  // The rule dialog, not the record modal the page already carries hidden.
  const modal = c.$$('.modal').find((m) => m.querySelector('#ar-name')) || null;
  obs.new_mode.dialog_title = modal ? modal.querySelector('.modal-head h2').textContent : null;
  if (modal) {
    modal.querySelector('#ar-name').value = 'Cup';
    c.click(modal.querySelector('.modal-foot .btn-primary'));
    await c.wait(20);
  }
  const created = c.sent.filter((x) => x.method === 'POST' && x.url.includes('/api/auto-rules')).pop();
  obs.new_mode.created_search = created ? created.body.search : null;
  obs.new_mode.navigated = c.errors.some((e) => /navigation/i.test(e));
  obs.new_mode.pending_toast = JSON.parse(c.window.sessionStorage.getItem('app-pending-toast') || 'null');

  const EDIT = { mode: 'edit', value: '7', id: 7, name: 'Cup Series', url: '/rules/7' };
  c = boot({ url: `${AIR}&q=Cup&rule=7`, ruleCtx: EDIT });
  await c.settle();
  obs.edit_mode = Object.assign(view(c), { errors: c.errors.slice() });
  obs.edit_mode.saved_menu_offers_create = savedMenuOffersCreate(c);
  c.click(c.$('#rule-save'));
  await c.wait(20);
  const put = c.sent.filter((x) => x.method === 'PUT').pop();
  obs.edit_mode.put = put ? { url: put.url, body: put.body } : null;
  obs.edit_mode.navigated = c.errors.some((e) => /navigation/i.test(e));
  obs.edit_mode.pending_toast = JSON.parse(c.window.sessionStorage.getItem('app-pending-toast') || 'null');

  /* A new search that leaves scheduled recordings behind: the save's 409 names them, the
     page asks, and the answer goes back with the ids it showed (dev/changelog/1203). */
  const UNMATCHED = { error: 'The new search no longer matches 2 recordings this rule has scheduled.',
                      unmatched: [{ id: 41, name: 'Cup Race - Alpha', when: 'Sun Oct 18, 3:00 PM' },
                                  { id: 42, name: 'Cup Race - Bravo', when: 'Sun Oct 25, 3:00 PM' }],
                      determined: true, reason: null };
  c = boot({ url: `${AIR}&q=Cup&rule=7`, ruleCtx: EDIT, ruleAnswers: [
    { status: 409, payload: UNMATCHED },
    { status: 200, payload: { success: true, cancelled: 2, kept: 0,
                              evaluation: { queued: false, rule_id: 7, scheduled: 1, skipped: {},
                                            already_scheduled: 0, retracked: 0, error: null,
                                            problems: null, abandoned: false,
                                            guide_reach: '2026-10-16T23:00:00' } } },
  ] });
  await c.settle();
  c.click(c.$('#rule-save'));
  await c.wait(20);
  const asked = c.$$('.modal').find((m) => m.querySelector('input[name="ru-fate"]')) || null;
  obs.unmatched = {
    asked: !!asked,
    title: asked ? asked.querySelector('.modal-head h2').textContent : null,
    listed: asked ? Array.from(asked.querySelectorAll('.statlist .sk')).map((e) => e.textContent) : [],
    navigated_before_answer: c.errors.some((e) => /navigation/i.test(e)),
    puts_before_answer: c.sent.filter((x) => x.method === 'PUT').length,
  };
  if (asked) {
    c.click(asked.querySelector('.modal-foot .btn-primary'));
    await c.wait(20);
  }
  const answered = c.sent.filter((x) => x.method === 'PUT').pop();
  obs.unmatched.answer = answered ? answered.body.unmatched || null : null;
  obs.unmatched.navigated = c.errors.some((e) => /navigation/i.test(e));
  obs.unmatched.pending_toast = JSON.parse(c.window.sessionStorage.getItem('app-pending-toast') || 'null');

  c = boot({ url: `${AIR}&rule=7`, ruleCtx: EDIT });
  await c.settle();
  c.click(c.$('#rule-x'));
  await c.settle();
  obs.dismissed = Object.assign(view(c), { toasts: c.toasts, errors: c.errors });

  c = boot({ url: `${AIR}&rule=7`, ruleCtx: null });
  await c.settle();
  obs.stale = Object.assign(view(c), { errors: c.errors });
  return obs;
}

/* ── 5b. The one bulk guide action, and the three answers a selection can give ──
   `in_guide` is per-channel, so a selection can hold both answers at once. The action is
   one button that becomes Add or Remove. On a mixed selection it adds the channels that are
   not in the guide, behind a dialog that says how many it leaves alone (dev/changelog/2176;
   it disabled itself there before, dev/changelog/792). Nothing about that is reachable from
   Python: the label, the disabled flag and the dialog are all written by the page over a Map
   that lives only in the page. */
async function guideActionScenario() {
  const c = boot();
  await c.settle();
  const obs = {};
  /* CHANNEL rows only. A group row carries `in_guide` too and its id is a GROUP id, so
     including them puts group ids into a set that is then asked about channel ids - and
     the two id spaces overlap, so the scenario would pick a channel that is not in the
     guide and assert against the wrong half of the fixture. */
  const inGuide = new Set(
    ROWS.rows.filter((r) => r.kind !== 'group' && r.in_guide).map((r) => r.id));
  const boxes = () => c.$$('#ch-list input[type=checkbox]')
    .filter((b) => b.dataset.id !== undefined);
  const boxFor = (pred) => boxes().find((b) => pred(inGuide.has(Number(b.dataset.id))));
  const tick = async (box, on) => { box.checked = on; c.change(box); await c.wait(20); };
  const read = () => ({
    label: c.$('#sel-add').textContent.trim(),
    disabled: !!c.$('#sel-add').disabled,
    note_element: !!c.$('#sel-guide-note'),
    bar_note: c.$('#sel-note').textContent.trim(),
    // Which of the bar's own buttons are drawn as the lead (dev/changelog/1290).
    primaries: c.$$('#sel-bar > button.btn-primary').map((b) => b.id),
  });
  obs.bar_button_order = c.$$('#sel-bar > button').map((b) => b.id);

  const outBox = boxFor((v) => !v);
  const inBox = boxFor((v) => v);
  obs.fixture_has_both = !!outBox && !!inBox;
  if (!obs.fixture_has_both) { obs.errors = c.errors; return obs; }

  obs.nothing_selected = read();
  await tick(outBox, true);
  obs.only_not_in_guide = read();
  await tick(inBox, true);
  obs.mixed = read();
  await tick(outBox, false);
  obs.only_in_guide = read();

  // The action itself, from the all-in-guide state: ONE request for the whole selection.
  const n = c.posts().length;
  c.click(c.$('#sel-add'));
  await c.wait(60);
  const post = c.posts().slice(n)[0] || {};
  obs.remove_post_url = post.url || '';
  obs.remove_post_body = post.body || null;
  obs.remove_post_count = c.posts().slice(n).filter((p) => p.url.includes('/remove')).length;
  obs.toasts_after_remove = c.toasts.slice();
  // Kept, not cleared - undoing an accidental bulk remove has to be one click.
  obs.selection_survives_remove = c.$('#sel-bar').classList.contains('show');
  // The rows were redrawn by the remove, so the out-of-guide box is found again and ticked to
  // make the selection mixed once more. The action on it asks first and names what it leaves alone; Cancel adds
  // nothing, Add posts only the channel that is not in the guide.
  await tick(boxFor((v) => !v), true);
  const dialog = () => c.$$('.modal').find((m) => (m.querySelector('.modal-head h2') || {}).textContent === 'Add to your guide') || null;
  const addPosts = () => c.posts().filter((p) => /\/add(\?|$)/.test(p.url));
  const before = addPosts().length;
  c.click(c.$('#sel-add'));
  await c.wait(30);
  const asked = dialog();
  obs.mixed_dialog = {
    shown: !!asked,
    text: asked ? asked.querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim() : '',
    confirm: asked ? asked.querySelector('.modal-foot .btn-primary').textContent.trim() : '',
    posts_before_answer: addPosts().length - before,
  };
  if (asked) { c.click(asked.querySelector('.modal-foot .btn:not(.btn-primary)')); await c.wait(30); }
  obs.mixed_after_cancel = addPosts().length - before;
  c.click(c.$('#sel-add'));
  await c.wait(30);
  const again = dialog();
  if (again) { c.click(again.querySelector('.modal-foot .btn-primary')); await c.wait(60); }
  obs.mixed_after_add = addPosts().length - before;

  /* NO ROW CARRIES A GUIDE CONTROL at this width any more (dev/changelog/860) - not a
     channel row, and not a group row either. The checkbox plus this bar is the one path,
     which is what the two counts below stand for. */
  await c.settle();
  obs.row_guide_controls = c.$$('#ch-list [data-act="add-guide"], #ch-list [data-act="in-guide"]').length;
  obs.group_guide_controls = c.$$(
    '#ch-list [data-act="group-add-guide"], #ch-list [data-act="group-in-guide"]').length;
  obs.group_rows_on_screen = c.$$('#ch-list .arow.is-group').length;
  obs.errors = c.errors;
  return obs;
}

/* ── Search's two channel collection dialogs: Make (the whole search) and Add to (the ticked
   channels), each with "Also put it on the IPTV output" (dev/changelog/2262). What each
   posts with the box ticked and not, and what it says afterwards. */
async function collectionDialogsScenario() {
  const c = boot();
  await c.settle();
  const obs = {};
  const dialog = (title) => c.$$('.modal').find((m) => (m.querySelector('.modal-head h2') || {}).textContent.startsWith(title)) || null;
  const collPosts = () => c.posts().filter((p) => p.url.endsWith('/api/channel-collections'));
  const pending = () => {
    const raw = c.window.sessionStorage.getItem('app-pending-toast');
    c.window.sessionStorage.removeItem('app-pending-toast');
    return raw ? JSON.parse(raw) : null;
  };
  const make = async (name, tick) => {
    const n = collPosts().length;
    c.click(c.$('#sel-mkcoll'));
    await c.wait(30);
    const m = dialog('Make a channel collection');
    if (!m) return { shown: false };
    const box = m.querySelector('[data-also-out]');
    const label = box ? box.closest('label').textContent.replace(/\s+/g, ' ').trim() : '';
    if (box) box.checked = tick;
    m.querySelector('#mkcoll-name').value = name;
    c.click([...m.querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === 'Make it'));
    await c.wait(60);
    const post = collPosts().slice(n);
    return { shown: true, label, posts: post.length, body: (post[0] || {}).body || null, said: pending() };
  };
  obs.make_empty_name = await (async () => {
    const n = collPosts().length;
    c.toasts.length = 0;
    c.click(c.$('#sel-mkcoll'));
    await c.wait(30);
    const m = dialog('Make a channel collection');
    m.querySelector('#mkcoll-name').value = '  ';
    c.click([...m.querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === 'Make it'));
    await c.wait(30);
    const seen = { posts: collPosts().length - n, toasts: c.toasts.slice() };
    c.click([...m.querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === 'Cancel'));
    await c.wait(30);
    return seen;
  })();
  obs.make_plain = await make('Racing', false);
  // A second boot: a save that worked holds the dialog's one-request mark until the page leaves.
  const c2 = boot();
  await c2.settle();
  obs.make_on_output = await (async () => {
    c2.click(c2.$('#sel-mkcoll'));
    await c2.wait(30);
    const m = c2.$$('.modal').find((x) => (x.querySelector('.modal-head h2') || {}).textContent === 'Make a channel collection');
    m.querySelector('[data-also-out]').checked = true;
    m.querySelector('#mkcoll-name').value = 'Racing';
    c2.click([...m.querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === 'Make it'));
    await c2.wait(60);
    const post = c2.posts().filter((p) => p.url.endsWith('/api/channel-collections'));
    const raw = c2.window.sessionStorage.getItem('app-pending-toast');
    return { posts: post.length, body: (post[0] || {}).body || null, said: raw ? JSON.parse(raw) : null };
  })();

  // Add to a channel collection: one ticked channel, a new collection, the box ticked.
  const c3 = boot();
  await c3.settle();
  const box = c3.$$('#ch-list input[type=checkbox]').find((b) => b.dataset.id !== undefined);
  box.checked = true;
  c3.change(box);
  await c3.wait(20);
  c3.toasts.length = 0;
  c3.click(c3.$('#sel-coll'));
  await c3.wait(40);
  const add = c3.$$('.modal').find((x) => ((x.querySelector('.modal-head h2') || {}).textContent || '').includes('to a channel collection'));
  obs.add = { shown: !!add };
  if (add) {
    obs.add.title = add.querySelector('.modal-head h2').textContent.trim();
    obs.add.offers = [...add.querySelectorAll('#addcoll-pick option')].map((o) => o.textContent.trim());
    obs.add.label = add.querySelector('[data-also-out]').closest('label').textContent.replace(/\s+/g, ' ').trim();
    add.querySelector('[data-also-out]').checked = true;
    const name = add.querySelector('#addcoll-name');
    name.value = 'Picked';
    name.dispatchEvent(new c3.window.Event('input', { bubbles: true }));
    c3.click([...add.querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === 'Add'));
    await c3.wait(60);
    const post = c3.posts().filter((p) => p.url.endsWith('/api/channel-collections'));
    obs.add.posts = post.length;
    obs.add.body = (post[0] || {}).body || null;
    obs.add.ticked_id = Number(box.dataset.id);
    obs.add.toasts = c3.toasts.slice();
  }
  // A page that leaves for the new collection is a navigation jsdom does not implement.
  obs.errors = [...c.errors, ...c2.errors, ...c3.errors].filter((e) => !/navigation/i.test(e));
  return obs;
}

/* ── Search's + Category: the ticked channels, put in a new category of the owner's own or one
   there already. What each posts and says. */
async function categoryDialogScenario() {
  c7Off = 0;
  const c = boot();
  await c.settle();
  const obs = { zero: c.$('#sel-cat').textContent };
  const box = c.$$('#ch-list input[type=checkbox]').find((b) => b.dataset.id !== undefined);
  box.checked = true;
  c.change(box);
  await c.wait(20);
  obs.label = c.$('#sel-cat').textContent;
  obs.ticked_id = Number(box.dataset.id);
  const run = async (fill) => {
    const n = c.posts().length;
    c.toasts.length = 0;
    c.click(c.$('#sel-cat'));
    await c.wait(40);
    const m = c.$$('.modal').find((x) => ((x.querySelector('.modal-head h2') || {}).textContent || '').endsWith('to a category'));
    const seen = { title: m.querySelector('.modal-head h2').textContent.trim(), text: m.querySelector('.modal-body').textContent.replace(/\s+/g, ' ').trim(),
      offers: [...m.querySelectorAll('#addcat-pick option')].map((o) => o.textContent.trim()) };
    fill(m);
    c.click([...m.querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === 'Add'));
    await c.wait(60);
    seen.posts = c.posts().slice(n).map((p) => ({ url: p.url, body: p.body }));
    seen.toasts = c.toasts.slice();
    if (m.isConnected) c.click([...m.querySelectorAll('.modal-foot .btn')].find((b) => b.textContent.trim() === 'Cancel'));
    await c.wait(30);
    return seen;
  };
  const typed = (m, v) => { const el = m.querySelector('#addcat-name'); el.value = v; el.dispatchEvent(new c.window.Event('input', { bubbles: true })); };
  const chosen = (m, v) => { const el = m.querySelector('#addcat-pick'); el.value = v; c.change(el); };
  obs.no_name = await run(() => {});
  obs.made = await run((m) => typed(m, ' Picks '));
  obs.added = await run((m) => chosen(m, '7'));
  obs.hidden = await run((m) => chosen(m, '3'));
  // The one already showing, picked: the list opens and no change is reported.
  obs.showing = await run((m) => c.click(m.querySelector('#addcat-pick')));
  c7Off = 1;
  obs.was_off = await run((m) => chosen(m, '7'));
  c7Off = 0;
  obs.still_ticked = c.$('#sel-cat').textContent;
  obs.errors = c.errors;
  return obs;
}

/* ── 6. Phone width: cards, the chip row, and no rail ────────────────────
   The same page, the same state, the same requests - only the drawing changes.
   `width: 375` is what the matchMedia stub above answers from. */
async function mobileScenario() {
  const c = boot({ width: 375 });
  await c.settle();
  const obs = {
    // The rail is NOT BUILT down here, rather than built and hidden: on a phone the
    // rail and + Filter are the same thing, so a populated one would be a second,
    // invisible copy of every filter control.
    rail_html: c.$('#rail').innerHTML.trim(),
    table_rows: c.$$('#ch-list .arow').length,
    card_count: c.$$('#ch-list .ccard').length,
    chips: c.$$('#chiprow [data-mchip]').map((el) => el.dataset.mchip),
    sort_chip_text: (c.$('[data-mchip="sort"]') || {}).textContent || '',
    scope_chip_text: (c.$('[data-mchip="scope"]') || {}).textContent || '',
    cols_btn_label: c.$('#cols-btn').textContent.trim(),
    // The name is its own full-width line and is never truncated (DESIGN.md 9.4).
    first_card_name: (c.$('#ch-list .ccard .cc-name') || {}).textContent || '',
    // Two fixed tracks: a short label, then the value. The labels are what round 3
    // was picked to add - an unlabeled card is the thing that could not be deciphered.
    first_card_labels: c.$$('#ch-list .ccard').length
      ? Array.from(c.$$('#ch-list .ccard')[0].querySelectorAll('.cr-l')).map((el) => el.textContent.trim())
      : [],
    first_card_label_value_pairs: c.$$('#ch-list .ccard').length
      ? [c.$$('#ch-list .ccard')[0].querySelectorAll('.cr-l').length,
         c.$$('#ch-list .ccard')[0].querySelectorAll('.cr-v').length]
      : [],
    // Every card, both kinds: a channel card's kebab carries its channel actions and a
    // GROUP card's carries the group's (dev/changelog/811). What the assertion is about is
    // that no card is left with nowhere to put its single-row actions.
    every_card_has_a_kebab: c.$$('#ch-list .ccard').length
      === c.$$('#ch-list .ccard [data-rowkebab], #ch-list .ccard [data-groupkebab]').length,
    no_per_card_add_button: c.$$('#ch-list .ccard [data-act="add-guide"]').length,
  };

  // Selecting: short labels, and the body class that gives the fixed bar its room.
  const cb = c.$('#ch-list .ccard input[type=checkbox]');
  cb.checked = true;
  c.change(cb);
  obs.sel_bar_labels = ['#sel-add', '#sel-group', '#sel-hide'].map((s) => c.$(s).textContent.trim());
  obs.body_has_selbar_class = c.document.body.classList.contains('has-selbar');

  // The Fields sheet: visibility only, no re-query, and its own pref row.
  c.click(c.$('#cols-btn'));
  await c.wait(20);
  obs.fields_sheet_title = (c.$('.cs-sheet .modal-head h2') || {}).textContent || '';
  obs.fields_sheet_keys = c.$$('.cs-sheet [data-cardfield]').map((el) => el.dataset.cardfield);
  const before = c.sent.length;
  const health = c.$('.cs-sheet [data-cardfield="health"]');
  health.checked = false;
  c.change(health);
  await c.wait(20);
  obs.labels_after_hiding_health = c.$$('#ch-list .ccard')[0]
    ? Array.from(c.$$('#ch-list .ccard')[0].querySelectorAll('.cr-l')).map((el) => el.textContent.trim())
    : [];
  obs.requests_after_hiding_a_field = c.sent.slice(before)
    .map((s) => `${s.method} ${s.url.split('?')[0]}`);
  obs.errors = c.errors;
  return obs;
}

/* ── 7. Phone width: every sheet, driven ─────────────────────────────────- */
async function mobileSheetsScenario() {
  const c = boot({ rows: ROWS_DUP, width: 375 });
  await c.settle();
  const obs = {};
  const sheetBody = () => c.$('.cs-sheet .modal-body');
  const sheetTitle = () => ((c.$('.cs-sheet .modal-head h2') || {}).textContent || '').trim();

  /* The Filters sheet: the rail's two-level replacement, plus Fixed Exclusions as
     its footer rather than a card of its own. */
  c.click(c.$('#addf2'));
  await c.wait(20);
  obs.filters_title = sheetTitle();
  obs.filters_dims = c.$$('.cs-sheet [data-fdim]').map((el) => el.dataset.fdim);
  obs.filters_standing_at_top_level = c.$$('.cs-sheet [data-standing]').map((el) => el.dataset.standing);
  c.click(c.$('.cs-sheet [data-fdim="acct"]'));
  await c.wait(20);
  obs.after_drill_title = sheetTitle();
  obs.after_drill_has_back = !!c.$('.cs-sheet [data-fback]');
  obs.after_drill_value_rows = c.$$('.cs-sheet .prow[data-key]').length;
  obs.after_drill_tri_pairs = c.$$('.cs-sheet .tri button[data-dir]').length;
  // Excluding from the sheet's three-state, which is what the one-tap suggestion
  // row down here deliberately cannot do.
  const exc = c.$$('.cs-sheet .tri button[data-dir="exc"]')[0];
  if (exc) c.click(exc);
  await c.settle();
  obs.request_after_exclude = c.params();
  obs.sheet_still_open_after_picking = !!c.$('.cs-sheet');
  obs.chip_count_after_exclude = (c.$('#well-lbl-slot .nsel') || {}).textContent || '';
  c.click(c.$('.cs-sheet [data-fback]'));
  await c.wait(20);
  obs.after_back_dims = c.$$('.cs-sheet [data-fdim]').map((el) => el.dataset.fdim);
  // A standing option, from the sheet's footer. One that is off by default, so the toggle
  // puts it into the URL.
  c.click(c.$('.cs-sheet [data-standing="showhidden"]'));
  await c.settle();
  obs.standing_after_toggle = (c.params().standing || []);
  // The Filters sheet's entry point is the well's `+ Filter` since dev/changelog/811, and
  // that button is in the page BODY, under the open sheet - so it closes by its own X,
  // which is what a real tap can actually reach.
  c.click(c.$('.cs-sheet .modal-head button'));
  await c.wait(20);
  obs.filters_sheet_closed_by_its_x = !c.$('.cs-sheet');

  /* Searching in: the desktop popover's left pane, as its own sheet. */
  c.click(c.$('[data-mchip="scope"]'));
  await c.wait(20);
  // A CHIP still toggles its own sheet - the chip row stays above the sheet, so the tap
  // reaches it. This is the half of that rule that survives.
  c.click(c.$('[data-mchip="scope"]'));
  await c.wait(20);
  obs.sheet_closed_by_its_own_chip = !c.$('.cs-sheet');
  c.click(c.$('[data-mchip="scope"]'));
  await c.wait(20);
  obs.scope_title = sheetTitle();
  obs.scope_fields = c.$$('.cs-sheet [data-field]').map((el) => el.dataset.field);
  obs.scope_has_match_segment = c.$$('.cs-sheet [data-wjoin]').map((el) => el.dataset.wjoin);
  const desc = c.$('.cs-sheet [data-field="epg-desc"]');
  desc.checked = true;
  c.change(desc);
  await c.settle();
  obs.fields_after_tick = c.params().in || [];
  obs.box_focused_after_tick = c.document.activeElement === c.bar();
  c.click(c.$('.cs-sheet [data-wjoin="any"]'));
  await c.settle();
  obs.match_after_any = c.params().match || [];

  /* Sort: the entry point the column headers used to be. */
  c.click(c.$('[data-mchip="sort"]'));
  await c.wait(20);
  obs.sort_options = c.$$('.cs-sheet [data-sortkey]').map((el) => el.dataset.sortkey);
  // `category`, deliberately NOT the boot default: picking the field that is already
  // active is a re-pick, so with `name` here (the default since dev/changelog/699) the
  // first click measured the reversal rule instead of the pick rule.
  c.click(c.$('.cs-sheet [data-sortkey="category"]'));
  await c.settle();
  obs.sort_after_pick = c.params().sort || [];
  c.click(c.$('.cs-sheet [data-sortkey="category"]'));
  await c.settle();
  obs.sort_after_repick = c.params().sort || [];
  // ...and a DIFFERENT field must start ascending rather than inherit that descending.
  c.click(c.$('.cs-sheet [data-sortkey="health"]'));
  await c.settle();
  obs.sort_after_switching_field = c.params().sort || [];
  c.click(c.$('.cs-sheet .modal-close'));
  await c.wait(20);

  /* The suggestion menu at 375: ONE pane, plus the scope footer that is the only
     thing left linking what you type to what it matches. */
  c.type(c.bar(), 'es');
  c.focus(c.bar());
  await c.settle();
  obs.sugg_open = c.$('#sugg').classList.contains('show');
  obs.sugg_has_scope_pane = !!c.$('#suggscope');
  obs.sugg_has_scope_footer = !!c.$('#sugg [data-openscope]');
  obs.sugg_tri_buttons = c.$$('#sugg .tri button').length;
  // OPENING ANY OVERLAY CLOSES THE MENU. It is not a .menu, so nothing else does,
  // and a sheet opening over it hands back a page covered in stale suggestions
  // when the sheet is dismissed (dev/changelog/394).
  c.click(c.$('#addf2'));
  await c.wait(20);
  obs.sugg_open_after_a_sheet_opened = c.$('#sugg').classList.contains('show');
  c.click(c.$('.cs-sheet .modal-close'));
  await c.wait(20);

  /* The row kebab: every single-channel action, and the selection written through
     the same Map the checkbox writes. */
  const kebab = c.$('#ch-list .ccard [data-rowkebab]');
  const rowId = Number(kebab.dataset.rowkebab);
  c.click(kebab);
  await c.wait(20);
  obs.row_sheet_actions = c.$$('.cs-sheet .prow[data-act]').map((el) => el.dataset.act);
  obs.row_sheet_has_select = !!c.$('.cs-sheet [data-rowsel]');
  obs.row_sheet_has_test = !!c.$('.cs-sheet [data-rowtest]');
  obs.row_sheet_note = (c.$('.cs-sheet .sh-note:last-child') || {}).textContent || '';
  c.click(c.$('.cs-sheet [data-rowsel]'));
  await c.wait(20);
  obs.card_ticked_after_selecting_in_the_sheet =
    c.$(`#ch-list .ccard input[data-id="${rowId}"]`).checked;
  obs.row_sheet_says_deselect_now = sheetBody().textContent.includes('Deselect this channel');
  c.click(c.$('.cs-sheet .modal-close'));
  await c.wait(20);

  /* The sheet's guide row is the ONE per-row guide control left on this page - the
     desktop row's went in dev/changelog/860 - so this is where the single-channel remove
     endpoint is covered. It used to synthesize a form POST to /channels/<id>/toggle and
     reload the whole page, which no fetch stub would ever see. */
  const inGuideCard = ROWS.rows.find((r) => r.kind !== 'group' && r.in_guide);
  obs.sheet_remove_offered = false;
  if (inGuideCard) {
    c.click(c.$(`#ch-list .ccard [data-rowkebab="${inGuideCard.id}"]`));
    await c.wait(20);
    const removeRow = c.$('.cs-sheet [data-act="in-guide"]');
    obs.sheet_remove_offered = !!removeRow;
    if (removeRow) {
      const m = c.posts().length;
      c.click(removeRow);
      await c.wait(60);
      const rp = c.posts().slice(m)[0] || {};
      obs.sheet_remove_post_url = rp.url || '';
      obs.sheet_remove_post_body = rp.body || null;
    }
    await c.settle();
  }

  obs.errors = c.errors;
  return obs;
}

/* ── The Programs notice for channels that match by name (dev/changelog/1437) ───── */
async function nameNoticeScenario() {
  const obs = {};
  const AIR = 'http://localhost:5000/channels?grain=airings';
  const noticeOf = (c) => {
    const el = c.$('#cs-name-notice');
    return {
      shown: el.style.display !== 'none',
      title: (el.querySelector('.notice-banner-title') || {}).textContent,
      sub: (el.querySelector('.notice-banner-sub') || {}).textContent,
      button: (el.querySelector('[data-name-notice-go]') || {}).textContent,
      bold_in_sub: !!el.querySelector('.notice-banner-sub b, .notice-banner-sub strong'),
      after: el.previousElementSibling ? el.previousElementSibling.id : '',
      before: el.nextElementSibling ? el.nextElementSibling.id : '',
    };
  };
  const noticeRequests = (c) => c.sent.filter((s) => s.url.includes('/search/counts')
    && s.url.includes('f.listings'));
  // The search it asked about, without the request bookkeeping the address bar never carries.
  const asked = (c) => noticeRequests(c).map((s) => {
    const p = new URLSearchParams(s.url.split('?')[1]);
    p.delete('sid');
    p.delete('seq');
    return Object.fromEntries([...new Set(p.keys())].map((k) => [k, p.getAll(k)]));
  });

  const c = boot({ url: `${AIR}&q=wembley`, listingsTotal: 21 });
  await c.settle();
  obs.listings_on_screen = c.rowCount();
  obs.with_rows = noticeOf(c);
  obs.destination = asked(c).pop();
  {
    const last = noticeRequests(c).pop();
    const qs = new URLSearchParams(last.url.split('?')[1]);
    const rowsAt = c.sent.findIndex((s) => s.url.includes('/api/channels/search?'));
    obs.request = {
      seq: qs.get('seq'),
      row_seq: c.lastSearch().get('seq'),
      has_sid: !!qs.get('sid'),
      after_the_rows: rowsAt >= 0 && rowsAt < c.sent.indexOf(noticeRequests(c)[0]),
    };
  }
  obs.count_line_mentions_it = c.$('#cs-count').textContent.includes('21');

  c.click(c.$('[data-name-notice-go]'));
  await c.settle();
  obs.after_click = {
    grain: c.params().grain || [],
    q: c.params().q,
    fields: c.params().in,
    listings: c.params()['f.listings'],
    standing: c.params().standing,
    chip: c.$('#cs-well, .cs-well') ? c.$('#cs-well, .cs-well').textContent : '',
    notice: noticeOf(c).shown,
    asked_again: asked(c).length,
    errors: c.errors,
  };
  // The chip the button leaves behind reads as one phrase, not "Listings is None scheduled".
  const chipOf = (cc, rm) => {
    const x = cc.$(`#wellbody [data-rm="${rm}"]`);
    const chip = x ? x.closest('.cs-chip') : null;
    return chip ? {
      text: chip.textContent.replace(/\s+/g, ' ').trim(),
      tip: chip.getAttribute('data-tip') || '',
      neg: chip.classList.contains('neg'),
      parked: chip.classList.contains('parked'),
    } : null;
  };
  obs.listings_chip = chipOf(c, 'listings');
  obs.after_click.same_search_as_counted = JSON.stringify(obs.destination)
    === JSON.stringify(Object.fromEntries(Object.keys(obs.destination).map(
      (k) => [k, c.params()[k]])));

  c.click(c.$('#grainslot-panel [data-grain="airings"]'));
  await c.settle();
  obs.back_on_programs = { notice: noticeOf(c), listings_sent: c.params()['f.listings'] || [] };
  obs.listings_chip_parked = chipOf(c, 'listings:parked:channels');
  c.click(c.$('#grainslot-panel [data-grain="channels"]'));
  await c.settle();
  obs.channels_again_listings = c.params()['f.listings'];

  const excluded = boot({ url: 'http://localhost:5000/channels?q=wembley&x.listings=none' });
  await excluded.settle();
  obs.listings_chip_excluded = chipOf(excluded, 'listings:ex');
  obs.listings_chip_excluded_errors = excluded.errors;

  const none = boot({ url: `${AIR}&q=zzz-nothing`, listingsTotal: 3 });
  await none.settle();
  obs.no_rows = noticeOf(none);
  obs.no_rows_empty_state = none.emptyShown();

  const one = boot({ url: `${AIR}&q=zzz-one`, listingsTotal: 1 });
  await one.settle();
  obs.one = noticeOf(one);
  const oneBelow = boot({ url: `${AIR}&q=wembley`, listingsTotal: 1 });
  await oneBelow.settle();
  obs.one_below = noticeOf(oneBelow);
  const two = boot({ url: `${AIR}&q=wembley`, listingsTotal: 2 });
  await two.settle();
  obs.two = noticeOf(two);
  const many = boot({ url: `${AIR}&q=wembley`, listingsTotal: 4260 });
  await many.settle();
  obs.many = noticeOf(many);

  const zero = boot({ url: `${AIR}&q=wembley`, listingsTotal: 0 });
  await zero.settle();
  obs.zero = noticeOf(zero).shown;

  const silent = async (url, opts = {}) => {
    const s = boot({ url, listingsTotal: 21, ...opts });
    await s.settle();
    return { shown: noticeOf(s).shown, asked: asked(s).length };
  };
  obs.nothing_typed = await silent(AIR);
  obs.only_excluded = await silent(`${AIR}&q=-flyers`);
  obs.quoted_excluded = await silent(`${AIR}&q=${encodeURIComponent('-"a b"')}`);
  obs.name_unticked = await silent(`${AIR}&q=wembley&in=epg-title`);
  obs.channels_tab = await silent('http://localhost:5000/channels?q=wembley');
  obs.declined = await silent(`${AIR}&q=wembley`, { declineWhy: 'too expensive' });

  const scope = boot({ url: `${AIR}&q=wembley&in=name&in=cat`, listingsTotal: 21 });
  await scope.settle();
  obs.chosen_scope_crosses = (asked(scope).pop() || {}).in;

  const when = boot({ url: `${AIR}&q=wembley&f.when=today`, listingsTotal: 21 });
  await when.settle();
  obs.when = { notice: noticeOf(when), destination_has_when: !!(asked(when).pop() || {})['f.when'] };

  // The set the page itself sends once "Show airings that have ended" is ticked.
  const past = boot({ url: `${AIR}&q=wembley&standing=grpdedup&standing=shownoepg&standing=showpast`
    + '&standing=showuntested', listingsTotal: 21 });
  await past.settle();
  obs.past = { notice: noticeOf(past).shown, standing: (asked(past).pop() || {}).standing };

  const held = boot({ url: `${AIR}&q=wembley`, listingsTotal: 21, holdCounts: true });
  await held.settle();
  obs.while_counting = noticeOf(held).shown;
  held.setHoldCounts(false);
  held.release();
  await held.settle();
  obs.after_counting = noticeOf(held).shown;

  const rule = boot({ url: `${AIR}&q=wembley&rule=new`, listingsTotal: 21, ruleCtx: { mode: 'new', value: 'new' } });
  await rule.settle();
  obs.rule = noticeOf(rule);

  const phone = boot({ url: `${AIR}&q=wembley`, listingsTotal: 21, width: 375 });
  await phone.settle();
  obs.phone = { notice: noticeOf(phone), cards: phone.$$('#ch-list .acard').length, errors: phone.errors };
  obs.errors = c.errors;
  return obs;
}

/* ── 8. The AIRING grain: the toggle, and what a showing draws ─────────── */
async function airingScenario() {
  const obs = {};
  const c = boot();
  await c.settle();

  const tabs = () => c.$$('#grainslot-panel .grainpill').map((b) => b.textContent.trim());
  const activeTab = () => (c.$('#grainslot-panel .grainpill.on') || {}).textContent;
  obs.tabs = tabs();
  obs.tab_active_at_boot = (activeTab() || '').trim();
  obs.grain_absent_from_default_request = !(c.params().grain || []).length;

  // Type something and pick a filter FIRST, so the flip has state to carry.
  c.type(c.bar(), 'wembley');
  await c.settle();
  obs.q_before_flip = (c.params().q || [])[0];

  c.click(c.$('#grainslot-panel [data-grain="airings"]'));
  await c.settle();

  obs.grain_after_flip = (c.params().grain || [])[0];
  obs.tab_active_after_flip = (activeTab() || '').trim();
  // The typed text, the scope and the match mode all carry - only the RESULT SHAPE changes.
  obs.q_after_flip = (c.params().q || [])[0];
  obs.fields_after_flip = c.params().in || [];
  // A sort the user never PICKED does not cross, even when the target grain can express
  // it. `category` is a valid airing sort AND the channel grain's boot default, so before
  // dev/changelog/692 it followed the flip and the airing grain's own default (`when`) was
  // unreachable by clicking the tab. An EXPLICIT sort still crosses - driven below.
  obs.sort_after_flip = (c.params().sort || [])[0];
  obs.standing_after_flip = (c.params().standing || []).slice().sort();
  // The channel default is `name`, which no airing can be ordered by, so this plain tab
  // click takes the "cannot cross" branch every single time. It must still remap SILENTLY:
  // a note explaining a fallback from a sort nobody picked would fire on every flip
  // (dev/changelog/699).
  obs.count_line_after_flip = (c.$('#cs-count') || {}).textContent || '';
  obs.count_html_after_flip = (c.$('#cs-count') || {}).innerHTML || '';
  // The tooltip on the distinct-channel count, which is where what it counts is stated.
  const onChans = c.$('#cs-count .onchans');
  obs.on_channels_tip = onChans ? (onChans.getAttribute('data-tip') || '') : '';

  // The header is the airing registry's, and the pinned column is the PROGRAM.
  obs.head_labels = c.$$('#ahead > div').map((d) => d.textContent.replace(/[▲▼]/g, '').trim());
  obs.sortable_heads = c.$$('#ahead [data-sort]').map((el) => el.dataset.sort);

  const rows = c.$$('#ch-list .arow-air');
  obs.row_count = rows.length;
  obs.rows_are_airing_rows = rows.length === c.$$('#ch-list .arow').length;
  obs.first_row_has_when = !!c.$('#ch-list .arow-air .a-when');
  obs.spanning_showing_day_word = (c.$$('#ch-list .arow-air')
    .find((r) => r.textContent.includes('Marathon Across Midnight'))
    ?.querySelector('.aw-day') || {}).textContent || '';
  obs.first_row_title = (c.$('#ch-list .arow-air .a-ptitle') || {}).textContent;
  // The checkbox carries BOTH ids: the selection is a set of channels on both grains.
  const cb = c.$('#ch-list .arow-air input[type=checkbox]');
  obs.checkbox_has_channel_id = !!(cb && cb.dataset.id);
  obs.checkbox_has_airing_id = !!(cb && cb.dataset.air);

  // Every record state the seeded corpus produces, and what each drew.
  obs.record_states = (ROWS_AIRINGS.rows || []).map((r) => r.record_state);
  obs.record_buttons = c.$$('#ch-list .arow-air .a-act button').map((b) => ({
    label: b.textContent.trim(), act: b.dataset.act || '', disabled: b.disabled,
  }));

  // Nothing ticked: no showing to schedule, so the action is not offered.
  obs.sched_shown_before = (c.$('#sel-sched') || { style: {} }).style.display !== 'none';
  // A tick selects the SHOWING; its channel comes along for the channel actions, and two
  // showings on one channel are still one CHANNEL - which is what keeps that count honest.
  const tick = (box, on) => {
    box.checked = on;
    box.dispatchEvent(new c.window.Event('change', { bubbles: true }));
  };
  c.$$('#ch-list .arow-air input[type=checkbox]').forEach((box) => tick(box, true));
  obs.selected_count_text = (c.$('#sel-group') || {}).textContent;
  obs.distinct_channels_in_rows =
    new Set((ROWS_AIRINGS.rows || []).map((r) => (r.channel || {}).id)).size;
  obs.airing_rows = (ROWS_AIRINGS.rows || []).length;
  obs.sched_shown_after = c.$('#sel-sched').style.display !== 'none';
  obs.sched_text = c.$('#sel-sched').textContent;
  obs.every_airing_box_checked = c.$$('#ch-list .arow-air input[type=checkbox]')
    .every((b) => b.checked);

  // Untick the showings of one channel that has two: the first untick keeps the channel
  // (another showing on it is still ticked), the last one lets it go.
  const byChannel = {};
  c.$$('#ch-list .arow-air input[type=checkbox]').forEach((b) => {
    (byChannel[b.dataset.id] = byChannel[b.dataset.id] || []).push(b);
  });
  const twin = Object.values(byChannel).find((boxes) => boxes.length >= 2);
  obs.fixture_has_two_showings_on_one_channel = !!twin;
  if (twin) {
    tick(twin[0], false);
    obs.group_text_after_one_untick = c.$('#sel-group').textContent;
    obs.sched_text_after_one_untick = c.$('#sel-sched').textContent;
    obs.twin_sibling_still_checked = twin[1].checked;
    twin.slice(1).forEach((b) => tick(b, false));
    obs.group_text_after_all_unticked = c.$('#sel-group').textContent;
    twin.forEach((b) => tick(b, true));
  }

  // Schedule selected hands the modal one item per ticked SHOWING, never per channel.
  const bulkOpened = [];
  c.window.openBulkScheduleModal = (opts) => bulkOpened.push(opts);
  c.click(c.$('#sel-sched'));
  obs.bulk_items = bulkOpened.length ? bulkOpened[0].items : null;
  obs.bulk_urls = bulkOpened.length
    ? [bulkOpened[0].previewUrl, bulkOpened[0].scheduleUrl] : null;

  // The Record click fetches its context rather than trusting the masked row payload.
  const openedWith = [];
  c.window.openModal = (prog, ch) => openedWith.push({ prog, ch });
  const recBtn = c.$('#ch-list .arow-air [data-act="rec-new"]');
  if (recBtn) {
    c.click(recBtn);
    await c.settle();
    obs.record_click_fetched_context =
      c.sent.some((x) => x.url.includes('/record-context'));
    obs.record_click_opened_modal = openedWith.length;
    obs.record_modal_got_raw_url =
      !!(openedWith[0] && String(openedWith[0].prog.stream_url).indexOf('***') < 0);
  }

  // Back to channels: the sort remap. Sort by When first, which channels cannot express.
  const whenHead = c.$('#ahead [data-sort="when"]');
  if (whenHead) { c.click(whenHead); await c.settle(); }
  obs.sort_before_back = (c.params().sort || [])[0];
  c.click(c.$('#grainslot-panel [data-grain="channels"]'));
  await c.settle();
  obs.sort_after_back = (c.params().sort || [])[0];
  obs.count_line_after_back = (c.$('#cs-count') || {}).textContent || '';
  obs.head_labels_after_back = c.$$('#ahead > div').map((d) => d.textContent.replace(/[▲▼]/g, '').trim());

  // The other half of the rule above: a sort the user PICKED still crosses. `health` is in
  // both registries, so nothing forces a remap - only the explicit/default distinction
  // decides, and losing a chosen sort on every flip would be the real regression.
  const healthHead = c.$('#ahead [data-sort="health"]');
  if (healthHead) { c.click(healthHead); await c.settle(); }
  obs.sort_chosen_on_channels = (c.params().sort || [])[0];
  c.click(c.$('#grainslot-panel [data-grain="airings"]'));
  await c.settle();
  obs.sort_after_flip_when_chosen = (c.params().sort || [])[0];

  obs.errors = c.errors;
  return obs;
}

/* ── 8b. Ctrl-click and middle-click open a new tab, on both grains ─────────
   The airing grain's program title was a <span> and its row navigated by assigning
   location.href, so Ctrl-click replaced the page (dev/docs/BUGS.md 2026-09-16 @ 10:27:44 AM,
   dev/changelog/996). Only MODIFIED clicks are driven here: jsdom implements no navigation
   and reports a plain one as an error, which this harness counts as a page failure. */
async function navClickScenario() {
  const obs = {};
  const probe = async (url, rowSel) => {
    const c = boot({ url });
    await c.settle();
    const opened = [];
    c.window.open = (u, target) => { opened.push({ url: u, target }); return {}; };
    const CFG = c.window.CHANNEL_SEARCH_CONFIG;
    const row = c.$$(`#ch-list ${rowSel}`).find((r) => !r.dataset.group);
    const out = { row_found: !!row, opened_by: {} };
    if (!row) { out.errors = c.errors; return out; }
    out.expected_url = `${CFG.channelUrlBase}${row.dataset.id}`;
    // A cell with no link, button or input in it: the row itself is what is clicked.
    const cell = Array.from(row.querySelectorAll('.acell'))
      .find((el) => !el.querySelector('a, button, input, label') && !el.closest('a'));
    const fire = (el, type, init) => {
      opened.length = 0;
      el.dispatchEvent(new c.window.MouseEvent(type, { bubbles: true, cancelable: true, ...init }));
      return opened.slice();
    };
    if (cell) {
      out.opened_by.ctrl = fire(cell, 'click', { button: 0, ctrlKey: true });
      out.opened_by.meta = fire(cell, 'click', { button: 0, metaKey: true });
      out.opened_by.middle = fire(cell, 'auxclick', { button: 1 });
    }
    const box = row.querySelector('input[type=checkbox]');
    if (box) out.opened_by.ctrl_on_checkbox = fire(box, 'click', { button: 0, ctrlKey: true });
    const title = row.querySelector('.a-ptitle, .a-name');
    out.title_tag = title ? title.tagName : null;
    out.title_href = title ? title.getAttribute('href') : null;
    out.errors = c.errors;
    return out;
  };
  obs.airings = await probe('http://localhost:5000/channels?grain=airings', '.arow-air');
  obs.channels = await probe('http://localhost:5000/channels', '.arow');
  obs.errors = [...obs.airings.errors, ...obs.channels.errors];
  return obs;
}

/* The rail's + Create tag / + Create group open a NEW TAB, so the search on screen survives,
   and the first return to this tab re-fetches the catalog so what was made there shows up
   (dev/changelog/1393). */
async function createLinkScenario() {
  const c = boot();
  await c.settle();
  const opened = [];
  c.window.open = (u, target) => { opened.push({ url: u, target }); return null; };
  const before = c.window.location.href;
  const catalogs = () => c.sent.filter((s) => s.url.includes('/catalog')).length;
  const press = (key) => {
    const b = c.$(`#rail [data-make="${key}"]`);
    if (b) b.dispatchEvent(new c.window.MouseEvent('click', { bubbles: true, cancelable: true }));
    return !!b;
  };
  const obs = { found: { tag: press('tag'), group: press('group') } };
  obs.opened = opened.slice();
  obs.location_kept = c.window.location.href === before;
  obs.facet_still_open = !!c.$('#rail [data-fac="tag"].open');
  const catalogsBefore = catalogs();
  Object.defineProperty(c.document, 'visibilityState', { value: 'visible', configurable: true });
  c.document.dispatchEvent(new c.window.Event('visibilitychange'));
  await c.settle();
  obs.catalog_refetched = catalogs() - catalogsBefore;
  c.document.dispatchEvent(new c.window.Event('visibilitychange'));
  await c.settle();
  obs.catalog_refetched_again = catalogs() - catalogsBefore;
  obs.cfg = { tag: c.window.CHANNEL_SEARCH_CONFIG.newTagUrl, group: c.window.CHANNEL_SEARCH_CONFIG.groupsUrl };
  obs.errors = c.errors;
  return obs;
}

/* ── 9. A `when` filter, and what parking one does to it ───────────────── */
async function whenScenario() {
  const obs = {};
  const c = boot({ url: 'http://localhost:5000/channels?grain=airings' });
  await c.settle();
  obs.grain_from_url = (c.params().grain || [])[0];

  // The rail leads with `when` on this grain: a dimension that exists only on the grain
  // you just entered is the reason you entered it.
  obs.rail_first_facet = (c.$('#rail .fac') || {}).dataset
    ? c.$('#rail .fac').dataset.fac : '';
  obs.rail_facets = c.$$('#rail .fac').map((f) => f.dataset.fac);

  // The three fixed values come from the catalog; the two fill-ins are the page's own.
  obs.when_values = c.$$('#rail [data-fac="when"] .prow[data-value]').map((r) => r.dataset.value);
  obs.when_fill_controls = c.$$('#rail [data-fac="when"] .when-fill').length;
  obs.rel_row_off_before_typing = !c.$('#rail [data-fac="when"] .when-fill.on');

  // Typing a number spells `next:<n>:<unit>` into the ONE filter value.
  const relBox = () => c.$('#rail [data-whenrel="n"]');
  // .focus() for real, not the FocusEvent helper: jsdom only moves activeElement for the
  // method, and activeElement is exactly what the rail's focus restore reads.
  if (relBox()) { relBox().focus(); c.type(relBox(), '3'); await c.settle(); }
  obs.when_after_rel = c.params()['f.when'] || [];
  // The rail is rewritten by that apply, so the box is re-queried rather than reused -
  // and the page has to have put the caret back in it, which is what this checks.
  obs.rel_box_kept_focus = c.document.activeElement === relBox();
  obs.rel_box_value_after_apply = (relBox() || {}).value;

  // Retyping REPLACES it rather than adding a second window.
  if (relBox()) { c.type(relBox(), '5'); await c.settle(); }
  obs.when_after_retype = c.params()['f.when'] || [];

  // Now flip to Channels: `when` is not a channel dimension, so the chip is PARKED -
  // visible, struck through, and not in the request.
  c.click(c.$('#grainslot-panel [data-grain="channels"]'));
  await c.settle();
  obs.when_sent_on_channels = c.params()['f.when'] || [];
  obs.parked_chip_visible = !!c.$('#wellbody .cs-chip.parked');
  obs.parked_chip_text = (c.$('#wellbody .cs-chip.parked') || {}).textContent || '';
  obs.no_toast_on_flip = c.toasts.slice();

  // ...and flipping back un-parks it, restoring both the chip and its controls.
  c.click(c.$('#grainslot-panel [data-grain="airings"]'));
  await c.settle();
  obs.when_after_flip_back = c.params()['f.when'] || [];
  obs.parked_chip_gone = !c.$('#wellbody .cs-chip.parked');
  obs.rel_control_value = (c.$('#rail [data-whenrel="n"]') || {}).value;

  /* THE CARET. Neither engine lets it be read off a number box (Chrome refuses selection on
     `type=number`, jsdom returns null), and the bug a real browser showed was digits landing
     backwards: "36" became "63" (dev/changelog/414), and later "24" became "42" on Program
     length, because a rebuilt number box takes the caret at its FRONT and Chrome will not let
     it be moved (dev/changelog/1187). The guarantee is now structural - the rail is not
     redrawn under a focused number box at all - so what is asserted is that the box typed
     into is the SAME node after the apply, still focused, holding both digits. */
  if (relBox()) {
    const before = relBox();
    before.focus();
    c.type(before, '1');
    await c.settle();
    obs.caret_box_same_node = relBox() === before;
    c.type(before, '12');
    await c.settle();
    obs.caret_box_still_focused = c.document.activeElement === before;
    obs.caret_box_value = before.value;
    obs.when_after_two_digits = c.params()['f.when'] || [];
    // Polled, never a flat sleep. The catch-up redraw is on a 0 ms timer, and Node runs a
    // whole list of same-length timers before a shorter one set earlier: with another
    // pooled scenario mid-sleep and the loop 20 ms behind, a 20 ms sleep set after the
    // blur returns before the redraw has run (dev/docs/BUGS.md 2026-11-10).
    before.blur();
    obs.caret_redraw_waited_ms = await c.waitUntil(() => relBox() !== before && !!relBox());
    obs.caret_box_redrawn_after_blur = relBox() !== before && !!relBox();
  }

  obs.errors = c.errors;
  return obs;
}

/* ── 9b. Day of week and Time of day (dev/changelog/1187) ──────────────── */
async function dayTimeScenario() {
  const obs = {};
  // Arriving with a time range in the URL: the boxes have to come back with it, or the
  // chip sits over two empty controls - a filter you can see and cannot edit.
  const c = boot({ url: 'http://localhost:5000/channels?grain=airings&f.tod=tod%3A18%3A00..23%3A59' });
  await c.settle();
  const fac = (key) => c.$(`#rail [data-fac="${key}"]`);
  obs.rail_facets = c.$$('#rail .fac').map((f) => f.dataset.fac);

  // The week, all of it, Monday first, with no find box and no "Show all 7".
  obs.dow_values = c.$$('#rail [data-fac="dow"] .prow[data-value]').map((r) => r.dataset.value);
  obs.dow_labels = c.$$('#rail [data-fac="dow"] .prow[data-value] .pv').map((r) => r.textContent.trim());
  obs.dow_has_find_box = !!(fac('dow') && fac('dow').querySelector('.rsearch'));
  obs.dow_has_show_all = !!(fac('dow') && fac('dow').querySelector('.fac-more'));
  const dayBtn = (day, dir) => c.$(`#rail [data-fac="dow"] .tri button[data-value="${day}"][data-dir="${dir}"]`);
  if (dayBtn('sat', 'inc')) { c.click(dayBtn('sat', 'inc')); await c.settle(); }
  if (dayBtn('sun', 'inc')) { c.click(dayBtn('sun', 'inc')); await c.settle(); }
  obs.dow_after_picking = c.params()['f.dow'] || [];
  if (dayBtn('mon', 'exc')) { c.click(dayBtn('mon', 'exc')); await c.settle(); }
  obs.dow_excluded = c.params()['x.dow'] || [];
  obs.chip_texts = c.$$('#wellbody .cs-chip').map((el) => el.textContent.replace(/\s+/g, ' ').trim());

  // The time range: hydrated, chipped in the display clock format, one value.
  const box = (end) => c.$(`#rail [data-todrange="${end}"]`);
  obs.tod_hydrated = { from: (box('from') || {}).value, to: (box('to') || {}).value };
  obs.tod_sent_at_boot = c.params()['f.tod'] || [];
  obs.tod_fill_on = !!(fac('tod') && fac('tod').querySelector('.when-fill.on'));
  obs.tod_value_rows = c.$$('#rail [data-fac="tod"] .prow[data-value]').map((r) => r.dataset.value);
  // The range's own words are its value row's: the control's heading is a fixed name
  // (dev/changelog/1393), and the row is what says what is being filtered on.
  const todRowLabel = () => ((fac('tod') && fac('tod').querySelector('.prow[data-value^="tod:"] .pv')) || {}).textContent || '';
  obs.tod_fill_label = todRowLabel();

  // Retyping the end REPLACES the one range rather than adding a second. While the box has
  // focus the rail is not redrawn under it at all - the SAME node, not a new one given the
  // focus - and once focus leaves, the rail catches up.
  const toBefore = box('to');
  if (toBefore) { toBefore.focus(); c.type(toBefore, '02:00'); await c.settle(); }
  obs.tod_after_retype = c.params()['f.tod'] || [];
  obs.tod_box_kept_focus = c.document.activeElement === box('to');
  obs.tod_box_same_node_while_focused = !!toBefore && box('to') === toBefore;
  obs.tod_label_while_focused = todRowLabel();
  // The catch-up runs on a 0 ms timer after the focusout, which four pooled scenarios in
  // one event loop can hold off for longer than any flat sleep allows (dev/docs/BUGS.md
  // 2026-10-26): polled, with the cap saying "never" apart from "late".
  if (toBefore) {
    toBefore.blur();
    obs.tod_redraw_waited_ms = await c.waitUntil(() => box('to') !== toBefore && !!box('to'));
  }
  obs.tod_box_redrawn_after_blur = !!toBefore && box('to') !== toBefore && !!box('to');
  obs.tod_label_after_retype = todRowLabel();

  // The usual way out of the box is a press on something else in the rail. Mousedown moves
  // focus before mouseup, so a redraw at the focusout would detach the pressed button and
  // its click would never arrive. The held-back redraw has to wait for the release.
  const toAgain = box('to');
  if (toAgain) { toAgain.focus(); c.type(toAgain, '02:00'); await c.settle(); }
  obs.press_deferred = !!toAgain && box('to') === toAgain;
  const fri = dayBtn('fri', 'inc');
  const fire = (el, type) => el.dispatchEvent(new c.window.MouseEvent(type, { bubbles: true, cancelable: true }));
  if (fri) {
    fire(fri, 'pointerdown');
    fire(fri, 'mousedown');
    fri.focus();                         // a press's default action, which is the focusout
    await c.wait(40);
    obs.pressed_button_still_attached = fri.isConnected;
    fire(fri, 'pointerup');
    fire(fri, 'mouseup');
    c.click(fri);
    await c.settle();
  }
  obs.dow_after_press = c.params()['f.dow'] || [];

  // Excluded, then retyped: retyping a time is not a decision to flip it.
  const todExc = c.$('#rail [data-fac="tod"] .tri button[data-dir="exc"]');
  if (todExc) { c.click(todExc); await c.settle(); }
  if (box('from')) { box('from').focus(); c.type(box('from'), '19:30'); await c.settle(); }
  obs.tod_excluded_after_retype = { inc: c.params()['f.tod'] || [], exc: c.params()['x.tod'] || [] };

  // One end emptied: the other stands alone. Both emptied: no value at all.
  if (box('from')) { box('from').focus(); c.type(box('from'), ''); await c.settle(); }
  obs.tod_one_end = (c.params()['x.tod'] || []).concat(c.params()['f.tod'] || []);
  if (box('to')) { box('to').focus(); c.type(box('to'), ''); await c.settle(); }
  obs.tod_none = (c.params()['x.tod'] || []).concat(c.params()['f.tod'] || []);

  // Program length's boxes keep the caret too - the same rebuild, the same restore.
  const durMin = () => c.$('#rail [data-durrange="min"]');
  if (durMin()) { durMin().focus(); c.type(durMin(), '2'); await c.settle(); }
  obs.dur_sent = c.params()['f.duration'] || [];
  obs.dur_box_kept_focus = c.document.activeElement === durMin();
  if (durMin()) durMin().blur();
  await c.wait(20);

  // A range taken off the search keeps its row and boxes, ready to put back - and its count
  // reads "not counted", never a zero the engine did not say.
  if (box('from')) { box('from').focus(); c.type(box('from'), '18:00'); await c.settle(); }
  if (box('from')) { box('from').blur(); await c.wait(20); }
  obs.tod_before_chip_removed = (c.params()['x.tod'] || []).concat(c.params()['f.tod'] || []);
  const todChipX = c.$$('#wellbody .cs-chip').find((el) => /Time of day/.test(el.textContent));
  const rm = todChipX && todChipX.querySelector('[data-rm]');
  if (rm) { c.click(rm); await c.settle(); }
  obs.tod_sent_after_chip_removed = (c.params()['x.tod'] || []).concat(c.params()['f.tod'] || []);
  const todCount = c.$('#rail [data-fac="tod"] .prow[data-value] .pcount');
  obs.tod_count_after_removed = todCount ? { text: todCount.textContent.trim(),
    uncounted: todCount.classList.contains('uncounted'), zero: todCount.classList.contains('zero') } : null;

  // The editor a chip's value opens can set the fill-ins too, and does not call them empty:
  // from a chip, All filters, then Program length.
  const e = boot({ url: 'http://localhost:5000/channels?grain=airings&f.dow=1' });
  await e.settle();
  const dowEdit = e.$('#wellbody [data-edit="dow"]');
  if (dowEdit) { e.click(dowEdit); await e.wait(20); }
  const toAll = e.$('#fb-pop [data-back]');
  if (toAll) { e.click(toAll); await e.wait(20); }
  const popRow = e.$('#fb-pop [data-dim="duration"]');
  if (popRow) { e.click(popRow); await e.wait(20); }
  obs.pop_duration_boxes = e.$$('#fb-pop [data-durrange]').map((el) => el.dataset.durrange);
  obs.pop_duration_says_none = !!e.$('#fb-pop .fac-none');
  const popMin = e.$('#fb-pop [data-durrange="min"]');
  if (popMin) { popMin.focus(); e.type(popMin, '4'); await e.settle(); }
  obs.pop_duration_sent = e.params()['f.duration'] || [];
  obs.pop_still_open = e.$('#fb-pop').classList.contains('open');
  obs.errors = c.errors.concat(e.errors);

  // Filters opened from the WELL's pill, with nothing set yet: the first digit typed into
  // Program length makes the first chip, and the pill moves to sit after the chips. When the
  // pill held the + Filter popover that move blurred the box mid-number; the panel is not
  // inside the pill, and the box must still keep its digits.
  const p = boot({ url: 'http://localhost:5000/channels?grain=airings' });
  await p.settle();
  p.click(p.$('#addf2'));
  await p.wait(20);
  const pmin = p.$('#rail [data-durrange="min"]');
  if (pmin) {
    pmin.focus();
    p.type(pmin, '2');
    await p.settle();
    obs.pill_pop_first_chip = (p.params()['f.duration'] || []).slice();
    obs.pill_pop_kept_focus = p.document.activeElement === pmin;
    p.type(pmin, '24');
    await p.settle();
    obs.pill_pop_two_digits = p.params()['f.duration'] || [];
    // The pill's move to the tail slot is held back the same way and polled the same way.
    pmin.blur();
    obs.pill_move_waited_ms = await p.waitUntil(() => !!p.$('#addf-slot-tail #addfpw2'));
  }
  obs.pill_after_chips = !!p.$('#addf-slot-tail #addfpw2');
  obs.pill_pop_errors = p.errors;

  // At phone width the Filters sheet carries both, the time boxes inside the drill-in.
  const m = boot({ width: 375, url: 'http://localhost:5000/channels?grain=airings' });
  await m.settle();
  m.click(m.$('#addf2'));
  await m.wait(20);
  obs.sheet_dims = m.$$('.cs-sheet [data-fdim]').map((el) => el.dataset.fdim);
  m.click(m.$('.cs-sheet [data-fdim="dow"]'));
  await m.wait(20);
  obs.sheet_dow_rows = m.$$('.cs-sheet .prow[data-key="dow"]').length;
  obs.sheet_dow_find_box = !!m.$('.cs-sheet .rsearch');
  m.click(m.$('.cs-sheet [data-fback]'));
  await m.wait(20);
  m.click(m.$('.cs-sheet [data-fdim="tod"]'));
  await m.wait(20);
  obs.sheet_tod_boxes = m.$$('.cs-sheet [data-todrange]').map((el) => el.dataset.todrange);
  const sheetTo = m.$('.cs-sheet [data-todrange="to"]');
  if (sheetTo) { m.type(sheetTo, '09:00'); await m.settle(); }
  obs.sheet_tod_sent = m.params()['f.tod'] || [];
  obs.mobile_errors = m.errors;

  // Facets the server left out on purpose: said once at the top of the rail, in its words,
  // and on each `--` they cover - not a column of bare dashes nobody can explain.
  const u = boot({ url: 'http://localhost:5000/channels?grain=airings',
                   uncounted: FACETS_FIRSTONLY.uncounted });
  await u.settle();
  obs.served_uncounted = Object.keys(FACETS_FIRSTONLY.uncounted || {}).sort();
  obs.uncounted_notes = u.$$('#rail .rnote').map((el) => el.textContent.replace(/\s+/g, ' ').trim());
  const dash = u.$('#rail [data-fac="dow"] .pcount.uncounted');
  obs.uncounted_dow_tip = dash ? dash.getAttribute('data-tip') : null;
  const acct = u.$('#rail [data-fac="acct"] .pcount');
  obs.uncounted_acct_still_counted = !!acct && !acct.classList.contains('uncounted');
  obs.uncounted_errors = u.errors;
  return obs;
}

/* ── 10. The airing grain at 375px: cards, not a table ─────────────────── */
async function airingMobileScenario() {
  const obs = {};
  const c = boot({ width: 375, url: 'http://localhost:5000/channels?grain=airings' });
  await c.settle();
  obs.strip_tabs = c.$$('#grainslot-panel .grainpill').map((b) => b.textContent.trim());
  obs.cards = c.$$('#ch-list .acard').length;
  obs.no_table_rows = c.$$('#ch-list .arow').length === 0;
  obs.card_title = (c.$('#ch-list .acard .ac-title') || {}).textContent || '';
  // P4, kebab only: the card carries the STATE as a badge and no Record button.
  obs.card_has_no_record_button = !c.$('#ch-list .acard [data-act^="rec-"]');
  obs.card_kebabs = c.$$('#ch-list .acard .cc-kebab').length;
  obs.card_kebab_carries_airing = c.$$('#ch-list .acard .cc-kebab')
    .every((k) => !!k.dataset.air);

  // The kebab sheet leads with the record action and names the showing.
  c.click(c.$('#ch-list .acard .cc-kebab'));
  await c.wait(30);
  const sheet = c.$('.cs-sheet');
  obs.sheet_opened = !!sheet;
  if (sheet) {
    obs.sheet_title = (c.$('.cs-sheet .modal-head h2') || {}).textContent || '';
    obs.sheet_rows = c.$$('.cs-sheet .prow .pv').map((el) => el.textContent.trim());
  }
  obs.errors = c.errors;
  return obs;
}

/* ── 11. The loading state: first paint, and a slow SAME-grain request ─── */
/* Two halves of one boot, because they are two halves of one rule (§12.2 of
   DESIGN-channel-search.md): nothing fetched yet puts the spinner up with no delay,
   and rows that are merely stale keep the floor until SLOW_RESULTS_MS. The 100ms
   observation is the flicker guard - it is what proves the delay exists at all. */
async function loadingScenario() {
  const obs = {};
  const c = boot({ hold: 'channels' });
  // Long enough for the catalog to land and the first rows request to go out and be
  // parked, and far short of the 600ms timer, which is not armed on a first paint.
  await c.wait(120);
  obs.first_paint_held = c.held();
  obs.first_paint_loading = c.loading();
  obs.first_paint_rows = c.rowCount();
  obs.first_paint_empty_shown = c.emptyShown();
  obs.first_paint_label = c.$('#all-loading-lbl').textContent;
  // The tab strip is drawn before any rows exist: it says which grain is loading.
  obs.first_paint_tabs = c.$$('#grainslot-panel .grainpill').map((b) => b.textContent.trim());
  obs.first_paint_count_line = c.$('#cs-count').textContent;
  obs.first_paint_pager = c.$('#pager').innerHTML;
  obs.first_paint_head_count = c.$('#all-head-count').textContent;

  c.release();
  await c.settle();
  obs.after_release_loading = c.loading();
  obs.after_release_rows = c.rowCount();

  // Now a SAME-grain request over the same held channel: the rows in hand are the
  // right shape, so they must survive the debounce and the first half-second.
  c.type(c.bar(), 'espn');
  await c.wait(400);              // 250ms debounce spent, ~150ms into the 600ms window
  obs.slow_early_rows = c.rowCount();
  obs.slow_early_loading = c.loading();
  // The spinner is armed by the page's own timers: 250ms debounce, then SLOW_RESULTS_MS
  // (600ms), so it lands 850ms after the keystroke. This observation is a poll rather than
  // a sleep to 900ms - the early one above can stay a flat sleep because starvation only
  // ever delays, which pushes it further INTO the window it is asserting about.
  obs.slow_late_waited_ms = await c.waitUntil(() => c.loading());
  obs.slow_late_rows = c.rowCount();
  obs.slow_late_loading = c.loading();
  obs.slow_late_count_line = c.$('#cs-count').textContent;
  obs.slow_late_scount = c.$('#scount').textContent;

  c.release();
  await c.settle();
  obs.slow_after_release_loading = c.loading();
  obs.slow_after_release_rows = c.rowCount();
  obs.errors = c.errors;
  return obs;
}

/* ── 12. Flipping the grain must not leave the other grain's rows up ───── */
async function loadingFlipScenario() {
  const obs = {};
  const c = boot();
  await c.settle();
  obs.before_rows = c.rowCount();
  obs.before_loading = c.loading();
  // Glyph-stripped like every other head-label capture in this file: the pinned
  // Channel column now carries the default sort's ▲, which is not a label.
  obs.before_head_labels = c.$$('#ahead > div')
    .map((d) => d.textContent.replace(/[▲▼]/g, '').trim());

  // Every airing request from here on is parked, so the flip can be observed mid-flight.
  c.setHold('airings');
  c.click(c.$('#grainslot-panel [data-grain="airings"]'));
  // 20ms: inside the debounce-free flip path and nowhere near the 600ms timer, so a
  // spinner here can only have come from the wrong-shape rule.
  await c.wait(20);
  obs.during_rows = c.rowCount();
  obs.during_loading = c.loading();
  obs.during_label = c.$('#all-loading-lbl').textContent;
  obs.during_empty_shown = c.emptyShown();
  obs.during_pager = c.$('#pager').innerHTML;
  obs.during_head_count = c.$('#all-head-count').textContent;
  obs.during_count_line = c.$('#cs-count').textContent;
  // The header has already become the airing grain's - which is exactly why the
  // channel rows underneath it were a mismatch and not merely stale.
  obs.during_head_labels = c.$$('#ahead > div').map((d) => d.textContent.trim());
  obs.during_active_tab = (c.$('#grainslot-panel .grainpill.on') || {}).textContent;

  await c.wait(80);
  c.release();
  await c.settle();
  obs.after_loading = c.loading();
  obs.after_airing_rows = c.$$('#ch-list .arow-air').length;
  obs.after_channel_rows = c.$$('#ch-list .arow:not(.arow-air)').length;
  obs.errors = c.errors;
  return obs;
}

/* ── An empty result says ended airings were left out ─ */
async function endedHintScenario() {
  const obs = {};
  const AIR = 'http://localhost:5000/channels?grain=airings';

  const none = boot({ url: `${AIR}&q=zzz-nothing` });
  await none.settle();
  obs.empty_text = none.$('#all-empty').textContent;
  obs.standing_before = (none.params().standing || []).slice();
  const hint = none.$('#all-empty [data-standing-off="showpast"]');
  if (hint) { none.click(hint); await none.settle(); }
  obs.standing_after = (none.params().standing || []).slice();
  obs.empty_text_after = none.$('#all-empty').textContent;

  const channels = boot({ url: 'http://localhost:5000/channels?q=zzz-nothing' });
  await channels.settle();
  obs.channels_empty_text = channels.$('#all-empty').textContent;

  obs.errors = [...none.errors, ...channels.errors];
  return obs;
}

/* ── 13. A request that never answers must not spin forever ────────────── */
async function loadingFailScenario() {
  const obs = {};
  const c = boot();
  await c.settle();
  c.setHold('airings');
  c.click(c.$('#grainslot-panel [data-grain="airings"]'));
  await c.wait(20);
  obs.loading_before_reject = c.loading();

  c.rejectHeld('the engine said no');
  await c.settle();
  obs.loading_after_reject = c.loading();
  obs.rows_after_reject = c.rowCount();
  obs.empty_shown = c.emptyShown();
  obs.empty_text = c.$('#all-empty').textContent;
  obs.toasts = c.toasts;
  obs.count_line = c.$('#cs-count').textContent;
  obs.errors = c.errors;
  return obs;
}

/* ── 14. A superseded request is CANCELLED, not merely ignored ─────────── */
/* The seq guard drops the stale answer; on 2026-08-01 the request behind it kept
   scanning 1.9M rows anyway, and ten of those at once exhausted the connection pool and
   killed a sync (dev/changelog/417). Every request is parked here, so all three
   generations are in flight at once and "which one was called off" is observable. */
async function supersededScenario() {
  const obs = {};
  const c = boot({ hold: 'channels' });
  await c.wait(120);                 // catalog answered; first rows + facets parked
  c.type(c.bar(), 'sup');
  await c.wait(300);                 // 250ms debounce spent: generation 2 is out
  c.type(c.bar(), 'supe');
  await c.wait(300);                 // generation 3 is out; 1 and 2 are superseded
  await c.settle();

  const searches = c.sent.filter((s) => s.url.includes('/api/channels/search')
    && !s.url.includes('/catalog') && !s.url.includes('/counts'));
  obs.requests = searches.map((s) => {
    const p = new c.window.URLSearchParams(s.url.split('?')[1] || '');
    return {
      q: p.get('q') || '',
      // `facets=` present-but-empty is the ROWS request; a non-empty list is the rail's.
      kind: (p.get('facets') || '') === '' ? 'rows' : 'facets',
      has_signal: !!s.signal,
      aborted: !!s.aborted,
    };
  });
  obs.held = c.held();
  obs.toasts = c.toasts;
  obs.empty_shown = c.emptyShown();
  obs.loading = c.loading();
  obs.errors = c.errors;
  return obs;
}

/* ── The proactive degraded-search notice ────────────────────────────────
   Driven by calling window.__applySearchReadiness directly rather than by faking a
   nav-status response: the harness evaluates util.js and channel-search.js only, and
   base.html's inline poll (which is what calls the hook in the real page) never runs
   here, nor would jsdom fetch it. That is the right seam anyway - the one line in
   base.html is verified by reading it, and what needs a DOM is the page's own
   behaviour. dev/changelog/427. */
async function readinessScenario() {
  const obs = {};
  const c = boot();
  await c.settle();
  /* Both readers tolerate the notice not existing at all, so that a page missing the
     element or the hook reports FALSE per observation rather than throwing and taking the
     whole class down as one setUpClass error - which would prove nothing about which
     assertion guards what. */
  const bar = () => c.$('#cs-degraded');
  const shown = () => { const el = bar(); return !!el && el.style.display !== 'none'; };
  const apply = (p) => {
    if (typeof c.window.__applySearchReadiness === 'function') c.window.__applySearchReadiness(p);
  };

  // Served HIDDEN and left that way by a page whose JS ran but was never told anything -
  // the nothing-active state has to survive boot on its own.
  obs.hidden_before_any_payload = !shown();
  obs.hook_registered = typeof c.window.__applySearchReadiness === 'function';

  const READY = { channels: { ready: true, reason: '' }, programs: { ready: true, reason: '' } };
  const PROGRAMS_STALE = {
    channels: { ready: true, reason: '' },
    programs: { ready: false, reason: 'the programs search index is stale - its source has changed' },
  };

  apply(READY);
  obs.hidden_when_ready = !shown();

  /* THE FIELD-SET CHOICE COMES FIRST NOW, because it decides whether a stale `programs`
     index is this search's problem at all. The channel grain's default scope is the
     channel's NAME alone (dev/changelog/860), which touches the channel index and nothing
     else - so the page opens in the state that must stay SILENT under PROGRAMS_STALE, and
     every "the notice is up" observation below has to put a program field in scope first. */
  apply(PROGRAMS_STALE);
  obs.hidden_for_default_channel_scope = !shown();
  obs.fields_at_default = c.params().in || [];
  // The scope switches live in the suggestion menu, which is built on focus - so there is
  // nothing to tick until the box has it.
  c.focus(c.bar());
  const epgTitle = c.$('#sugg input[data-field="epg-title"]');
  obs.found_epg_switch = !!epgTitle;
  if (epgTitle) { epgTitle.checked = true; c.change(epgTitle); }
  await c.wait(30);
  obs.fields_after_tick = c.params().in || [];
  obs.shown_with_a_program_field = shown();
  obs.shown_when_degraded = shown();
  obs.degraded_html = bar().innerHTML;

  // ...and it takes itself back down when the sync ends, without a reload.
  apply(READY);
  obs.hidden_after_flip_back = !shown();
  apply(PROGRAMS_STALE);

  /* And back off again, to the channel-only scope. Re-queried rather than reusing the node
     above - setField re-renders the whole menu, so the switch that was clicked is detached
     and a change event on it reaches no listener. */
  const epgTitleOff = c.$('#sugg input[data-field="epg-title"]');
  if (epgTitleOff) { epgTitleOff.checked = false; c.change(epgTitleOff); }
  await c.wait(30);
  obs.fields_after_untick = c.params().in || [];
  obs.hidden_for_channels_only_search = !shown();

  /* Back on once more: still no poll has happened between these states, so re-rendering on
     poll alone would leave the page silent until the next tick. */
  const epgTitle2 = c.$('#sugg input[data-field="epg-title"]');
  if (epgTitle2) { epgTitle2.checked = true; c.change(epgTitle2); }
  await c.wait(30);
  obs.shown_again_after_reticking = shown();

  // A degraded CHANNELS index warns whatever is being searched - it is under everything.
  apply({
    channels: { ready: false, reason: 'the channels search index has never been built' },
    programs: { ready: false, reason: 'the channels search index has never been built' },
  });
  obs.shown_when_channels_index_bad = shown();

  // The unindexed BADGE is a different region with a different trigger and must be
  // untouched by any of this (dev/changelog/418).
  obs.count_html = c.$('#cs-count').innerHTML;
  obs.errors = c.errors;
  obs.toasts = c.toasts;
  return obs;
}

/* ── The notice's Rebuild now button (dev/changelog/1430) ───────────────
   Both answers are unusable, so the notice is up whichever fields are in scope. */
async function readinessRebuildScenario() {
  const obs = {};
  const rebuildPosts = (c) => c.sent.filter(
    (s) => s.url.includes('/api/settings/search-index/rebuild') && s.method === 'POST');
  const STALE = (refused = '') => ({
    channels: { ready: false, reason: 'the channels search index is stale', rebuild_refused: refused },
    programs: { ready: false, reason: 'the channels search index is stale', rebuild_refused: refused },
  });
  const READY = {
    channels: { ready: true, reason: '', rebuild_refused: '' },
    programs: { ready: true, reason: '', rebuild_refused: '' },
  };

  const c = boot();
  await c.settle();
  const bar = () => c.$('#cs-degraded');
  const button = () => c.$('#cs-degraded button');
  const apply = (p) => c.window.__applySearchReadiness(p);

  apply(STALE());
  const first = button();
  obs.offered_text = first ? first.textContent : null;
  apply(STALE());
  obs.same_node_after_an_identical_poll = button() === first;

  c.click(first);
  obs.posts_on_click = rebuildPosts(c).length;
  obs.disabled_while_asking = !!button() && button().disabled;
  obs.text_while_asking = button() ? button().textContent : null;
  // A poll that lands before the server has answered must not hand the button back.
  apply(STALE());
  obs.still_disabled_after_a_poll_mid_request = !!button() && button().disabled;
  await c.settle();
  obs.toast_after_success = c.toasts.slice();
  obs.disabled_until_the_next_poll = !!button() && button().disabled;

  const refusal = 'A search index rebuild is already running.';
  apply(STALE(refusal));
  obs.button_while_refused = button();
  obs.bar_while_refused = bar().innerHTML;
  apply(READY);
  obs.hidden_once_ready = bar().style.display === 'none';
  apply(STALE());
  obs.offered_again_on_a_later_stale = !!button() && !button().disabled;
  obs.posts_total = rebuildPosts(c).length;
  obs.errors = c.errors;

  // A rebuild that ended before any poll saw it: the next poll still frees the button.
  const quick = boot();
  await quick.settle();
  quick.window.__applySearchReadiness(STALE());
  quick.click(quick.$('#cs-degraded button'));
  await quick.settle();
  quick.window.__applySearchReadiness(STALE());
  const freed = quick.$('#cs-degraded button');
  obs.freed_by_the_next_poll = !!freed && !freed.disabled;

  // The server turns it down: its reason is the toast, and the button comes back.
  const sync = '"Provider Two" is syncing right now.';
  const turned = boot({ rebuildAnswer: { status: 409, payload: { error: sync } } });
  await turned.settle();
  turned.window.__applySearchReadiness(STALE());
  turned.click(turned.$('#cs-degraded button'));
  await turned.settle();
  obs.toast_on_refusal = turned.toasts.slice();
  const back = turned.$('#cs-degraded button');
  obs.enabled_after_refusal = !!back && !back.disabled;
  return obs;
}

/* ── The airing grain's row/counts split (dev/changelog/598) ─────────────
   The row query and the standing-breakdown count are answered by two separate requests
   on the airing grain now - `holdCounts` parks only the second one, so "rows are on
   screen, the total is still pending" is an observable state rather than something that
   only ever exists for one microtask under a synchronous stub. */
async function countsSplitScenario() {
  const obs = {};
  const c = boot({ holdCounts: true });
  await c.settle();
  c.click(c.$('#grainslot-panel [data-grain="airings"]'));
  await c.settle();

  const rowReq = c.sent.find((s) => s.url.includes('/api/channels/search?')
    && s.url.includes('grain=airings'));
  obs.row_request_asked_to_skip_counts = !!(rowReq && rowReq.url.includes('counts=0'));
  obs.counts_request_made = c.sent.some((s) => s.url.includes('/api/channels/search/counts')
    && s.url.includes('grain=airings'));

  /* The page tells the server which of ITS requests each one is, so a superseded scan can
     be cancelled instead of running to completion for an answer nobody will read
     (dev/changelog/678). `/counts` shares the ROW request's seq deliberately: those numbers
     describe that specific row response, so a newer ROW request is what invalidates them. */
  const q = (url) => new URLSearchParams((url || '').split('?')[1] || '');
  const countsReq = c.sent.find((s) => s.url.includes('/api/channels/search/counts')
    && s.url.includes('grain=airings'));
  const facetsReq = c.sent.find((s) => s.url.includes('/api/channels/search/facets'));
  obs.row_request_sid = q(rowReq && rowReq.url).get('sid');
  obs.row_request_seq = q(rowReq && rowReq.url).get('seq');
  obs.counts_request_sid = q(countsReq && countsReq.url).get('sid');
  obs.counts_request_seq = q(countsReq && countsReq.url).get('seq');
  obs.facets_request_seq = q(facetsReq && facetsReq.url).get('seq');
  // Every request of one page load carries the same id, or the server cannot tell two of
  // its requests apart from two different pages'.
  obs.every_request_shares_one_sid = c.sent
    .filter((s) => s.url.includes('/api/channels/search'))
    .map((s) => q(s.url).get('sid'))
    .filter((v) => v !== null)
    .every((v, _i, all) => v === all[0]);
  // Monotonic, per lane: a seq that repeated or went backwards would either cancel nothing
  // or cancel the live request.
  obs.row_seqs_in_order = c.sent
    .filter((s) => s.url.includes('/api/channels/search?'))
    .map((s) => Number(q(s.url).get('seq')))
    .every((v, i, all) => i === 0 || v > all[i - 1]);

  obs.counts_held_count = c.held();
  obs.rows_shown_while_counts_pending = c.$$('#ch-list .arow-air').length;
  obs.empty_shown_while_pending = c.emptyShown();

  // Nothing here may claim a wrong number while the total is still unknown - the honest
  // options are a real partial number, or no number, never a fabricated zero.
  obs.head_count_while_pending = (c.$('#all-head-count') || {}).textContent;
  obs.pager_html_while_pending = (c.$('#pager') || {}).innerHTML;
  obs.count_line_while_pending = (c.$('#cs-count') || {}).innerHTML;
  obs.in_box_count_while_pending = (c.$('#scount') || {}).textContent;

  c.release();
  await c.settle();

  obs.head_count_after = (c.$('#all-head-count') || {}).textContent;
  obs.count_line_after = (c.$('#cs-count') || {}).innerHTML;
  obs.errors = c.errors;
  return obs;
}

/* Same split, but on the CHANNEL grain: the breakdown there is already cheap
   (DESIGN-channel-search.md §10), so it stays bundled with the row response rather than
   paying a second round trip for no benefit - this pins that the split is airing-grain
   only, not a blanket behavior change. */
async function countsSplitChannelGrainScenario() {
  const obs = {};
  const c = boot();
  await c.settle();
  const rowReq = c.sent.find((s) => s.url.includes('/api/channels/search?'));
  obs.row_request_did_not_skip_counts = !!(rowReq && !rowReq.url.includes('counts=0'));
  obs.counts_request_made = c.sent.some((s) => s.url.includes('/api/channels/search/counts'));
  obs.head_count = (c.$('#all-head-count') || {}).textContent;
  obs.errors = c.errors;
  return obs;
}

/* ── 19. A declined aggregate is labeled with the SERVER'S reason ────────
   Two different things make the numbers too expensive to have - the index is unusable
   right now, or the index cannot answer this search at all - and they read differently
   because their remedies are different (wait vs. change a control). The page used to
   hardcode the first, so the second one's copy was simply wrong (dev/changelog/681). */
const DECLINE_WHY = 'showings that have already ended are not in the search index, and '
  + '"Show airings that have ended" is on';

async function declinedNumbersScenario() {
  const obs = {};
  const c = boot({ declineWhy: DECLINE_WHY });
  await c.settle();
  obs.row_count = c.rowCount();
  // #cs-count is renderCount()'s region - the "Showing these 100 ..." line under the bar.
  // #all-head-count above it is the plain "N channels" heading and carries no decline.
  obs.count_line_html = (c.$('#cs-count') || {}).innerHTML || '';
  const note = c.$('#rail .rnote');
  obs.rail_note_text = note ? note.textContent.trim() : '';
  obs.rail_note_tip = note ? (note.getAttribute('data-tip') || '') : '';
  const uncounted = c.$('#cs-count .uncounted');
  obs.count_tip = uncounted ? (uncounted.getAttribute('data-tip') || '') : '';
  obs.errors = c.errors;
  obs.toasts = c.toasts;
  return obs;
}

/* A channel no account has a row for (dev/changelog/2048): drawn as a row and as a card,
   never selectable, its name a link to its own page, a reason in each cell it cannot fill. */
async function uncarriedScenario() {
  const obs = {};
  const probe = async (width) => {
    const c = boot({ rows: ROWS_UNCARRIED, width });
    await c.settle();
    const el = c.$('#ch-list [data-uncarried]');
    const out = { found: !!el, errors: c.errors };
    if (!el) return out;
    out.classes = el.className;
    out.has_checkbox = !!el.querySelector('input[type=checkbox]');
    out.links = Array.from(el.querySelectorAll('a')).map((a) => a.getAttribute('href'));
    out.name = (el.querySelector('.a-name, .cc-name') || {}).textContent || '';
    out.marks = Array.from(el.querySelectorAll('.cs-mark')).map((m) => m.getAttribute('aria-label'));
    out.reasons = Array.from(el.querySelectorAll('.acell[data-tip]')).map((d) => d.getAttribute('data-tip'));
    out.card_reasons = Array.from(el.querySelectorAll('.cr-v[data-tip]')).map((d) => d.getAttribute('data-tip'));
    // Select all on the page must leave it out: there is no row to act on.
    const all = c.$('#sel-all-btn');
    out.select_all_found = !!all;
    if (all) all.dispatchEvent(new c.window.MouseEvent('click', { bubbles: true, cancelable: true }));
    out.checked_ids = c.$$('#ch-list input[type=checkbox]:checked').map((b) => b.dataset.id);
    out.ordinary_rows = c.$$('#ch-list .arow[data-id], #ch-list .ccard[data-id]').length;
    return out;
  };
  obs.desktop = await probe(1280);
  obs.phone = await probe(375);
  obs.id = (ROWS_UNCARRIED.rows.find((r) => r.kind === 'uncarried') || {}).id;
  obs.errors = [...obs.desktop.errors, ...obs.phone.errors];
  return obs;
}

/* A search whose total was declined still pages: Prev and Next with a plain page number while a
   full page came back, nothing while everything fits, and an empty page past the end says so. */
async function uncountedPagerScenario() {
  const obs = {};
  const pager = (c) => ({
    html: c.$('#pager').innerHTML.trim(),
    label: (c.$('#pager .pg-lbl') || {}).textContent || null,
    prevOff: !!(c.$('#pager [data-pg="prev"]') || {}).disabled,
    nextOff: !!(c.$('#pager [data-pg="next"]') || {}).disabled,
    hasPrev: !!c.$('#pager [data-pg="prev"]'),
    menu: !!c.$('#pager #pg-size'),
    menuSizes: c.$('#pager #pg-size') ? Array.from(c.$('#pager #pg-size').options).map((o) => o.value) : [],
  });
  let c = boot({ rows: ROWS_PAGED, declineWhy: DECLINE_WHY, url: 'http://localhost:5000/channels?per_page=1' });
  await c.settle();
  obs.first = pager(c);
  obs.count_line = (c.$('#cs-count') || {}).textContent || '';
  // A missing button is what the test reports, not a crash.
  const press = async (which) => {
    const b = c.$(`#pager [data-pg="${which}"]`);
    if (b) { c.click(b); await c.settle(); }
  };
  await press('next');
  obs.page_sent = (c.params().page || [])[0];
  obs.second = pager(c);
  await press('prev');
  obs.back_sent = (c.params().page || [])[0];
  obs.errors = c.errors.slice();

  c = boot({ declineWhy: DECLINE_WHY });
  await c.settle();
  obs.fits = pager(c);
  obs.errors.push(...c.errors);

  c = boot({ declineWhy: DECLINE_WHY, url: 'http://localhost:5000/channels?q=zzz-none&page=2&per_page=100' });
  await c.settle();
  obs.past_end = pager(c);
  obs.past_end_text = (c.$('#all-empty') || {}).textContent || '';
  obs.errors.push(...c.errors);

  // The control: a counted total of 0 on page 2 is an ordinary no-match, not a page past the end.
  c = boot({ url: 'http://localhost:5000/channels?q=zzz-none&page=2&per_page=100' });
  await c.settle();
  obs.counted_empty_text = (c.$('#all-empty') || {}).textContent || '';
  obs.errors.push(...c.errors);
  return obs;
}

async function servedNumbersScenario() {
  /* The same observations with nothing declined, so "the note says X" cannot pass by
     virtue of the note always being there. */
  const obs = {};
  const c = boot();
  await c.settle();
  obs.rail_note_present = !!c.$('#rail .rnote');
  obs.count_uncounted_present = !!c.$('#cs-count .uncounted');
  obs.errors = c.errors;
  return obs;
}

const run = async () => {
  // The registries themselves, so the Python side compares the page against the catalog
  // it was served rather than against a re-typed list of fields, dimensions and sorts.
  /* The CHANNEL grain's visible dimensions, in that grain's rail order - not every
     dimension in the registry. Since the airing grain shipped, `when` is in the registry
     and is deliberately NOT offered on the channel grain, so comparing the page against
     the whole registry would demand it render a facet it cannot evaluate. */
  {
    const byKey = Object.fromEntries(CATALOG.dimensions.map((d) => [d.key, d]));
    out.catalog_dimensions = (CATALOG.by_grain.channels.dimensions || [])
      .map((k) => byKey[k]).filter((d) => d && !d.hidden);
  }
  out.catalog_fields = CATALOG.fields;
  out.catalog_sorts = CATALOG.sorts;
  /* Most of this run is waiting out the page's real debounce, ~114 settle() calls, so the
     scenarios that only read where the page SETTLES run a few at a time: each boot() owns
     its window, fetch stub and request lists, and nothing here mutates shared state. The
     pool stays small because one event loop serves them all - a boot is ~0.5-1s of
     synchronous script, and more of them at once would make every pending timer late.
     The scenarios in ALONE are about the page's timers MID-FLIGHT (the 600ms spinner
     window, debounce generations, a request parked and released), and they run one at a
     time after the pool has drained, exactly as they did when the whole run was serial
     (dev/changelog/1259). A new scenario that observes an intermediate frame goes in ALONE. */
  const POOLED = [
    ['boot', bootScenario],
    ['box', boxScenario],
    ['filters_entry', filtersEntryScenario],
    ['suggestion_facets', suggestionFacetScenario],
    ['empty_category', emptyCategoryScenario],
    ['table', tableScenario],
    ['restyle', restyleScenario],
    ['phone_marks', phoneMarksScenario],
    ['searched_marks', searchedMarksScenario],
    ['name_col', nameColScenario],
    ['saved', savedScenario],
    ['page_size', pageSizeScenario],
    ['context', contextScenario],
    ['rule_errand', ruleErrandScenario],
    ['guide_action', guideActionScenario],
    ['collection_dialogs', collectionDialogsScenario],
    ['category_dialog', categoryDialogScenario],
    ['mobile', mobileScenario],
    ['mobile_sheets', mobileSheetsScenario],
    ['airing', airingScenario],
    ['nav_click', navClickScenario],
    ['create_link', createLinkScenario],
    ['when', whenScenario],
    ['day_time', dayTimeScenario],
    ['airing_mobile', airingMobileScenario],
    ['declined_numbers', declinedNumbersScenario],
    ['uncounted_pager', uncountedPagerScenario],
    ['served_numbers', servedNumbersScenario],
    ['uncarried', uncarriedScenario],
    ['standing_inversion', standingInversionScenario],
    ['ended_hint', endedHintScenario],
    ['tucked', tuckedScenario],
  ];
  const ALONE = [
    ['loading', loadingScenario],
    ['loading_flip', loadingFlipScenario],
    ['loading_fail', loadingFailScenario],
    ['superseded', supersededScenario],
    ['readiness', readinessScenario],
    ['readiness_rebuild', readinessRebuildScenario],
    ['counts_split', countsSplitScenario],
    ['counts_split_channels', countsSplitChannelGrainScenario],
    ['suggestion_count', suggestionCountScenario],
    ['name_notice', nameNoticeScenario],
  ];
  const POOL_SIZE = 4;
  const queue = POOLED.slice();
  const worker = async () => {
    while (queue.length) {
      const [key, scenario] = queue.shift();
      out[key] = await scenario();
    }
  };
  await Promise.all(Array.from({ length: POOL_SIZE }, worker));
  for (const [key, scenario] of ALONE) out[key] = await scenario();
  out.decline_why = DECLINE_WHY;
  out.catalog_by_grain = CATALOG.by_grain;
  out.catalog_when_values = CATALOG.when_values;
  out.catalog_dow_values = CATALOG.dow_values;
  out.airing_rows = ROWS_AIRINGS.rows;
  // Exit from the write's callback: past one pipe buffer (64 KiB) the write is not finished
  // when it returns, and exiting at once cut the report short.
  process.stdout.write(JSON.stringify(out), () => process.exit(0));
};

run().catch((e) => {
  process.stdout.write(JSON.stringify({ harness_error: `${e && e.stack ? e.stack : e}` }));
  process.exit(3);
});
