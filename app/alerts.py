"""
In-app alert creation and routing.

create_alert() is the single entry point for all alert sources.
It writes an Alert row (if in-app enabled for the type) and enqueues
push notifications (handled by notifications.py rate limiter).
"""
import logging
import re
from datetime import datetime

log = logging.getLogger(__name__)

_ALERT_TITLE_DIGITS_RE = re.compile(r'\d+')

# The two per-notification-service standing alerts. Named because app/notifications.py
# raises, dedupes and dismisses them by type in six places; every other type below is
# referenced once by its literal at its single raise site.
#: A service's stored URL is still the example placeholder shown in its own field.
NOTIFICATION_SERVICE_URL_PLACEHOLDER = 'NOTIFICATION_SERVICE_URL_PLACEHOLDER'
#: A service is configured but its sends are failing, so pushes are being dropped.
NOTIFICATION_SERVICE_SEND_FAILED = 'NOTIFICATION_SERVICE_SEND_FAILED'

#: auth.enabled is on with no password_hash, so the gate is inert and the app is serving
#: unauthenticated. Named for the same reason as the two above: app/auth.py raises and
#: dismisses it by type.
AUTH_GATE_INERT = 'AUTH_GATE_INERT'

#: A configured storage directory has stopped being usable. Named for the same reason as
#: the three above: update_storage_path_alert() below raises and dismisses it by type.
STORAGE_PATH_UNUSABLE = 'STORAGE_PATH_UNUSABLE'

#: ffmpeg or ffprobe could not be run on this install. Named for the same reason as the
#: four above: app/toolchain.py raises and dismisses it by type, one row per binary.
EXTERNAL_TOOL_MISSING = 'EXTERNAL_TOOL_MISSING'

#: recording.post_process.video_encoder asks for the GPU and its trial encode failed, so
#: conversions are being re-encoded in software instead. Named because app/toolchain.py
#: raises and dismisses it by type, one row per configured device (dev/changelog/1125).
GPU_ENCODER_UNAVAILABLE = 'GPU_ENCODER_UNAVAILABLE'

#: A recording is waiting on a dead stream (RETRYING) and capturing nothing. Named because
#: app/watchdog.py raises it and clear_recording_retrying_alert() below dismisses it
#: (dev/changelog/1264).
RECORDING_RETRYING = 'RECORDING_RETRYING'

#: The APScheduler loop thread exited, so nothing scheduled fires again until the app
#: restarts. Named because app/scheduler.py raises it from the dying thread and dismisses
#: it by type when the next start brings the loop back (dev/changelog/1114).
SCHEDULER_STOPPED = 'SCHEDULER_STOPPED'
#: One pass of that loop failed after handing jobs to workers and the loop carried on.
#: Named because the raise site is a scheduler subclass whose reader should not have to
#: find the literal (dev/changelog/1114).
SCHEDULER_PASS_FAILED = 'SCHEDULER_PASS_FAILED'

#: A capture failed because the account's active stream host stopped resolving, and the
#: account rolled onto the next host on its list - or could not, because none resolves.
#: Named because app/account_links.py raises and dismisses it by type: cleared when the
#: account next syncs on the new host or the user edits the list (dev/changelog/1168).
ACCOUNT_HOST_ROLLED = 'ACCOUNT_HOST_ROLLED'

#: A channel group's delete date came and a recording scheduled from it kept the group. Named
#: because app/channel_groups.py raises and dismisses it by type, keyed on the group
#: (channel_groups.delete_alert_source()), as do the routes that change the date or delete the
#: group (dev/changelog/1839).
GROUP_DELETE_HELD = 'GROUP_DELETE_HELD'
#: A channel group's delete date came and the delete itself failed. Raised once per delete date by
#: app/channel_groups.py; a record of a failure, not a standing condition, so it is dismissed by a
#: person (dev/changelog/1839).
GROUP_DELETE_FAILED = 'GROUP_DELETE_FAILED'

#: A capture failed because the active host on a LOGIN's own list stopped resolving, and the
#: login rolled onto its next host - or could not (DESIGN-account-providers.md §14.6,
#: dev/changelog/1778). Not ACCOUNT_HOST_ROLLED: no account's stored URLs moved. Keyed on the
#: login; cleared when the login's host list is edited or another host is made active.
LOGIN_HOST_ROLLED = 'LOGIN_HOST_ROLLED'

#: The account's active stream host did not answer at its last full check (app/host_checks.py,
#: dev/changelog/1674). Named because host_checks raises and clears it by type, per account.
ACCOUNT_HOST_NOT_ANSWERING = 'ACCOUNT_HOST_NOT_ANSWERING'

#: The active host on a LOGIN's own list did not answer at its last full check
#: (DESIGN-account-providers.md §14.7). Keyed on the login, so it shows on every account
#: holding it; not ACCOUNT_HOST_NOT_ANSWERING, whose source and words are one account's.
LOGIN_HOST_NOT_ANSWERING = 'LOGIN_HOST_NOT_ANSWERING'

#: A standby host on the account started or stopped answering between two full checks. Named
#: because host_checks raises it by type; one per change, so each is a line on Activity.
ACCOUNT_HOST_ANSWER_CHANGED = 'ACCOUNT_HOST_ANSWER_CHANGED'

#: A capture failed because the server refused the credentials of one of the account's
#: listed logins (ffmpeg's 401/403). Named because app/account_links.py raises it by type,
#: at most once per refusal cooldown window per login (dev/changelog/1169).
ACCOUNT_LOGIN_REFUSED = 'ACCOUNT_LOGIN_REFUSED'

#: The end date an Xtream account's provider reports is within a week, or has passed. Named
#: because app/account_expiry.py raises and clears both by type (dev/changelog/2002).
ACCOUNT_EXPIRING = 'ACCOUNT_EXPIRING'
ACCOUNT_EXPIRED = 'ACCOUNT_EXPIRED'

#: A sync found the account's playlist on a different host or login than the row listed for
#: it, and rewrote the row (app/account_links.py, dev/changelog/1670). Two types because the
#: severity is the type's: the row is turned on, so new streams go out with a host or login
#: the user did not pick (WARN) - or it is off, so nothing changes for streams (INFO).
ACCOUNT_PLAYLIST_CHANGED = 'ACCOUNT_PLAYLIST_CHANGED'
ACCOUNT_PLAYLIST_CHANGED_UNUSED = 'ACCOUNT_PLAYLIST_CHANGED_UNUSED'

#: Recordings on two or more accounts of one provider stalled within a few minutes of each
#: other - the provider's outage, said once per provider rather than once per recording
#: (app/provider_stalls.py, dev/changelog/1476).
PROVIDER_STALLS_CORRELATED = 'PROVIDER_STALLS_CORRELATED'

# The ways an auto-record rule cannot do its job (app/auto_rules.py,
# DESIGN-autoschedule.md §6). A rule scheduling something is never an alert - its history and
# the recording's own event show that (dev/changelog/923).
AUTO_RULE_CAPPED = 'AUTO_RULE_CAPPED'
AUTO_RULE_BROKEN = 'AUTO_RULE_BROKEN'
AUTO_RULES_GUIDE_SHORT = 'AUTO_RULES_GUIDE_SHORT'
#: A rule that names a league has a game starting within hours that nothing lists and no event
#: channel names, so it will be missed (app/auto_rules.py, dev/changelog/1490).
AUTO_RULE_GAME_UNLISTED = 'AUTO_RULE_GAME_UNLISTED'

