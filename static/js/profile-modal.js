/* Shared create/edit modal for the app's profile types (Health Check Profiles now,
   Recording Profiles in the same rollout). Replaces the two standalone
   `/…/new` + `/…/edit` form pages, which were the last surfaces still with
   page chrome of their own.

   Both profile types are the same form in different clothes: a name, then a list of
   "leave blank to inherit the global default" overrides. So the modal is spec-driven -
   a section list describes the fields, and everything below is type-driven from it.
   Adding the second type is a spec, not a second modal.

   Two things about it are load-bearing and must not drift:

   1. **Unset is not zero.** A blank numeric field means "inherit the global default"
      and travels as `null`; `0` is a real value the user chose. The parse path keeps
      those distinct end to end (pmPayload -> the API's _read_profile_body), because
      collapsing them silently rewrites a profile's meaning - a blank Test duration
      would become "test each channel for 0 seconds".
   2. **The client-side checks are presentation, not enforcement.** The API runs the
      same validation and is what actually protects the row (CLAUDE.md: enforcement
      lives server-side). Failing to submit here is a courtesy; the submit path still
      handles the error arriving from the server anyway.

   The pure helpers below the spec block are declared at FILE TOP LEVEL on purpose, the
   same way check-modal.js's are: tests/test_profile_modal_js.py evaluates this file in
   node and calls them directly. Nothing test-only lives here - no module.exports tail,
   no injected globals.

   Depends on util.js (escHtml, jsonFetch, showToast, buildModal, settingRow, settingsTierBar).
*/

/* Field spec entry:
     key         - the API field name, and the input's id suffix
     label       - on-screen label; also what a validation error names
     meta        - the explanatory line under the label
     type        - 'text' | 'int' | 'tristate' | 'skip' (util.js::checkSkipHtml, never
                   inherits: blank skips nothing) | 'template' (a filename template, edited in
                   the filename designer - see pmTemplateHtml)
     required    - text only; blocks submit when empty
     inheritable - blank/unset falls back to the global default (adds the hint sentence)
     unit        - appended to the default value in the hint ('s', 'm', …)
     trueLabel / falseLabel - tristate option labels, also used in its default hint
     tier        - 'advanced' for a field only the Advanced view shows; anything else is Basic */
const HEALTH_CHECK_PROFILE_SECTIONS = [
  {
    title: 'Profile',
    fields: [
      { key: 'name', label: 'Name', type: 'text', required: true,
        placeholder: 'e.g. Quick Check, Deep Scan, Flaky Account',
        meta: 'A friendly label shown when picking a profile for a health check.' },
    ],
  },
  {
    title: 'Testing',
    fields: [
      { key: 'test_duration_seconds', label: 'Test duration', type: 'int',
        inheritable: true, unit: 's',
        meta: 'How long each channel is watched before the test moves on.' },
      { key: 'wait_between_channels_seconds', label: 'Wait between channels', type: 'int',
        inheritable: true, unit: 's',
        meta: 'Pause after finishing one channel before the next one starts.' },
      { key: 'screenshots_enabled', tier: 'advanced', label: 'Capture screenshots', type: 'tristate',
        inheritable: true, trueLabel: 'Always capture', falseLabel: 'Never capture',
        meta: 'Grab a still frame during each channel test.' },
      { key: 'skip_checked', tier: 'advanced', label: 'Skip channels already checked', type: 'skip',
        meta: 'For a check of a list of channels: leaves out each one whose latest check, by anything, ' +
          'passed or failed, is recent enough, or each one ever checked. Test now on a channel\'s own page, Test ' +
          'selected and the check before a recording test the channel anyway. A check of a game that stops once enough ' +
          'channels work ignores it, since a channel checked lately is the one most worth counting.' },
    ],
  },
  {
    title: 'Connecting',
    fields: [
      { key: 'connect_retries', tier: 'advanced', label: 'Connect retries', type: 'int', inheritable: true,
        meta: 'Extra connection attempts after the first one fails.' },
      { key: 'connect_timeout_seconds', tier: 'advanced', label: 'Connect timeout', type: 'int',
        inheritable: true, unit: 's',
        meta: 'How long to wait for the first byte of data per attempt.' },
      { key: 'connect_retry_delay_seconds', tier: 'advanced', label: 'Retry delay', type: 'int',
        inheritable: true, unit: 's',
        meta: 'How long to wait between connection attempts.' },
    ],
  },
];

