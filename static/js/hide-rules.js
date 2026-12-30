/* Hide channels (dev/changelog/780; rebuilt on a plain table from mockup 100). The rules are
   one plain table (plain-table.js, design/standard.md 4.11): its headings sort it and + Filter
   holds Status, Type and Account. Every mutation (add, edit, delete, toggle a rule, pick
   categories) is a real request against /api/channel-hide-rules, followed by a toast and a
   page reload (the jobs.js/tags.js convention), which keeps this file from ever re-deriving
   `Channel.hidden`/`hidden_deferred` client-side: app/channel_hiding.py computes those as one
   indexed column, not something a 136,940-channel table's worth of GLOB matching should be
   re-run for in a browser.

   A materialize refusal (the save succeeded but the rule pass was refused, e.g. by database
   contention) is surfaced by the page itself: hide_rules_page() hands the pending retry down
   as `pending_materialize` and the template paints a banner naming the blocker and when it
   will retry (scheduler.py::pending_hide_materialize). The toasts below point at that banner
   rather than restating the refusal (dev/changelog/928).

   The big numbers (#hr-tiles) are server-rendered from real Channel.hidden / hidden_deferred
   aggregates. The Account filter rescopes them from the per-account split of those same
   aggregates the page hands down (renderTiles) - a sum of server numbers, never a
   re-derivation of what is hidden. The rules and the account list come from the snapshot
   embedded in window.HIDE_RULES_CONFIG at page load. */

const CFG = window.HIDE_RULES_CONFIG;
const API_BASE = '/api/channel-hide-rules';

const RULES = CFG.rules;          // page-load snapshot; a mutation reloads the page rather
                                   // than patching this, so it never goes stale mid-session
let activeWizardOverlay = null;
let lastWizKind = 'category';     // remembered across a Back navigation within one wizard session
let lastCatMode = 'pick';
let categoriesCache = null;       // all categories, every account - fetched once, reused
                                   // across every time the picker is opened this page load

// ── Generic sort helpers, for the category picker table ────────────────────────────────
function sortBy(rows, keyFn, dir) {
  const mul = dir === 'desc' ? -1 : 1;
  return rows.slice().sort((a, b) => {
    const ka = keyFn(a), kb = keyFn(b);
    if (ka < kb) return -1 * mul;
    if (ka > kb) return 1 * mul;
    return 0;
  });
}
function sortTh(col, label, sortState, extraClass) {
  const active = sortState.col === col;
  const dir = active && sortState.dir === 'desc' ? 'sort-desc' : 'sort-asc';
  return `<th class="sortable${extraClass ? ' ' + extraClass : ''}" data-sortcol="${col}">${escHtml(label)}${icon(dir, `sort-caret${active ? ' active' : ''}`)}</th>`;
}
function wireSortHeaders(root, sortState, onSort) {
  root.querySelectorAll('th.sortable').forEach(th => th.addEventListener('click', () => {
    const col = th.dataset.sortcol;
    if (sortState.col === col) sortState.dir = sortState.dir === 'asc' ? 'desc' : 'asc';
    else { sortState.col = col; sortState.dir = 'asc'; }
    onSort();
  }));
}

// ── Rules list: a plain table (design/standard.md 4.11, plain-table.js) ──────────────────
// Its headings sort it, + Filter holds Status, Type and Account, and the big numbers above
// follow what it shows. Account is a rule's own: "Account is X" lists X's rules and no others
// (a rule for every account is "Every account"), and Matches counts them on X alone.
let table = null;
const KIND_TONE = { name_glob: 'b-done', category_glob: 'b-sched', category_exact: 'b-sched', lineup_repeat: 'b-auto' };
// What a rule hides by, in the words the list and its Type filter use (mockup 100); the
// server's longer labels (CFG.targetLabels) stay the dialogs'.
const KIND_LABEL = { category_exact: 'Category', category_glob: 'Category pattern', name_glob: 'Channel name pattern',
  lineup_repeat: 'Repeated headings' };
// The rule for a lineup's repeated headings (dev/changelog/2471): its "pattern" is a number of
// names, it is for every lineup, and it counts lines of the lineups rather than channels.
const HEADINGS = 'lineup_repeat';
const HEADINGS_DEFAULT = '20';
const isHeadings = (r) => r.target === HEADINGS;
const linesWord = (n) => `${nf(n)} lineup line${n === 1 ? '' : 's'}`;
// What a rule is called where its pattern stands: a number alone would say nothing.
const ruleName = (r) => (isHeadings(r) ? `More than ${nf(parseInt(r.pattern, 10))} names on one stream` : r.pattern);

function accountById(id) { return CFG.accounts.find(a => a.id === id) || null; }
function accountLabel(accountId) { return accountId == null ? 'Every account' : ((accountById(accountId) || {}).name || `Account ${accountId}`); }

function reloadAfter(message, type) {
  showToast(message, type ? { type } : undefined);
  setTimeout(() => window.location.reload(), 1500);
}

// A save/edit/delete succeeded; `data` is the API response ({success, rule, materialized,
// refusal?}). materialized:false means the rule is saved but not yet applied - the banner
// the reload paints names the blocker and when it retries, so this only has to point at it.
function afterSave(data, successMessage) {
  if (data.materialized === false) {
    reloadAfter('Saved, but not applied to your channels yet - see the banner for why. It will retry automatically.', 'warning');
  } else {
    reloadAfter(successMessage, 'success');
  }
}

// The accounts the list is counted on: the ones "Account is" names, or, with only "is not"
// entries, every account but those. "Every account" has no counts of its own, so it adds none.
function scopeIds() {
  const mine = ((table && table.entries()) || []).filter(([k, v]) => k === 'acct' && v !== 'all');
  const is = mine.filter(([, , op]) => op !== 'not').map(([, v]) => parseInt(v, 10));
  const not = mine.filter(([, , op]) => op === 'not').map(([, v]) => parseInt(v, 10));
  if (!is.length && !not.length) return [];
  return (is.length ? is : CFG.accounts.map(a => a.id)).filter(id => !not.includes(id));
}

// What a new rule starts with in its Account box: the one account the list is filtered to.
function defaultAccountForForm() {
  const ids = scopeIds();
  return ids.length === 1 ? ids[0] : null;
}

function accountChannels(id) { return (accountById(id) || {}).channels || 0; }

// What one rule matches in the current scope. With no account picked that is the rule's own
// stored total; with accounts picked it is the stored per-account split summed over the picked
// accounts the rule reaches. `counted` false means the rule has no per-account split yet,
// which is not the same as matching nothing on those accounts.
function scopedCounts(r) {
  const ids = scopeIds();
  if (isHeadings(r)) return { counted: true, matched: r.headings.lines, deferred: 0, parts: [], scopeTotal: 0 };
  if (!ids.length) {
    return { counted: true, matched: r.match_count, deferred: r.deferred_count, parts: [],
      scopeTotal: r.account_id ? accountChannels(r.account_id) : CFG.totals.channels };
  }
  const reach = r.account_id == null ? ids : ids.filter(id => id === r.account_id);
  const scopeTotal = reach.reduce((n, id) => n + accountChannels(id), 0);
  if (!r.account_counts) return { counted: false, matched: null, deferred: 0, parts: [], scopeTotal, reach };
  const parts = reach.map((id) => {
    const c = r.account_counts[String(id)] || { matched: 0, deferred: 0 };
    return { id, matched: c.matched, deferred: c.deferred };
  });
  return { counted: true, parts, scopeTotal, reach,
    matched: parts.reduce((n, p) => n + p.matched, 0),
    deferred: parts.reduce((n, p) => n + p.deferred, 0) };
}