#: Types nothing raises any more, kept in ALERT_TYPES below purely so the rows already in
#: the database still render with a label.
#:
#: An alert is for a real problem: content already lost, a recording that will fail, the app
#: broken or needing a human, or guide/stream data going bad (dev/changelog/923). Each type
#: here reports something that is none of those, and each is shown instead on the group,
#: recording, account or page it concerns - which is both quieter and more useful, since it
#: is where somebody asking the question already looks. In the week measured before this
#: changed, these twelve were 189 of 198 alerts raised (dev/changelog/928).
#:
#: The three SYNC_EPG_* types are the exception: still real problems, retired because the
#: per-source EPG_SOURCE_* types replaced them (dev/changelog/1101).
#:
#: Adding a type here means its raise sites go at the same time; ALERT_TYPES keeps the entry.
#: Enforced by tests/test_retired_alert_types.py, which fails on a create_alert() of any of
#: them anywhere in app/.
RETIRED_ALERT_TYPES = frozenset({
    'GROUP_FORMAT_MISMATCH',
    'GROUP_NO_ELIGIBLE_MEMBER',
    'RECORDING_FORMAT_OVERRIDE',
    'RECORDING_FORMAT_CHANGED',
    'SYNC_CHANNELS_NEW',
    'SYNC_CHANNELS_MISSING',
    'SYNC_STREAM_URLS_CONSTRUCTED',
    'MALFORMED_CHANNEL_URLS',
    'DUPLICATE_STREAM_IDS_SKIPPED',
    'HEALTH_CHECK_COMPLETE',
    'JOB_SKIPPED',
    'CHANNEL_HIDE_RULES_NOT_APPLIED',
    'SYNC_EPG_FETCH_FAILED',
    'SYNC_EPG_COLLAPSE_REFUSED',
    'SYNC_EPG_IMPORT_TRUNCATED',
    # Nothing has written it since a recording that cannot have a connection slot waits for one
    # instead of connecting over the limit (dev/changelog/854).
    'RECORDING_OVER_CONNECTION_LIMIT',
})