/* Recording Profiles. Two shapes here differ from the health-check spec above and both
   are deliberate (they mirror ProfileField declarations in app/routes/profiles.py):

   - The padding fields are NOT inheritable and carry blankValue 0 - their columns are
     NOT NULL, so clearing one stores 0 rather than "inherit".
   - `retention_days` IS inheritable, and its 0 is not its blank: blank inherits the
     global retention window, 0 means never auto-delete even when a global window is set.
     Those are opposite outcomes, which is why the copy spells both out.

   `filename_template` is edited in the filename designer, opened as a step inside this
   modal, exactly as Settings edits the global one: the template and its two tag-cleanup
   lists are one unit, saved with the profile (dev/changelog/1161). */
const RECORDING_PROFILE_SECTIONS = [
  {
    title: 'Profile',
    fields: [
      { key: 'name', label: 'Name', type: 'text', required: true,
        placeholder: 'e.g. Sports, Movies, Flaky Stream',
        meta: 'A friendly label shown when picking a profile for a recording.' },
      { key: 'filename_template', label: 'Filename template', type: 'template',
        inheritable: true,
        meta: 'Names the finished file for recordings using this profile, together with ' +
          'its own tag cleanup.' },
    ],
  },
  {
    title: 'Padding',
    fields: [
      { key: 'pre_padding_minutes', label: 'Pre-record padding', type: 'int', blankValue: 0,
        meta: 'Starts this many minutes early. Applies to recordings made from a guide ' +
          'listing: when one is scheduled, and when an edit picks this profile while its times ' +
          'are still the ones ChannelBin set. Only a starting suggestion - you can still edit ' +
          'the times before saving. Blank counts as 0.' },
      { key: 'post_padding_minutes', label: 'Post-record padding', type: 'int', blankValue: 0,
        meta: 'Keeps recording this many minutes past the scheduled end, under the same ' +
          'terms as pre-record padding. Blank counts as 0.' },
    ],
  },
  {
    title: 'When a stream drops',
    fields: [
      { key: 'stall_timeout_seconds', tier: 'advanced', label: 'Stall timeout', type: 'int',
        inheritable: true, unit: 's',
        meta: 'How long the file can stop growing before that counts as a stall.' },
      { key: 'restart_delay_seconds', tier: 'advanced', label: 'Restart delay', type: 'int',
        inheritable: true, unit: 's',
        meta: 'How long to wait before restarting ffmpeg after a stall.' },
      { key: 'max_consecutive_failures', tier: 'advanced', label: 'Max consecutive failures', type: 'int',
        inheritable: true,
        meta: 'How many restarts in a row may fail before the recording moves to another ' +
          'channel, when it has one, or waits and tries again until its window ends.' },
      { key: 'stall_move_count', tier: 'advanced', label: 'Stalls before moving on', type: 'int',
        inheritable: true,
        meta: 'For a recording from a merged channel: how many stalls the current channel ' +
          'may take inside the window below before the recording moves to another ' +
          'channel, even when every restart works. The channel is demoted, not dropped - ' +
          'a small merged channel cycles back around to it. 0 turns this off.' },
      { key: 'stall_move_window_minutes', tier: 'advanced', label: 'Stall window', type: 'int',
        inheritable: true, unit: ' min',
        meta: 'The rolling window those stalls have to fall inside. Wider is a looser ' +
          'trigger, not a stricter one.' },
    ],
  },
  {
    title: 'Housekeeping',
    fields: [
      { key: 'retention_days', label: 'Auto-delete after', type: 'int',
        inheritable: true, unit: ' days',
        meta: 'Deletes recordings made with this profile, and their files, once they are ' +
          'this old. Enter 0 to keep them forever even when a global retention window is ' +
          'set - that is different from leaving it blank, which follows the global.' },
      { key: 'pre_check_enabled', tier: 'advanced', label: 'Pre-recording health check', type: 'tristate',
        inheritable: true, trueLabel: 'Enabled', falseLabel: 'Disabled',
        meta: 'Tests the channel shortly before the recording starts, so a dead feed is ' +
          'caught while there is still time to do something about it.' },
      { key: 'metadata_sidecar_enabled', tier: 'advanced', label: 'Metadata file for media servers',
        type: 'tristate', inheritable: true, trueLabel: 'Enabled', falseLabel: 'Disabled',
        meta: 'Saves a .nfo file, a poster and a background beside each finished recording made with ' +
          'this profile, so Plex, Jellyfin, Emby and Kodi show its real title, synopsis ' +
          'and genre instead of guessing from the filename.' },
      { key: 'move_when_account_full', tier: 'advanced', label: 'When the account is full', type: 'tristate',
        inheritable: true, trueLabel: 'Move to another channel', falseLabel: 'Wait for a connection',
        meta: 'When a recording on one channel finds its account with no connection free, it ' +
          'moves to another channel showing the same program, on an account with one free. ' +
          'Channels whose latest health check passed are tried first, then channels never ' +
          'checked, then ones whose latest check failed. Wait keeps it on its own channel ' +
          'until a connection frees. At start, a recording from a merged channel is not ' +
          'affected - the merged channel chooses among its own channels.' },
    ],
  },
];