function matchesCellHtml(r) {
  const c = scopedCounts(r);
  if (isHeadings(r)) {
    const where = r.headings.lineups.length ? ` in ${joinLabels(r.headings.lineups)}` : '';
    const says = r.enabled ? 'hidden by this rule' : 'this rule would hide';
    return `<span class="tip-plain" data-tip="${escHtml(`${linesWord(c.matched)}${where} ${says}.\nThese are lines of your lineups, not channels, so the numbers above do not count them.`)}">${nf(c.matched)}</span><div class="small text-faint">lineup lines</div>`;
  }
  if (!c.counted) {
    return '<span class="tip-plain" data-tip="Not counted by account yet.\nIt is counted the next time your rules are applied to your channels, at the latest when an account next syncs.">-</span>';
  }
  let tip = `${nf(c.matched)} of ${nf(c.scopeTotal)} channels in scope`;
  if (c.reach) {
    tip = `${nf(c.matched)} of ${nf(c.scopeTotal)} channels on ${joinLabels(c.reach.map(accountLabel))}`;
    if (c.parts.length > 1) tip += `: ${c.parts.map(p => `${accountLabel(p.id)} ${nf(p.matched)}`).join(', ')}`;
  }
  const kept = c.deferred > 0
    ? `<div class="small text-warning tip-plain" data-tip="${nf(c.deferred)} of these are in your TV Guide or a merged channel, so they stay visible until you remove them from there.">+${nf(c.deferred)} kept visible</div>`
    : '';
  return `<span class="tip-plain" data-tip="${escHtml(tip)}">${nf(c.matched)}</span>${kept}`;
}

// The one line a phone card has for what a rule hides: the Matches column's number and its
// kept-visible note, and "Not counted yet" for a rule with no per-account split.
function phoneHidesLine(r) {
  const c = scopedCounts(r);
  if (isHeadings(r)) return `${r.enabled ? 'Hides' : 'Would hide'} ${linesWord(c.matched)}`;
  if (!c.counted) return 'Not counted by account yet';
  return `Hides ${nf(c.matched)}${c.deferred > 0 ? ` <span class="text-warning">+${nf(c.deferred)} kept visible</span>` : ''}`;
}

function ruleSwitchHtml(r) {
  return `<label class="switch tip-plain" data-tip="${r.enabled ? 'Enabled: this rule is being applied.' : 'Disabled: kept for later, not applied right now.'}"><input type="checkbox" ${r.enabled ? 'checked' : ''} data-act="toggle-rule" data-id="${r.id}" aria-label="Rule ${escHtml(ruleName(r))} enabled"><span class="knob"></span></label>`;
}

function ruleMenuHtml(r) {
  const items = r.target === 'category_exact'
    ? `<button class="menu-item danger" data-act="delete-rule" data-id="${r.id}">Delete rule</button>`
    : `<button class="menu-item" data-act="edit-rule" data-id="${r.id}">Edit</button><div class="sep"></div><button class="menu-item danger" data-act="delete-rule" data-id="${r.id}">Delete rule</button>`;
  return `<span class="menu-wrap"><button class="btn btn-sm btn-icon" data-menu aria-label="More actions for this rule">${icon('more')}</button><div class="menu pop-left">${items}</div></span>`;
}

const RULE_COLS = [
  { k: 'type', label: 'Type', sortLabel: 'Type, then pattern', cls: 'pc-chips',
    sort: r => `${Object.keys(CFG.targetLabels).indexOf(r.target)}|${r.pattern.toLowerCase()}`,
    cell: r => `<span class="badge ${KIND_TONE[r.target] || 'b-neutral'}">${escHtml(KIND_LABEL[r.target] || r.target)}</span>` +
      `<span class="pc-only">${accountPillOrAll(r)}</span><span class="pc-only">${ruleSwitchHtml(r)}</span>` },
  { k: 'pattern', label: 'Pattern', cls: 'pc-main', sort: r => ruleName(r).toLowerCase(),
    cell: r => `${isHeadings(r) ? escHtml(ruleName(r)) : `<code>${escHtml(r.pattern)}</code>`}<div class="pc-only small text-faint">${phoneHidesLine(r)}</div>` },
  { k: 'acct', label: 'Account', sort: r => (r.account_id == null ? '' : accountLabel(r.account_id).toLowerCase()),
    cell: r => accountPillOrAll(r) },
  { k: 'matches', label: 'Matches', cls: 'num', start: -1, up: 'fewest first', down: 'most first',
    tip: 'Matches.\nChannels the rule hides on the accounts in view, or lines of your lineups for repeated headings. Its number\'s tooltip says more.',
    sort: r => { const c = scopedCounts(r); return c.counted ? c.matched : null; },
    cell: r => matchesCellHtml(r) },
  { k: 'on', label: 'Enabled', start: -1, up: 'disabled first', down: 'enabled first',
    sort: r => (r.enabled ? 1 : 0), cell: r => ruleSwitchHtml(r) },
  { k: 'menu', label: '', cls: 'pc-menu row-menu', cell: r => ruleMenuHtml(r) },
];

function accountPillOrAll(r) {
  if (isHeadings(r)) return '<span class="text-faint">Every lineup</span>';
  return r.account_id == null ? '<span class="text-faint">Every account</span>' : accountPill(accountById(r.account_id) || { name: accountLabel(r.account_id) });
}

const RULE_DIMS = [
  { k: 'state', label: 'Status', values: [{ v: 'on', label: 'Enabled' }, { v: 'off', label: 'Disabled' }],
    match: (r, v) => (v === 'on') === !!r.enabled },
  { k: 'kind', label: 'Type', values: Object.keys(CFG.targetLabels).map(k => ({ v: k, label: KIND_LABEL[k] || CFG.targetLabels[k] })),
    match: (r, v) => r.target === v },
  // A rule is for every account or for one. "Account is X" lists X's own rules, and the big
  // numbers and Matches count X.
  { k: 'acct', label: 'Account',
    values: [{ v: 'all', label: 'Every account' }].concat(CFG.accounts.map(a => ({ v: String(a.id), label: a.name }))),
    match: (r, v) => (v === 'all' ? r.account_id == null : r.account_id === parseInt(v, 10)) },
];

