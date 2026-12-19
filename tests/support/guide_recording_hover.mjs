/* Drives the REAL /guide page in jsdom with the shipped util.js + filter-bar.js + guide.js over
   the routes' real /api/guide/epg payload, and reports what hovering and clicking where
   recordings run lights and opens (dev/changelog/2117). Called by
   tests/test_guide_recording_hover_js.py, which owns every assertion.

   argv: <fixture dir> <repo root>. The fixture dir holds guide.html and epg.json. jsdom lays
   nothing out, so a row's left edge is at 0 and a pointer's clientX is its x in the row. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , DIR, REPO] = process.argv;
const EPG = JSON.parse(fs.readFileSync(`${DIR}/epg.json`, 'utf8'));
const JS = ['util.js', 'filter-bar.js', 'guide.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));

async function boot() {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const fetchStub = (target) => {
    const payload = String(target).includes('/api/guide/epg') ? EPG : { success: true, results: [] };
    return Promise.resolve({
      ok: true, status: 200, headers: { get: () => 'application/json' },
      json: () => Promise.resolve(payload), text: () => Promise.resolve(JSON.stringify(payload)),
    });
  };
  const dom = new JSDOM(fs.readFileSync(`${DIR}/guide.html`, 'utf8'), {
    runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/', virtualConsole: vc,
    beforeParse(w) {
      w.fetch = fetchStub;
      w.fetchAndRender = function () {};
      Object.defineProperty(w, 'innerWidth', { value: 1440, configurable: true });
      w.matchMedia = (query) => ({
        media: query, matches: false, onchange: null,
        addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
        dispatchEvent() { return false; },
      });
    },
  });
  const { window } = dom;
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = () => {};
  // The page's own state is `let`, scoped to the script it is evaluated in, so the reads the
  // driver needs are evaluated with it.
  window.eval(`${JS.join('\n')}\nwindow.__guide = { channels: () => channelData, layout: () => LAYOUT };`);
  // What a click opens, recorded rather than drawn: the program chooser is its own script,
  // and the record dialog and the phone's sheet are checked by what they are handed.
  const calls = { chooser: [], modal: [], sheet: [] };
  const realOpenModal = window.openModal;
  window.openProgramChooser = (prog) => calls.chooser.push(prog.title);
  window.openModal = (prog) => calls.modal.push({ recording_id: prog.recording_id, title: prog.title, recording_name: prog.recording_name });
  window.openMenuSheet = (items, opts) => calls.sheet.push({ title: opts.title, items: items.map((i) => (i.sep ? '-' : i.label)) });
  window.fetchAndRender();
  for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 0));
  return { window, doc: window.document, errors, calls, realOpenModal };
}

function tools(window, doc) {
  const chOf = (name) => window.__guide.channels().find((c) => c.name === name);
  const rowOf = (name) => doc.querySelector(`.guide-row[data-channel-id="${chOf(name).id}"]`);
  const recId = (chName, recName) => String(chOf(chName).recordings.find((r) => r.name === recName).id);
  const nameOf = (chName, id) => chOf(chName).recordings.find((r) => String(r.id) === id).name;
  const pieces = (chName, recName) => [...rowOf(chName).querySelectorAll('.guide-recording-band')]
    .filter((b) => b.dataset.recId === recId(chName, recName))
    .map((b) => [parseFloat(b.style.left), parseFloat(b.style.left) + parseFloat(b.style.width)]);
  const cellAt = (chName, px) => [...rowOf(chName).querySelectorAll('.guide-program')].find((c) => {
    const l = parseFloat(c.style.left);
    return px >= l && px < l + parseFloat(c.style.width);
  });
  const fire = (el, type, px, extra = {}) => el.dispatchEvent(new window.MouseEvent(type, { bubbles: true, cancelable: true, clientX: px, ...extra }));
  const lit = (chName, cls) => [...rowOf(chName).querySelectorAll(`.${cls}.is-lit`)].map((el) => nameOf(chName, el.dataset.recId)).sort();
  const state = (chName) => ({
    bands: lit(chName, 'guide-recording-band'),
    outlines: lit(chName, 'guide-recording-outline'),
    on_rec: [...doc.querySelectorAll('.guide-program.on-rec')].map((c) => (c.querySelector('.guide-program-title') || c).textContent.trim()),
  });
  const menu = () => {
    const m = doc.getElementById('guide-which');
    if (!m || !m.classList.contains('open')) return null;
    return {
      title: m.querySelector('.pop-title').textContent.trim(),
      items: [...m.querySelectorAll('.menu-item')].map((i) => ({
        text: i.querySelector('b').textContent.trim(), href: i.getAttribute('href'), tag: i.tagName.toLowerCase(),
      })),
    };
  };
  return { chOf, rowOf, pieces, cellAt, fire, state, menu };
}

const out = {};
{
  const { window, doc, errors, calls, realOpenModal } = await boot();
  const t = tools(window, doc);
  out.rec_ids = Object.fromEntries(t.chOf('Channel One').recordings.map((r) => [r.name, r.id]));
  const A = t.pieces('Channel One', 'Rec A')[0];
  const D = t.pieces('Channel One', 'Rec D')[0];
  const hover = (px, ch = 'Channel One') => { t.fire(t.cellAt(ch, px), 'mousemove', px); return t.state(ch); };
  out.hover_off_recording = hover(A[0] - 20);
  out.hover_one = hover(A[0] + 10);
  out.hover_two_meet = hover(A[1] - 2);
  out.hover_back_to_back = hover(D[0] + 0.5);
  hover(A[0] + 10);
  t.fire(doc.body, 'mousemove', 5);
  out.hover_off_grid = t.state('Channel One');
  hover(A[0] + 10);
  t.fire(doc.body, 'mouseout', 5, { relatedTarget: null });
  out.hover_out_of_window = t.state('Channel One');

  const click = (px, ch = 'Channel One') => { t.fire(t.cellAt(ch, px), 'click', px); return t.menu(); };
  out.click_off_recording = { menu: click(A[0] - 20), chooser: calls.chooser.slice() };
  out.click_one = click(A[0] + 10);
  // Choosing the recording opens its dialog on the program it starts on.
  doc.querySelector('#guide-which button[data-which="rec0"]').dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  out.click_one_choose = { modal: calls.modal.slice(), menu_open: !!t.menu() };
  out.click_two_meet = click(A[1] - 2);
  doc.querySelector('#guide-which button[data-which="prog"]').dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  out.click_two_meet_program = { chooser: calls.chooser.slice() };
  // A scroll of the grid under the open menu closes it; one that moved nothing does not.
  click(A[0] + 10);
  const area = doc.getElementById('guide-program-area');
  area.dispatchEvent(new window.Event('scroll'));
  const stillOpen = !!t.menu();
  area.scrollLeft = 40;
  area.dispatchEvent(new window.Event('scroll'));
  out.menu_scroll = { after_no_move: stillOpen, after_move: !!t.menu() };
  window.eval('closeMenus()');
  // Opened on a page scrolled down: the scroll lock pins the body, which puts window.scrollY
  // at 0 and fires a scroll; that is not the page moving, so the menu stays open
  // (dev/changelog/2119).
  area.scrollLeft = 0;
  doc.getElementById('guide-which').getClientRects = () => [{}];
  Object.defineProperty(window, 'scrollY', {
    configurable: true, get: () => (doc.body.classList.contains('scroll-locked') ? 0 : 300),
  });
  click(A[0] + 10);
  doc.dispatchEvent(new window.Event('scroll'));
  out.menu_scrolled_page = { open: !!t.menu(), locked: doc.body.classList.contains('scroll-locked') };
  window.eval('closeMenus()');
  Object.defineProperty(window, 'scrollY', { configurable: true, get: () => 0 });
  const C = t.pieces('Channel One', 'Rec C')[0];
  out.click_completed = click(C[0] + 10);
  window.isPhone = () => true;
  click(A[1] - 2);
  out.click_phone = calls.sheet.slice();
  window.isPhone = () => false;
  // The real record dialog, opened on a recording the way the chooser opens it and the way
  // the menu does: its name field reads the recording's own name.
  window.openModal = realOpenModal;
  const morning = t.chOf('Channel One').programs.find((p) => p.title === 'Morning Show');
  window.openModal(morning, t.chOf('Channel One'));
  out.dialog_name_from_chooser = doc.getElementById('modal-name').value;
  click(A[1] - 2);
  doc.querySelector('#guide-which button[data-which="rec1"]').dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  out.dialog_name_from_menu = doc.getElementById('modal-name').value;
  out.errors = errors;
  window.close();
}
{
  // Collapse gaps on, with a search: Rec E crosses the cut, so it is two pieces, and hovering
  // either lights both.
  const { window, doc, errors } = await boot();
  window.__guide.layout().collapse_gaps = true;
  doc.getElementById('guide-search').value = 'show';
  window.renderGuide();
  const t = tools(window, doc);
  const E = t.pieces('Channel Two', 'Rec E');
  t.fire(t.cellAt('Channel Two', E[1][0] + 2), 'mousemove', E[1][0] + 2);
  out.collapsed = { pieces: E.length, ...t.state('Channel Two'), errors };
  window.close();
}
console.log(JSON.stringify(out));
process.exit(0);