function pmFlatFields(sections) {
  return sections.reduce((acc, s) => acc.concat(s.fields), []);
}

/* The poster and background a recording profile pins (app/profile_posters.py). Deliberately
   NOT entries in RECORDING_PROFILE_SECTIONS: each travels as a file through
   /api/profiles/<id>/<role>, never inside the JSON body, and the row's image columns are
   written by that route alone. `spec` is RP_CONFIG.posterSpec or .backgroundSpec - the size,
   the shape and the cap are stated by the server so the form's copy and the upload's own
   check cannot name two different numbers.

   pmSizeAdvice mirrors profile_posters.size_advice(): the modal says it BEFORE the upload,
   from the picked file's own pixel size, which is the moment the user can still choose a
   different file. Nothing is resized either way. */
function pmSizeAdvice(width, height, spec) {
  if (width === spec.width && height === spec.height) return null;
  const expected = `${spec.width} x ${spec.height}`;
  const ratio = spec.ratio || '2:3';
  if (width * spec.height === height * spec.width) {
    return `This image is ${width} x ${height}. It has the right ${ratio} shape but is ` +
      `${width < spec.width ? 'smaller' : 'larger'} than the ${expected} media servers ` +
      'expect, so it will be scaled by the server.';
  }
  return `This image is ${width} x ${height}. Media servers expect ${spec.expected || 'a portrait poster'} of ` +
    `${expected} (${ratio}), so this one will be cropped or letterboxed to fit.`;
}

const PM_IMAGE_ROLES = {
  poster: {
    label: 'Pinned poster', shape: 'portrait', wide: false,
    none: 'No poster is pinned. Recordings made with this profile get a frame captured from the recording.',
    use: 'Used as the cover of every recording made with this profile, in place of a frame from ' +
      'the recording, whenever a metadata file is written for it.',
  },
  background: {
    label: 'Pinned background', shape: 'landscape', wide: true,
    none: 'No background is pinned. Recordings made with this profile get a frame captured from the recording.',
    use: 'Used as the background of every recording made with this profile - the widescreen ' +
      'image a media server shows behind its details and in spots like Continue Watching - in ' +
      'place of a frame from the recording, whenever a metadata file is written for it.',
  },
};

function pmPosterCardHtml(src, line, advice, removable, role = 'poster') {
  return `<img class="pm-poster-img${PM_IMAGE_ROLES[role].wide ? ' is-wide' : ''}" src="${escHtml(src)}" alt="">` +
    `<div class="pm-poster-meta"><div>${escHtml(line)}</div>` +
    (advice ? `<div class="pm-poster-advice">${escHtml(advice)}</div>`
      : '<div>Matches what media servers expect.</div>') +
    (removable ? `<button type="button" class="btn btn-sm" data-image-remove="${role}">Remove ${role}</button>` : '') +
    '</div>';
}

function pmImageRowHtml(role, image, spec) {
  const r = PM_IMAGE_ROLES[role];
  const current = image
    ? `<div class="pm-poster">${pmPosterCardHtml(image.url,
      `${image.kind}, ${image.width} x ${image.height}`, image.advice, true, role)}</div>`
    : `<div class="pm-poster-none">${escHtml(r.none)}</div>`;
  const meta = `${r.use} Needs to be ${spec.width} x ${spec.height} pixels ` +
    `(${r.shape}, ${spec.ratio || '2:3'}), JPG or PNG, up to ${spec.maxMb} MB. ` +
    'It is used exactly as uploaded - nothing is resized, cropped or converted.';
  return settingRow({
    label: r.label, desc: escHtml(meta), tier: 'advanced',
    control: `<div class="pm-ctl"><div id="pm-${role}-current">${current}</div>` +
      `<input type="file" id="pm-${role}-file" accept="image/jpeg,image/png">` +
      `<div id="pm-${role}-preview" class="pm-poster" hidden></div></div>`,
  });
}