// A rule's switch. Applying a rule re-checks every channel, so the switch says it is working
// at once rather than after the answer (dev/changelog/1946).
function onToggleRule(cb) {
  const enabled = cb.checked;
  // A row holds the switch twice, one for a desktop and one for a phone card: both move.
  const twins = () => Array.from(holder.querySelectorAll(`[data-act="toggle-rule"][data-id="${cb.dataset.id}"]`));
  twins().forEach((t) => { t.checked = enabled; });
  const send = (extra = {}) => {
    showToast(enabled ? 'Turning the rule on...' : 'Turning the rule off...',
      { type: 'busy', durationMs: 3600000 });
    return jsonFetch(`${API_BASE}/${cb.dataset.id}`,
      { method: 'PATCH', body: JSON.stringify({ enabled, ...extra }) });
  };
  const putBack = () => { twins().forEach((t) => { t.checked = !enabled; }); };   // the knob where the server has it
  send()
    .catch((err) => {
      // A rule that hides its whole scope is switched on only once the person has seen
      // how many channels that is, as the form asks before saving one.
      const p = err && err.status === 409 && err.data && err.data.preview;
      if (!(enabled && p && p.hides_everything)) throw err;
      hideToast();
      return confirmModal({
        title: 'Turn on a rule that hides everything?',
        message: `This rule matches every channel in its scope, all ${nf(p.matched)} of them. Turning it on hides them all.`,
        consequence: 'They stay on their pages, and turning the rule off shows them again.',
        confirmLabel: 'Turn on',
        danger: true,
      }).then((ok) => {
        if (!ok) { putBack(); return null; }
        return send({ confirm: true });
      });
    })
    .then((data) => {
      if (!data) return;
      if (isHeadings(data.rule)) {
        afterSave(data, enabled ? `Rule turned on. It hides ${linesWord(data.rule.headings.lines)}.`
          : 'Rule turned off. The lines it hid are listed again.');
        return;
      }
      afterSave(data, enabled
        ? `Rule turned on. Re-applying to ${nf(data.rule.match_count)} channels...`
        : 'Rule turned off. Channels it matched may become visible again.');
    })
    .catch((err) => {
      putBack();
      showToast(err.message || 'Could not change that rule.', { type: 'error' });
    });
}

function confirmDeleteRule(id) {
  const r = RULES.find(x => x.id === id);
  if (!r) return;
  confirmModal({
    title: 'Delete rule',
    message: isHeadings(r) ? 'Delete the rule for repeated headings?' : `Delete the rule ${r.pattern}?`,
    consequence: isHeadings(r) ? 'The lines it hides are listed again, unless another rule or your own hide still covers them.' : 'Channels it currently hides become visible again, unless another rule or your own hide still covers them.',
    confirmLabel: 'Delete rule',
    danger: true,
  }).then((ok) => {
    if (!ok) return;
    jsonFetch(`${API_BASE}/${id}`, { method: 'DELETE' })
      .then((data) => afterSave(data, 'Rule deleted. Re-checking affected channels...'))
      .catch((err) => showToast(err.message || 'Could not delete that rule.', { type: 'error' }));
  });
}

// ── Add rule: what do you want to hide? (mirrors clone-modal.js's openCloneTypeModal
// step-1/step-2 shape - a scope choice first, the target-specific screen second) ───────
function openAddRuleWizard() {
  formState = null;
  picker = null;
  lastWizKind = 'category';
  lastCatMode = 'pick';
  openWizStepKind();
}

function typeChoiceHtml(name, options, current) {
  return `<div class="clone-type-choice">${options.map(o => {
    const sel = current === o.value ? ' sel' : '';
    return `<label class="clone-type-opt${sel}">
      <input type="radio" name="${name}" value="${o.value}"${current === o.value ? ' checked' : ''}>
      <strong>${escHtml(o.title)}</strong><br><span class="text-muted small">${escHtml(o.meta)}</span></label>`;
  }).join('')}</div>`;
}

function openWizStepKind() {
  const state = { kind: lastWizKind };
  const body = document.createElement('div');
  function render() {
    body.innerHTML = typeChoiceHtml('hr-kind', [
      { value: 'category', title: 'Provider categories', meta: 'Hide all channels found in one or more categories.' },
      { value: 'channel', title: 'Channel names', meta: 'Hide channels that match a pattern, e.g. everything starting with "24/7".' },
      { value: 'headings', title: 'Repeated headings in a lineup', meta: 'Hide lines like "ALABAMA" or "FOOTBALL" that a lineup lists as channels but are only labels.' },
    ], state.kind);
  }
  body.addEventListener('change', (e) => { if (e.target.name === 'hr-kind') { state.kind = e.target.value; render(); } });
  const modal = buildModal({
    title: 'Add rule - what do you want to hide?',
    body,
    onClose: () => { activeWizardOverlay = null; },
    footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Continue', class: 'btn btn-primary', onClick: (close) => {
        close();
        lastWizKind = state.kind;
        if (state.kind === 'headings') {
          // There is one such rule, so with one saved this opens it.
          const have = RULES.find(isHeadings);
          if (have) openPatternForm(have);
          else openPatternForm(null, { target: HEADINGS, account_id: null, pattern: HEADINGS_DEFAULT, onBack: openWizStepKind });
        } else if (state.kind === 'channel') {
          openPatternForm(null, { target: 'name_glob', account_id: defaultAccountForForm(), onBack: openWizStepKind });
        } else {
          openCategoryModeChoice(openWizStepKind);
        }
        return false;
      } },
    ],
  });
  activeWizardOverlay = modal;
  render();
}

function openCategoryModeChoice(onBack) {
  const state = { mode: lastCatMode };
  const body = document.createElement('div');
  function render() {
    body.innerHTML = typeChoiceHtml('hr-catmode', [
      { value: 'pick', title: 'Pick specific categories', meta: 'Browse your provider categories and select the ones to hide.' },
      { value: 'pattern', title: 'Match with a pattern', meta: 'Hide every category whose name matches a pattern, e.g. "*Sports*".' },
    ], state.mode);
  }
  body.addEventListener('change', (e) => { if (e.target.name === 'hr-catmode') { state.mode = e.target.value; render(); } });
  const modal = buildModal({
    title: 'Add rule - provider categories',
    body,
    onClose: () => { activeWizardOverlay = null; },
    footer: [
      { label: 'Back', class: 'btn', onClick: (close) => { close(); onBack(); return false; } },
      { label: 'Cancel', class: 'btn' },
      { label: 'Continue', class: 'btn btn-primary', onClick: (close) => {
        close();
        lastCatMode = state.mode;
        if (state.mode === 'pick') openCategoryPicker(() => openCategoryModeChoice(onBack));
        else openPatternForm(null, { target: 'category_glob', account_id: defaultAccountForForm(), onBack: () => openCategoryModeChoice(onBack) });
        return false;
      } },
    ],
  });
  activeWizardOverlay = modal;
  render();
}

// ── Pattern form (channel-name path, and the category "match with a pattern" leaf) ─────
let formState = null;   // { editingId, target, account_id, pattern, confirmed }
let previewTimer = null;
let previewSeq = 0;     // ignore a stale preview response overtaken by a newer keystroke