# Registry of all known alert types.
# severity: ERROR | CRIT | WARN | INFO
#
# self_clearing: True marks a type the app dismisses BY ITSELF once the condition stops
# being true. It is what puts a row under the Alerts page's "Active alerts" card, which
# carries no Dismiss - offering one would let a problem that is still happening be hidden,
# and the card's own name would stop being true (dev/changelog/932).
#
# Set it on a new type only when a clearing path actually exists and you can point at it.
# The flag lives on the entry rather than in a list elsewhere so that it is in front of
# whoever adds the type; tests/test_self_clearing_alerts.py scans app/ for the dismiss call
# sites and fails if the two disagree in either direction.
#
# desc: one short sentence on when or why the kind fires, under its name on the Alerts page's
# Notifications tab. A kind whose name already says it has none (dev/changelog/2133).
ALERT_TYPES = {
    'LOG_ERROR': {
        'label': 'Application error (log)', 'severity': 'ERROR',
        'desc': 'Any error ChannelBin writes to its log.'},
    'LOG_CRIT': {
        'label': 'Application critical (log)', 'severity': 'CRIT',
        'desc': 'Anything ChannelBin writes to its log as critical.'},
    'JOB_SKIPPED': {'label': 'Scheduled job skipped',      'severity': 'INFO'},
    'MALFORMED_CHANNEL_URLS': {'label': 'Malformed channel URLs skipped', 'severity': 'INFO'},
    # A stream_id repeated within one playlist/catalog - the URL-derived id can collide
    # innocuously (a .ts/.m3u8 variant of the same numeric tail) or genuinely conflict (two
    # distinct provider URLs landing on the same parsed/hashed id), and either way the second
    # occurrence is dropped (dev/docs/BUGS.md 2026-08-30). Retired: the count is a column on
    # the sync that skipped them and is shown on the account page (dev/changelog/926).
    'DUPLICATE_STREAM_IDS_SKIPPED': {
        'label': 'Duplicate stream IDs skipped', 'severity': 'INFO'},
    # A hide-rule pass was refused for database contention, so the rules are saved but not
    # yet reflected in what you are being offered (dev/changelog/776). Retired: the Hide
    # Rules page itself now banners that state, naming the blocker and the retry time, which
    # is the page the person who just saved the rule is already looking at.
    'CHANNEL_HIDE_RULES_NOT_APPLIED': {
        'label': 'Channel hide rules not applied yet', 'severity': 'INFO'},
    # A one-time startup repair moved stored health scores back onto the observations on
    # record, after a repeated post-capture analysis had counted some of them twice
    # (app/health_recompute.py::repair_duplicated_capture_corrections, dev/changelog/951). The
    # scores move with nothing the user did behind them, which is precisely the number a user
    # cannot otherwise explain, so it is announced rather than left on each channel's timeline.
    'HEALTH_SCORES_REPAIRED': {
        'label': 'Channel health scores recomputed', 'severity': 'INFO',
        'desc': 'ChannelBin fixed health scores that had counted something twice.'},
    'GROUP_FORMAT_MISMATCH': {'label': 'Merged channel format mismatch', 'severity': 'WARN'},
    # Retired along with GROUP_FORMAT_MISMATCH above: a group whose lock leaves nothing
    # eligible says so on the group page's own override banner, and the recording made under
    # that override carries a RECORDING_FORMAT_OVERRIDE event that survives onto the artifact
    # - which is the disclosure that actually matters six weeks later.
    'GROUP_NO_ELIGIBLE_MEMBER': {'label': 'Merged channel has no eligible channel', 'severity': 'WARN'},
    # A group sitting in the TV Guide with nothing switched on for recording, reached
    # without a human to confirm it (DESIGN-channel-groups-model.md 15, breach path 3).
    # ERROR rather than WARN, and deliberately louder than GROUP_NO_ELIGIBLE_MEMBER above:
    # that one is a group that can still record, badly. This one cannot produce a file at
    # all, and the row will go on looking normal in the guide until somebody fixes it.
    'GROUP_GUIDE_NO_RECORDING_MEMBER': {
        'label': 'Merged channel in guide has no recording channel', 'severity': 'ERROR',
        'self_clearing': True,
        'desc': 'A merged channel in the guide has no channel set to record, so it cannot record.'},
    # A group's delete date came, and a recording scheduled from it kept the group: deleting it
    # would have cancelled that recording, which only a person decides
    # (app/channel_groups.py::delete_due_groups, dev/changelog/1839). It stays kept until the
    # person acts, so it is taken down by a change of the date and by the group's delete.
    'GROUP_DELETE_HELD': {
        'label': 'Merged channel kept for a scheduled recording', 'severity': 'WARN',
        'self_clearing': True,
        'desc': "A merged channel's delete date came, but a scheduled recording still needs it."},
    'GROUP_DELETE_FAILED': {
        'label': 'Merged channel delete failed', 'severity': 'WARN',
        'desc': 'A merged channel could not be deleted on its delete date.'},
    'RECORDING_FORMAT_OVERRIDE': {'label': 'Recording started off the merged channel format', 'severity': 'WARN'},
    # A recording that actually changed format part-way through. Distinct from the override
    # above, which is about where a recording STARTED: this one is about the finished file
    # having two formats in it, since the container header advertises only the first
    # (dev/changelog/754). Retired: every divergent segment still writes its own
    # RECORDING_FORMAT_CHANGED event, and the recording's detail page is where a question
    # about that file gets asked.
    'RECORDING_FORMAT_CHANGED': {'label': 'Recording changed format mid-run', 'severity': 'WARN'},
    # Not self_clearing, unlike every other SYNC_* type below: _alert_url_drift refreshes a
    # standing row but has no dismiss branch, because nothing observes the URLs going back
    # to what they were. A drift that has been dealt with is dismissed by hand.
    'PROVIDER_URLS_CHANGED': {
        'label': 'Provider stream URLs changed', 'severity': 'WARN',
        'desc': "A sync found the provider's stream addresses changed."},
    # Retired: the three per-account EPG types became the per-source EPG_SOURCE_* types
    # below, so a provider feed and a URL feed fail the same way (DESIGN-epg-sources.md §9,
    # dev/changelog/1101). Kept so their rows still render.
    'SYNC_EPG_FETCH_FAILED': {'label': 'EPG fetch failed', 'severity': 'WARN'},
    'SYNC_EPG_COLLAPSE_REFUSED': {
        'label': 'EPG import refused (collapse guard)', 'severity': 'WARN'},
    'SYNC_EPG_IMPORT_TRUNCATED': {
        'label': 'EPG import cut short (truncated feed)', 'severity': 'WARN'},
    # One EPG source's refresh degraded (DESIGN-epg-sources.md §9.1). Keyed on the source,
    # so a feed several accounts read raises once, and each clears on that source's next
    # healthy refresh.
    'EPG_SOURCE_FETCH_FAILED': {
        'label': 'EPG source fetch failed', 'severity': 'WARN', 'self_clearing': True},
    'EPG_SOURCE_COLLAPSE_REFUSED': {
        'label': 'EPG source import refused (collapse guard)', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'A guide came back far smaller than before, so the old listings were kept.'},
    # Distinct from the two above because the source's old listings are already gone by
    # the time this fires: the delete commits before the parse loop, so their "previous
    # listings were kept" wording would be false here (DESIGN-sync-resilience.md §3).
    'EPG_SOURCE_IMPORT_TRUNCATED': {
        'label': 'EPG source import cut short (truncated feed)', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'A guide download ended early, so some listings are missing.'},
    # An import left channels that had a guide with none from any source - at least
    # sync.epg_coverage_lost_alert_percent of them; a smaller loss is routine provider churn
    # and is named on the sync log only (dev/changelog/1360). The one surface that sees a
    # feed landing just above the collapse threshold: the guard counts rows, this names
    # channels (DESIGN-epg-sources.md §9.1). Not self_clearing: it reports something one
    # import did, and the next import counts only channels that still had a guide, so
    # nothing ever observes the loss being over. One row per lossy import, dismissed by the
    # user - it used to clear on the next import that lost nothing new, which hid a loss
    # nobody had read while the channels stayed dark (dev/changelog/1361).
    'EPG_SOURCE_COVERAGE_LOST': {
        'label': 'Channels lost their guide', 'severity': 'WARN',
        'desc': 'A guide import left channels with no listings.'},
    # A source on its own refresh interval with no good refresh in twice that interval. A
    # source riding its owner's sync is covered by SYNC_ACCOUNT_OVERDUE instead
    # (DESIGN-epg-sources.md §12.1).
    'EPG_SOURCE_STALE': {
        'label': 'EPG source stale', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'A guide has not refreshed in twice its usual time.'},
    # A lineup's last refresh failed or was refused; its entries are the ones it held. Clears
    # at its next good refresh, when it is turned off, or when it is deleted
    # (provider_lineups._update_alert(), dev/changelog/2046).
    'PROVIDER_LINEUP_REFRESH_FAILED': {
        'label': 'Lineup not refreshed', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'A lineup could not refresh, so it keeps the channels it had.'},
    # An account that was really a curated list became a lineup (app/lineup_conversion.py,
    # dev/changelog/2053); the report it links to is on the lineup's page. And one that
    # stopped partway, which clears when a later try finishes it.
    'ACCOUNT_BECAME_LINEUP': {
        'label': 'Account became a lineup', 'severity': 'INFO',
        'desc': 'An account that only listed channels was turned into a lineup.'},
    # An account delete a stop interrupted could not be finished at the next start
    # (routes/accounts.py::resume_interrupted_deletes(), dev/changelog/2148). Cleared with the
    # account's other alerts when the account goes.
    'ACCOUNT_DELETE_INTERRUPTED': {
        'label': 'An account delete did not finish', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'A delete was interrupted and the account is still here with part of its channels.'},
    'LINEUP_CONVERSION_STOPPED': {
        'label': 'Turning an account into a lineup stopped', 'severity': 'WARN',
        'self_clearing': True},
    # The expiration date the user gave a source (EpgSource.expires_on) is near, or has come.
    # Both clear when the date is moved later or taken off, the source is turned off or
    # deleted; the heads-up also clears when the expired one takes its place
    # (accounts.update_source_expiry_alerts(), dev/changelog/1724).
    'EPG_SOURCE_EXPIRING': {
        'label': 'EPG source expires soon', 'severity': 'INFO', 'self_clearing': True,
        'desc': 'The end date you gave a guide is near.'},
    'EPG_SOURCE_EXPIRED': {
        'label': 'EPG source expired', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'The end date you gave a guide has passed.'},
    # The end date an Xtream account's provider reports is within a week, or has passed
    # (app/account_expiry.py, dev/changelog/2002). Keyed on the account and the date, so a
    # renewal clears it and a person's Dismiss holds for that date. WARN while nothing is
    # lost yet; ERROR once the provider will refuse every stream on it.
    ACCOUNT_EXPIRING: {
        'label': 'IPTV subscription expires soon', 'severity': 'WARN', 'self_clearing': True,
        'desc': "The provider's end date is less than a week away."},
    ACCOUNT_EXPIRED: {
        'label': 'IPTV subscription expired', 'severity': 'ERROR', 'self_clearing': True,
        'desc': 'The provider says the subscription has ended. Its streams will be refused.'},
    # A source other accounts read was deleted, by hand or with its owner. Not
    # self-clearing: nothing will ever refresh a source that is gone, so this is the one
    # place its readers' lost channels are named (DESIGN-epg-sources.md §9.5).
    'EPG_SOURCE_REMOVED': {
        'label': 'EPG source removed', 'severity': 'INFO',
        'desc': 'A guide other accounts used was deleted.'},
    'SYNC_FEED_SHRUNK': {
        'label': 'Provider feed shrunk', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'A sync listed far fewer channels than the one before.'},
    'SYNC_LIVE_CLASSIFY_UNAVAILABLE': {
        'label': 'Live/VOD catalog unavailable', 'severity': 'WARN', 'self_clearing': True,
        'desc': "The provider's catalog could not be read to tell live channels from VOD."},
    'SYNC_LIVE_CLASSIFY_REFUSED': {
        'label': 'Live/VOD filtering refused (collapse guard)', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'Telling live channels from VOD would have dropped too many, so it was skipped.'},
    'SYNC_STREAM_URLS_CONSTRUCTED': {'label': 'Stream URLs constructed, not provided', 'severity': 'INFO'},
    # app/stream_check.py: a stream check found the account itself not working (a refused
    # login, an unreachable stream server, URLs the provider does not recognize). Cleared by
    # the next check in which a channel plays (dev/changelog/1665).
    'ACCOUNT_STREAM_CHECK_FAILED': {
        'label': 'Account stream check failed', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'A stream check found the account not working: a refused login, or a server that does not answer.'},
    'SYNC_URL_CONSTRUCTION_BLOCKED': {
        'label': 'Cannot build stream URLs (no format set)', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'An account has no stream address format, so no channels could be added.'},
    'SYNC_CHANNELS_MISSING': {'label': 'Channels missing from provider', 'severity': 'INFO'},
    'SYNC_CHANNELS_NEW': {'label': 'New channels from provider', 'severity': 'INFO'},
    # Retired, kept purely so historical rows still render with a label: nothing writes it any
    # more. A recording that cannot have a slot now waits for one instead of connecting over
    # the limit (dev/changelog/854), which is RECORDING_WAITING_FOR_CONNECTION_SLOT below.
    'RECORDING_OVER_CONNECTION_LIMIT': {'label': 'Recording started over connection limit', 'severity': 'WARN'},
    # WARN, not ERROR: nothing malfunctioned, and the recording may yet start in full. It
    # is not INFO either - a recording that is not capturing while its window runs is
    # degrading, and the user is the only one who can free a slot or raise the limit.
    'RECORDING_WAITING_FOR_CONNECTION_SLOT': {
        'label': 'Recording waiting for a connection slot', 'severity': 'WARN',
        'self_clearing': True,
        'desc': "A recording is waiting for one of the account's connections to free up."},
    'RECORDING_FAILED_CONNECTION_LIMIT': {
        'label': 'Recording failed (waited for a connection slot)', 'severity': 'ERROR',
        'desc': 'A recording waited for a free connection, and none came in time.'},
    'RECORDING_CHANNEL_FAILING': {
        'label': 'Scheduled recording channel failing', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'The channel for an upcoming recording is failing.'},
    # ERROR, unlike the pre-start warning above: this is content being lost right now, and
    # the person may still have time to record it some other way. One row per outage,
    # cleared when a segment captures past the dead-stream window again or the recording
    # ends (dev/changelog/1264).
    RECORDING_RETRYING: {
        'label': 'Recording not capturing (retrying a dead stream)', 'severity': 'ERROR',
        'self_clearing': True,
        'desc': "A recording's stream died, and ChannelBin is retrying it."},
    # The watchdog ran out of things to try before the stop time and ended the capture, which is
    # joined. ERROR: the rest of the window is lost. Not self-clearing, since nothing brings that
    # back; a record of the loss, cleared by the user (dev/changelog/1404).
    'RECORDING_GAVE_UP': {
        'label': 'Recording ended early', 'severity': 'ERROR',
        'desc': 'A recording ran out of things to try and stopped before its end time.'},
    'SEARCH_INDEX_REBUILD_FAILED': {
        'label': 'Search index rebuild failed', 'severity': 'ERROR', 'self_clearing': True},
    'CONVERSION_FAILED': {
        'label': 'Conversion failed', 'severity': 'ERROR', 'self_clearing': True,
        'desc': 'A finished recording could not be converted.'},
    # The three below name failures that used to reach the Alerts page only through the
    # log->alert catch-all in app/__init__.py. With no type of their own they had no deep
    # link and, more to the point, nothing that could ever clear them: one sync failure
    # sat open through eight days of successful syncs (dev/changelog/930). ERROR because
    # each one is work already lost, not a degradation.
    'SYNC_FAILED': {
        'label': 'Account sync failed', 'severity': 'ERROR', 'self_clearing': True},
    # "Try it with example channels" finished without doing everything it said it would
    # (app/examples.py, dev/changelog/1281): the body names each part that did not happen
    # and why. WARN: the examples are a demonstration, so nothing of the user's is at risk.
    # Not self-clearing - nothing re-runs the load - so the user dismisses it.
    'EXAMPLES_INCOMPLETE': {
        'label': 'Example channels loaded only in part', 'severity': 'WARN'},
    # An account that has fallen a whole sync interval past due because its scheduled syncs
    # keep being deferred past recordings (dev/changelog/941). WARN, not ERROR: nothing has
    # been lost yet, the channel list and guide are just going stale. An individual deferred
    # sync is deliberately NOT an alert - it is shown on the account's own sync history and in
    # the corrected "next sync" time (dev/changelog/923 decision 8).
    'SYNC_ACCOUNT_OVERDUE': {
        'label': 'Account sync overdue', 'severity': 'WARN', 'self_clearing': True,
        'desc': "An account's sync keeps waiting for recordings and is now a full interval late."},
    # The account's active stream host stopped resolving and a capture failure rolled it
    # onto the next listed host, rewriting the account's stream URLs (app/account_links.py,
    # dev/changelog/1168). WARN: the recording that tripped it relaunches on the new host
    # at its next segment, so nothing is lost unless every listed host is dead - and then
    # the same type says so. Self-clearing: the next successful sync on the new host, or
    # the user editing the host list, dismisses it.
    ACCOUNT_HOST_ROLLED: {
        'label': 'Account stream host rolled', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'The stream host in use stopped working, so ChannelBin moved to the next one.'},
    # The same for a login's own host list (dev/changelog/1778): streams seated on the login
    # go out on the new host from their next segment, on every account holding it. Cleared
    # when the user edits the login's list or makes another of its hosts active; a sync
    # proves nothing about a login's host, so it does not clear it.
    LOGIN_HOST_ROLLED: {
        'label': 'Login stream host rolled', 'severity': 'WARN', 'self_clearing': True,
        'desc': "A login's stream host stopped working, so ChannelBin moved to the next one."},
    # The active host did not answer at its last full check (dev/changelog/1674). WARN, not
    # ERROR: streams still use it, and a host is swapped only when it stops resolving, so this
    # is the user's cue to Make active another one. Self-clearing: the next full check that
    # finds it answering, or the account moving to another active host, dismisses it.
    ACCOUNT_HOST_NOT_ANSWERING: {
        'label': 'Account active stream host not answering', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'The stream host in use did not answer its last check.'},
    # The same for a login's own active host: streams seated on the login still use it on
    # every account holding it. Self-clearing: a full check that finds it answering, or the
    # login moving to another active host, dismisses it.
    LOGIN_HOST_NOT_ANSWERING: {
        'label': 'Login active stream host not answering', 'severity': 'WARN', 'self_clearing': True,
        'desc': "A login's stream host in use did not answer its last check."},
    # A standby host started or stopped answering. INFO: nothing streams from it, so it is a
    # line on the account's Activity card, not a problem; the user dismisses it.
    ACCOUNT_HOST_ANSWER_CHANGED: {
        'label': 'Account standby stream host answer changed', 'severity': 'INFO',
        'desc': 'A standby stream host started or stopped answering.'},
    # A listed login was refused by the server (401/403) and is skipped for the refusal
    # cooldown while another login on the account has a free seat (dev/changelog/1169).
    # WARN: the capture relaunches on another login at its next segment. NOT self-clearing,
    # on purpose: there is no cheap "a capture on this login succeeded since" signal, and a
    # self-clearing alert cannot be dismissed by hand, so a one-off panel hiccup would sit
    # in Active alerts until the login was removed. Raised at most once per cooldown window
    # per login instead, and the user dismisses it.
    ACCOUNT_LOGIN_REFUSED: {
        'label': 'Account login refused', 'severity': 'WARN',
        'desc': 'The provider refused a login, so ChannelBin uses another for a while.'},
    # A sync rewrote the playlist's own host or login row because the playlist changed; the
    # switch beside it stayed where the user left it. One alert per change, so each is a line
    # on the account's Activity card. Not self-clearing: it is a fact about one sync, not a
    # standing condition, and the user dismisses it.
    ACCOUNT_PLAYLIST_CHANGED: {
        'label': 'Account playlist host or login changed (in use)', 'severity': 'WARN',
        'desc': 'A sync found a new host or login in the playlist.'},
    ACCOUNT_PLAYLIST_CHANGED_UNUSED: {
        'label': 'Account playlist host or login changed (turned off)', 'severity': 'INFO',
        'desc': 'A sync found a new host or login in the playlist, for one you turned off.'},
    # Stalls on two or more accounts of one provider inside five minutes. WARN: every
    # recording restarts and fails over on its own; this is the one line that says the stalls
    # are one outage. Refreshed while the window keeps filling, never stacked. NOT
    # self-clearing, for the same reason as ACCOUNT_LOGIN_REFUSED: "the provider recovered"
    # has no cheap signal, and a self-clearing alert cannot be dismissed by hand.
    PROVIDER_STALLS_CORRELATED: {
        'label': 'Provider stalls correlated', 'severity': 'WARN',
        'desc': "Streams stalled on two or more of one provider's accounts within 5 minutes."},
    'RECORDING_MOVE_FAILED': {
        'label': 'Recording move failed', 'severity': 'ERROR', 'self_clearing': True,
        'desc': 'A finished recording could not be moved to its folder.'},
    # The converted file is missing video its source has, so the source was kept rather than
    # deleted (dev/changelog/1200). WARN, not ERROR: nothing is lost while the source is on
    # disk, and a Retry converts it again. Cleared by a later conversion that checks clean,
    # and at startup once the kept source is gone - deleting it by hand is how the user
    # accepts the damaged file, since an Active alert offers no Dismiss.
    'CONVERTED_FILE_GAPS': {
        'label': 'Converted file has gaps', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'A converted file is missing video the original has, so the original was kept.'},
    # The picture and sound end apart (app/track_ends.py). No self-clearing path: nothing
    # re-captures the recording, so what clears it is a person who has looked.
    'RECORDING_OUT_OF_STEP': {
        'label': 'Picture and sound out of step', 'severity': 'WARN',
        'desc': "A recording's picture and sound end at different times."},
    # Unlike the two above, this one has no self-clearing path and is not expected to grow
    # one: nothing re-runs a concatenation that found nothing to concatenate, so it is a
    # record of a loss and is cleared only by deleting the recording.
    # The TYPE is stored on existing rows and compared against, so it keeps its name; only
    # the label a human reads is the phase's own word (dev/changelog/961).
    'CONCATENATION_FAILED': {
        'label': 'Join failed', 'severity': 'ERROR',
        'desc': "A recording's pieces could not be joined into one file."},
    'CONFIG_FILE_MISSING': {'label': 'Config file missing', 'severity': 'CRIT'},
    # A setting a user had turned on no longer exists, so what it did has stopped. Raised once,
    # when startup removes the key from config.yaml (dev/changelog/1498).
    'SETTING_REMOVED': {
        'label': 'Setting removed', 'severity': 'WARN',
        'desc': 'An upgrade removed a setting you had on, so what it did has stopped.'},
    # A setting startup moved somewhere else, where it still does what it did. Raised once,
    # when the key leaves config.yaml (the main IPTV output login, dev/changelog/1781).
    'SETTING_MOVED': {
        'label': 'Setting moved', 'severity': 'INFO',
        'desc': 'An upgrade moved a setting. It still works.'},
    'HEALTH_CHECK_COMPLETE': {'label': 'Health check completed', 'severity': 'INFO'},
    # A repeating health check whose row has no hour or minute, so it was not scheduled
    # and will never run on its own (dev/changelog/1110). Registering it anyway would fire
    # it every second. Not self_clearing: the delete path cancels a job's schedule inside
    # its caller's commit unit, where an alert dismiss would commit that unit early.
    'HEALTH_CHECK_SCHEDULE_INVALID': {
        'label': 'Health check has no time set', 'severity': 'WARN',
        'desc': 'A repeating health check has no time set, so it never runs.'},
    # Raised once per check that kept being cut off (app/restart_resume.py).
    'HEALTH_CHECK_NOT_RESUMED': {
        'label': 'Health check not carried on', 'severity': 'WARN',
        'desc': 'ChannelBin kept stopping soon after it carried on with a health check, so it '
                'stopped trying.'},
    'HEALTH_CHECK_WINDOW': {
        'label': 'Maintenance window closed with work left over', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'The maintenance window closed before its work was done.'},
    # WARN, not ERROR: the log->alert handler in app/__init__.py already creates an alert
    # for any ERROR-level log record, so this stays WARN to avoid a second, duplicate alert
    # if the lockout is also logged at ERROR - it isn't (log.warning), but the severity
    # still has to not collide with that path.
    'AUTH_LOGIN_LOCKOUT': {
        'label': 'Login lockout (too many failed attempts)', 'severity': 'WARN',
        'desc': 'Too many wrong passwords, so logins are paused for a while.'},
    NOTIFICATION_SERVICE_URL_PLACEHOLDER: {
        'label': 'Notification service URL is still its placeholder', 'severity': 'WARN',
        'self_clearing': True,
        'desc': "A service's address is still the example one."},
    # WARN for the same reason its placeholder sibling above is: nothing in the app
    # malfunctioned, one outbound service is degraded. ERROR would also double up with the
    # log->alert handler, since the send failure is logged on the way here.
    NOTIFICATION_SERVICE_SEND_FAILED: {
        'label': 'Push notification service failing', 'severity': 'WARN',
        'self_clearing': True},
    'SECOND_INSTANCE_DETECTED': {
        'label': 'Second live instance detected', 'severity': 'CRIT',
        'desc': 'Another ChannelBin is running on the same files.'},
    # The output feed (app/output_feed.py, DESIGN-output-feed.md section 8). INFO for the two
    # about one viewer: a recording taking an IPTV player's seat is ChannelBin doing what it is for, and
    # the IPTV player reconnects on its own; the point is that the cut is named, never silent. WARN
    # for a group played with nothing servable - that one is a configuration to fix.
    'VIEWER_PREEMPTED': {
        'label': 'IPTV player cut for a recording', 'severity': 'INFO',
        'desc': 'A recording took the connection an IPTV player was using.'},
    'VIEWER_REFUSED': {
        'label': 'IPTV player refused', 'severity': 'INFO',
        'desc': 'An IPTV player asked for a channel and was turned away.'},
    'FEED_NO_MEMBER': {
        'label': 'IPTV output has nothing to play', 'severity': 'WARN',
        'desc': 'An IPTV player asked for a channel, and nothing could play it.'},
    # The one thread every scheduled recording, sync and window check depends on has
    # exited. Self-clearing because the only thing that ends the condition is the next
    # start, and init_scheduler() dismisses the row there (dev/changelog/1114).
    'SCHEDULER_STOPPED': {
        'label': 'Scheduler stopped', 'severity': 'ERROR', 'self_clearing': True,
        'desc': 'The scheduler stopped, so nothing scheduled will start.'},
    # A scheduler pass failed between dispatching its jobs and writing their next run
    # times, and the loop kept going. Not self-clearing: it is an event, not a state, and
    # a job handed off just before the failure may have run twice - that is for a person
    # to look at and dismiss.
    'SCHEDULER_PASS_FAILED': {
        'label': 'Scheduler pass failed', 'severity': 'ERROR',
        'desc': 'A scheduler pass failed, so a job may have run twice.'},
    'RECORDING_RESUME_REFUSED': {
        'label': 'Recording resume refused (segment still growing)', 'severity': 'ERROR',
        'desc': 'After a restart, a recording looked like it was still running, so it was left alone.'},
    # WARN, not ERROR: nothing in the app malfunctioned - it was not running. The
    # recording is degraded (its tail was never captured), which is the WARN band the
    # sync-degradation types above already use.
    'CAPTURE_LOST_TO_OUTAGE': {
        'label': 'Capture lost while service was down', 'severity': 'WARN',
        'desc': 'ChannelBin was not running for part of a recording.'},
    'RECORDING_FAILED_CONVERSION_COLLISION': {
        'label': 'Recording failed (waited for conversion)', 'severity': 'ERROR',
        'desc': 'A recording waited for a conversion to finish, and its time ran out.'},
    # WARN, matching the log level the same condition is written at, and matching the band
    # every other "nothing malfunctioned, something the user asked for is degraded" type
    # above already uses. Not ERROR/CRIT: those would also double up with the log->alert
    # handler in app/__init__.py, and the condition here is a configuration state rather
    # than a failure.
    AUTH_GATE_INERT: {
        'label': 'Login gate enabled but has no password', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'Require a password is on, but no password is set.'},
    # ERROR, unlike the WARN band the other "configuration is degraded" types above sit
    # in: a DVR output directory that stopped answering does not degrade recording, it
    # disables it outright, and every recording that starts meanwhile fails immediately.
    # No double-up with the log->alert handler in app/__init__.py, which keys on a log
    # record's own level - the condition is logged at WARNING (app/fs_utils.py).
    STORAGE_PATH_UNUSABLE: {
        'label': 'Storage path unusable', 'severity': 'ERROR', 'self_clearing': True,
        'desc': 'A recordings folder stopped answering, so recordings there fail.'},
    # ERROR for the same reason STORAGE_PATH_UNUSABLE above is, and not the WARN band the
    # "something is degraded" types sit in: a missing ffmpeg does not degrade recording, it
    # disables it, and every recording that starts meanwhile fails immediately. A missing
    # ffprobe shares the band deliberately - it is silent rather than loud on every other
    # surface, which is exactly what makes it worth the louder one here. No double-up with
    # the log->alert handler in app/__init__.py: the condition is logged at WARNING
    # (app/toolchain.py).
    EXTERNAL_TOOL_MISSING: {
        'label': 'External tool missing (ffmpeg/ffprobe)', 'severity': 'ERROR',
        'self_clearing': True,
        'desc': 'ffmpeg or ffprobe cannot be found, so nothing can record.'},
    # WARN, not ERROR: a conversion still completes, on the CPU. The alert exists so a GPU
    # that was asked for and is not doing the work is never a quiet fallback
    # (dev/changelog/1125). Raised by app/toolchain.py when the trial encode fails and
    # dismissed by it on the next pass, so it clears itself the moment the device works.
    GPU_ENCODER_UNAVAILABLE: {
        'label': 'GPU encoder not working (conversion falling back to software)',
        'severity': 'WARN', 'self_clearing': True,
        'desc': 'The GPU failed its test, so conversions use the CPU.'},
    # A rule left at least one upcoming showing unscheduled because it already has as many
    # scheduled recordings as its cap allows: a recording that will not be made. Cleared by
    # an evaluation that leaves none, or by the rule being paused, edited or deleted.
    AUTO_RULE_CAPPED: {
        'label': 'Auto-record rule at its cap', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'A rule skipped a showing because it is at its limit of recordings.'},
    # A rule that cannot run at all - it names something that is gone, its search no longer
    # parses, or it matches more than the engine will read. Never a rule quietly matching
    # nothing. Cleared by an evaluation that runs it, or by a pause, edit or delete.
    AUTO_RULE_BROKEN: {
        'label': 'Auto-record rule cannot run', 'severity': 'WARN', 'self_clearing': True,
        'desc': 'A rule names something that is gone, or its search no longer works.'},
    # An enabled rule exists and the guide, or a source a rule's matches depend on, reaches
    # less than a day ahead: every rule would match nothing from it and look fine. One row,
    # recomputed by every evaluation.
    AUTO_RULES_GUIDE_SHORT: {
        'label': 'Guide too short for auto-record rules', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'The guide reaches less than a day ahead, so rules have little to match.'},
    # A game an auto-record rule is about starts within six hours with no guide listing, no event
    # channel naming it and nothing recording it. Days ahead that is normal and only shown on the
    # rule's page; this close it is a recording that will not happen. Cleared by the next
    # evaluation that finds something, or by a pause, edit or delete.
    AUTO_RULE_GAME_UNLISTED: {
        'label': 'Auto-record rule has a game nothing lists', 'severity': 'WARN',
        'self_clearing': True,
        'desc': 'A game a rule wants starts within 6 hours, and no channel lists it.'},
}