/* `background`/`backgroundSpec` are optional so a caller with only a poster still renders. */
function pmPosterSectionHtml(poster, spec, preferSports, background, backgroundSpec) {
  return pmImageRowHtml('poster', poster, spec) +
    (backgroundSpec ? pmImageRowHtml('background', background, backgroundSpec) : '') +
    // Saved with the profile's JSON body, not the images' file routes (pmPosterPayload).
    settingRow({
      label: "Use TheSportsDB's images when the game has them", tier: 'advanced',
      desc: "For a recording matched to a TheSportsDB event, use the event's own poster and " +
        'background instead of the pinned ones. The pinned images are still used for every ' +
        "other recording, and for an event missing one. TheSportsDB's background never " +
        'replaces a pinned poster.',
      control: '<label class="switch"><input type="checkbox" id="pm-prefer-sports-art"' +
        `${preferSports ? ' checked' : ''}><span class="knob"></span></label>`,
    });
}

/* The section's one setting that travels in the JSON body. Every save sends it, like every
   other field (pmPayload), so turning it off is a save like any other. */
function pmPosterPayload(section) {
  const box = section.querySelector('#pm-prefer-sports-art');
  return { prefer_sports_art: !!(box && box.checked) };
}

/* Wires one image row: a picked file is previewed with its size and the advice line, an
   oversize pick is refused here as a courtesy (the route refuses it again), and Remove
   is deferred to Save so Cancel still cancels everything. `state` is {file, remove}. */
function pmWireImageRow(section, role, spec, state) {
  const input = section.querySelector(`#pm-${role}-file`);
  const preview = section.querySelector(`#pm-${role}-preview`);
  const current = section.querySelector(`#pm-${role}-current`);
  if (!input) return;
  section.addEventListener('click', (e) => {
    if (!e.target.closest(`[data-image-remove="${role}"]`)) return;
    state.remove = true;
    current.innerHTML = `<div class="pm-poster-none">The ${role} will be removed when you save.</div>`;
  });
  input.addEventListener('change', () => {
    const file = input.files && input.files[0];
    state.file = null;
    preview.hidden = true;
    preview.innerHTML = '';
    if (!file) return;
    if (file.size > spec.maxMb * 1024 * 1024) {
      showToast(`That file is larger than ${spec.maxMb} MB. Nothing here resizes it.`, { type: 'error' });
      input.value = '';
      return;
    }
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      state.file = file;
      preview.innerHTML = pmPosterCardHtml(url,
        `Ready to upload: ${img.naturalWidth} x ${img.naturalHeight}`,
        pmSizeAdvice(img.naturalWidth, img.naturalHeight, spec), false, role);
      preview.hidden = false;
    };
    img.onerror = () => {
      input.value = '';
      showToast('That file could not be read as an image.', { type: 'error' });
    };
    img.src = url;
  });
}

/* The request that carries one row's change after the JSON save, or null when it has none. */
function pmImageRequest(id, role, state) {
  if (state.file) {
    const form = new FormData();
    form.append(role, state.file);
    return () => jsonFetch(`/api/profiles/${id}/${role}`, { method: 'POST', body: form });
  }
  if (state.remove) return () => jsonFetch(`/api/profiles/${id}/${role}`, { method: 'DELETE' });
  return null;
}

/* The "blank = inherit" sentence appended to an inheritable field's meta. Kept pure and
   separate because it is the one piece of copy that has to stay true to the server's
   resolved defaults - it renders whatever `defaults` actually says rather than a literal
   repeated in the template (app/routes/health_check_profiles.py hands over
   channel_tester.global_test_settings(), the single source for those fallbacks). */
