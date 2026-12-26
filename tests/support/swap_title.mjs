/* Runs util.js's swapFromServer() in jsdom against a fresh copy of the page whose <title> and
   heading carry a new name, and prints what the tab's title and the heading read afterwards as
   JSON. Called by tests/test_layout_slips.py, which owns every assertion. The shipped util.js is
   evaluated the way base.html's <script src> would have been.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');
const page = (name) => `<!doctype html><html><head><title>${name} - Channels on the IPTV output - ChannelBin</title>
  <meta name="csrf-token" content="t"></head><body><main><div id="head"><h1>${name}</h1></div></main></body></html>`;

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
const dom = new JSDOM(page('Movies'), {
  runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/iptv-output/category/3', virtualConsole: vc,
});
const w = dom.window;
const asked = [];
w.fetch = async (url) => {
  asked.push(String(url));
  const other = String(url).includes('/other');
  return { ok: true, status: 200, redirected: sentOn, text: async () => page(sentOn ? 'Sign in' : other ? 'Another page' : 'Films') };
};
let sentOn = false;
w.eval(UTIL);

await w.swapFromServer(['#head']);
const own = { title: w.document.title, heading: w.document.querySelector('h1').textContent };
await w.swapFromServer(['#head'], 'http://localhost:5000/other');
const other = { title: w.document.title, heading: w.document.querySelector('h1').textContent };
// The request was sent on to another page (an expired sign-in): its title is not this page's.
sentOn = true;
await w.swapFromServer(['#head']);
const redirected = { title: w.document.title };
console.log(JSON.stringify({ own, other, redirected, asked, errors }));
