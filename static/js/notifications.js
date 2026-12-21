(() => {
  /* The Alerts page's Notifications tab (templates/notifications_settings.html, mockup 106,
     dev/changelog/2136).

     - Services: a row each (design/standard.md 4.9), opened in an Edit dialog; Send test on the
       row, Remove in its menu, Add a service in the card's head listing names only. One writer,
       renderServices(), draws the rows, the count and the Add menu from SVC, so the three cannot
       describe different sets (DESIGN.md 15.7).
     - Delivery: server-rendered field rows under Basic and Advanced, each saved on its change.
     - Each kind of alert: a plain table (plain-table.js). Its switch and its push save as they
       change, sending only what changed, so a kind hidden from the Alerts page or the bell while
       this tab was open stays hidden (dev/changelog/2135). A switch never moves its row: the
       row's cells are rewritten in place, and the order and filters catch up on the next draw. */
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  const BOOT = readBootJson('notif-boot');
  if (!BOOT) return;

  const SVC = BOOT.services;            // key -> {label, hint, enabled, url, added, broken, rate_limit_seconds}
  const KINDS = BOOT.routing;           // alert type -> {label, desc, severity, in_app, push_services}
  const SEV = BOOT.severities;          // severity -> [word, chip class], the most serious first
  const SEV_ORDER = Object.keys(SEV);
  const ALL = Object.keys(SVC);

  const toast = (msg, isError) =>
    showToast(msg, { type: isError ? 'error' : 'success', durationMs: isError ? 6000 : 2500 });
  const addedServices = () => ALL.filter((k) => SVC[k].added);
  const enabledServices = () => ALL.filter((k) => SVC[k].enabled);

  /* ── Services ─────────────────────────────────────────────────────────────── */
  function stateChip(s) {
    if (s.broken) return '<span class="badge b-fail">Broken</span>';
    return s.enabled ? '<span class="badge b-done">On</span>' : '<span class="badge b-neutral">Off</span>';
  }

  function windowLine(s) {
    if (s.rate_limit_seconds === null || s.rate_limit_seconds === undefined) {
      return `Push window: ${BOOT.rate_limit} s, the default`;
    }
    return s.rate_limit_seconds === 0 ? 'Push window: none, each alert at once' : `Push window: ${s.rate_limit_seconds} s`;
  }

  function svcRowHtml(key) {
    const s = SVC[key];
    const name = escHtml(s.label);
    const chip = stateChip(s);
    return `<div class="band-row h-row nt-svc" data-svc="${escHtml(key)}">
      <div class="row-lead">${iconTile('nav-alerts', 'blue')}</div>
      <div class="row-main">
        <div class="row-name">${name}</div>
        <div class="row-sub">${escHtml(windowLine(s))}</div>
        ${s.broken ? '<div class="row-note bad">Its address is still the example one, so nothing is pushed to it.</div>' : ''}
      </div>
      <div class="row-chips pc-only">${chip}</div>
      <div class="row-acts">
        <span class="pc-desk">${chip}</span>
        <button type="button" class="btn btn-sm" data-act="test">Send test</button>
        <span class="menu-wrap row-menu">
          <button type="button" class="btn btn-sm btn-icon" data-menu aria-label="More for ${name}">${icon('more')}</button>
          <div class="menu">
            <button type="button" class="menu-item" data-act="edit">Edit</button>
            <div class="sep"></div>
            <button type="button" class="menu-item danger" data-act="remove">Remove</button>
          </div>
        </span>
      </div>
    </div>`;
  }

  function renderServices() {
    const added = addedServices();
    const left = ALL.filter((k) => !SVC[k].added);
    $('#nt-svc-n').textContent = added.length ? String(added.length) : '';
    $('#nt-svc-rows').innerHTML = added.length ? added.map(svcRowHtml).join('')
      : `<div class="empty-state">${iconTile('nav-alerts', 'blue')}<b>No services yet</b>` +
        '<span>Add one to have alerts pushed to your phone or email.</span></div>';
    $('#nt-add').innerHTML = left.length
      ? `<button type="button" class="btn btn-sm" data-menu>${icon('add')} Add a service</button>` +
        `<div class="menu">${left.map((k) => `<button type="button" class="menu-item" data-svc-add="${escHtml(k)}">${escHtml(SVC[k].label)}</button>`).join('')}</div>`
      : `<button type="button" class="btn btn-sm" disabled>${icon('add')} Every service is added</button>`;
  }

  // Edit (or add) one service: on or off, its Apprise address, its own push window.
  function openService(key, adding) {
    const s = SVC[key];
    const on = adding ? true : s.enabled;
    const rl = s.rate_limit_seconds === null || s.rate_limit_seconds === undefined ? '' : s.rate_limit_seconds;
    const body = '<div class="nt-dlg">' +
      (s.broken ? '<div class="notice notice-warn">This address is still the example one, so nothing is pushed. Paste the real one.</div>' : '') +
      settingRow({ label: 'On', desc: 'Pushes go to it while it is on.', tier: 'basic',
        control: `<label class="switch"><input type="checkbox" data-f="enabled"${on ? ' checked' : ''} aria-label="${escHtml(s.label)} is on"><span class="knob"></span></label>` }) +
      settingRow({ label: 'Apprise address', desc: `For example: <code>${escHtml(s.hint)}</code>`, tier: 'basic',
        control: `<div class="secret-field"><input type="text" data-f="url" value="${escHtml(adding ? '' : s.url)}" placeholder="${escHtml(s.hint)}" aria-label="Apprise address" autocomplete="off"></div>` }) +
      settingRow({ label: 'Push window (seconds)', desc: `Blank uses the default, ${BOOT.rate_limit} s. 0 sends each alert at once.`, tier: 'basic',
        control: `<input type="number" data-f="rate" min="0" max="3600" value="${escHtml(String(rl))}" placeholder="${BOOT.rate_limit}" aria-label="Push window in seconds">` }) +
      '</div>';
    const overlay = buildModal({
      title: `${adding ? 'Add' : 'Edit'} ${s.label}`,
      tile: ['nav-alerts', 'blue'],
      body,
      footer: [
        { label: 'Cancel', class: 'btn' },
        { label: 'Save', class: 'btn btn-primary', onClick: (close) => saveService(key, overlay, close) },
      ],
    });
    // The eyeball only where an address is stored (.claude/rules/config.md), cloned from the macro.
    const tpl = $('#reveal-tpl');
    if (tpl && !adding && s.url) {
      const btn = tpl.content.firstElementChild.cloneNode(true);
      btn.dataset.secretPath = `notifications.services.${key}.url`;
      $('.secret-field', overlay).appendChild(btn);
      initSecretReveal(overlay);
    }
  }

  function saveService(key, overlay, close) {
    const enabled = $('[data-f="enabled"]', overlay).checked;
    const url = $('[data-f="url"]', overlay).value.trim();
    const raw = $('[data-f="rate"]', overlay).value.trim();
    const rate = raw === '' ? null : Number(raw);
    if (!url && (enabled || !SVC[key].added)) { toast('Paste its Apprise address first.', true); return; }
    if (rate !== null && (!Number.isInteger(rate) || rate < 0)) { toast('The push window is a whole number of seconds.', true); return; }
    jsonFetch(`/api/notifications/services/${encodeURIComponent(key)}`, {
      method: 'POST', body: JSON.stringify({ enabled, url, rate_limit_seconds: rate }),
    }).then(() => {
      close();
      const s = SVC[key];
      // An address left as it loaded is the masked stored one: a Broken service is still broken.
      Object.assign(s, { enabled, url, rate_limit_seconds: rate, added: enabled || !!url,
        broken: s.broken && enabled && (url === s.url || url === s.hint) });
      renderServices();
      repaintPush();
      toast(`${s.label} saved`);
    }).catch((e) => toast(e.message || 'Could not save the service', true));
  }

  function testService(key) {
    jsonFetch(`/api/notifications/services/${encodeURIComponent(key)}/test`, { method: 'POST' })
      .then(() => toast(`Test sent through ${SVC[key].label}`))
      .catch((e) => toast(e.message || 'The test did not go through', true));
  }

  function removeService(key) {
    const label = SVC[key].label;
    confirmModal({
      title: `Remove ${label}?`,
      message: `${label} leaves this list and its address is cleared.`,
      consequence: 'No kind of alert pushes to it after that. Turning it off instead keeps the address.',
      confirmLabel: 'Remove', danger: true,
    }).then((ok) => {
      if (!ok) return;
      jsonFetch(`/api/notifications/services/${encodeURIComponent(key)}`, { method: 'DELETE' })
        .then(() => {
          SVC[key] = { ...SVC[key], enabled: false, url: '', added: false, broken: false };
          // The server prunes the stored push lists in the same save; mirror it here so the
          // table and config.yaml cannot disagree about where a kind pushes.
          Object.values(KINDS).forEach((r) => { r.push_services = r.push_services.filter((x) => x !== key); });
          renderServices();
          repaintPush();
          toast(`${label} removed`);
        })
        .catch((e) => toast(e.message || 'Could not remove the service', true));
    });
  }

  function runServiceAct(act, key) {
    if (act === 'edit') openService(key, false);
    else if (act === 'test') testService(key);
    else if (act === 'remove') removeService(key);
  }

  const svcCard = $('#nt-svcs');
  svcCard.addEventListener('click', (e) => {
    const add = e.target.closest('[data-svc-add]');
    if (add) { closeMenus(); openService(add.dataset.svcAdd, true); return; }
    const row = e.target.closest('.nt-svc');
    if (!row) return;
    const act = e.target.closest('[data-act]');
    if (act) { closeMenus(); runServiceAct(act.dataset.act, row.dataset.svc); return; }
    // The row opens its service, as a tag's row opens its dialog (design/standard.md 4.9).
    if (!e.target.closest('button, a, .menu')) openService(row.dataset.svc, false);
  });
  // On a phone a row's menu is the bottom sheet, as on every rebuilt list (util.js openMenuSheet).
  svcCard.addEventListener('click', (e) => {
    const btn = e.target.closest('.nt-svc [data-menu]');
    if (!btn || !isPhone()) return;
    e.preventDefault();
    e.stopPropagation();
    closeMenus();
    const key = btn.closest('.nt-svc').dataset.svc;
    openMenuSheet(btn.parentElement.querySelector('.menu'), {
      title: SVC[key].label,
      onAct: (act) => runServiceAct(act, key),
    });
  }, true);

  /* ── Delivery ─────────────────────────────────────────────────────────────── */
  const delivery = $('#nt-delivery');
  function drawTierBar() {
    const nAdv = $$('.frow[data-tier="advanced"]', delivery).length;
    $('#nt-tierbar').outerHTML = settingsTierBar(delivery.dataset.view, nAdv).replace('class="set-note"', 'class="set-note" id="nt-tierbar"');
  }
  delivery.addEventListener('click', (e) => {
    const tier = e.target.closest('[data-tier-set]');
    if (!tier) return;
    delivery.dataset.view = tier.dataset.tierSet === 'advanced' ? 'advanced' : 'basic';
    drawTierBar();
    jsonFetch(`/api/user-prefs/${delivery.dataset.tierPref}`, { method: 'POST', body: JSON.stringify({ value: delivery.dataset.view }) })
      .catch(() => toast('Could not keep that view for next time.', true));
  });

  const markChanged = (path, changed) => {
    const row = $(`.frow[data-path="${path}"]`, delivery);
    if (!row) return;
    if (changed) row.dataset.changed = 'true'; else delete row.dataset.changed;
  };

  function updateUrlPreview() {
    const val = $('#base-url-input').value.trim();
    $('#base-url-preview').textContent = val
      ? `Example link: ${val.replace(/\/+$/, '')}/recordings/44`
      : 'No link will be included.';
  }

  delivery.addEventListener('input', (e) => { if (e.target.id === 'base-url-input') updateUrlPreview(); });
  delivery.addEventListener('change', (e) => {
    if (e.target.id === 'base-url-input') {
      jsonFetch('/api/settings/field', {
        method: 'POST', body: JSON.stringify({ path: 'flask.public_url', value: e.target.value.trim() }),
      }).then((r) => { markChanged('flask.public_url', r && r.changed_from_default); toast('Saved'); })
        .catch((err) => toast(err.message || 'Could not save', true));
    } else if (e.target.id === 'rate-limit-input') {
      const val = parseInt(e.target.value, 10);
      if (Number.isNaN(val) || val < 1) { toast('The push window is at least 1 second', true); return; }
      jsonFetch('/api/notifications/rate-limit', { method: 'POST', body: JSON.stringify({ seconds: val }) })
        .then((r) => {
          markChanged('notifications.push_rate_limit_seconds', r && r.changed_from_default);
          BOOT.rate_limit = val;
          renderServices();
          toast('Saved');
        })
        .catch((err) => toast(err.message || 'Could not save', true));
    }
  });

  /* ── Each kind of alert ───────────────────────────────────────────────────── */
  const sevChip = (s) => `<span class="badge ${escHtml((SEV[s] || [s, 'b-neutral'])[1])}">${escHtml((SEV[s] || [s])[0])}</span>`;
  const pushNames = (key) => KINDS[key].push_services.filter((k) => SVC[k] && SVC[k].enabled).map((k) => SVC[k].label);

  registerDropdown('push', {
    title: () => 'Push this kind to',
    rows: () => enabledServices().map((k) => ({ v: k, label: SVC[k].label })),
    on: (key) => KINDS[key].push_services,
    /* The stored list is never pruned when a service is turned off: that would throw away a
       choice over a pause. The label names only the services a push can reach now. Removing a
       service outright is the one thing that prunes it (the DELETE route). */
    label: (key) => {
      const n = pushNames(key);
      if (!n.length) return 'Push to nowhere';
      return n.length > 2 ? `Push to ${n.length} services` : `Push to ${joinLabels(n)}`;
    },
    toggle: (key, svc, checked) => {
      const list = KINDS[key].push_services.filter((x) => x !== svc);
      if (checked) list.push(svc);
      KINDS[key].push_services = list;
      saveKind(key, { push_services: [...list] });
    },
  });

  // A hidden kind is never pushed (app/alerts.py::create_alert), so its button says so; its
  // services are kept for when it is shown again.
  function pushHtml(key) {
    const r = KINDS[key];
    if (!r.in_app) {
      return `<span class="tip-plain" data-tip="Hidden kinds are not pushed. Show it on the Alerts page to push it."><button type="button" class="btn btn-sm msel" disabled><span class="mlbl">Not pushed</span>${icon('dropdown')}</button></span>`;
    }
    if (!enabledServices().length) {
      return `<span class="tip-plain" data-tip="Turn a service on first."><button type="button" class="btn btn-sm msel" disabled><span class="mlbl">Push to nowhere</span>${icon('dropdown')}</button></span>`;
    }
    return dropdownTriggerHtml(`push:${key}`);
  }
  const pushCell = (key) => `<span data-push="${escHtml(key)}">${pushHtml(key)}</span>`;

  // Every push button on the page again (a service changed what each one can offer).
  function repaintPush() {
    $$('[data-push]').forEach((el) => { el.innerHTML = pushHtml(el.dataset.push); });
  }

  // Saves go out one after another, so two quick ticks cannot land in the wrong order. What the
  // server last took for each kind is kept: a refused save puts the kind back to it, but only
  // when no later change to that kind is waiting, which would otherwise be undone by it.
  const confirmed = {};
  Object.entries(KINDS).forEach(([k, v]) => { confirmed[k] = { in_app: v.in_app, push_services: [...v.push_services] }; });
  const asked = {};
  let saving = Promise.resolve();
  function saveKind(key, fields) {
    const n = (asked[key] = (asked[key] || 0) + 1);
    saving = saving.then(() => jsonFetch('/api/notifications/routing', {
      method: 'POST', body: JSON.stringify({ [key]: fields }),
    }).then(() => {
      Object.entries(fields).forEach(([f, v]) => { confirmed[key][f] = Array.isArray(v) ? [...v] : v; });
      toast('Saved');
    }).catch((e) => {
      if (asked[key] === n) {
        KINDS[key].in_app = confirmed[key].in_app;
        KINDS[key].push_services = [...confirmed[key].push_services];
        closeDropdown();
        drawKind(key);
      }
      toast(e.message || 'Could not save', true);
    }));
    return saving;
  }

  // A kind's switch and push buttons, from KINDS (a row holds its push twice: a desktop's
  // column and a phone card's line).
  function drawKind(key) {
    $$(`[data-kind-show="${CSS.escape(key)}"]`).forEach((x) => { x.checked = KINDS[key].in_app; });
    $$(`[data-push="${CSS.escape(key)}"]`).forEach((el) => { el.innerHTML = pushHtml(key); });
  }

  const rows = Object.entries(KINDS).map(([k, v]) => ({ k, ...v }));
  createPlainTable({
    el: $('#nt-kinds-table'),
    rows,
    key: (r) => r.k,
    noun: 'kind',
    per: 200,
    // The cards in a narrow box too: four columns do not fit a 1024 window beside the sidebar.
    tableClass: 'cards-under-900',
    // Its key (config.yaml's name for it) still finds it, though the row no longer shows it.
    search: { hint: 'Find a kind of alert', text: (r) => `${r.label} ${r.desc || ''} ${r.k}` },
    sort: { k: 'label', dir: 1 },
    dims: [
      { k: 'sev', label: 'Severity', values: SEV_ORDER.map((s) => ({ v: s, label: SEV[s][0] })), match: (r, v) => r.severity === v },
      // One value, as on the Alerts tab: "Status is not Hidden" is the kinds that show.
      { k: 'status', label: 'Status', values: [{ v: 'hidden', label: 'Hidden' }], match: (r) => !KINDS[r.k].in_app },
      { k: 'push', label: 'Push', values: () => addedServices().map((k) => ({ v: k, label: SVC[k].label })),
        match: (r, v) => KINDS[r.k].in_app && KINDS[r.k].push_services.includes(v) },
    ],
    cols: [
      { k: 'label', label: 'Kind of alert', cls: 'pc-main', sort: (r) => r.label.toLowerCase(),
        cell: (r) => `<div class="row-name">${escHtml(r.label)}</div>${r.desc ? `<div class="row-sub nt-desc">${escHtml(r.desc)}</div>` : ''}` },
      { k: 'sev', label: 'Severity', cls: 'pc-chips', sort: (r) => SEV_ORDER.indexOf(r.severity), up: 'most serious first', down: 'least serious first',
        cell: (r) => `${sevChip(r.severity)}<span class="pc-only">${pushCell(r.k)}</span>` },
      // A switch's own column has no sort: On first would move a row the moment it is switched
      // (design/standard.md 4.11).
      { k: 'in', label: 'On the Alerts page', cls: 'pc-menu nt-in',
        cell: (r) => `<label class="switch"><input type="checkbox" data-kind-show="${escHtml(r.k)}"${KINDS[r.k].in_app ? ' checked' : ''} aria-label="Show ${escHtml(r.label)} on the Alerts page"><span class="knob"></span></label>` },
      { k: 'push', label: 'Push to', cls: 'nt-pushcol', cell: (r) => pushCell(r.k) },
    ],
  });

  $('#nt-kinds-table').addEventListener('change', (e) => {
    const sw = e.target.closest('[data-kind-show]');
    if (!sw) return;
    const key = sw.dataset.kindShow;
    KINDS[key].in_app = sw.checked;
    drawKind(key);
    saveKind(key, { in_app: sw.checked });
  });

  updateUrlPreview();
  drawTierBar();
  renderServices();
})();