function pmHintText(f, defaults) {
  if (!f.inheritable) return '';
  const d = (defaults || {})[f.key];
  if (d === undefined || d === null) return 'Leave blank to use the global default.';
  if (f.type === 'tristate') {
    return `Leave unset to use the global default (${d ? f.trueLabel : f.falseLabel}).`;
  }
  // A text default (a filename template) can be long and the placeholder already shows
  // it verbatim - quoting it here too just prints the same string twice in one row.
  if (f.type === 'text') return 'Leave blank to use the global default.';
  if (f.type === 'template') {
    return 'Without one, the global template and its tag cleanup are used.';
  }
  return `Leave blank to use the global default (${d}${f.unit || ''}).`;
}

/* First failing field's message, or null. Mirrors the API's _read_profile_body so the
   two agree on what "a non-negative whole number" means - notably that an empty numeric
   field is valid (it means inherit) while `-1` and `1.5` are not. */
function pmFirstInvalid(fields, values) {
  for (const f of fields) {
    const v = values[f.key];
    if (f.type === 'text' || f.type === 'template') {
      if (f.required && !String(v == null ? '' : v).trim()) return { field: f, message: `${f.label} is required.` };
    } else if (f.type === 'int') {
      const raw = v == null ? '' : String(v).trim();
      if (raw === '') continue;
      if (!/^\d+$/.test(raw)) return { field: f, message: `${f.label} must be a non-negative whole number.` };
    } else if (f.type === 'skip') {
      const why = checkSkipProblem(v);
      if (why) return { field: f, message: why };
    }
  }
  return null;
}

function pmValidate(fields, values) {
  const bad = pmFirstInvalid(fields, values);
  return bad ? bad.message : null;
}

/* The request body. Every field is always present - an omitted key and an explicit null
   would both read as "unset" to the API, but only sending all of them makes an edit that
   CLEARS a value work (the update path assigns every field it is given). */
function pmPayload(fields, values) {
  const body = {};
  for (const f of fields) {
    const v = values[f.key];
    // `blankValue` is what an emptied control stores. It defaults to null (= inherit the
    // global default); a field whose column is NOT NULL declares its own, which is why
    // clearing a padding box stores 0 rather than trying to write NULL. Mirrors
    // ProfileField.blank_value in app/profile_forms.py.
    const blank = f.blankValue === undefined ? null : f.blankValue;
    if (f.type === 'text' || f.type === 'template') {
      const raw = String(v == null ? '' : v).trim();
      body[f.key] = (f.inheritable && raw === '') ? blank : raw;
    } else if (f.type === 'int') {
      const raw = v == null ? '' : String(v).trim();
      body[f.key] = raw === '' ? blank : Number(raw);
    } else if (f.type === 'tristate') {
      const raw = v == null ? '' : String(v);
      body[f.key] = raw === '' ? blank : raw === 'true';
    } else if (f.type === 'skip') {
      body[f.key] = v === undefined ? null : v;
    }
  }
  return body;
}

/* The template field's read-out: what this profile names files with, and the cleanup that
   travels with it. `cleanup` is {remove, replace}. Pure, so the three states - its own
   template, its own with no cleanup, inheriting - are asserted in node. */
function pmTemplateSummaryHtml(template, cleanup, defaults) {
  if (!template) {
    const d = (defaults || {}).filename_template;
    return '<div class="pm-tpl-now pm-tpl-inherit">Uses the global template' +
      (d ? `: <code>${escHtml(d)}</code>` : '') + ', with its tag cleanup.</div>';
  }
  const remove = (cleanup && cleanup.remove) || [];
  const replace = (cleanup && cleanup.replace) || [];
  const parts = [];
  if (remove.length) parts.push(`remove ${remove.map(escHtml).join(', ')}`);
  if (replace.length) parts.push(`replace ${replace.map(escHtml).join(', ')}`);
  return `<div class="pm-tpl-now"><code>${escHtml(template)}</code></div>` +
    `<div class="pm-tpl-cleanup">Tag cleanup: ${parts.length ? parts.join('; ') : 'none'}</div>`;
}

function pmTemplateHtml(f, value, defaults, cleanup) {
  const v = value == null ? '' : String(value);
  return `<div class="pm-ctl"><input type="hidden" id="pm-${f.key}" value="${escHtml(v)}">` +
    `<div class="pm-tpl" data-pm-tpl>${pmTemplateSummaryHtml(v, cleanup, defaults)}</div>` +
    '<div class="pm-tpl-acts">' +
    '<button type="button" class="btn btn-sm" data-pm-design>Open the designer</button>' +
    `<button type="button" class="btn btn-sm" data-pm-tpl-clear${v ? '' : ' hidden'}>Use the global template</button>` +
    '</div></div>';
}

