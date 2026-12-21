/* Draws the Jobs tab's table the way a browser would and prints the card's markup, for the
   tests that read what a job's row says (tests/support/jobs_render.py). The rows are drawn by
   static/js/jobs.js from the page's boot list since dev/changelog/2139, so the server's HTML
   alone no longer holds them.

   argv: <page.html> <repo root> [phone]. With "phone" the mobile breakpoint matches. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , PAGE, REPO, MODE] = process.argv;
const html = fs.readFileSync(PAGE, 'utf8');
const JS = ['util.js', 'sort-menu.js', 'filter-bar.js', 'plain-table.js', 'jobs.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
const dom = new JSDOM(html, {
  runScripts: 'outside-only',
  pretendToBeVisual: true,
  url: 'http://localhost:5000/jobs',
  virtualConsole: vc,
  beforeParse(w) {
    w.fetch = () => new Promise(() => {});
    w.matchMedia = (query) => ({
      media: query, matches: MODE === 'phone', onchange: null,
      addEventListener() {}, removeEventListener() {},
      addListener() {}, removeListener() {}, dispatchEvent() { return false; },
    });
  },
});
JS.forEach((src) => dom.window.eval(src));
const card = dom.window.document.getElementById('jb-card');
process.stdout.write(JSON.stringify({ errors, card: card ? card.outerHTML : null }));
process.exit(0);