#: The self_clearing types above, as a set. Derived rather than written out a second time:
#: two hand-kept copies of this membership is how the "Active alerts" card would come to
#: claim a type nothing clears.
SELF_CLEARING_ALERT_TYPES = frozenset(
    name for name, meta in ALERT_TYPES.items() if meta.get('self_clearing'))


def is_self_clearing(alert_type: str) -> bool:
    """True if the app dismisses this type by itself once its condition stops being true.

    An open alert of such a type describes a problem that is STILL HAPPENING, so the Alerts
    page lists it under "Active alerts" and offers no Dismiss: hiding it would throw away
    the only standing evidence of something nobody has fixed, and the app would put it
    straight back (dev/changelog/932). An unknown type is never self-clearing - there is no
    code that would clear it.
    """
    return alert_type in SELF_CLEARING_ALERT_TYPES


def _get_routing(alert_type: str) -> dict:
    """Return routing config for an alert type, merged with defaults."""
    from .config import load_config
    cfg = load_config()
    routing = cfg.get('notifications', {}).get('routing', {})
    defaults = {'in_app': True, 'push_services': []}
    return {**defaults, **routing.get(alert_type, {})}


# ---------------------------------------------------------------------------
# Hiding a whole kind of alert (dev/changelog/2135). A kind is hidden when its routing row's
# `in_app` is false: no row is written and nothing is pushed, whatever `push_services` holds.
# The services stay in the row so showing the kind again pushes where it did. `hidden_at` (UTC)
# and `hidden_from` say when and where it was hidden, for the Alerts page's Hidden tab; a row
# hidden before they existed has neither.
# ---------------------------------------------------------------------------