function pmControlHtml(f, value, defaults, cleanup) {
  const id = `pm-${f.key}`;
  if (f.type === 'template') return pmTemplateHtml(f, value, defaults, cleanup);
  if (f.type === 'skip') return `<div data-pm-skip>${checkSkipHtml(id, value)}</div>`;
  if (f.type === 'tristate') {
    const d = (defaults || {})[f.key];
    const dLabel = d === undefined || d === null
      ? 'Default' : `Default (${d ? f.trueLabel : f.falseLabel})`;
    const sel = (v) => (String(value == null ? '' : value) === v ? ' selected' : '');
    return `<select id="${id}">` +
      `<option value=""${sel('')}>${escHtml(dLabel)}</option>` +
      `<option value="true"${sel('true')}>${escHtml(f.trueLabel)}</option>` +
      `<option value="false"${sel('false')}>${escHtml(f.falseLabel)}</option>` +
      '</select>';
  }
  const v = value == null ? '' : String(value);
  const d = (defaults || {})[f.key];
  const hasDefault = d !== undefined && d !== null;
  if (f.type === 'int') {
    // A non-inheritable number inherits nothing, so "Default" would be a lie - its
    // placeholder shows the value clearing it actually stores (the padding fields' 0).
    const blank = f.blankValue === undefined ? null : f.blankValue;
    const ph = f.inheritable
      ? (hasDefault ? `Default (${d})` : 'Default')
      : (blank === null ? '' : String(blank));
    return `<input type="number" id="${id}" min="0" step="1" value="${escHtml(v)}" ` +
      `placeholder="${escHtml(ph)}">`;
  }
  const ph = (f.inheritable && hasDefault) ? `Default (${d})` : (f.placeholder || '');
  return `<input type="text" id="${id}" value="${escHtml(v)}" ` +
    `placeholder="${escHtml(ph)}">`;
}

/* The spec's fields as Settings-list rows (design/standard.md 4.14): the section titles are
   the spec's grouping and the list does not draw them. */
function pmRowsHtml(sections, values, defaults, cleanup) {
  return pmFlatFields(sections).map((f) => {
    const hint = pmHintText(f, defaults);
    return settingRow({
      label: f.label,
      tier: f.tier,
      desc: escHtml(f.meta) + (hint ? ` ${escHtml(hint)}` : ''),
      control: pmControlHtml(f, values[f.key], defaults, cleanup),
    });
  }).join('');
}

/* opts:
     title        - modal title
     sections     - field spec (HEALTH_CHECK_PROFILE_SECTIONS, …)
     values       - current values keyed by field key; {} for a new profile
     defaults     - resolved global defaults, for the hints and placeholders
     view         - 'advanced' to open on the Advanced view, else Basic
     notice       - optional HTML notice rendered above the fields
     submitUrl / method / submitLabel
     extra        - optional element of Settings-list rows appended after the spec-driven rows
     cleanup      - {remove, replace}: the tag cleanup that travels with a 'template' field.
                    Sent as filename_tags_remove / filename_tags_replace; omit for a type
                    with no template field
     extraPayload() - optional; keys from `extra` merged into the request body
     afterSave(res) - optional; a promise for follow-up requests that need the saved
                    row's id (the image uploads). Its failure is reported but never leaves
                    the modal open over a profile that IS saved - a second Save on the
                    create path would make a duplicate.
     onDone()     - called after a successful save; call sites reload */
