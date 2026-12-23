/* Drives util.js's phone bottom edge in jsdom and prints what it observed as JSON:
   initBackToTop() (the one Back to the top button), shellBottomEdge() and positionMenu()'s
   flip at the tab bar's top. Called by tests/test_phone_bottom_edge_js.py, which owns every
   assertion - this file only reports. Same shape as tests/support/util_shared.mjs: the
   shipped util.js is evaluated as base.html's <script src> would have, not stubbed.

   jsdom computes no layout, so every rect the code reads is stubbed here: the tab bar's top,
   the trigger's rect and the menu's size. matchMedia is stubbed before util.js runs so the
   breakpoint is drivable. argv: <repo root> <phone: 1 | 0>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO, PHONE] = process.argv;
const phone = PHONE === '1';
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');

const PAGE = `<!doctype html><html><head><meta name="csrf-token" content="t"></head><body>
  <div class="menu-wrap"><button id="trig" data-menu>+ Filter</button><div class="menu" id="m">x</div></div>
  <nav class="tabbar" id="tb"${phone ? '' : ' style="display:none"'}></nav>
</body></html>`;

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(PAGE, {
  runScripts: 'dangerously', pretendToBeVisual: true,
  url: 'http://localhost:5000/', virtualConsole: vc,
  beforeParse(win) {
    win.matchMedia = (q) => ({ media: q, matches: phone, addEventListener() {}, removeEventListener() {} });
  },
});
const w = dom.window;
const d = w.document;

// A 375 x 812 phone whose tab bar starts 64px above the bottom.
const H = 812;
Object.defineProperty(w, 'innerHeight', { value: H, configurable: true });
Object.defineProperty(w, 'innerWidth', { value: 375, configurable: true });
let scrollY = 0;
Object.defineProperty(w, 'scrollY', { get: () => scrollY, configurable: true });
const scrolls = [];
w.scrollTo = (opts) => { scrolls.push(opts); };
const rect = (top, h, left = 20, wd = 100) => () => ({ top, bottom: top + h, left, right: left + wd, width: wd, height: h, x: left, y: top });
d.getElementById('tb').getBoundingClientRect = rect(H - 64, 64, 0, 375);

w.eval(UTIL);

const raf = () => new Promise((r) => w.requestAnimationFrame(() => setTimeout(r, 0)));
const out = { errors, phone };

(async () => {
  out.edge = w.shellBottomEdge();

  w.initBackToTop();
  w.initBackToTop();
  const btns = d.querySelectorAll('.to-top');
  out.buttons = btns.length;
  const b = btns[0];
  out.label = b && b.getAttribute('aria-label');
  out.hasIcon = !!(b && b.querySelector('svg use, svg'));
  out.hiddenAtTop = b.hidden;

  scrollY = H * 0.5;
  w.dispatchEvent(new w.Event('scroll'));
  await raf();
  out.hiddenAtHalf = b.hidden;

  scrollY = H * 2;
  w.dispatchEvent(new w.Event('scroll'));
  await raf();
  out.hiddenAfterAScreen = b.hidden;

  b.click();
  out.scrolledTo = scrolls[scrolls.length - 1] || null;

  // Under a scroll lock the body is pinned and scrollY reads 0: the button keeps its state
  // for the CSS to hide, rather than flickering to "at the top".
  d.body.classList.add('scroll-locked');
  scrollY = 0;
  w.dispatchEvent(new w.Event('scroll'));
  await raf();
  out.hiddenUnderLock = b.hidden;
  d.body.classList.remove('scroll-locked');

  // A 200px menu under a trigger whose bottom is at 540: it fits above the window's bottom
  // (812) but not above the tab bar's top (748), so on a phone it flips up.
  const trig = d.getElementById('trig');
  const menu = d.getElementById('m');
  trig.getBoundingClientRect = rect(510, 30);
  Object.defineProperty(menu, 'offsetHeight', { value: 200, configurable: true });
  Object.defineProperty(menu, 'offsetWidth', { value: 160, configurable: true });
  w.positionMenu(menu, trig);
  out.menuTop = parseFloat(menu.style.top);
  out.menuBottom = out.menuTop + 200;

  process.stdout.write(JSON.stringify(out));
})().catch((e) => { process.stdout.write(JSON.stringify({ errors: [String(e && e.stack || e)] })); });