function headingsFormBodyHtml() {
  return `
    <p class="preview-hint hr-lead">Some lineups put labels between their channels by listing one stream again and again under other names. This hides a stream's lines when one lineup lists it under more names than this. A line with the name your accounts use for the stream stays.</p>
    <div class="rule-form-row">
      <label><span class="fl-label">Hide when one stream has more than this many names</span>
        <input type="text" inputmode="numeric" id="rf-pattern" class="mono" autocomplete="off" value="${escHtml(formState.pattern)}">
      </label>
    </div>
    <div class="preview-section-t">What this will hide</div>
    <div class="preview-box" id="rf-preview"></div>`;
}

const NAMES_SHOWN = 6;
function namesCell(names) {
  if (!names.length) return '<span class="text-faint">None</span>';
  const more = names.length - NAMES_SHOWN;
  return `<span class="tip-plain" data-tip="${escHtml(names.join(', '))}">${escHtml(names.slice(0, NAMES_SHOWN).join(', '))}${more > 0 ? ` and ${nf(more)} more` : ''}</span>`;
}

// The preview of the headings rule: each stream over the limit with what goes and what stays,
// and first the ones left with no line at all, since a real channel could be among them.
function headingsPreviewHtml(h) {
  if (!h.streams.length) return '<div class="preview-headline">Nothing to hide</div><span class="preview-hint">No lineup lists one stream under that many names.</span>';
  const bare = h.streams.filter((s) => s.left_out);
  const bareHtml = bare.length
    ? `<div class="warn-box"><strong>${nf(bare.length)} ${bare.length === 1 ? 'channel has' : 'channels have'} no line left to be shown under:</strong> ${escHtml(joinLabels(bare.map((s) => `"${s.name}"`)))}. ${bare.length === 1 ? 'It is' : 'They are'} hidden from search. If one is a real channel, set one of its lines to always show on its lineup's page.</div>` : '';
  return `<div class="preview-headline"><span class="n">${nf(h.lines)}</span> lineup ${h.lines === 1 ? 'line' : 'lines'}${h.lineups.length ? ` in ${escHtml(joinLabels(h.lineups))}` : ''}</div>${bareHtml}
    <div class="preview-table-wrap hr-headings table-scroll"><table class="tbl">
      <thead><tr><th>Channel</th><th>Hidden</th><th>Still shown</th></tr></thead>
      <tbody>${h.streams.map((s) => `<tr><td>${escHtml(s.name)}<div class="small text-faint">${nf(s.names)} names</div></td><td data-label="Hidden">${namesCell(s.hides)}<div class="small text-faint">${linesWord(s.lines)}</div></td><td data-label="Still shown">${namesCell(s.keeps)}</td></tr>`).join('')}</tbody>
    </table></div>`;
}

function patternFormBodyHtml() {
  if (isHeadings(formState)) return headingsFormBodyHtml();
  const accOpts = [`<option value="">All accounts</option>`]
    .concat(CFG.accounts.map(a => `<option value="${a.id}" ${formState.account_id === a.id ? 'selected' : ''}>${escHtml(a.name)}</option>`));
  const exact = formState.target === 'category_exact';
  const kindLabel = formState.target === 'name_glob' ? 'Channel name pattern'
    : (exact ? 'A whole category, by its exact name' : 'Category pattern');
  const placeholder = formState.target === 'name_glob' ? 'e.g. 24/7* or *TEST*'
    : (exact ? 'The category\'s name, exactly as it is listed' : 'e.g. *Sports* or *Movies*');
  return `
    <div class="preview-section-t" style="margin:0 0 10px;">${escHtml(kindLabel)}</div>
    <div class="rule-form-row">
      <label><span class="fl-label">Account</span>
        <select id="rf-account">${accOpts.join('')}</select>
      </label>
      <label><span class="fl-label">${formState.target === 'category_exact' ? 'Category' : 'Pattern'}</span>
        <input type="text" id="rf-pattern" class="mono" autocomplete="off" spellcheck="false"
          placeholder="${placeholder}" value="${escHtml(formState.pattern)}">
      </label>
    </div>
    <div class="preview-section-t">What this WILL hide</div>
    <div class="preview-box" id="rf-preview"></div>`;
}

function wireFormInputs(onChange) {
  const accountSelect = document.getElementById('rf-account');   // not on the headings form
  if (accountSelect) accountSelect.addEventListener('change', (e) => {
    formState.account_id = e.target.value ? parseInt(e.target.value, 10) : null;
    formState.confirmed = false;
    onChange();
  });
  const patternInput = document.getElementById('rf-pattern');
  patternInput.addEventListener('input', (e) => {
    formState.pattern = e.target.value;
    formState.confirmed = false;
    previewSeq += 1;   // an answer for the pattern before this one is stale now
    clearTimeout(previewTimer);
    document.getElementById('rf-preview').innerHTML = '<span class="preview-spin"></span><span class="preview-hint">Checking...</span>';
    previewTimer = setTimeout(onChange, 300);
  });
  setTimeout(() => patternInput.focus(), 30);
}

function sampleTableHtml(items, colLabel, matchedTotal) {
  if (!items.length) return '';
  const shown = items.slice(0, 20);
  const moreRow = matchedTotal > shown.length
    ? `<tr><td class="text-faint">+${nf(matchedTotal - shown.length)} more</td></tr>` : '';
  return `<div class="preview-table-wrap table-scroll"><table class="tbl">
    <thead><tr><th>${escHtml(colLabel)}</th></tr></thead>
    <tbody>${shown.map(n => `<tr><td>${escHtml(n)}</td></tr>`).join('')}${moreRow}</tbody>
  </table></div>`;
}

// Fetches the live preview for the form's current target/account/pattern (debounced by the
// caller) and renders it. `p` is handed to onConfirmChange so the Save button can read
// hides_everything/duplicate state without a second round trip.
function renderPreview(onConfirmChange) {
  const el = document.getElementById('rf-preview');
  if (!el) return;
  if (!formState.pattern) { el.innerHTML = `<span class="preview-hint">Type a ${isHeadings(formState) ? 'number' : 'pattern'} to see what it would hide.</span>`; onConfirmChange(null); return; }
  const seq = ++previewSeq;
  jsonFetch(`${API_BASE}/preview`, { method: 'POST', body: JSON.stringify({
    target: formState.target, account_id: formState.account_id, pattern: formState.pattern }) })
    .then((data) => { if (seq === previewSeq) renderPreviewResult(data, onConfirmChange); })
    .catch((err) => {
      if (seq !== previewSeq) return;
      el.innerHTML = `<span class="preview-hint">${escHtml(err.message || 'That pattern is not valid.')}</span>`;
      onConfirmChange(null);
    });
}