function openProfileModal(opts) {
  const sections = opts.sections;
  const fields = pmFlatFields(sections);
  const values = Object.assign({}, opts.values || {});
  const onDone = opts.onDone || (() => window.location.reload());

  const cleanup = opts.cleanup
    ? { remove: (opts.cleanup.remove || []).slice(), replace: (opts.cleanup.replace || []).slice() }
    : null;

  // The dialog is a Settings list: Basic shows the common fields, Advanced all of them. A
  // hidden field is still read and saved, and a failed check on one opens Advanced.
  const body = document.createElement('div');
  body.className = 'setlist';
  body.dataset.view = opts.view === 'advanced' ? 'advanced' : 'basic';
  const rowsHost = document.createElement('div');
  rowsHost.innerHTML = pmRowsHtml(sections, values, opts.defaults, cleanup);
  if (opts.extra) { opts.extra.style.display = 'contents'; rowsHost.append(opts.extra); }
  const nAdv = rowsHost.querySelectorAll('.frow[data-tier="advanced"]').length;
  const drawBar = () => {
    const bar = body.querySelector('.set-note');
    const html = settingsTierBar(body.dataset.view, nAdv);
    if (bar) bar.outerHTML = html; else body.insertAdjacentHTML('afterbegin', html);
  };
  body.innerHTML = (opts.notice || '');
  drawBar();
  body.append(rowsHost);
  body.addEventListener('click', (e) => {
    const t = e.target.closest('[data-tier-set]');
    if (!t) return;
    body.dataset.view = t.dataset.tierSet === 'advanced' ? 'advanced' : 'basic';
    drawBar();
  });

  const read = () => {
    const out = {};
    fields.forEach((f) => {
      const el = body.querySelector(`#pm-${f.key}`);
      out[f.key] = f.type === 'skip' ? checkSkipRead(body, `pm-${f.key}`) : (el ? el.value : null);
    });
    return out;
  };

  const payload = (current) => {
    const out = pmPayload(fields, current);
    if (cleanup) {
      out.filename_tags_remove = cleanup.remove;
      out.filename_tags_replace = cleanup.replace;
    }
    if (opts.extraPayload) Object.assign(out, opts.extraPayload());
    return out;
  };

  fields.filter((f) => f.type === 'skip').forEach((f) => checkSkipWire(body, `pm-${f.key}`));

  let saving = false;
  function submit(close) {
    // One request per click: a second Add while the first is out makes a second profile.
    if (saving) return;
    const current = read();
    const bad = pmFirstInvalid(fields, current);
    if (bad) {
      if (bad.field.tier === 'advanced' && body.dataset.view !== 'advanced') {
        body.dataset.view = 'advanced';
        drawBar();
      }
      showToast(bad.message, { type: 'error' });
      return;
    }
    const name = pmPayload(fields, current).name;
    saving = true;
    jsonFetch(opts.submitUrl, {
      method: opts.method,
      body: JSON.stringify(payload(current)),
    }).then((res) => {
      if (!opts.afterSave) return true;
      return opts.afterSave(res).then(() => true, (err) => {
        // The page reloads a moment later, so the message gets its time on screen first.
        showToast(`Profile "${name}" saved, but its image was not: ${err.message}`,
          { type: 'error', durationMs: 10000 });
        close();
        setTimeout(onDone, 5000);
        return false;
      });
    }).then((ok) => {
      if (!ok) return;
      showToast(`Profile "${name}" saved.`);
      close();
      onDone();
    }).catch((err) => showToast(err.message, { type: 'error' })).finally(() => { saving = false; });
  }

  const modal = buildModal({
    title: opts.title,
    body,
    // Closing from inside the designer step (the x, the backdrop) takes the step with it.
    onClose: () => { if (window.FilenameDesigner) window.FilenameDesigner.release(modal); },
    footer: [
      { label: 'Cancel', class: 'btn', onClick: (c) => c() },
      { label: opts.submitLabel, class: 'btn btn-primary',
        onClick: (close) => { submit(close); return false; } },
    ],
  });
  if (cleanup) pmWireTemplateField(body, modal, cleanup, opts.defaults);
  const first = body.querySelector('input:not([type="hidden"]), select');
  if (first) first.focus();
  return modal;
}

/* The template field's two buttons. The designer is a STEP in this modal, never a second
   overlay: FilenameDesigner.embed() swaps this modal's body for the designer and back, so
   there is one Escape handler and one scroll lock (DESIGN.md 15.1). It hands back the
   template and both lists and writes nothing; they are saved with the profile. */