#: A severity in words, its chip class and the class of an unread row's edge: the Alerts page and
#: the bell both read it (the bell through _summary_alert_dict), so the two say the same word.
SEVERITY_CHIPS = {
    'CRIT':  ('Critical', 'b-fail', 'al-bad'),
    'ERROR': ('Error', 'b-fail', 'al-bad'),
    'WARN':  ('Warning', 'b-warn', 'al-warn'),
    'INFO':  ('Info', 'b-running', 'al-info'),
}
#: The order severities are listed in, the most serious first.
SEVERITY_ORDER = ('CRIT', 'ERROR', 'WARN', 'INFO')

#: Where a kind was hidden: from an alert's "Hide alerts like this", or its switch on Notifications.
HIDDEN_FROM_ALERT = 'alert'
HIDDEN_FROM_NOTIFY = 'notify'
_HIDDEN_FROM = (HIDDEN_FROM_ALERT, HIDDEN_FROM_NOTIFY)


def routing_row(old: dict, in_app: bool, push_services, hidden_from: str) -> dict:
    """The routing row to store for a kind, from the row it had. The one place the row's shape
    is decided, so every writer keeps the stamp the same way: a kind that goes from shown to
    hidden is stamped now and from where; one already hidden keeps the stamp it had (or none);
    a shown kind carries none."""
    if hidden_from not in _HIDDEN_FROM:
        raise ValueError(f'unknown hidden_from {hidden_from!r}')
    old = old or {}
    row = {'in_app': bool(in_app), 'push_services': list(push_services or [])}
    if row['in_app']:
        return row
    if old.get('in_app', True) is False:
        for key in ('hidden_at', 'hidden_from'):
            if old.get(key) is not None:
                row[key] = old[key]
        return row
    row['hidden_at'] = datetime.utcnow().replace(microsecond=0).isoformat()
    row['hidden_from'] = hidden_from
    return row