function renderPreviewResult(p, onConfirmChange) {
  const el = document.getElementById('rf-preview');
  if (!el) return;
  if (p.headings) { el.innerHTML = headingsPreviewHtml(p.headings); onConfirmChange(p); return; }
  const scopeName = formState.account_id ? accountLabel(formState.account_id) : 'all accounts';
  const deferredHtml = p.deferred ? ` <span style="color:var(--warn)">(${nf(p.deferred)} kept visible)</span>` : '';
  let tablesHtml = '';
  if (p.sample && p.sample.length) {
    tablesHtml += `<div class="preview-section-t" style="margin-top:10px">Sample channels</div>${sampleTableHtml(p.sample.map(s => s.name), 'Channel name', p.matched)}`;
  }
  if (p.categories && p.categories.length) {
    tablesHtml += `<div class="preview-section-t">Categories caught</div>${sampleTableHtml(p.categories, 'Category', p.categories.length)}`;
  }
  let warnHtml = '';
  if (p.hides_everything) {
    warnHtml = `<div class="warn-box">This pattern matches every channel in scope - all ${nf(p.matched)} of them.
      <label><input type="checkbox" id="rf-confirm" ${formState.confirmed ? 'checked' : ''}> I understand - hide all ${nf(p.matched)} channels anyway.</label>
    </div>`;
  }
  // A duplicate is a hard stop (no override), so it is named right under the headline rather
  // than only in the Save button's hover title - a disabled button with no visible reason is
  // exactly the "number the user can't explain" CLAUDE.md's principle 1 rules out.
  let dupHtml = '';
  if (duplicateRuleExists()) {
    dupHtml = `<div class="dup-box">A rule for this exact pattern already exists for ${escHtml(scopeName)}. Edit or delete it from the Rules list instead of adding it again.</div>`;
  }
  // What it would hide in the lineups, which are not channel rows: a category only a lineup
  // has matches no channel above and still hides every line of it.
  const lu = p.lineups || { lines: 0 };
  const lineupHtml = lu.lines
    ? `<div class="preview-lineups"><span class="n">${nf(lu.lines)}</span> lineup ${lu.lines === 1 ? 'line' : 'lines'} (${nf(lu.channels)} ${lu.channels === 1 ? 'channel' : 'channels'}) in ${escHtml(joinLabels(lu.lineups))}</div>`
    : '';
  el.innerHTML = `<div class="preview-headline"><span class="n">${nf(p.matched)}</span> matched in ${escHtml(scopeName)} <span style="color:var(--text-faint);font-weight:400;">(${nf(p.scope_total)} channels)</span>${deferredHtml}</div>${lineupHtml}${dupHtml}${tablesHtml}${warnHtml}`;
  const confirmBox = document.getElementById('rf-confirm');
  if (confirmBox) confirmBox.addEventListener('change', (e) => { formState.confirmed = e.target.checked; onConfirmChange(p); });
  onConfirmChange(p);
}

function duplicateRuleExists() {
  return RULES.some(r => r.id !== formState.editingId && r.target === formState.target
    && r.account_id === formState.account_id && r.pattern === formState.pattern);
}

function openPatternForm(existingRule, opts) {
  opts = opts || {};
  previewSeq += 1;   // a late answer for the form before this one draws nowhere
  formState = existingRule
    ? { editingId: existingRule.id, target: existingRule.target, account_id: existingRule.account_id, pattern: existingRule.pattern, confirmed: false }
    : { editingId: null, target: opts.target || 'name_glob',
        account_id: ('account_id' in opts) ? opts.account_id : defaultAccountForForm(),
        pattern: opts.pattern || '', confirmed: false };
  const isEdit = formState.editingId != null;
  const footer = [];
  if (opts.onBack && !isEdit) footer.push({ label: 'Back', class: 'btn', onClick: (close) => { close(); opts.onBack(); return false; } });
  footer.push({ label: 'Cancel', class: 'btn' });
  footer.push({ label: isEdit ? 'Save' : 'Save rule', class: 'btn btn-primary', onClick: (close, btn) => trySaveForm(close, btn) });

  const modal = buildModal({
    title: isHeadings(formState) ? `${isEdit ? 'Edit rule' : 'Add rule'} - repeated headings` : isEdit ? 'Edit rule' : (formState.target === 'name_glob' ? 'Add rule - channel name pattern'
      : (formState.target === 'category_exact' ? 'Add rule - a whole category' : 'Add rule - category pattern')),
    body: patternFormBodyHtml(),
    onClose: () => { activeWizardOverlay = null; },
    footer,
  });
  activeWizardOverlay = modal;
  const saveBtn = modal.querySelector('.modal-foot .btn-primary');
  const updateSaveState = (p) => {
    if (saveBtn.dataset.running) return;
    const dup = duplicateRuleExists();
    const badNumber = isHeadings(formState) && !/^\s*0*[1-9]\d{0,8}\s*$/.test(formState.pattern);
    saveBtn.disabled = !formState.pattern || badNumber || dup || (p && p.hides_everything && !formState.confirmed);
    saveBtn.title = dup ? 'That rule already exists.' : '';
  };
  wireFormInputs(() => renderPreview(updateSaveState));
  renderPreview(updateSaveState);
}

// What a saved rule reaches, for its toast: channels, and the lineup lines when it hides any.
function savedReach(preview) {
  const p = preview || {};
  if (p.headings) return linesWord(p.headings.lines);
  const lines = p.lineups ? p.lineups.lines : 0;
  const channels = `${nf(p.matched || 0)} channel${p.matched === 1 ? '' : 's'}`;
  return lines ? `${channels} and ${nf(lines)} lineup line${lines === 1 ? '' : 's'}` : channels;
}

// Always returns false: closing is this function's own job (only on a successful save),
// never buildModal's automatic one, so a failed save leaves the form open to fix and retry.
function trySaveForm(closeFn, btn) {
  if (!formState.pattern) return false;
  if (duplicateRuleExists()) { showToast('That rule already exists.', { type: 'error' }); return false; }
  const isEdit = formState.editingId != null;
  const payload = { target: formState.target, account_id: formState.account_id, pattern: formState.pattern };
  if (formState.confirmed) payload.confirm = true;
  const url = isEdit ? `${API_BASE}/${formState.editingId}` : API_BASE;
  runFromDialog(btn, 'Saving', (onJob) => jsonFetch(url, { method: isEdit ? 'PATCH' : 'POST', body: JSON.stringify(payload), onJob }))
    .then((data) => {
      closeFn();
      afterSave(data, isEdit ? 'Rule updated.' : `Rule saved. Re-applying to ${savedReach(data.preview)}...`);
    })
    .catch((err) => {
      if (!err.shown) showToast(err.message || 'Could not save that rule.', { type: 'error' });
    });
  return false;
}

// ── Category picker (the "pick specific categories" leaf) - Provider Categories,
// sortable, filterable by account, and switchable between a flat list and groups ───────
//
// Whether a category is already hidden is the server's answer (app/channel_hiding.py's own
// GLOB matching, via category_list()'s `hidden`/`hidden_reason`), never re-derived here - a
// hidden category simply never reaches `picker.rows`, so every row the picker draws is free
// to pick. `picker.leftOut` is how many were left off, shown above the controls.
let picker = null;   // { onBack, search, sort: {col, dir}, picked: Set<'accountId|name'>, view,
                     //   accounts: Set<accountId string>, openGroups: Set<prefix string>, rows,
                     //   groupSort: {k, dir}, leftOut }
