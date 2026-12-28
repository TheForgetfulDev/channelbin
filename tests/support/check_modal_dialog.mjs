/* Opens the REAL new-check dialog (static/js/check-modal.js over util.js) in jsdom and prints
   what it showed as JSON. Called by tests/test_check_modal_js.py::DialogEstimateTests, which
   owns every assertion. Faked: the network, and the schedule fields, which answer "every day in
   the maintenance window". argv: <repo root>. */
import fs from 'fs';
import { JSDOM } from 'jsdom';

const REPO = process.argv[2];
const settings = { test_duration_seconds: 5, wait_between_channels_seconds: 10, screenshots_enabled: false,
  connect_retries: 1, connect_timeout_seconds: 10, connect_retry_delay_seconds: 5 };
const PROFILES = [{ id: null, name: 'Default', settings, from_default: [] }, { id: 7, name: 'Long', settings, from_default: [] },
  { id: 8, name: 'Deleted meanwhile', settings, from_default: [] }];
const ESTIMATE = { success: true, profiles: [{ id: null, seconds: 120, accounts: 3 }, { id: 7, seconds: 601, accounts: 1 }] };
const PLAN = { success: true, window_seconds: 600, days: {} };
const settle = () => new Promise((r) => setTimeout(r, 30));

async function open(fails) {
  const dom = new JSDOM('<!doctype html><body></body>', { runScripts: 'outside-only', url: 'http://localhost/' });
  const w = dom.window;
  const asked = [];
  let planAsked = 0;
  w.matchMedia = () => ({ matches: false, addEventListener() {}, addListener() {} });
  const src = ['util.js', 'check-modal.js'].map((f) => fs.readFileSync(`${REPO}/static/js/${f}`, 'utf8')).join('\n');
  w.eval(`${src}\nwindow.openIt = openCreateCheckModal; window.setFetch = (f) => { jsonFetch = f; };`);
  w.setFetch(async (url, opts) => {
    if (url.endsWith('/window-plan')) {
      planAsked += 1;
      if (planAsked > 5) { process.stderr.write('asked for the window plan without end'); process.exit(1); }
    } else asked.push(JSON.parse(opts.body));
    if (fails) throw new Error('down');
    return url.endsWith('/window-plan') ? PLAN : ESTIMATE;
  });
  w.mountScheduleFields = () => ({ prefill() {}, setMode() {}, onChange() {}, payload: () => ({}),
    value: () => ({ useWindow: true, recurDay: 0, recurTime: '03:00' }) });
  const modal = w.openIt({ channelIds: [4, 5, 6], memberCount: 3, profiles: PROFILES });
  const text = (id) => modal.querySelector(id).textContent.replace(/\s+/g, ' ');
  const out = { before: text('#cc-readout') };
  await settle();
  Object.assign(out, { after: text('#cc-readout'), window_after: text('#cc-firstrun') });
  const pick = modal.querySelector('#cc-profile');
  pick.value = '7';
  pick.dispatchEvent(new w.Event('change', { bubbles: true }));
  Object.assign(out, { other_profile: text('#cc-readout'), window_other_profile: text('#cc-firstrun'),
    asked, plan_asked: planAsked });
  pick.value = '8';
  pick.dispatchEvent(new w.Event('change', { bubbles: true }));
  out.deleted_profile = text('#cc-readout');
  w.close();
  return out;
}

console.log(JSON.stringify({ answered: await open(false), failed: await open(true) }));
