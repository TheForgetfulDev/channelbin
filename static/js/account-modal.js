/* An account's settings as a form reads and sends them: the checks a save runs first and the
   request body, shared by the account page's Settings tab (account-detail.js,
   dev/changelog/2075) and the list's Add account dialog (openAddAccount below,
   dev/changelog/2077).

   1. **The password is never served back out.** Its field is blank, "leave blank to keep it",
      and its eye swaps the input's `type` so you can read WHAT YOU ARE TYPING RIGHT NOW - it is
      not §3.16's config-secret reveal, which fetches a stored value. There is no endpoint that
      returns an account password, `_is_sensitive_path()` is untouched, and a blank field keeps
      the stored password rather than clearing it (app/routes/accounts.py::_type_fields).
   2. **The client-side checks are presentation, not enforcement.** app/routes/accounts.py runs
      the same rules through `_validate_account_form`, and that is what protects the row
      (CLAUDE.md: enforcement lives server-side). The duplicate-account warning exists only
      there, because it is a question about the database.

   Depends on util.js (icon, buildModal, settingRow, settingsTierBar, colorPickerHtml,
   wireColorPicker, initLocalReveal, jsonFetch, showToastAfterLoad).
*/

/* The eye pair the secret_reveal_btn macro (templates/_macros.html) draws, for a control
   built in JS; the CSS that toggles the two is the shipped .secret-reveal-btn. `var`, like
   util.js's MOBILE_MQ: account-detail.js reads it by name, and a `const` evaluated through
   window.eval (how the jsdom harnesses load these files) stays inside that eval. */
var ACCOUNT_EYE_SVG = icon('reveal', 'eye-on') + icon('conceal', 'eye-off');  // eslint-disable-line no-var

/* First failing rule's message, or null. Mirrors _validate_account_form in
   app/routes/accounts.py, which is what actually rejects a bad save. */
function accountValidate(values) {
  if (!String(values.name || '').trim()) return 'Name is required.';
  if (values.account_type === 'm3u') {
    if (!String(values.m3u_url || '').trim()) return 'M3U URL is required.';
  } else {
    if (!String(values.base_url || '').trim()) return 'Server is required.';
    if (!String(values.username || '').trim()) return 'Username is required.';
  }
  const conn = String(values.max_connections || '').trim();
  if (conn && !(/^\d+$/.test(conn) && Number(conn) >= 1)) {
    return 'Max connections must be a positive whole number.';
  }
  return null;
}

/* The request body. An empty string means "no per-account override" for the two inherited
   settings and "keep the stored one" for the password - never "set it to blank". */
function accountPayload(values) {
  return {
    name: String(values.name || '').trim(),
    account_type: values.account_type,
    m3u_url: values.m3u_url,
    base_url: values.base_url,
    username: values.username,
    password: values.password,
    color: values.color,
    url_normalization: values.url_normalization,
    sync_interval_hours: values.sync_interval_hours,
    max_connections: values.max_connections,
    sync_enabled: !!values.sync_enabled,
    xtream_debug_override: !!values.xtream_debug_override,
    // Only a form that has the field sends it: the server leaves the end date alone when
    // the key is absent, and Add account has no such field (dev/changelog/2247).
    ...(values.exp_date_override === undefined ? {} : { exp_date_override: values.exp_date_override }),
  };
}

/* Add account (design/standard.md 4.3 and 4.14, mockup 100, dev/changelog/2077): a dialog
   holding a Settings list, Basic and Advanced at its top, posted whole to POST /api/accounts.
   `form` is the list page's #acct-add-data (routes/accounts.py::add_account_form). On success
   the account's own page opens, the words for it shown there. */