def set_kind_shown(alert_type: str, shown: bool, hidden_from: str = HIDDEN_FROM_ALERT) -> None:
    """Show or hide every alert of a kind, keeping where it pushes. Holds the config lock across
    the whole read-modify-write (.claude/rules/config.md)."""
    from .config import config_write_lock, load_for_edit, save_config
    if alert_type not in ALERT_TYPES:
        raise ValueError(f'unknown alert type {alert_type!r}')
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        merged = (cfg.get('notifications', {}).get('routing', {}) or {}).get(alert_type) or {}
        routing = file_cfg.setdefault('notifications', {}).setdefault('routing', {})
        routing[alert_type] = routing_row(merged, shown, merged.get('push_services'), hidden_from)
        save_config(file_cfg)


def _stamp_time(value):
    """A stored `hidden_at` as a naive UTC datetime. YAML reads an unquoted timestamp a person
    typed as a datetime and a quoted one as a string; anything else is no time at all."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip()).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def hidden_kinds(cfg: dict) -> list:
    """Every kind of alert hidden whole, from a loaded config: its type, label, when it was hidden
    (None when the row predates the stamp) and from where, the most recently hidden first."""
    routing = (cfg.get('notifications', {}) or {}).get('routing', {}) or {}
    out = []
    for alert_type, row in routing.items():
        if alert_type not in ALERT_TYPES or not isinstance(row, dict) or row.get('in_app', True):
            continue
        hidden_from = row.get('hidden_from')
        out.append({'type': alert_type, 'label': ALERT_TYPES[alert_type]['label'],
                    'hidden_at': _stamp_time(row.get('hidden_at')),
                    'hidden_from': hidden_from if hidden_from in _HIDDEN_FROM else HIDDEN_FROM_NOTIFY})
    out.sort(key=lambda k: k['label'])
    out.sort(key=lambda k: k['hidden_at'] or datetime.min, reverse=True)
    return out


def _build_recording_link(recording_id):
    """Absolute URL to a recording's detail page, for push notifications.

    Returns None if there's no recording_id or no base_url configured (background
    threads have no Flask request context, so url_for(_external=True) isn't usable -
    the base URL has to come from config instead).
    """
    if not recording_id:
        return None
    from .config import load_config, public_url
    base_url = public_url(load_config())
    if not base_url:
        return None
    return f"{base_url}/recordings/{recording_id}"


def normalize_alert_title(title: str) -> str:
    """Collapse embedded numbers in an alert title to a placeholder, so two alerts that
    differ only in a count/id compare equal. This is the match key an ignored-alert
    pattern is keyed on - MALFORMED_CHANNEL_URLS's title carries a live count that changes
    every sync ('skipped 250 malformed channel URL(s)' -> 'skipped 251 ...')."""
    return _ALERT_TITLE_DIGITS_RE.sub('#', title or '')


def has_open_alert(alert_type: str, source: str) -> bool:
    """True if an undismissed alert of this (type, source) pair already stands.

    The read half of the standing-alert pattern several subsystems share: raise one row
    for a condition that persists, dedupe every later observation against it, and dismiss
    it when the condition clears. `source` is the key that separates one instance of the
    condition from another (a service name, a recording/channel pair, a subsystem).
    """
    from .database import Alert
    return Alert.query.filter_by(
        alert_type=alert_type, source=source, dismissed_at=None).first() is not None


def mark_cleared(rows, now=None) -> bool:
    """Take down the open alerts in `rows` because what they describe is over - the app's
    half of dismissed_at, as against a person's Dismiss. Mutates without committing and
    returns whether anything changed; an already-dismissed row keeps its timestamp and its
    owner. Every place the app takes an alert down comes through here, so the Alerts page's
    "Cleared recently" card can tell "it went away" from "someone hid it"
    (dev/changelog/1293, enforced by tests/test_alerts_cleared_recently.py)."""
    now = now or datetime.utcnow()
    changed = False
    for row in rows:
        if row.dismissed_at is None:
            row.dismissed_at = now
            row.cleared_by_app = True
            changed = True
    return changed


def settle_dated_alert(alert_types, prefix: str, want, source, title: str = '',
                       body: str = '') -> None:
    """The one alert a row holds about a date (a subscription or a guide that ends on a
    day): `want`, one of `alert_types` or None, stands under `source`, and every other open
    alert of those types whose source starts with `prefix` is cleared. `source` carries the
    date, so a person's Dismiss holds for that date instead of the hourly check raising the
    alert again, and a moved date is a new question. A standing row keeps its time and read
    state and takes only new wording (dev/changelog/2002, dev/changelog/2242)."""
    from . import db
    from .database import Alert
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _clear_others_and_refresh():
        rows = Alert.query.filter(Alert.alert_type.in_(tuple(alert_types)),
                                  Alert.source.like(f'{prefix}%')).all()
        stale = [a for a in rows if a.dismissed_at is None and a.source != source]
        # A row the app cleared (the date moved away and came back) is no answer; one a
        # person dismissed is.
        current = [a for a in rows if want and a.source == source and a.alert_type == want
                   and (a.dismissed_at is None or not a.cleared_by_app)]
        changed = mark_cleared(stale)
        for a in current:
            if a.dismissed_at is None and (a.title != title[:255] or a.body != body):
                a.title, a.body = title[:255], body
                changed = True
        if changed:
            db.session.commit()
        return bool(current)

    if _clear_others_and_refresh() or not want:
        return
    create_alert(want, title=title, body=body, source=source)


def dismiss_open_alerts(alert_type: str, source: str):
    """Dismiss every undismissed alert of this (type, source) pair - the clear half of
    has_open_alert's pattern. A no-op when nothing stands, so it is safe to call on every
    healthy pass rather than only on the transition."""
    from . import db
    from .database import Alert
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _dismiss():
        rows = Alert.query.filter_by(
            alert_type=alert_type, source=source, dismissed_at=None).all()
        if mark_cleared(rows):
            db.session.commit()
    _dismiss()


def _dismiss_recording_alerts(recording_id: int, alert_type: str = None,
                              unlink: bool = False) -> bool:
    """Dismiss the open alerts carrying `recording_id` - and, when `unlink`, drop the id
    from every row that carries it, dismissed or not.

    Mutates without committing and returns whether anything changed; the two wrappers
    below own the commit. An already-dismissed row keeps its original timestamp, per the
    anchors-only-move-forward rule.

    Only the non-unlink case is a clear: a recording being deleted takes its alerts down
    because the person deleted it, not because anything recovered, so those rows are not
    "Cleared recently" on the Alerts page.
    """
    from .database import Alert

    q = Alert.query.filter(Alert.recording_id == recording_id)
    if alert_type is not None:
        q = q.filter(Alert.alert_type == alert_type)
    rows = q.all()
    if not unlink:
        return mark_cleared(rows)
    now = datetime.utcnow()
    for row in rows:
        if row.dismissed_at is None:
            row.dismissed_at = now
        row.recording_id = None
    return bool(rows)


def dismiss_open_alerts_for_recording(recording_id: int, alert_type: str = None):
    """Dismiss every open alert carrying `recording_id`, optionally narrowed to one type -
    the recording-keyed sibling of dismiss_open_alerts.

    A condition about one recording whose raise sites do not share a single `source`
    string cannot be cleared by the (type, source) pair, but the id column names it
    exactly. A no-op when nothing stands.

    The row keeps its recording_id: the recording still exists, and the dismissed alert is
    part of its history. Deleting the recording is the other case, and goes through
    database.py::detach_recording_references instead.
    """
    from . import db
    from .database import Alert  # noqa: F401 - imported for the query inside the closure
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _dismiss():
        if _dismiss_recording_alerts(recording_id, alert_type):
            db.session.commit()

    _dismiss()


def clear_recording_retrying_alert(recording_id: int):
    """Dismiss a recording's RECORDING_RETRYING row: its stream is capturing again, or
    the recording is ending and nothing more will be retried. A no-op when none stands."""
    dismiss_open_alerts_for_recording(recording_id, RECORDING_RETRYING)


def recording_retrying_alert_open(recording_id: int) -> bool:
    """Whether a recording's RECORDING_RETRYING row still stands - the read half of the
    clear above, keyed the same way."""
    from .database import Alert
    return Alert.query.filter_by(alert_type=RECORDING_RETRYING, recording_id=recording_id,
                                 dismissed_at=None).first() is not None


def detach_recording_alerts(recording_id: int):
    """Dismiss and unlink every alert naming a recording that is being deleted.

    Mutates without committing: the delete paths call this inside the same
    retry_on_locked closure that deletes the Recording row, so the row and the alerts
    naming it cannot end up in different states. Reached through
    database.py::detach_recording_references, which is what those paths actually call -
    the id has to come off more tables than this one.
    """
    _dismiss_recording_alerts(recording_id, unlink=True)


def update_storage_path_alert(path, probe, what: str, consequence: str):
    """Raise - or clear - the standing alert for a configured storage directory.

    Create-or-dismiss on a single row keyed source=path, mirroring
    app/auth.py::refresh_auth and app/notifications.py::alert_placeholder_url. The path
    is the key because two configured directories fail independently and each has to be
    able to recover on its own; the type alone could not tell them apart.

    `probe` is a fs_utils.DirProbe. Any outcome other than PATH_OK raises, because a
    directory the user configured and the app cannot use is a stopped feature whatever
    the errno was - describe_dir_problem() already renders each one as its own sentence.
    `what` names the directory's role ('DVR output directory') and `consequence` names
    what stops working, since the path alone says neither.

    Callers must gate this on an actual change of outcome: the disk readout behind it is
    polled every 15s per open browser tab, and an ungated call would put two queries on
    every one of those polls forever.

    Inside a request the write waits until the view has returned. The readout runs in
    the middle of the Dashboard's render, and the commit the alert needs expires every
    row that render had loaded, so the timeline then re-read each recording and its
    segments one query at a time - 26 queries at 8 rows against 170 at 80, on the one
    request where a folder first turned unusable or recovered (dev/changelog/1355). An
    after-request function still runs inside the request's app context, on an error
    response the app builds too, so the alert lands after the page is built. Two edges
    of that: the page which discovers the dead folder renders without the alert it just
    raised - the next nav-status poll shows it - and with exception propagation on
    (flask.debug, or a test app) an unhandled view exception skips the after-request
    functions, so the alert then waits for the path's next change of state. Off a
    request (the storage sweep, readiness) the write is immediate as before.
    """
    from flask import after_this_request, has_app_context, has_request_context

    if not has_app_context():
        return
    if has_request_context():
        @after_this_request
        def _write_after_render(response):
            _write_storage_path_alert(path, probe, what, consequence)
            return response
        return
    _write_storage_path_alert(path, probe, what, consequence)


def _write_storage_path_alert(path, probe, what, consequence):
    from .fs_utils import PATH_OK, describe_dir_problem

    try:
        if probe.outcome == PATH_OK:
            dismiss_open_alerts(STORAGE_PATH_UNUSABLE, path)
            return
        if has_open_alert(STORAGE_PATH_UNUSABLE, path):
            return
        create_alert(
            STORAGE_PATH_UNUSABLE,
            f'{what} is unusable',
            body=(f'{describe_dir_problem(path, probe)}. {consequence} This alert clears '
                  f'itself once the path answers again.'),
            source=path)
    except Exception:
        # Never let the diagnostic break the thing it is describing: this sits on the
        # disk-readout path, and a failed alert write must not turn the sidebar's stats
        # poll into a 500 (CLAUDE.md, product principles corollary).
        log.exception('Could not update the storage-path alert for %s', path)


def _record_if_ignored(alert_type: str, title: str) -> bool:
    """True (and bumps the pattern's match_count/last_matched_at) if this alert matches a
    user-created IgnoredAlertPattern - the caller must skip writing the Alert row and
    enqueuing push. False if nothing matches, or the check itself failed (fail open: an
    alert an ignore-check can't confirm is suppressed still gets surfaced, never dropped)."""
    from . import db
    from .database import IgnoredAlertPattern
    from .db_utils import retry_on_locked

    pattern_text = normalize_alert_title(title)

    @retry_on_locked()
    def _bump_and_commit():
        row = IgnoredAlertPattern.query.filter_by(
            alert_type=alert_type, title_pattern=pattern_text).first()
        if row is None:
            return False
        row.match_count = (row.match_count or 0) + 1
        row.last_matched_at = datetime.utcnow()
        db.session.commit()
        return True

    try:
        return _bump_and_commit()
    except Exception:
        log.exception('Failed to check ignored-alert patterns (type=%s)', alert_type)
        try:
            db.session.rollback()
        except Exception:
            log.warning('Ignored-alert-pattern check rollback also failed', exc_info=True)
        return False


def create_alert(alert_type: str, title: str, body: str = None,
                 source: str = None, recording_id: int = None):
    """Create an in-app Alert and enqueue push notifications per config routing.

    Callers must hold an app context - a request, a job's `with app.app_context()`, or one
    a background thread pushed for itself. Nothing here pushes one: this module holds no
    app reference, and off-context the first query would raise and the alert would be lost
    inside a logged "Failed to write alert row". So an off-context call is refused up front
    with a WARNING that names the alert, and writes nothing (dev/changelog/1244).
    Skips an unknown alert_type with a WARNING (a misspelled type is an alert that would
    otherwise never fire), and silently skips alerts the user has hidden: one matching an
    IgnoredAlertPattern, or any alert of a kind hidden whole (routing `in_app` false). A hidden
    alert is never pushed, whatever its row's `push_services` holds (dev/changelog/2135). The
    underlying condition is still logged normally by whatever code called this - only the
    Alert row and the push are suppressed.
    """
    type_meta = ALERT_TYPES.get(alert_type)
    if type_meta is None:
        log.warning('create_alert: unknown alert_type %r, not raised: %s', alert_type, title)
        return
    from flask import has_app_context
    if not has_app_context():
        log.warning('create_alert(%s) was called with no app context, so the alert was not '
                    'written - the caller must push one: %s', alert_type, title)
        return

    if _record_if_ignored(alert_type, title):
        return

    routing = _get_routing(alert_type)
    if not routing.get('in_app', True):
        return

    _write_alert_row(alert_type, type_meta['severity'], title, body, source, recording_id)

    push_services = routing.get('push_services') or []
    if push_services:
        try:
            from .notifications import enqueue_push
            link = _build_recording_link(recording_id)
            enqueue_push(push_services, title, body or '', alert_type=alert_type, link=link)
        except Exception:
            log.exception('Failed to enqueue push notification for %s', alert_type)


def _write_alert_row(alert_type, severity, title, body, source, recording_id):
    """Write one Alert row inside an app context, catching any DB errors."""
    from . import db
    from .database import Alert
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _add_and_commit():
        alert = Alert(
            alert_type=alert_type,
            severity=severity,
            title=title[:255] if title else '',
            body=body,
            source=source,
            recording_id=recording_id,
            created_at=datetime.utcnow(),
        )
        db.session.add(alert)
        db.session.commit()

    try:
        _add_and_commit()
    except Exception:
        log.exception('Failed to write alert row (type=%s)', alert_type)
        try:
            db.session.rollback()
        except Exception:
            log.warning('Alert-write rollback also failed', exc_info=True)


def cleanup_old_alerts(app):
    """Delete *dismissed* alerts older than alerts.keep_days. 0 = keep forever.

    Only resolved (dismissed) alerts are ever removed; active/unread alerts are kept
    regardless of age. This is the only alert-table retention - dismissing a row just
    sets dismissed_at, so without this the table grows without bound."""
    from . import db
    from .config import load_config
    from .database import Alert
    from .db_utils import retry_on_locked
    from datetime import timedelta

    with app.app_context():
        keep_days = load_config().get('alerts', {}).get('keep_days', 90)
        if not keep_days or keep_days <= 0:
            return
        cutoff = datetime.utcnow() - timedelta(days=keep_days)

        @retry_on_locked()
        def _delete_and_commit():
            n = Alert.query.filter(
                Alert.dismissed_at.isnot(None),
                Alert.dismissed_at < cutoff,
            ).delete(synchronize_session=False)
            db.session.commit()
            return n

        deleted = _delete_and_commit()
        if deleted:
            log.info('Alert cleanup: deleted %d dismissed alert(s) older than %d day(s)',
                     deleted, keep_days)