function pmWireTemplateField(body, modal, cleanup, defaults) {
  const input = body.querySelector('#pm-filename_template');
  if (!input) return;
  const redraw = () => {
    body.querySelector('[data-pm-tpl]').innerHTML =
      pmTemplateSummaryHtml(input.value, cleanup, defaults);
    body.querySelector('[data-pm-tpl-clear]').hidden = !input.value;
  };
  body.addEventListener('click', (e) => {
    if (e.target.closest('[data-pm-tpl-clear]')) {
      input.value = '';
      cleanup.remove = [];
      cleanup.replace = [];
      redraw();
      return;
    }
    if (!e.target.closest('[data-pm-design]')) return;
    if (!window.FilenameDesigner) {
      showToast('The filename designer did not load on this page.', { type: 'error' });
      return;
    }
    // A profile without a template starts from the global one, which is what its files
    // are named with today.
    const start = input.value
      ? { template: input.value, remove: cleanup.remove, replace: cleanup.replace }
      : null;
    window.FilenameDesigner.embed(modal, {
      start,
      onSave: (v) => {
        input.value = v.template;
        cleanup.remove = v.remove.slice();
        cleanup.replace = v.replace.filter((n) => !v.remove.includes(n));
        redraw();
      },
    });
  });
}

/* Health Check Profiles list page (templates/health_check_profiles.html).
   opts: { profile, defaults, onDone } - profile omitted for the create flow. */
function openHealthCheckProfileModal(opts) {
  const p = opts.profile || null;
  return openProfileModal({
    title: p ? `Edit "${p.name}"` : 'Add a health check profile',
    sections: HEALTH_CHECK_PROFILE_SECTIONS,
    view: 'advanced',
    values: p || {},
    defaults: opts.defaults,
    notice: p
      ? '<div class="notice notice-info">Changes apply to every health check using this ' +
        'profile, including one that is queued, scheduled, or running right now.</div>'
      : '<div class="notice notice-info">A profile bundles the settings a health check runs ' +
        'with. Anything you leave blank falls back to the numbers in Settings, so a profile only ' +
        'has to spell out what it changes.</div>',
    submitUrl: p ? `/api/health-check-profiles/${p.id}` : '/api/health-check-profiles',
    method: p ? 'PUT' : 'POST',
    submitLabel: p ? 'Save' : 'Add profile',
    onDone: opts.onDone,
  });
}

/* Recording Profiles list page (templates/profiles.html).
   opts: { profile, defaults, posterSpec, backgroundSpec, onDone } - profile omitted for the
   create flow. The image section rides along as `extra`, and its uploads or removals run after the
   JSON save because a new profile has no id to attach a file to until then. */
function openRecordingProfileModal(opts) {
  const p = opts.profile || null;
  const spec = opts.posterSpec;
  const bgSpec = opts.backgroundSpec || null;
  const states = { poster: { file: null, remove: false }, background: { file: null, remove: false } };
  let extra = null;
  let afterSave;
  let extraPayload;
  if (spec) {
    extra = document.createElement('div');
    extra.innerHTML = pmPosterSectionHtml(p ? p.poster : null, spec, !!(p && p.prefer_sports_art),
      p ? p.background : null, bgSpec);
    pmWireImageRow(extra, 'poster', spec, states.poster);
    if (bgSpec) pmWireImageRow(extra, 'background', bgSpec, states.background);
    const section = extra;
    extraPayload = () => pmPosterPayload(section);
    // One after the other: each answer rewrites the same profile row.
    afterSave = (res) => ['poster', 'background']
      .map((role) => pmImageRequest(res.profile.id, role, states[role]))
      .filter(Boolean)
      .reduce((chain, send) => chain.then(send), Promise.resolve());
  }
  return openProfileModal({
    extra,
    extraPayload,
    afterSave,
    cleanup: {
      remove: (p && p.filename_tags_remove) || [],
      replace: (p && p.filename_tags_replace) || [],
    },
    title: p ? `Edit "${p.name}"` : 'Add a recording profile',
    sections: RECORDING_PROFILE_SECTIONS,
    values: p || {},
    defaults: opts.defaults,
    notice: p
      ? '<div class="notice notice-info">Changes apply to every recording using this profile, ' +
        'including one that is scheduled or running right now, and to any channel that has it ' +
        'set as its default.</div>'
      : '<div class="notice notice-info">A profile bundles the settings a recording runs with, ' +
        'so you can pick them by name when scheduling - or set one as a channel\'s default. ' +
        'Anything you leave blank falls back to your global settings.</div>',
    submitUrl: p ? `/api/profiles/${p.id}` : '/api/profiles',
    method: p ? 'PUT' : 'POST',
    submitLabel: p ? 'Save' : 'Add profile',
    onDone: opts.onDone,
  });
}