function openAddAccount(form) {
  const F = form || {};
  const gHours = F.global_sync_hours;
  const gConn = F.global_max_connections;
  const normDefault = ((F.norm_options || []).find((o) => o.value === '') || {}).label || 'Use global default';
  const providers = F.providers || [];
  const sel = (id, opts, value, name) => `<select class="form-control" id="${id}" aria-label="${escHtml(name)}">${opts.map(([v, label]) =>
    `<option value="${escHtml(String(v))}"${String(v) === String(value) ? ' selected' : ''}>${escHtml(label)}</option>`).join('')}</select>`;
  const sw = (id, on, label) => `<label class="switch"><input type="checkbox" id="${id}" aria-label="${escHtml(label)}"${on ? ' checked' : ''}><span class="knob"></span></label>`;
  const text = (id, label, extra = '') => `<input type="text" class="form-control" id="${id}" aria-label="${escHtml(label)}" ${extra}>`;
  const block = (name, rows, note = '') => `<div class="set-block"><div class="band"><span class="band-name">${escHtml(name)}</span><span class="band-n"></span></div>` +
    `${note ? `<p class="card-note sp-block-note">${note}</p>` : ''}${rows.join('')}</div>`;
  const provHint = (v) => (v === 'new'
    ? 'A new provider, made with this account on it. Pick it when you add the other accounts that reach the same backend.'
    : v ? `It follows ${escHtml((providers.find((p) => String(p.id) === v) || {}).name || '')}'s EPG order, and can share a login with the accounts on it.`
      : 'On no provider. You can put it on one later, on the Providers tab.');

  const body = document.createElement('div');
  body.className = 'setlist';
  body.dataset.view = 'basic';
  body.innerHTML = settingsTierBar('basic', 0) +
    '<p class="card-note sp-block-note">Logins and EPG sources can be added later, on the account\'s page.</p>' +
    block('What it is', [
      settingRow({ id: 'type', tier: 'basic', label: 'Account type',
        desc: 'Most providers send a server address, a username and a password: that is Xtream Codes. Pick M3U playlist if you were given one long link instead.',
        control: '<div class="tierseg" role="radiogroup" aria-label="Account type">' +
          '<button type="button" class="tierseg-opt on" data-aa-type="xtream" role="radio" aria-checked="true">Xtream Codes</button>' +
          '<button type="button" class="tierseg-opt" data-aa-type="m3u" role="radio" aria-checked="false">M3U playlist</button></div>' }),
      settingRow({ id: 'name', tier: 'basic', label: 'Name', desc: 'A friendly label, like the provider\'s name.',
        control: text('aa-name', 'Name', 'placeholder="Example: My IPTV provider"') }),
      settingRow({ id: 'provider', tier: 'basic', label: 'Provider',
        desc: 'Accounts that reach the same backend go on one provider, so they share their logins and their guides. Most people with one account leave it on None.',
        control: sel('aa-provider', [['', 'None'], ...providers.map((p) => [p.id, `${p.name} (${counted(p.accounts, 'account')})`]), ['new', 'New provider...']], '', 'Provider') +
          `<div class="fr-ctl-line" data-aa-newprov hidden>${text('aa-provname', 'New provider name', 'placeholder="The new provider\'s name"')}</div>` +
          `<div class="fr-ctl-line text-faint small" data-aa-provhint>${provHint('')}</div>` }),
    ]) +
    block('Where it connects', [
      settingRow({ id: 'base', tier: 'basic', label: 'Server',
        desc: 'The server address your provider gave you, port included if it has one. Example: <code>http://provider.com:8080</code>',
        control: text('aa-base', 'Server', 'placeholder="http://your-provider.com" spellcheck="false"') }),
      settingRow({ id: 'user', tier: 'basic', label: 'Username',
        control: text('aa-user', 'Username', 'autocomplete="off" spellcheck="false"') }),
      settingRow({ id: 'pass', tier: 'basic', label: 'Password', desc: 'The eye shows what you type here. ChannelBin never shows a stored password back.',
        // The local eye: no data-secret-path, so nothing fetches a stored value (DESIGN.md §17.4).
        control: '<span class="secret-field"><input type="password" class="form-control" id="aa-pass" autocomplete="new-password" placeholder="Password" aria-label="Password">' +
          `<button type="button" class="secret-reveal-btn" aria-label="Show what I am typing" title="Show what I am typing">${ACCOUNT_EYE_SVG}</button></span>` }),
      settingRow({ id: 'm3u', tier: 'basic', label: 'M3U URL', hide: true, desc: 'The full playlist address from your IPTV provider.',
        control: text('aa-m3u', 'M3U URL', 'placeholder="http://provider.com/get.php?username=...&amp;type=m3u_plus" spellcheck="false"') }),
      settingRow({ id: 'epg-x', tier: 'advanced', label: 'TV guide (EPG) URL',
        desc: 'Optional. An Xtream account usually brings its own guide; you can add more later under EPG sources. An XMLTV file, plain or <code>.gz</code>.',
        control: text('aa-epg-x', 'TV guide (EPG) URL', 'placeholder="http://example.com/guide.xml.gz" spellcheck="false"') }),
      settingRow({ id: 'epg-m', tier: 'basic', label: 'TV guide (EPG) URL', hide: true,
        desc: 'Optional. An M3U playlist has no guide of its own: paste the one your provider gave you, or add it later under EPG sources. An XMLTV file, plain or <code>.gz</code>.',
        control: text('aa-epg-m', 'TV guide (EPG) URL', 'placeholder="http://example.com/guide.xml.gz" spellcheck="false"') }),
    ]) +
    block('How it runs', [
      settingRow({ id: 'auto', tier: 'advanced', label: 'Automatic sync', def: 'On',
        desc: 'When it is off, nothing is fetched until you press Sync now.', control: sw('aa-auto', true, 'Automatic sync') }),
      settingRow({ id: 'hours', tier: 'advanced', label: 'Sync interval', def: `Every ${gHours} hours (Settings)`,
        desc: 'How often the channel list and guide are fetched.',
        control: sel('aa-hours', [['', `Default (${gHours}h, follows Settings)`], ...(F.sync_hours_choices || []).map((x) => [x, `Every ${x} hour${x === 1 ? '' : 's'}`])], '', 'Sync interval') }),
      settingRow({ id: 'conn', tier: 'advanced', label: 'Max simultaneous connections', def: `${gConn} (Settings)`,
        desc: 'How many streams ChannelBin may open on this account at once: recordings, health checks and previews each take one. Set it to your plan\'s limit, often 1.',
        control: `<input type="number" class="form-control" id="aa-conn" min="1" step="1" placeholder="Default (${escHtml(String(gConn))})" aria-label="Max simultaneous connections">` }),
      settingRow({ id: 'norm', tier: 'advanced', label: 'URL normalization', def: normDefault,
        desc: 'Rewrites every stream URL into one form. Only the shape changes: the address and credentials the provider supplied are kept. <span data-aa-norm-eg></span> <a href="#" data-aa-norm-table>See each form</a>.',
        control: sel('aa-norm', (F.norm_options || []).map((o) => [o.value, o.label]), '', 'URL normalization') }),
      settingRow({ id: 'check', tier: 'advanced', label: 'Test a few channels after the first sync', def: 'Off',
        desc: 'When the first sync finishes, ChannelBin test-plays up to 5 channels, one at a time, to show its stream URLs work. It opens real connections to your IPTV provider.',
        control: sw('aa-check', false, 'Test a few channels after the first sync') }),
      settingRow({ id: 'color', tier: 'advanced', label: 'Color',
        desc: 'Marks this account\'s channels in the TV Guide and the channel lists. Avoid the alert colors (red, orange, yellow, green and blue).',
        control: colorPickerHtml('aa-', F.default_color, F.default_color, F.preset_colors) }),
    ]);

  const $ = (s) => body.querySelector(s);
  let type = 'xtream';
  const readColor = wireColorPicker(body, 'aa-', F.default_color);
  initLocalReveal(body);

  // Basic or Advanced, each band's count, and the type's own rows: one set at a time, the
  // other kept as typed.
  function sync() {
    const xt = type === 'xtream';
    ['base', 'user', 'pass', 'epg-x'].forEach((id) => { $(`[data-frow="${id}"]`).hidden = !xt; });
    ['m3u', 'epg-m'].forEach((id) => { $(`[data-frow="${id}"]`).hidden = xt; });
    body.querySelectorAll('[data-aa-type]').forEach((b) => {
      const on = b.dataset.aaType === type;
      b.classList.toggle('on', on);
      b.setAttribute('aria-checked', String(on));
    });
    const rows = (el) => Array.from(el.querySelectorAll('.frow')).filter((r) => !r.hidden);
    const view = body.dataset.view;
    $('.set-note').outerHTML = settingsTierBar(view, rows(body).filter((r) => r.dataset.tier === 'advanced').length);
    body.querySelectorAll('.set-block').forEach((b) => {
      const all = rows(b).length;
      const basic = rows(b).filter((r) => r.dataset.tier !== 'advanced').length;
      b.toggleAttribute('data-tier', false);
      if (!basic) b.dataset.tier = 'advanced';
      b.querySelector('.band-n').textContent = view === 'advanced' || basic === all ? counted(all, 'setting') : `${basic} of ${all}`;
    });
    const pick = (F.norm_options || []).find((o) => o.value === $('#aa-norm').value);
    $('[data-aa-norm-eg]').innerHTML = pick && pick.example ? `Example: <code>${escHtml(pick.example)}</code>.` : '';
    const changed = (id, on) => $(`[data-frow="${id}"]`).toggleAttribute('data-changed', !!on);
    changed('auto', !$('#aa-auto').checked);
    changed('hours', $('#aa-hours').value !== '');
    changed('conn', $('#aa-conn').value.trim() !== '');
    changed('norm', $('#aa-norm').value !== '');
    changed('check', $('#aa-check').checked);
  }

  function openNormTable() {
    const rows = (F.norm_table || []).map(([label, before, after]) =>
      `<tr><td class="pc-main">${escHtml(label)}</td><td><code>${escHtml(before)}</code></td><td><code>${escHtml(after)}</code></td></tr>`).join('');
    buildModal({ title: 'URL normalization',
      body: '<p class="card-note">What each form does to a stream address spelled another way.</p>' +
        '<div class="table-scroll"><table class="tbl"><thead><tr><th>Form</th><th>Before</th><th>After</th></tr></thead>' +
        `<tbody><tr><td>Disabled</td><td>Any stream URL</td><td>Left exactly as the provider sent it</td></tr>${rows}</tbody></table></div>`,
      footer: [{ label: 'Close', class: 'btn btn-primary' }] });
  }

  body.addEventListener('click', (e) => {
    const tier = e.target.closest('[data-tier-set]');
    if (tier) { body.dataset.view = tier.dataset.tierSet === 'advanced' ? 'advanced' : 'basic'; sync(); return; }
    const t = e.target.closest('[data-aa-type]');
    if (t) { type = t.dataset.aaType; sync(); return; }
    if (e.target.closest('[data-aa-norm-table]')) { e.preventDefault(); openNormTable(); }
  });
  body.addEventListener('input', sync);
  body.addEventListener('change', (e) => {
    if (e.target.id === 'aa-provider') {
      const v = e.target.value;
      $('[data-aa-newprov]').hidden = v !== 'new';
      $('[data-aa-provhint]').innerHTML = provHint(v);
      if (v === 'new') $('#aa-provname').focus();
    }
    sync();
  });

  function values() {
    const xt = type === 'xtream';
    return {
      account_type: type, name: $('#aa-name').value, m3u_url: $('#aa-m3u').value.trim(),
      base_url: $('#aa-base').value.trim(), username: $('#aa-user').value.trim(), password: $('#aa-pass').value,
      color: readColor(), url_normalization: $('#aa-norm').value, sync_interval_hours: $('#aa-hours').value,
      max_connections: $('#aa-conn').value, sync_enabled: $('#aa-auto').checked, xtream_debug_override: false,
      epg_url: (xt ? $('#aa-epg-x') : $('#aa-epg-m')).value.trim(), stream_check: $('#aa-check').checked,
      provider: $('#aa-provider').value, provider_name: $('#aa-provname').value.trim(),
    };
  }
  // First failing rule, or null. The server runs the same rules (routes/accounts.py), and
  // its answer is what counts.
  function check(v) {
    const first = accountValidate(v);
    if (first) return first;
    if (v.account_type === 'xtream' && !v.password) return 'Password is required.';
    if (v.provider === 'new' && !v.provider_name) return 'Give the new provider a name.';
    return null;
  }

  let sending = false;
  const dlg = buildModal({
    title: 'Add account', body, tile: ['nav-accounts', 'blue'], footNote: true,
    footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Add account', class: 'btn btn-primary', onClick: () => {
        if (sending) return false;
        const v = values();
        const problem = check(v);
        dlg.footNote.textContent = problem || '';
        if (problem) return false;
        sending = true;
        const { epg_url: epgUrl, stream_check: streamCheck, provider, provider_name: providerName } = v;
        jsonFetch('/api/accounts', { method: 'POST', body: JSON.stringify({
          ...accountPayload(v), epg_url: epgUrl, stream_check: streamCheck, provider, provider_name: providerName,
        }) })
          .then((res) => {
            showToastAfterLoad(res.message, { durationMs: 10000 });
            window.location.href = res.url;  // nav-ok: the new account's page, once it exists
          })
          .catch((err) => { dlg.footNote.textContent = err.message || 'Could not add the account.'; sending = false; });
        return false;
      } },
    ],
  });
  sync();
  // On a phone the keyboard would push the tier bar under the sheet's head.
  if (!isPhone()) $('#aa-name').focus();
  return dlg;
}
