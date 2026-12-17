/* An account's settings as a form reads and sends them: the checks a save runs first and the
   request body. The account page's Settings tab (account-detail.js, dev/changelog/2075) uses
   them; the dialog that edited an account until then is gone.

   1. **The password is never served back out.** Its field is blank, "leave blank to keep it",
      and its eye swaps the input's `type` so you can read WHAT YOU ARE TYPING RIGHT NOW - it is
      not §3.16's config-secret reveal, which fetches a stored value. There is no endpoint that
      returns an account password, `_is_sensitive_path()` is untouched, and a blank field keeps
      the stored password rather than clearing it (app/routes/accounts.py::_type_fields).
   2. **The client-side checks are presentation, not enforcement.** app/routes/accounts.py runs
      the same rules through `_validate_account_form`, and that is what protects the row
      (CLAUDE.md: enforcement lives server-side). The duplicate-account warning exists only
      there, because it is a question about the database.

   Depends on util.js (icon).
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
  };
}