let pickerAfterChange = () => {};

function hasWildcardChars(text) { return /[*?[]/.test(text); }

// SQLite GLOB -> RegExp - the search box's own matcher, never the picker's authority for
// what is hidden (that is the server's, via category_list()). * = any run, ? = one char,
// [...] = a character class, case-sensitive, anchored to the whole string.
function globToRegExp(pattern) {
  let out = '';
  for (let i = 0; i < pattern.length; i++) {
    const c = pattern[i];
    if (c === '*') { out += '.*'; continue; }
    if (c === '?') { out += '.'; continue; }
    if (c === '[') {
      let j = i + 1, cls = '[';
      if (pattern[j] === '^' || pattern[j] === '!') { cls += '^'; j++; }
      while (j < pattern.length && pattern[j] !== ']') { cls += pattern[j]; j++; }
      cls += ']';
      out += cls;
      i = j;
      continue;
    }
    out += c.replace(/[.*+^${}()|[\]\\]/g, '\\$&');
  }
  return new RegExp('^' + out + '$');
}

function categoryMatchesSearch(name, text) {
  if (!text) return true;
  if (hasWildcardChars(text)) {
    try { return globToRegExp(text).test(name); } catch (e) { /* fall through */ }
  }
  return name.toLowerCase().includes(text.toLowerCase());
}

function prefixOf(name) {
  const m = name.match(/^([^|:]{1,14}[|:]\s?)/);
  if (m) return m[1];
  const w = name.trim().split(/\s+/)[0];
  return w || '(other)';
}

function loadCategories() {
  if (categoriesCache) return Promise.resolve(categoriesCache);
  return jsonFetch(`${API_BASE}/categories`).then((data) => { categoriesCache = data.categories; return categoriesCache; });
}

function pickerRows() {
  let rows = picker.rows;
  if (picker.accounts.size) rows = rows.filter(r => picker.accounts.has(String(r.account_id)));
  if (picker.search) rows = rows.filter(r => categoryMatchesSearch(r.category_name, picker.search));
  return rows;
}

function pickerRowKey(row) { return `${row.account_id}|${row.category_name}`; }
function splitPickerKey(key) {
  const idx = key.indexOf('|');
  return [key.slice(0, idx), key.slice(idx + 1)];
}

const CAT_SORT_KEYS = {
  category_name: r => r.category_name.toLowerCase(),
  account: r => accountLabel(r.account_id).toLowerCase(),
  channel_count: r => r.channel_count,
};

// Every row the picker draws is already free to pick - a category an enabled rule hides
// never reaches `picker.rows` (see loadCategories/showPickerModal below).
function pickerRowHtml(row) {
  const key = pickerRowKey(row);
  return `<tr>
    <td class="cat-check-cell"><input type="checkbox" ${picker.picked.has(key) ? 'checked' : ''} data-act="pick-cat" data-key="${escHtml(key)}"></td>
    <td class="cat-name-cell mono" title="${escHtml(row.category_name)}">${escHtml(row.category_name)}</td>
    <td class="muted small">${escHtml(accountLabel(row.account_id))}</td>
    <td class="num">${nf(row.channel_count)}</td>
    <td class="cat-actions-cell"><button type="button" class="btn btn-sm" data-editpattern="${escHtml(key)}">Edit as pattern</button></td>
  </tr>`;
}

function categoryPickerTableHtml(rows) {
  if (!rows.length) return '<div class="cat-empty">No categories match that search.</div>';
  const sorted = sortBy(rows, CAT_SORT_KEYS[picker.sort.col] || CAT_SORT_KEYS.category_name, picker.sort.dir);
  return `<div class="table-scroll cat-list-scroll"><table class="tbl">
    <thead><tr>
      <th></th>
      ${sortTh('category_name', 'Category', picker.sort)}
      ${sortTh('account', 'Account', picker.sort)}
      ${sortTh('channel_count', 'Channels', picker.sort, 'num')}
      <th></th>
    </tr></thead>
    <tbody>${sorted.map(pickerRowHtml).join('')}</tbody>
  </table></div>`;
}

// The Grouped view's own Sort for the groups themselves, apart from the column sort inside
// each group above. Name ignores case; "(other)" - the catch-all prefixOf() falls back to
// for a category with no real first word - sorts last whichever direction is picked, since
// it is not a real group to compare alphabetically.
const GROUP_SORT_KEYS = [
  { k: 'name', label: 'Group name', start: 1, up: 'A to Z', down: 'Z to A' },
  { k: 'category_count', label: 'Categories', start: -1, up: 'fewest first', down: 'most first' },
  { k: 'channel_count', label: 'Channels', start: -1, up: 'fewest first', down: 'most first' },
];

function compareGroups(a, b, k, dir) {
  if (k === 'name') {
    const la = a[0].trim() || '(other)', lb = b[0].trim() || '(other)';
    const aOther = la === '(other)', bOther = lb === '(other)';
    if (aOther !== bOther) return aOther ? 1 : -1;
    const la2 = la.toLowerCase(), lb2 = lb.toLowerCase();
    return la2 < lb2 ? -1 * dir : la2 > lb2 ? 1 * dir : 0;
  }
  const val = ([, grows]) => k === 'category_count' ? grows.length : grows.reduce((s, r) => s + r.channel_count, 0);
  return (val(a) - val(b)) * dir;
}

function categoryPickerGroupedHtml(rows) {
  const groups = new Map();
  for (const row of rows) {
    const p = prefixOf(row.category_name);
    if (!groups.has(p)) groups.set(p, []);
    groups.get(p).push(row);
  }
  const { k, dir } = picker.groupSort;
  const ordered = Array.from(groups.entries()).sort((a, b) => compareGroups(a, b, k, dir));
  return `<div>${ordered.map(([prefix, grows], i) => {
    const total = grows.reduce((s, r) => s + r.channel_count, 0);
    const gid = 'pg' + i;
    const isOpen = picker.openGroups.has(prefix);
    return `<div class="cat-group${isOpen ? ' open' : ''}" id="${gid}">
      <div class="cat-group-head" data-toggle="${gid}" data-prefix="${escHtml(prefix)}">
        <span class="cat-group-caret">${icon('expand')}</span>
        <span class="cat-group-name">${escHtml(prefix.trim() || '(other)')}</span>
        <span class="cat-group-meta">${grows.length} categor${grows.length === 1 ? 'y' : 'ies'} &middot; ${nf(total)} channels</span>
        <button class="btn btn-sm" data-hideall="${escHtml(prefix)}">Hide all ${icon('forward')}</button>
      </div>
      <div class="cat-group-body">${categoryPickerTableHtml(grows)}</div>
    </div>`;
  }).join('')}</div>`;
}

function pickerLeftOutHtml() {
  if (!picker.leftOut) return '';
  return `<div class="picker-left-out">${nf(picker.leftOut)} categor${picker.leftOut === 1 ? 'y' : 'ies'} already hidden aren't listed.</div>`;
}

function pickerToolbarHtml() {
  return `<div class="picker-toolbar">
    <input class="search cat-search" id="pk-search" type="text" placeholder="Search categories - try a pattern like *Sports*" value="${escHtml(picker.search)}">
    <button class="btn btn-sm" id="pk-select-all" type="button">Select all visible</button>
    <button class="btn btn-sm" id="pk-clear" type="button">Clear selection</button>
    <span class="picked-count">${picker.picked.size} selected</span>
  </div>`;
}

// Flat is the default view.
function pickerViewToggleHtml() {
  return `<div class="seg-toggle" id="pk-view-toggle">
    <button type="button" class="seg-btn${picker.view === 'flat' ? ' active' : ''}" data-view="flat">Flat list</button>
    <button type="button" class="seg-btn${picker.view === 'grouped' ? ' active' : ''}" data-view="grouped">Grouped</button>
  </div>`;
}

function pickerAccountFilterHtml() {
  const opts = CFG.accounts.map(a => ({ v: String(a.id), label: a.name }));
  return `<div class="scope-row picker-scope-row">
    <div class="scope-label">Account</div>
    <div class="scope-pills">${opts.map(o => `<button type="button" class="scope-pill${picker.accounts.has(o.v) ? ' active' : ''}" data-pkacc="${o.v}">${escHtml(o.label)}</button>`).join('')}</div>
  </div>`;
}

// The groups' own Sort button, shown only in Grouped view.
function pickerGroupSortRowHtml() {
  return `<div class="menu-wrap picker-group-sort-row" id="pk-group-sort-row" style="display:${picker.view === 'grouped' ? '' : 'none'}">
    <button type="button" class="btn btn-sm sort-btn" id="pk-group-sort-btn" data-menu>Sort</button>
    <div class="menu" id="pk-group-sort-menu"></div>
  </div>`;
}

function categoryPickerBodyHtml() {
  return `${pickerLeftOutHtml()}${pickerViewToggleHtml()}${pickerAccountFilterHtml()}${pickerToolbarHtml()}${pickerGroupSortRowHtml()}<div id="pk-table-wrap"></div>`;
}

function wirePickerViewToggle() {
  document.querySelectorAll('#pk-view-toggle .seg-btn').forEach(btn => btn.addEventListener('click', () => {
    picker.view = btn.dataset.view;
    document.querySelectorAll('#pk-view-toggle .seg-btn').forEach(b => b.classList.toggle('active', b.dataset.view === picker.view));
    const sortRow = document.getElementById('pk-group-sort-row');
    if (sortRow) sortRow.style.display = picker.view === 'grouped' ? '' : 'none';
    rerenderPickerTable();
  }));
}

function wirePickerGroupSort() {
  const btnEl = document.getElementById('pk-group-sort-btn');
  const menuEl = document.getElementById('pk-group-sort-menu');
  if (!btnEl || !menuEl) return;
  createSortMenu({
    btnEl, menuEl, keys: GROUP_SORT_KEYS, state: picker.groupSort,
    onChange: (state) => { picker.groupSort = state; rerenderPickerTable(); },
  });
}

function wirePickerAccountFilter() {
  document.querySelectorAll('.picker-scope-row .scope-pill').forEach(btn => btn.addEventListener('click', () => {
    const v = btn.dataset.pkacc;
    if (picker.accounts.has(v)) picker.accounts.delete(v); else picker.accounts.add(v);
    btn.classList.toggle('active');
    rerenderPickerTable();
  }));
}

function pickSaveLabel() { return picker.picked.size ? `Save ${picker.picked.size} rule${picker.picked.size === 1 ? '' : 's'}` : 'Save'; }

function wirePickerToolbar(afterChange) {
  pickerAfterChange = afterChange;
  document.getElementById('pk-search').addEventListener('input', (e) => {
    picker.search = e.target.value;
    rerenderPickerTable();
  });
  document.getElementById('pk-select-all').addEventListener('click', () => {
    pickerRows().forEach(row => picker.picked.add(pickerRowKey(row)));
    rerenderPickerTable();
  });
  document.getElementById('pk-clear').addEventListener('click', () => {
    picker.picked.clear();
    rerenderPickerTable();
  });
}

function wirePickerTableEvents() {
  const root = document.getElementById('pk-table-wrap');
  wireSortHeaders(root, picker.sort, () => rerenderPickerTable());
  root.querySelectorAll('[data-act="pick-cat"]').forEach(cb => cb.addEventListener('change', () => {
    if (cb.checked) picker.picked.add(cb.dataset.key); else picker.picked.delete(cb.dataset.key);
    rerenderPickerTable();
  }));
  root.querySelectorAll('[data-toggle]').forEach(h => h.addEventListener('click', (e) => {
    if (e.target.closest('[data-hideall]')) return;
    const prefix = h.dataset.prefix;
    if (picker.openGroups.has(prefix)) picker.openGroups.delete(prefix); else picker.openGroups.add(prefix);
    document.getElementById(h.dataset.toggle).classList.toggle('open');
  }));
  root.querySelectorAll('[data-hideall]').forEach(b => b.addEventListener('click', (e) => {
    e.stopPropagation();
    const prefix = b.dataset.hideall;
    if (activeWizardOverlay) activeWizardOverlay.closeModal();
    openPatternForm(null, { target: 'category_glob', account_id: null, pattern: prefix + '*',
                            onBack: () => showPickerModal() });
  }));
  root.querySelectorAll('[data-editpattern]').forEach(b => b.addEventListener('click', (e) => {
    e.stopPropagation();
    const [accIdStr, name] = splitPickerKey(b.dataset.editpattern);
    if (activeWizardOverlay) activeWizardOverlay.closeModal();
    openPatternForm(null, { target: 'category_glob', account_id: parseInt(accIdStr, 10), pattern: name,
                            onBack: () => showPickerModal() });
  }));
}

function rerenderPickerTable() {
  const rows = pickerRows();
  document.getElementById('pk-table-wrap').innerHTML = picker.view === 'grouped'
    ? categoryPickerGroupedHtml(rows) : categoryPickerTableHtml(rows);
  wirePickerTableEvents();
  const countEl = document.querySelector('.picked-count');
  if (countEl) countEl.textContent = `${picker.picked.size} selected`;
  pickerAfterChange();
}

// Closes immediately (matching the bulk-action convention elsewhere in the app) and reports
// once every request settles. Independent POSTs rather than one batch call: the API creates
// one rule at a time, and Promise.allSettled means one category that turns out to already be
// a duplicate does not stop the rest of the picked selection from saving.
function savePickerSelections(close) {
  if (!picker.picked.size) return false;
  const keys = Array.from(picker.picked);
  const reqs = keys.map((key) => {
    const [accIdStr, name] = splitPickerKey(key);
    return jsonFetch(API_BASE, { method: 'POST', body: JSON.stringify({
      target: 'category_exact', account_id: parseInt(accIdStr, 10), pattern: name }) });
  });
  close();
  Promise.allSettled(reqs).then((results) => {
    const ok = results.filter(r => r.status === 'fulfilled').length;
    const failed = results.length - ok;
    const anyRefused = results.some(r => r.status === 'fulfilled' && r.value.materialized === false);
    if (!ok) { showToast('Could not save any of those categories.', { type: 'error' }); return; }
    const msg = `${ok} categor${ok === 1 ? 'y' : 'ies'} hidden.` + (failed ? ` ${failed} could not be saved.` : '');
    if (anyRefused) reloadAfter(`${msg} Some rules were not applied to your channels yet - see the banner for why.`, 'warning');
    else reloadAfter(msg, failed ? 'warning' : 'success');
  });
  return true;
}

// Builds the modal from the current `picker` state without resetting it, so a Back from the
// pattern form (reached by "Edit as pattern" or "Hide all") returns to the same search, view,
// account filter, both sorts and ticks the person left - rather than a fresh picker.
function showPickerModal() {
  const footer = [];
  if (picker.onBack) footer.push({ label: 'Back', class: 'btn', onClick: (close) => { close(); picker.onBack(); return false; } });
  footer.push({ label: 'Cancel', class: 'btn' });
  footer.push({ label: 'Save', class: 'btn btn-primary', onClick: (close) => savePickerSelections(close) });
  const modal = buildModal({
    title: 'Add rule - pick categories',
    body: '<span class="preview-spin"></span><span class="preview-hint">Loading categories...</span>',
    onClose: () => { activeWizardOverlay = null; }, footer,
  });
  activeWizardOverlay = modal;
  const saveBtn = modal.querySelector('.modal-foot .btn-primary');
  saveBtn.disabled = true;
  const updateSaveBtn = () => {
    saveBtn.textContent = pickSaveLabel();
    saveBtn.disabled = picker.picked.size === 0;
  };
  loadCategories().then((all) => {
    const visible = all.filter(r => !r.hidden);
    picker.rows = visible;
    picker.leftOut = all.length - visible.length;
    modal.querySelector('.modal-body').innerHTML = categoryPickerBodyHtml();
    wirePickerToolbar(updateSaveBtn);
    wirePickerViewToggle();
    wirePickerAccountFilter();
    wirePickerGroupSort();
    rerenderPickerTable();
    updateSaveBtn();
  }).catch((err) => {
    modal.querySelector('.modal-body').innerHTML = `<span class="preview-hint">${escHtml(err.message || 'Could not load categories.')}</span>`;
  });
}

function openCategoryPicker(onBack) {
  picker = { onBack, search: '', sort: { col: 'category_name', dir: 'asc' }, picked: new Set(),
            view: 'flat', accounts: new Set(), openGroups: new Set(), rows: [],
            groupSort: { k: 'name', dir: 1 }, leftOut: 0 };
  showPickerModal();
}

// ── Boot ──────────────────────────────────────────────────────────────────────
document.getElementById('hr-add-btn').addEventListener('click', () => openAddRuleWizard());

// The big numbers follow the account the list is filtered to: every account with none picked,
// else the picked accounts' own counts summed. "Rules enabled" counts the rules the list is
// showing, so it always agrees with the table.
function renderTiles(shown) {
  const ids = scopeIds();
  const t = ids.length
    ? ids.reduce((acc, id) => {
      const a = accountById(id) || {};
      return { channels: acc.channels + (a.channels || 0), hidden: acc.hidden + (a.hidden || 0),
        deferred: acc.deferred + (a.deferred || 0) };
    }, { channels: 0, hidden: 0, deferred: 0 })
    : CFG.totals;
  const sub = ids.length ? `channels on ${joinLabels(ids.map(accountLabel))}` : 'channels on every account';
  const set = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
  set('hr-t-hidden', nf(t.hidden));
  set('hr-t-hidden-s', sub);
  set('hr-t-rules-on', String(shown.filter(r => r.enabled).length));
  set('hr-t-rules', String(shown.length));
  set('hr-t-rules-s', shown.length === RULES.length ? 'every rule' : 'the rules the list shows');
  set('hr-t-deferred', nf(t.deferred));
  set('hr-t-offered', nf(t.channels - t.hidden));
  set('hr-t-offered-s', sub);
  const tile = document.getElementById('hr-t-deferred-tile');
  if (tile) tile.classList.toggle('warn', t.deferred > 0);
}

const holder = document.getElementById('rules-section');
table = createPlainTable({
  el: holder, rows: RULES, key: r => r.id, noun: 'rule', per: 100,
  rowCls: r => (r.enabled ? '' : 'row-dim'),
  search: { hint: 'Find a rule by its pattern', text: r => (isHeadings(r) ? `${KIND_LABEL[HEADINGS]} ${ruleName(r)}` : r.pattern) },
  dims: RULE_DIMS, sort: { k: 'type', dir: 1 }, cols: RULE_COLS,
  empty: `<div class="empty-state">${iconTile('nav-hide-rules', 'violet')}<b>No rules yet</b><span>Add rule makes one.</span></div>`,
  onPaint: renderTiles,
});

holder.addEventListener('change', (e) => {
  const cb = e.target.closest('[data-act="toggle-rule"]');
  if (cb) onToggleRule(cb);
});
function runRuleAct(act, id) {
  if (act === 'edit-rule') openPatternForm(RULES.find(x => x.id === id));
  else if (act === 'delete-rule') confirmDeleteRule(id);
}
holder.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-act="edit-rule"], [data-act="delete-rule"]');
  if (btn) runRuleAct(btn.dataset.act, parseInt(btn.dataset.id, 10));
});
// On a phone a row's menu is the bottom sheet, as on every rebuilt list (util.js openMenuSheet).
holder.addEventListener('click', (e) => {
  const btn = e.target.closest('td.pc-menu [data-menu]');
  if (!btn || !isPhone()) return;
  e.preventDefault();
  e.stopPropagation();
  closeMenus();
  const rule = RULES.find(x => x.id === parseInt(btn.closest('tr').dataset.key, 10));
  openMenuSheet(btn.parentElement.querySelector('.menu'), {
    title: rule ? rule.pattern : '',
    onAct: (act, copy) => runRuleAct(act, parseInt(copy.dataset.id, 10)),
  });
}, true);

// A link from another page can open the new-rule form filled in (hide_rules_page()'s
// `prefill`): "Hide this category..." on a lineup category's page. The form shows what the
// rule would hide and waits for Save. The address loses its parameters at once, so the
// reload every save ends in does not open the form again.
if (CFG.prefill) {
  history.replaceState(null, '', window.location.pathname);
  openPatternForm(null, { target: CFG.prefill.target, pattern: CFG.prefill.pattern,
    account_id: CFG.prefill.account_id });
}
