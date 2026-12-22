/* Drives util.js's ticking rows (the `.pick-cell` click and shift-click, pickMemory) in jsdom
   and prints what it observed as JSON. Called by tests/test_ticking_rows_js.py, which owns
   every assertion - this file only reports.

   The page redraws its rows on every tick, as plain-table.js and the group page do, so a range
   that held on to the boxes it found first would click detached nodes.

   argv: <repo root>. */
import fs from 'fs';
import { JSDOM, VirtualConsole } from 'jsdom';

const [, , REPO] = process.argv;
const UTIL = fs.readFileSync(`${REPO}/static/js/util.js`, 'utf8');

const errors = [];
const run = (navType) => {
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  vc.on('error', (...a) => errors.push(`console.error: ${a.join(' ')}`));
  const dom = new JSDOM(`<!doctype html><html><head></head><body>
    <table><tbody id="list"></tbody></table></body></html>`, {
    runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/channels', virtualConsole: vc,
  });
  const w = dom.window;
  const d = w.document;
  w.performance.getEntriesByType = () => [{ type: navType }];
  w.eval(UTIL);
  const picked = new Set();
  const opened = [];
  const draw = () => {
    d.getElementById('list').innerHTML = [0, 1, 2, 3, 4, 5].map((i) => `<tr data-k="${i}">
      <td class="pick-cell"><input type="checkbox" data-k="${i}"${picked.has(i) ? ' checked' : ''}></td>
      <td class="logo">L${i}</td><td><a href="#" class="name">Channel ${i}</a></td></tr>`).join('');
  };
  draw();
  d.getElementById('list').addEventListener('change', (e) => {
    const k = Number(e.target.dataset.k);
    if (e.target.checked) picked.add(k); else picked.delete(k);
    draw();
  });
  d.getElementById('list').addEventListener('click', (e) => {
    if (e.target.closest('.logo')) opened.push('logo');
  });
  const box = (i) => d.querySelector(`input[data-k="${i}"]`);
  const cell = (i) => box(i).closest('td');
  const click = (el, shiftKey = false) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true, shiftKey }));
  return { w, d, picked, opened, box, cell, click };
};

const out = { errors };
const p = run('navigate');
// A click in the cell beside the box ticks it.
p.click(p.cell(1));
out.after_cell_click = [...p.picked].sort();
// A shift-click four rows down ticks every row between.
p.click(p.box(4), true);
await new Promise((r) => setTimeout(r, 10));
out.after_shift_range = [...p.picked].sort();
// A shift-click on the cell, not the box, unticks back up to row 2.
p.click(p.cell(2), true);
await new Promise((r) => setTimeout(r, 10));
out.after_shift_untick = [...p.picked].sort();
// A plain click on the box itself.
p.click(p.box(0));
out.after_box_click = [...p.picked].sort();

// pickMemory: kept for a Back, forgotten on any other arrival.
const mem = p.w.pickMemory('t');
mem.save([3, 5]);
const stored = p.w.sessionStorage.getItem('picks:/channels:t');
out.stored = stored;
const back = run('back_forward');
back.w.sessionStorage.setItem('picks:/channels:t', stored);
out.restored_on_back = back.w.pickMemory('t').restore();
const fresh = run('navigate');
fresh.w.sessionStorage.setItem('picks:/channels:t', stored);
out.restored_on_navigate = fresh.w.pickMemory('t').restore();
out.forgotten_after_navigate = fresh.w.sessionStorage.getItem('picks:/channels:t');
// A page that replaces the whole table on a tick (the EPG Manager) marks the element that
// stays `data-pick-list`, so the range's anchor survives the redraw.
{
  const vc = new VirtualConsole();
  vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.message}`));
  const dom = new JSDOM(`<!doctype html><html><body><div id="root" data-pick-list></div></body></html>`, {
    runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost:5000/epg-manager', virtualConsole: vc,
  });
  const w = dom.window;
  const d = w.document;
  w.performance.getEntriesByType = () => [{ type: 'navigate' }];
  w.eval(UTIL);
  const picked = new Set();
  const draw = () => {
    d.getElementById('root').innerHTML = `<table><tbody>${[0, 1, 2, 3, 4].map((i) => `<tr>
      <td class="pick-cell"><input type="checkbox" data-k="${i}"${picked.has(i) ? ' checked' : ''}></td></tr>`).join('')}</tbody></table>`;
  };
  draw();
  d.getElementById('root').addEventListener('change', (e) => {
    const k = Number(e.target.dataset.k);
    if (e.target.checked) picked.add(k); else picked.delete(k);
    draw();
  });
  const box = (i) => d.querySelector(`input[data-k="${i}"]`);
  const click = (el, shiftKey = false) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true, shiftKey }));
  click(box(1));
  click(box(3), true);
  await new Promise((r) => setTimeout(r, 10));
  out.whole_redraw_range = [...picked].sort();
}
process.stdout.write(JSON.stringify(out));
