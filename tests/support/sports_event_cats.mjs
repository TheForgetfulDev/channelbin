/* Drives the Settings tab's table of PPV, event and team categories (static/js/sports.js over the
   Sports page as the app rendered it) in jsdom and prints what it observed as JSON. Called by
   tests/test_event_categories_js.py, which owns every assertion. Faked: fetch, whose list is
   answered from LIST and changed by a PUT, and layout. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';
import { fakeLayout } from './jsdom_layout.mjs';

const [, , DIR, REPO] = process.argv;
const HTML = fs.readFileSync(`${DIR}/list.html`, 'utf8');
const JS = ['util.js', 'sort-menu.js', 'filter-bar.js', 'plain-table.js', 'sports.js']
  .map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8'));
const wait = (ms = 15) => new Promise((r) => setTimeout(r, ms));

const out = {};
const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(e.message));
const dom = new JSDOM(HTML, { runScripts: 'outside-only', pretendToBeVisual: true,
                              url: 'http://localhost:5000/sports', virtualConsole: vc });
const w = dom.window;
const d = w.document;
fakeLayout(w);
w.scrollTo = () => {};
w.setInterval = () => 1;

const cat = (name, channels, why, removed = false) => (
  { name, channels, accounts: [[1, channels]], counts: Boolean(why), why, removed });
const LIST = [cat('News <b>', 4, null), cat('Harbor PPV', 40, 'name'), cat('Quay Hub', 9, 'guide'),
  cat('Mine', 2, 'person'), cat('Gone Teams', 7, null, true)];
for (let i = 0; i < 30; i++) LIST.push(cat(`Zone ${String(i).padStart(2, '0')} PPV`, 1, 'name'));
const list = () => ({ success: true, categories: LIST, accounts: { 1: { id: 1, name: 'harbor-one', color: '#123456', provider: null } } });
const requests = [];
w.fetch = (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = String(url).replace('http://localhost:5000', '');
  const body = opts.body ? JSON.parse(opts.body) : null;
  if (path === '/api/sports/event-categories') {
    requests.push({ method, body });
    if (method === 'PUT') {
      LIST.filter((c) => body.names.includes(c.name)).forEach((c) => {
        c.counts = body.counts !== false; c.removed = body.counts === false;
        c.why = body.counts ? 'person' : body.counts === null ? 'name' : null;
      });
    }
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(list()))), text: () => Promise.resolve('') });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ success: true }), text: () => Promise.resolve(HTML) });
};
w.eval(JS[0]);
const config = HTML.match(/window\.SPORTS_ALL = \{[\s\S]*?\n\};/);
if (config) w.eval(config[0]);
JS.slice(1).forEach((js) => w.eval(js));

const click = async (el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(40); };
const names = () => Array.from(d.querySelectorAll('#sp-event-cats tbody .row-name')).map((x) => x.textContent);
const row = (name) => Array.from(d.querySelectorAll('#sp-event-cats tbody tr')).find((tr) => tr.dataset.key === name);
const foot = () => d.querySelector('#sp-event-cats [data-pt-count]').textContent;
const type = async (el, text) => { el.value = text; el.dispatchEvent(new w.Event('input', { bubbles: true })); await wait(); };

await wait();
out.asked_on_events = requests.length;
await click(d.querySelector('#sp-tabs [data-tab="settings"]'));
out.asked_on_settings = requests.length;
await click(d.querySelector('#sp-tabs [data-tab="events"]'));
await click(d.querySelector('#sp-tabs [data-tab="settings"]'));
out.asked_again = requests.length;
out.first = names();
out.foot = foot();
out.why = ['Harbor PPV', 'Mine', 'Quay Hub'].map((n) => row(n).children[3].textContent);

await click(row('Harbor PPV').querySelector('[data-act="event-cat-remove"]'));
out.remove_body = requests[requests.length - 1];
out.after_remove = names().includes('Harbor PPV');
await click(d.querySelector('#sp-event-cats [data-pt-toggle="removed"]'));
out.removed_view = names();
await click(row('Gone Teams').querySelector('[data-act="event-cat-back"]'));
out.back_body = requests[requests.length - 1];
out.removed_after_back = names();
await click(d.querySelector('#sp-event-cats [data-pt-toggle="removed"]'));

await click(d.querySelector('[data-act="event-cats-add"]'));
const dlg = () => d.querySelector('.sp-dialog-body');
const search = dlg().querySelector('input[type="search"]');
await type(search, 'news');
out.hit_html = dlg().querySelector('.sp-hits').innerHTML.includes('News &lt;b&gt;');
await type(search, 'quay');
out.counted_hit = { disabled: dlg().querySelector('.sp-offer input').disabled, text: dlg().querySelector('.sp-offer-row').textContent };
await type(search, 'news');
const box = dlg().querySelector('.sp-offer input');
box.checked = true;
box.dispatchEvent(new w.Event('change', { bubbles: true }));
await click(Array.from(d.querySelectorAll('.modal-foot button')).find((b) => b.textContent.trim() === 'Add'));
out.add_body = requests[requests.length - 1];
out.added_why = row('News <b>') ? row('News <b>').children[3].textContent : null;
out.errors = errors;
console.log(JSON.stringify(out));
process.exit(0);
