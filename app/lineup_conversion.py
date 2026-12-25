"""Turning an account that is really a curated list into a lineup
(DESIGN-provider-lineups.md 9, dev/changelog/2053).

Before lineups a curator's playlist could only be added as an account: an M3U account on a
provider that streams through logins borrowed from the real subscriptions there. This module
decides which accounts are that (`is_list()`), and turns one into a lineup of its provider
without losing what a person set up: its channel rows become the lineup's entries, its usage
days and its channels' history are kept, its guide becomes the provider's, and the account
goes through the ordinary account delete. What happened is a report kept on the lineup.

**Who starts one.** The upgrade, once, for every account that is a list then
(`find_at_upgrade()`, migration 187's obligation). After that nothing converts unless a
person says so: a change that would make an account a list is refused by its route until the
request says `become_lineup` (`needs_answer()`), so Cancel leaves everything as it was. An
account a sync turned into a list is only offered it on its page (`offered()`).

**One writer.** `lineup_conversions` is written here and nowhere else. `phase` is what is left
to do and is stamped in the same commit as the work before it; nothing infers it. Every
phase is re-runnable from the top, and a run that takes up a later phase says so in a
WARNING. While a conversion is open the account cannot sync, refresh its guide or be
deleted by hand (`open_for()`), and its lineup cannot be refreshed or deleted.

**It waits for quiet** (`quiet_reason()`): the delete is one write transaction of 15 s on a
list of 20,000 channels, so nothing that records, checks or plays is run into it. It holds
admission's sync ticket, since it ends in the writes an account sync ends in.
"""
import json
import logging
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from typing import NamedTuple, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from sqlalchemy import exists, func, select
from sqlalchemy.orm import aliased
from werkzeug.datastructures import MultiDict

from . import admission, db
from .database import (Account, AccountHost, AccountLogin, Channel, ChannelAvoid, ChannelCollection, ChannelGroup,
                       ChannelGroupMember, ChannelHideRule, EpgSource, LineupConversion, Login,
                       OutputDynamicMember, OutputFeedLogin, Provider,
                       ProviderChannel, ProviderLineup, ProviderLineupEntry, Recording, UserPref,
                       AutoRule,
                       LINEUP_CONVERSION_BY_PERSON, LINEUP_CONVERSION_BY_UPGRADE,
                       LINEUP_CONVERSION_DELETE, LINEUP_CONVERSION_DONE, LINEUP_CONVERSION_ENDED,
                       LINEUP_CONVERSION_GUIDE, LINEUP_CONVERSION_OFF, LINEUP_CONVERSION_REPORT,
                       LINEUP_CONVERSION_USAGE, LINEUP_CONVERSION_WAITING,
                       REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
                       REC_STATUS_SCHEDULED)
from .db_utils import chunked, retry_on_locked
from .fmt_utils import counted, join_labels, plural
from .url_utils import mask_account_urls_in_text

log = logging.getLogger(__name__)

#: How near a scheduled recording keeps a conversion from starting.
START_MARGIN = timedelta(minutes=10)
#: How long a conversion that stopped on an error is left before it is tried again.
RETRY_AFTER_ERROR = timedelta(minutes=15)
#: How many names one line of a report keeps.
NAMES_KEPT = 500
#: What a conversion is to a job its sync ticket refuses (admission.Ticket.what).
_WHAT = 'turning an account into a lineup'

_run_lock = threading.Lock()
_retry_at: dict = {}     # {conversion id: when it may be tried again after an error}


class Busy(Exception):
    """The conversion cannot go on right now; the message says what it waits for."""


# ── Is it a list ──────────────────────────────────────────────────────────────

class LoginFact(NamedTuple):
    home: Optional[int]      # the account the login was first added to
    enabled: bool
    playlist: bool           # it is the one the account's own file carries


class ListFacts(NamedTuple):
    """What `is_list()` reads, so a route can ask about an account as a change would leave it."""
    account_id: int
    account_type: str
    url: str
    provider_id: Optional[int]
    others: bool             # another account is on the provider
    logins: dict             # {login id: LoginFact}
    playlist_host_off: bool  # the host its own file carries is listed and switched off


def facts_for(account_id: int) -> Optional[ListFacts]:
    account = db.session.get(Account, account_id)
    if account is None:
        return None
    others = account.provider_id is not None and db.session.query(
        exists().where(Account.provider_id == account.provider_id,
                       Account.id != account_id)).scalar()
    logins = {lid: LoginFact(home, bool(on), playlist_of == account_id)
              for lid, home, on, playlist_of in db.session.query(
                  Login.id, Login.home_account_id, AccountLogin.enabled,
                  Login.playlist_account_id).join(
                  AccountLogin, AccountLogin.login_id == Login.id).filter(
                  AccountLogin.account_id == account_id)}
    host_off = db.session.query(exists().where(
        AccountHost.account_id == account_id, AccountHost.from_playlist.is_(True),
        AccountHost.enabled.is_(False))).scalar()
    return ListFacts(account_id, account.account_type or 'm3u', account.m3u_url or '',
                     account.provider_id, bool(others), logins, bool(host_off))


def is_list(f: Optional[ListFacts]) -> bool:
    """Whether an account is provably a curated list and not a subscription. Every part is a
    stored fact, and together they say a person has pointed it at other accounts' logins:

    * an M3U account on a provider that has another account;
    * it streams through at least one login, and every one that is switched on was first
      added to another account;
    * its file's own way of being opened is switched off: its own login, or the host its
      file names. A list's file may carry the real subscription's login (a curator's service
      that writes the buyer's own credentials into it), and then only the host says so."""
    if f is None or f.account_type != 'm3u' or f.provider_id is None or not f.others:
        return False
    if urlsplit(f.url).scheme not in ('http', 'https'):
        return False        # a lineup is refreshed from its address
    on = [lg for lg in f.logins.values() if lg.enabled]
    if not on or any(lg.home is None or lg.home == f.account_id for lg in on):
        return False
    own_login_off = any(not lg.enabled and (lg.playlist or lg.home == f.account_id)
                        for lg in f.logins.values())
    return own_login_off or f.playlist_host_off


# ── The question a change asks ────────────────────────────────────────────────

def needs_answer(account_id: int, **change) -> Optional[dict]:
    """What a route answers with when the change it was asked for would turn `account_id`
    into a list, or None when it would not (or it is one already, and its page offers it).
    `change` is the facts as the change would leave them:

    * `login_on` / `login_off` / `login_gone`: a login id;
    * `login_shared`: the id of a login another account holds, joining this one's, on;
    * `playlist_host_off`: True;
    * `provider_id`, `provider_name`, `with_accounts`: the provider it would be on and the
      accounts there. A login shared with an account that is not one of them is dropped by
      the move (account_links._drop_shares_off_provider()), so it does not count.

    Nothing has been written when this is asked, so a person who cancels has undone the
    change by not making it."""
    before = facts_for(account_id)
    if before is None or is_list(before):
        return None
    logins = dict(before.logins)
    if change.get('login_gone') is not None:
        logins.pop(change['login_gone'], None)
    for key, on in (('login_on', True), ('login_off', False)):
        if change.get(key) in logins:
            logins[change[key]] = logins[change[key]]._replace(enabled=on)
    if change.get('login_shared') is not None:
        login = db.session.get(Login, change['login_shared'])
        if login is not None:
            # A share takes the place of the account's own row for the same username and
            # password, with that row's switch (account_links.share_login()).
            twin = next((lid for lid, lg in logins.items() if lg.playlist and _same_login(
                lid, login)), None)
            on = logins.pop(twin).enabled if twin is not None else True
            logins[login.id] = LoginFact(login.home_account_id, on, twin is not None)
    after = before._replace(
        logins=logins,
        playlist_host_off=change.get('playlist_host_off', before.playlist_host_off))
    if 'with_accounts' in change:
        from .account_links import login_holders
        there = {int(a) for a in change['with_accounts']} - {account_id}
        holders = login_holders(logins)
        after = after._replace(
            # A provider being made has no id yet; the question only needs there to be one.
            provider_id=change.get('provider_id') or 0, others=bool(there),
            logins={lid: lg for lid, lg in logins.items()
                    if lg.playlist or set(holders.get(lid, ())) - {account_id} <= there})
    if not is_list(after):
        return None
    account = db.session.get(Account, account_id)
    name = change.get('provider_name') or db.session.get(Provider, after.provider_id).name
    return question(account, name, {lg.home for lg in after.logins.values() if lg.enabled})


def ask_first(data: dict, account_id: int, **change) -> Optional[dict]:
    """The 409 body a route answers with in place of making `change` (needs_answer()), or None
    to go ahead: the change makes no list, or the request's `become_lineup`, the ids of the
    accounts the person was asked about and said yes to, names this one (util.js::jsonFetch
    asks and sends the request again)."""
    if said_yes(data, account_id):
        return None
    asked = needs_answer(account_id, **change)
    if asked is None:
        return None
    return {'error': 'Nothing was changed.', 'becomes_lineup': asked}


def after_yes(data: dict, account_id: int) -> str:
    """Once the change is made: start the conversion a person said yes to. Returns what to
    add to the route's message, '' when none was asked for or the change made no list."""
    if not said_yes(data, account_id) or not is_list(facts_for(account_id)):
        return ''
    return ' ' + start(account_id)


def said_yes(data: dict, account_id: int) -> bool:
    ids = data.get('become_lineup')
    return isinstance(ids, list) and account_id in ids


def joining(account_id: int, there) -> list:
    """[(account id, accounts on the provider), ...] to ask about when `account_id` joins a
    provider holding `there`: itself, and the ones there, which get another account."""
    together = sorted({account_id, *there})
    return [(account_id, together)] + [(a, together) for a in there if a != account_id]


def locked(account_ids=(), lineup_ids=(), provider_ids=()) -> Optional[str]:
    """Why none of these may be deleted or moved right now: an account is partway to being a
    lineup of its provider. None otherwise."""
    ids, lineups, providers = list(account_ids), list(lineup_ids), list(provider_ids)
    conv = LineupConversion.query.filter(
        LineupConversion.lineup_id.isnot(None),
        LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED),
        db.or_(LineupConversion.account_id.in_(ids), LineupConversion.lineup_id.in_(lineups),
               LineupConversion.provider_id.in_(providers))).first()
    return f'{words(conv)} Try again once that has finished.' if conv is not None else None


def _same_login(login_id: int, other: Login) -> bool:
    mine = db.session.get(Login, login_id)
    return mine is not None and (mine.username, mine.password) == (other.username, other.password)


def question(account: Account, provider_name: str, homes) -> dict:
    """The prompt: what the account becomes, why, and what goes."""
    names = [n for (n,) in db.session.query(Account.name).filter(
        Account.id.in_(sorted(homes))).order_by(func.lower(Account.name))]
    channels = db.session.query(func.count(Channel.id)).filter(
        Channel.account_id == account.id).scalar() or 0
    return {
        'account_id': account.id,
        'title': f'Turn {account.name} into a lineup?',
        'text': (f'{account.name} would stream only through {join_labels(names)}, so it is a '
                 f'curated list and not a subscription of its own. It becomes a lineup of '
                 f'{provider_name} with its {counted(channels, "channel")}, and the account is '
                 'removed.'),
        'detail': ('Your merged channels, recordings, rules, guide and health history are kept. It '
                   'cannot be turned back into an account.'),
    }


def offered(account: Account) -> Optional[dict]:
    """The prompt for an account that is a list now and nobody has been asked about: a sync
    brought a login or a host that made it one. None otherwise, and while one is open."""
    if not is_list(facts_for(account.id)) or open_for(account.id) is not None:
        return None
    homes = {lg.home for lg in facts_for(account.id).logins.values() if lg.enabled}
    provider = db.session.get(Provider, account.provider_id)
    return question(account, provider.name, homes)


# ── Registering ───────────────────────────────────────────────────────────────

def open_for(account_id: int) -> Optional[LineupConversion]:
    """The account's conversion while it has not ended. One query."""
    return LineupConversion.query.filter(
        LineupConversion.account_id == account_id,
        LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED)).first()


def open_account_ids() -> dict:
    """{account id: its open conversion}, for a page that lists accounts. One query."""
    return {c.account_id: c for c in LineupConversion.query.filter(
        LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED))}


def open_lineup_ids() -> frozenset:
    """The lineups an account is still being turned into. One query."""
    return frozenset(lid for (lid,) in db.session.query(LineupConversion.lineup_id).filter(
        LineupConversion.lineup_id.isnot(None),
        LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED)))


def open_for_lineup(lineup_id: int) -> Optional[LineupConversion]:
    return LineupConversion.query.filter(
        LineupConversion.lineup_id == lineup_id,
        LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED)).first()


def words(conv: LineupConversion) -> str:
    """Where an open conversion is, as a sentence for the pages that show it."""
    if conv.last_error:
        return (f'{conv.account_name} is being turned into a lineup, and the last try stopped: '
                f'{conv.last_error} It is tried again every 15 minutes.')
    if conv.waiting_on:
        return f'{conv.account_name} is being turned into a lineup. Waiting: {conv.waiting_on}'
    return f'{conv.account_name} is being turned into a lineup.'


def _register(account: Account, started_by: str) -> LineupConversion:
    """The obligation, before anything is done about it. Does not commit."""
    conv = LineupConversion.query.filter_by(account_id=account.id).first()
    if conv is None:
        conv = LineupConversion(account_id=account.id, account_name=account.name,
                                provider_id=account.provider_id, started_by=started_by,
                                phase=LINEUP_CONVERSION_WAITING)
        db.session.add(conv)
    elif conv.phase == LINEUP_CONVERSION_OFF:
        conv.account_name = account.name
        conv.provider_id = account.provider_id  # provider-write-ok: the conversion's own record
        conv.started_by, conv.phase = started_by, LINEUP_CONVERSION_WAITING
        conv.waiting_on = conv.last_error = conv.finished_at = None
        conv.created_at = datetime.utcnow()
    db.session.flush()
    return conv


def find_at_upgrade() -> None:
    """Migration 187's obligation: register a conversion for every account that is a list at
    the upgrade, once. Called from create_app() after the provider channels' own backfills."""
    from .migrations import _BF_LIST_ACCOUNTS, finish_obligation, obligation_pending
    if not obligation_pending(_BF_LIST_ACCOUNTS):
        return

    @retry_on_locked()
    def _find_and_commit():
        found = []
        for account in Account.query.order_by(Account.id):
            if is_list(facts_for(account.id)):
                _register(account, LINEUP_CONVERSION_BY_UPGRADE)
                found.append(account.name)
        finish_obligation(_BF_LIST_ACCOUNTS)
        db.session.commit()
        return found

    found = _find_and_commit()
    if found:
        log.warning('%s %s a curated list that streams through other accounts\' logins and '
                    'will become %s, in the background, once nothing is recording, being '
                    'checked or playing', join_labels(found), plural(len(found), 'is', 'are'),
                    plural(len(found), 'a lineup', 'lineups'))


def start(account_id: int) -> str:
    """A person said yes. Registers the conversion and asks for a run now. Returns the
    sentence for the toast. Raises ValueError when the account is no list (any more)."""
    @retry_on_locked()
    def _register_and_commit():
        account = db.session.get(Account, account_id)
        if account is None or not is_list(facts_for(account_id)):
            db.session.rollback()
            raise ValueError('That account is not a curated list any more, so nothing was '
                             'changed.')
        _register(account, LINEUP_CONVERSION_BY_PERSON)
        name = account.name
        db.session.commit()
        return name

    name = _register_and_commit()
    from .scheduler import schedule_lineup_conversions
    schedule_lineup_conversions(soon=True)
    return (f'{name} is being turned into a lineup. It starts once nothing is recording, '
            'being checked or playing.')


# ── Running ───────────────────────────────────────────────────────────────────

def quiet_reason(now: Optional[datetime] = None) -> Optional[str]:
    """What a conversion waits for, as a sentence, or None when nothing records, is checked
    or plays and no recording is about to start. Whatever it runs on: the delete holds the
    one write lock."""
    from . import channel_tester, output_feed, preview
    now = now or datetime.utcnow()
    running = Recording.query.filter(Recording.status.in_(
        (REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING))).first()
    if running is not None:
        return f'"{running.name}" is recording.'
    soon = Recording.query.filter(
        Recording.status == REC_STATUS_SCHEDULED, Recording.start_time <= now + START_MARGIN,
        Recording.stop_time > now).order_by(Recording.start_time).first()
    if soon is not None:
        return f'"{soon.name}" is about to record.'
    if channel_tester.is_running():
        return 'a health check is running.'
    if output_feed.live_sessions():
        return 'something is playing on the IPTV output.'
    if preview.live_session(None, owner=None) is not None:
        return 'a channel is being previewed.'
    return None


def run_pending(app) -> int:
    """Take every open conversion as far as it can go, one at a time. The scheduler's job, and
    the run a person's yes asks for. Returns how many are still open."""
    if not _run_lock.acquire(blocking=False):
        return 1
    try:
        with app.app_context():
            ids = [cid for (cid,) in db.session.query(LineupConversion.id).filter(
                LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED)).order_by(
                LineupConversion.id)]
        left = 0
        for cid in ids:
            if _retry_at.get(cid, datetime.min) > datetime.utcnow():
                left += 1
                continue
            with app.app_context():
                left += not _run_one(app, cid)
        return left
    finally:
        _run_lock.release()


def _run_one(app, conversion_id: int) -> bool:
    """One conversion, from the phase it is at to the end. True when it has ended."""
    conv = db.session.get(LineupConversion, conversion_id)
    if conv is None:
        return True
    ticket = None
    try:
        reason = quiet_reason()
        if reason is not None:
            raise Busy(reason)
        ticket = admission.try_start(admission.KIND_SYNC, f'"{conv.account_name}"', what=_WHAT)
        if not ticket.granted:
            raise Busy(f'{ticket.reason}.')
        if conv.phase != LINEUP_CONVERSION_WAITING:
            log.warning('Turning "%s" into a lineup: resumed at its "%s" step, which an earlier '
                        'run did not finish', conv.account_name, conv.phase)
        steps = {LINEUP_CONVERSION_WAITING: _make_lineup, LINEUP_CONVERSION_USAGE: _move_usage,
                 LINEUP_CONVERSION_GUIDE: _move_guide, LINEUP_CONVERSION_DELETE: _delete_account,
                 LINEUP_CONVERSION_REPORT: _finish}
        while True:
            db.session.expire_all()
            conv = db.session.get(LineupConversion, conversion_id)
            if conv is None or conv.phase in LINEUP_CONVERSION_ENDED:
                break
            _note(conversion_id, waiting_on=None, last_error=None)
            before = conv.phase
            steps[before](app, conversion_id)
            db.session.expire_all()
            conv = db.session.get(LineupConversion, conversion_id)
            if conv is not None and conv.phase == before:
                raise RuntimeError(f'its "{before}" step ended without moving on')
        _retry_at.pop(conversion_id, None)
        _standing_alert(conversion_id, None)
        return True
    except Busy as exc:
        db.session.rollback()
        _note(conversion_id, waiting_on=str(exc), last_error=None)
        return False
    except Exception as exc:  # noqa: BLE001 - the boundary of a background job: logged, stored, alerted
        db.session.rollback()
        conv = db.session.get(LineupConversion, conversion_id)
        if conv is not None and conv.phase == LINEUP_CONVERSION_DONE:
            # What follows the last commit is the lineup's own refresh job and the categories'
            # refresh, which the next start and the next sync do as well. Nothing is left to
            # retry, so there is nothing to raise a standing alert about.
            log.exception('"%s" is a lineup now, but what follows it stopped', conv.account_name)
            _standing_alert(conversion_id, None)
            return True
        log.exception('Turning account conversion #%d into a lineup stopped', conversion_id)
        detail = _masked_error(conv, exc)
        _note(conversion_id, waiting_on=None, last_error=detail)
        _retry_at[conversion_id] = datetime.utcnow() + RETRY_AFTER_ERROR
        _standing_alert(conversion_id, detail)
        return False
    finally:
        admission.release(ticket)


def _masked_error(conv: Optional[LineupConversion], exc: Exception) -> str:
    """Why a run stopped, for the page and the alert, with the account's and the lineup's
    addresses masked: a database error prints the values it wrote, a lineup's address among
    them, and both go wherever the alert is pushed (dev/changelog/2061)."""
    urls = []
    if conv is not None:
        account = db.session.get(Account, conv.account_id)
        if account is not None:
            urls.extend((account.m3u_url, account.epg_url, account.base_url))
        lineup = db.session.get(ProviderLineup, conv.lineup_id) if conv.lineup_id else None
        if lineup is not None:
            urls.append(lineup.url)
    return mask_account_urls_in_text(f'{type(exc).__name__}: {exc}', *urls)[:340]


def _note(conversion_id: int, **values) -> None:
    """What it waits for or why it stopped, for the pages. Written only when it changed."""
    @retry_on_locked()
    def _note_and_commit():
        conv = db.session.get(LineupConversion, conversion_id)
        if conv is None or all(getattr(conv, k) == v for k, v in values.items()):
            return
        for k, v in values.items():
            setattr(conv, k, v)
        db.session.commit()

    _note_and_commit()


def _standing_alert(conversion_id: int, error: Optional[str]) -> None:
    from .accounts import _raise_or_resolve_standing_alert
    conv = db.session.get(LineupConversion, conversion_id)
    _raise_or_resolve_standing_alert(
        'LINEUP_CONVERSION_STOPPED', source=f'lineup-conversion:{conversion_id}',
        active=error is not None,
        title=f'"{conv.account_name}" could not be turned into a lineup' if error else '',
        body=(f'It stopped at its "{conv.phase}" step: {error} Nothing it had already done is '
              'lost, and it is tried again every 15 minutes. The log has the detail. This alert '
              'clears itself when it finishes.') if error else '')


def _report(conv: LineupConversion) -> dict:
    return json.loads(conv.report) if conv.report else {}


# ── Step 1: the lineup and its entries ────────────────────────────────────────

def _make_lineup(app, conversion_id: int) -> None:
    from . import provider_lineups
    from .config import load_config
    cfg = load_config()
    conv = db.session.get(LineupConversion, conversion_id)
    account_id = conv.account_id
    before = _what_searches_find(cfg) if is_list(facts_for(account_id)) else {}
    interval = ((cfg.get('sync') or {}).get('sync_interval_hours') or 24)

    @retry_on_locked()
    def _make_and_commit():
        conv = db.session.get(LineupConversion, conversion_id)
        account = db.session.get(Account, account_id)
        # An account being deleted by hand goes a chunk of channels to a commit, and this
        # step could land between two: the lineup would be made from the rows still there
        # and then lose its account, with nothing able to finish or delete it.
        from .accounts import DELETE_OBLIGATION
        from .migrations import obligation_pending
        going = account is None or obligation_pending(f'{DELETE_OBLIGATION}{account_id}')
        if going or not is_list(facts_for(account_id)):
            conv.phase = LINEUP_CONVERSION_OFF
            conv.finished_at = datetime.utcnow()
            db.session.commit()
            return None
        conv.started_at = conv.started_at or datetime.utcnow()
        # The provider it is on now, which is the lineup's: it may have been moved while this
        # waited. Once the lineup exists nothing can move it (locked()).
        conv.provider_id = account.provider_id  # provider-write-ok: the conversion's own record
        said = {'searches': _rewrite_searches(account)}
        rules = ChannelHideRule.query.filter_by(account_id=account_id).all()
        said['hide_rules'] = [r.pattern for r in rules if r.enabled]
        said['hide_rules_off'] = [r.pattern for r in rules if not r.enabled]
        lineup = provider_lineups.add_from_account(account, account.sync_interval_hours or interval)
        said['always_hide'] = db.session.query(func.count(ProviderLineupEntry.id)).filter(
            ProviderLineupEntry.lineup_id == lineup.id,
            ProviderLineupEntry.hidden_override.isnot(None)).scalar() or 0
        for rule in rules:
            db.session.delete(rule)
        said['sync_off'] = not account.sync_enabled
        conv.lineup_id = lineup.id
        conv.report = json.dumps({'before': before, 'said': said})
        conv.phase = LINEUP_CONVERSION_USAGE
        db.session.commit()
        return lineup.id

    if _make_and_commit() is None:
        log.warning('"%s" is no curated list any more, so it stays an account', conv.account_name)


def _pairs(state) -> dict:
    return {f.key: f for f in state.filters}


def _channels_in(names) -> set:
    """The provider channels a category filter naming `names` finds before the list is a
    lineup: in one of them on any account, or listed there by a lineup that exists already."""
    out = set()
    for chunk in chunked(sorted(names), 400):
        out.update(pc for (pc,) in db.session.query(Channel.provider_channel_id).filter(
            Channel.category_name.in_(chunk), Channel.provider_channel_id.isnot(None)).distinct())
        out.update(pc for (pc,) in db.session.query(ProviderLineupEntry.provider_channel_id).filter(
            ProviderLineupEntry.category.in_(chunk),
            ProviderLineupEntry.provider_channel_id.isnot(None)).distinct())
    return out


def _categories_to_add(account: Account, names) -> list:
    """The list's own categories a filter on `names` needs so it goes on finding what it
    finds: once the list is a lineup, its channels are in the lineup's categories and no
    longer in their subscription's (provider_lineups, DESIGN-provider-lineups.md 5.2). Only a
    category whose every channel that another account carries the filter already found, so
    nothing new comes in."""
    names = set(names)
    found = _channels_in(names)
    if not found:
        return []
    other = aliased(Channel)
    carried = exists().where(other.provider_channel_id == Channel.provider_channel_id,
                             other.account_id != account.id)
    mine: dict = {}
    for category, pc_id in db.session.query(Channel.category_name, Channel.provider_channel_id).filter(
            Channel.account_id == account.id, Channel.category_name != '', carried).distinct():
        mine.setdefault(category, set()).add(pc_id)
    out = []
    for category, channels in sorted(mine.items()):
        if category in names or not channels <= found:
            continue
        # The same name may be a category of another account: what adding it would bring
        # in there has to have been found too.
        elsewhere = {pc for (pc,) in db.session.query(Channel.provider_channel_id).filter(
            Channel.category_name == category, Channel.account_id != account.id).distinct()}
        if elsewhere <= found:
            out.append(category)
    return out


def _rewrite_searches(account: Account) -> list:
    """Rewrite each stored search that names the account or a category, so it goes on
    finding what it found. The account's own filter becomes its provider's other accounts,
    which are what carries the lineup's channels: there is no filter on a lineup, so it can
    find more than the list held, and the report names what it gains. Returns what changed, for the report.
    Does not commit."""
    from .auto_rules import parse_search as parse_rule
    from .channel_search import DimensionFilter, SearchState, SearchStateError
    from .channel_collections import parse_search as parse_category
    others = [str(aid) for (aid,) in db.session.query(Account.id).filter(
        Account.provider_id == account.provider_id, Account.id != account.id).order_by(Account.id)]
    me, said = str(account.id), []

    def rewritten(state):
        """(filters, categories added, whether the account was named), or None unchanged."""
        filters, added, named = [], [], False
        for f in state.filters:
            values, ex = list(f.values), list(f.ex)
            if f.key == 'acct' and me in values + ex:
                named = True
                if me in values:
                    values = [v for v in values if v != me]
                    values += [o for o in others if o not in values]
                ex = [v for v in ex if v != me]
            elif f.key == 'cat':
                for side in (values, ex):
                    more = _categories_to_add(account, side) if side else []
                    side.extend(more)
                    added += more
            if values or ex:
                filters.append(DimensionFilter(f.key, tuple(values), tuple(ex)))
        return (tuple(filters), added, named) if added or named else None

    def note(kind, name, change):
        said.append({'kind': kind, 'name': name, 'categories': change[1], 'account': change[2]})

    for rule in AutoRule.query.order_by(AutoRule.id):
        try:
            state = parse_rule(rule.search_params)
        except SearchStateError:
            continue        # already broken, and every evaluation says so
        change = rewritten(state)
        if change:
            rule.search_params = urlencode(replace(state, filters=change[0]).to_params(explicit=True))
            note('rule', rule.name, change)
    # A channel collection's saved search (a category on the IPTV output is built on one,
    # dev/changelog/2262).
    for coll in ChannelCollection.query.filter(ChannelCollection.search_params.isnot(None)).order_by(
            ChannelCollection.id):
        try:
            state = parse_category(coll.search_params)
        except SearchStateError:
            continue        # already unreadable, and its page says so
        change = rewritten(state)
        if change:
            coll.search_params = urlencode(replace(state, filters=change[0]).to_params(explicit=True))
            note('collection', coll.name or '', change)
    from .routes.channels import CHANNEL_SEARCH_SAVED_PREF
    pref = db.session.get(UserPref, CHANNEL_SEARCH_SAVED_PREF)
    try:
        saved = json.loads(pref.value) if pref is not None and pref.value else []
    except ValueError:
        saved = []          # the page ignores it the same way, and logs it
    moved = False
    for row in saved if isinstance(saved, list) else []:
        if not isinstance(row, dict) or not row.get('params'):
            continue
        try:
            state = SearchState.from_params(MultiDict(parse_qsl(row['params'], keep_blank_values=True)))
        except SearchStateError:
            continue
        change = rewritten(state)
        if change:
            row['params'] = urlencode(replace(state, filters=change[0]).to_params())
            note('saved', row.get('name') or '', change)
            moved = True
    if moved:
        pref.value = json.dumps(saved)
    return said


def _category_names() -> dict:
    from .database import OutputCategory
    return dict(db.session.query(OutputCategory.id, OutputCategory.name))


def _what_searches_find(cfg) -> dict:
    """{'collections': {id: [channel, ...]}, 'rules': {id: [channel, ...]}}: the provider
    channels each channel collection's search and each enabled auto-record rule finds now,
    which the report compares with what they find afterward. A report stored before
    dev/changelog/2262 has 'categories' in place of 'collections', keyed by category id, and
    _search_lines() still reads it."""
    from .auto_rules import channels_found
    from .channel_search import SearchContext, SearchStateError, matching_channels
    from .channel_collections import parse_search
    out = {'collections': {}, 'rules': {}}
    ctx = None
    for collection_id, params in db.session.query(ChannelCollection.id, ChannelCollection.search_params).filter(
            ChannelCollection.search_params.isnot(None)).all():
        ctx = ctx or SearchContext.build(cfg)
        try:
            out['collections'][str(collection_id)] = sorted(
                {r.provider_channel_id for r in matching_channels(parse_search(params), ctx)
                 if r.provider_channel_id is not None})
        except SearchStateError:
            continue
    for rule_id, params in db.session.query(AutoRule.id, AutoRule.search_params).filter(
            AutoRule.enabled.is_(True)).all():
        ctx = ctx or SearchContext.build(cfg)
        try:
            out['rules'][str(rule_id)] = sorted(channels_found(params, ctx))
        except SearchStateError:
            continue
    return out


# ── Step 2: its usage ─────────────────────────────────────────────────────────

def _move_usage(app, conversion_id: int) -> None:
    from . import account_stats
    # Everything finished is folded first, so the days that move are whole.
    account_stats.refresh_ledger()

    @retry_on_locked()
    def _move_and_commit():
        conv = db.session.get(LineupConversion, conversion_id)
        account_stats.give_days_to_lineup(conv.account_id, conv.lineup_id)
        conv.phase = LINEUP_CONVERSION_GUIDE
        db.session.commit()

    _move_and_commit()


# ── Step 3: its guide, and the settings that name the account ─────────────────

def _move_guide(app, conversion_id: int) -> None:
    """The sources the account owns become its provider's, each ahead of the slot for the
    accounts' own guides, where its listings already stood; the first one it reads is the
    lineup's guide. Nothing is downloaded. Skips what an earlier run moved."""
    from . import epg_sources, provider_lineups
    from .config import load_config
    from .scheduler import schedule_epg_source_refresh
    cfg = load_config()
    conv = db.session.get(LineupConversion, conversion_id)
    account_id, provider_id, lineup_id = conv.account_id, conv.provider_id, conv.lineup_id
    account = db.session.get(Account, account_id)
    busy = epg_sources.refreshing_source_names(epg_sources.provider_account_ids(provider_id), [])
    if busy:
        raise Busy(epg_sources.refresh_busy_message(busy))
    case_sensitive = epg_sources.case_sensitive_matching(cfg)
    interval = account.sync_interval_hours or (cfg.get('sync') or {}).get('sync_interval_hours') or 24
    reads = epg_sources.subscriptions_for([account_id])[account_id]
    owned = [sid for (sid,) in db.session.query(EpgSource.id).filter(
        EpgSource.owner_account_id == account_id).order_by(EpgSource.id)]
    # Said before it is done: a run cut short after a move finds nothing left to say.
    _keep_said(conversion_id, 'sources', [n for (n,) in db.session.query(EpgSource.name).filter(
        EpgSource.id.in_(owned))])
    _keep_said(conversion_id, 'output', _output_lists_naming(account, cfg))
    for sid in [s for s in reads if s in owned] + [s for s in owned if s not in reads]:
        epg_sources.move_source_to_provider(sid, provider_id, interval, case_sensitive,
                                            ahead_of_own=True)
        schedule_epg_source_refresh(app, sid, force_reschedule=True)
    provider_owned = {sid for (sid,) in db.session.query(EpgSource.id).filter(
        EpgSource.owner_provider_id == provider_id)}
    guide = next((sid for sid in reads if sid in provider_owned), None)
    _leave_output_lists(account)

    @retry_on_locked()
    def _name_and_commit():
        conv = db.session.get(LineupConversion, conversion_id)
        lineup = db.session.get(ProviderLineup, lineup_id)
        if guide is not None and lineup.epg_source_id != guide:
            provider_lineups.edit(lineup, epg_source_id=guide)
        conv.phase = LINEUP_CONVERSION_DELETE
        db.session.commit()

    _name_and_commit()


def _keep_said(conversion_id: int, key: str, names) -> None:
    """Add `names` to what the report will say under `key`, keeping what an earlier run put
    there."""
    @retry_on_locked()
    def _keep_and_commit():
        conv = db.session.get(LineupConversion, conversion_id)
        report = _report(conv)
        held = report['said'].get(key) or []
        report['said'][key] = held + [n for n in names if n not in held]
        conv.report = json.dumps(report)
        db.session.commit()

    _keep_and_commit()


def _output_lists_naming(account: Account, cfg) -> list:
    """Each of the IPTV output's lists that names the account, for the report."""
    from . import output_feed
    fcfg = output_feed.feed_config(cfg)
    said = []
    if account.id in (output_feed.allowed_account_ids(fcfg) or ()):
        said.append("the IPTV output's accounts")
    if account.id in output_feed.held_seats_map(fcfg):
        said.append('the seats held back from the IPTV output')
    return said + [f'IPTV output login "{login.username}"' for login in OutputFeedLogin.query.filter(
        OutputFeedLogin.accounts.isnot(None)) if account.id in output_feed.accounts_of(login)]


def _leave_output_lists(account: Account) -> None:
    """Take the account out of the IPTV output's account lists: the output's own in
    config.yaml, its held seats, and each login's. A list left with nothing gets the
    accounts whose logins the list streamed through, never nothing, which on the output means
    every account. Finds nothing to do the second time."""
    from . import output_feed
    from .config import config_write_lock, load_for_edit, save_config, set_nested
    homes = sorted({lg.home for lg in facts_for(account.id).logins.values()
                    if lg.enabled and lg.home not in (None, account.id)})
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        fcfg = output_feed.feed_config(cfg)
        allowed = output_feed.allowed_account_ids(fcfg)
        seats = {str(a): n for a, n in output_feed.held_seats_map(fcfg).items()}
        changed = False
        if allowed is not None and account.id in allowed:
            set_nested(file_cfg, 'integrations.output_feed.accounts',
                       sorted(allowed - {account.id}) or homes)
            changed = True
        if seats.pop(str(account.id), None) is not None:
            set_nested(file_cfg, 'integrations.output_feed.held_seats', seats)
            changed = True
        if changed:
            save_config(file_cfg)

    @retry_on_locked()
    def _rewrite_and_commit():
        for login in OutputFeedLogin.query.filter(OutputFeedLogin.accounts.isnot(None)):
            ids = output_feed.accounts_of(login)
            if account.id in ids:
                login.accounts = json.dumps(sorted(ids - {account.id}) or homes)
        db.session.commit()

    _rewrite_and_commit()


# ── Step 4: the account goes ──────────────────────────────────────────────────

class RowsHandedOn:
    """What the account delete asks a conversion (routes/accounts.py::
    _delete_account_and_jobs()), inside the delete's own unit."""

    def __init__(self, conversion_id: int):
        self.conversion_id = conversion_id

    def before(self, account: Account, channel_ids) -> None:
        """First in the unit, while every row is there: count what goes with the rows, and
        hand their history to the rows that stay."""
        from .health_recompute import rehome_rows
        conv = db.session.get(LineupConversion, self.conversion_id)
        report = _report(conv)
        said = report['said']
        staying = {pc for (pc,) in db.session.query(Channel.provider_channel_id).filter(
            Channel.account_id != account.id).distinct()}
        said['logins'] = [n for (n,) in db.session.query(Login.name).join(
            AccountLogin, AccountLogin.login_id == Login.id).filter(
            AccountLogin.account_id == account.id, Login.home_account_id != account.id)]
        said['adjusted'] = [n for (n,) in db.session.query(Channel.name).filter(
            Channel.account_id == account.id, Channel.manual_health_adjustment != 0)]
        from .channel_avoids import REACH_ONE
        said['kept_off'] = [n for (n,) in db.session.query(Channel.name).join(
            ChannelAvoid, ChannelAvoid.channel_id == Channel.id).filter(
            Channel.account_id == account.id, ChannelAvoid.reach == REACH_ONE)]
        names = dict(db.session.query(ChannelCollection.id, ChannelCollection.name))
        said['members_gone'] = [
            f'{name} ({names.get(coll, "a channel collection")})'
            for pc, name, coll in db.session.query(
                OutputDynamicMember.provider_channel_id, Channel.name,
                OutputDynamicMember.collection_id).join(
                Channel, Channel.provider_channel_id == OutputDynamicMember.provider_channel_id)
            .filter(Channel.account_id == account.id) if pc not in staying]
        said.update(_left_behind(account, staying))
        moved = rehome_rows(channel_ids)
        said['history'] = {k: moved[k] for k in ('checks', 'checks_left', 'replacements',
                                                 'replacements_left')}
        conv.report = json.dumps(report)

    def after(self) -> None:
        """Last in the unit: the account is gone, in the commit that says so."""
        conv = db.session.get(LineupConversion, self.conversion_id)
        conv.phase = LINEUP_CONVERSION_REPORT


def _left_behind(account: Account, staying) -> dict:
    """What the ordinary delete takes from the channels no other account has: their own TV
    Guide rows, places on the IPTV output, pictures in a picture-in-picture channel. And the
    scheduled recordings that stay on them with nothing to record from."""
    from .database import PIP_SOURCE_CHANNEL, PipChannel
    alone = {}
    for pc, name in db.session.query(Channel.provider_channel_id, Channel.name).filter(
            Channel.account_id == account.id, Channel.provider_channel_id.isnot(None)):
        if pc not in staying:
            alone[pc] = name
    out = {'guide_rows': [], 'on_output': [], 'pictures': [], 'recordings': []}
    for chunk in chunked(sorted(alone), 900):
        # A channel is on the output as its own guide row; on_output is on for every channel
        # until a person turns it off, so alone it says nothing.
        for pc, on_output in db.session.query(ProviderChannel.id, ProviderChannel.on_output).filter(
                ProviderChannel.id.in_(chunk),
                # guide-flag-read-ok: which of these have a guide row of their own to lose
                ProviderChannel.in_guide.is_(True)):
            out['guide_rows'].append(alone[pc])
            if on_output:
                out['on_output'].append(alone[pc])
    for pip in PipChannel.query:
        out['pictures'] += [f'{pip.name}: {alone[ref]}' for kind, ref in (
            (pip.main_kind, pip.main_ref), (pip.inset_kind, pip.inset_ref))
            if kind == PIP_SOURCE_CHANNEL and ref in alone]
    for name, pc in db.session.query(Recording.name, Recording.provider_channel_id).filter(
            Recording.status == REC_STATUS_SCHEDULED, Recording.provider_channel_id.isnot(None)):
        if pc in alone:
            out['recordings'].append(f'{name} ({alone[pc]})')
    return out


def _delete_account(app, conversion_id: int) -> None:
    from .routes.accounts import _delete_account_and_jobs
    conv = db.session.get(LineupConversion, conversion_id)
    deleted, why = _delete_account_and_jobs(conv.account_id, handing_on=RowsHandedOn(conversion_id))
    if not deleted:
        raise Busy(why)


# ── Step 5: the report ────────────────────────────────────────────────────────

def _finish(app, conversion_id: int) -> None:
    from . import epg_sources, provider_lineups
    from .alerts import create_alert
    from .config import load_config
    from .database import DYNAMIC_TRIGGER_SYNC, Alert
    from .channel_collections import queue_refresh_guarded
    from .health_recompute import settle_stream_changes
    from .scheduler import schedule_provider_lineup_refresh
    from .search_index import rebuild_search_indexes
    cfg = load_config()
    settle_stream_changes(cfg)
    epg_sources.settle_owed_guides()
    conv = db.session.get(LineupConversion, conversion_id)
    name = conv.account_name
    after = _what_searches_find(cfg)
    lines = _report_lines(conv, after)
    # Before the commit that ends it: the alert is how a person finds the report, so a run cut
    # short here raises it at the next one, once.
    lineup = db.session.get(ProviderLineup, conv.lineup_id)
    source = f'provider-lineup:{lineup.id}:converted'
    if Alert.query.filter_by(alert_type='ACCOUNT_BECAME_LINEUP', source=source).first() is None:
        create_alert('ACCOUNT_BECAME_LINEUP', title=f'"{name}" is a lineup now',
                     body=(f'{lines[0]["text"]} The full report is on the lineup\'s Activity tab, '
                           f'under Accounts.'), source=source)

    @retry_on_locked()
    def _write_and_commit():
        conv = db.session.get(LineupConversion, conversion_id)
        lineup = db.session.get(ProviderLineup, conv.lineup_id)
        conv.report = json.dumps({'lines': lines})
        conv.phase = LINEUP_CONVERSION_DONE
        conv.finished_at = datetime.utcnow()
        provider_lineups.add_event(
            provider_lineups.owner_of(lineup), provider_lineups.EVENT_CONVERTED,
            f'The account "{name}" became this lineup. The report above says what moved.',
            lineup_id=lineup.id)
        db.session.commit()
        return lineup.id, lineup.name

    lineup_id, lineup_name = _write_and_commit()
    log.info('"%s" is the lineup "%s" now: %s', name, lineup_name,
             ' '.join(line['text'] for line in lines))
    # As a sync does when it ends: deleting the account's rows left both indexes stale, and a
    # search falls back to reading every row until something rebuilds them. Before the
    # categories' refresh, whose searches read them. Never raises.
    rebuild_search_indexes(f'"{name}" became a lineup', only_changes=True)
    schedule_provider_lineup_refresh(app, lineup_id)
    queue_refresh_guarded(DYNAMIC_TRIGGER_SYNC, f'"{name}" became a lineup')


def _line(text: str, names=()) -> dict:
    names = sorted({n for n in names if n}, key=str.lower)
    return {'text': text, 'names': names[:NAMES_KEPT], 'more': max(0, len(names) - NAMES_KEPT)}


def _channel_names(pc_ids) -> dict:
    """{provider channel id: the name it is shown under}."""
    out = {}
    for chunk in chunked(sorted(pc_ids), 900):
        out.update({pc: own or lead or f'channel {pc}' for pc, own, lead in db.session.query(
            ProviderChannel.id, ProviderChannel.name, Channel.name).outerjoin(
            Channel, Channel.id == ProviderChannel.lead_channel_id).filter(
            ProviderChannel.id.in_(chunk))})
    return out


def _report_lines(conv: LineupConversion, after: dict) -> list:
    """The report: [{'text', 'names', 'more'}, ...], the lineup itself first. A line is there
    only when it has something to say."""
    from .account_stats import lineup_totals
    from .account_stats_view import fmt_hours
    report = _report(conv)
    said, before = report.get('said', {}), report.get('before', {})
    lineup = db.session.get(ProviderLineup, conv.lineup_id)
    provider = db.session.get(Provider, conv.provider_id)
    on = provider.name if provider is not None else 'its provider'
    channels = lineup.carried_count + lineup.uncarried_count
    text = (f'{counted(channels, "channel")} became the lineup "{lineup.name}" on {on}: '
            f'{lineup.carried_count:,} on your accounts')
    if lineup.uncarried_count:
        text += (f', {lineup.uncarried_count:,} on none of them. Those are left out of search '
                 f'while {on}\'s "Show channels not on your accounts" is off')
    out = [_line(text + '.')]

    entry = ProviderLineupEntry
    mine = select(entry.provider_channel_id).where(
        entry.lineup_id == lineup.id, entry.provider_channel_id.isnot(None))
    stuck = db.session.query(ChannelGroup.name, ProviderChannel.id, ChannelGroupMember.recording_enabled).join(
        ChannelGroupMember, ChannelGroupMember.group_id == ChannelGroup.id).join(
        ProviderChannel, ProviderChannel.id == ChannelGroupMember.provider_channel_id).filter(
        ProviderChannel.carried.is_(False), ProviderChannel.id.in_(mine)).all()
    if stuck:
        names = _channel_names({pc for _g, pc, _r in stuck})
        recording = sum(1 for _g, _pc, r in stuck if r)
        out.append(_line(
            f'{counted(len(stuck), "channel")} in your merged channels {plural(len(stuck), "is", "are")} on '
            f'none of your accounts now'
            + (f', {recording:,} with Recording on' if recording else '')
            + f'. {plural(len(stuck), "It stays in its merged channel", "They stay in their merged channels")} and '
            'cannot be used until an account lists '
            + plural(len(stuck), 'it', 'them') + ' again.',
            [f'{g}: {names.get(pc, "")}' for g, pc, _r in stuck]))

    guide = db.session.get(EpgSource, lineup.epg_source_id) if lineup.epg_source_id else None
    if guide is not None:
        out.append(_line(
            (f'Its guide "{guide.name}" belongs to {on} now and is the lineup\'s guide.'
             if said.get('sources') else f'Its guide is {on}\'s "{guide.name}".')
            + ' Nothing was downloaded again.', said.get('sources') or ()))
    else:
        out.append(_line('It had no guide of its own, so the lineup has none. You can choose one '
                         'in its settings.'))

    usage = lineup_totals([lineup.id]).get(lineup.id)
    if usage:
        out.append(_line(
            f'{fmt_hours(usage["capture_seconds"])} recorded, '
            f'{counted(usage["checks_passed"] + usage["checks_failed"], "check")} and '
            f'{fmt_hours(usage["output_seconds"])} watched were counted on the account. They stay '
            f'with the lineup: that time ran on {on}\'s accounts and nothing stored says which.'))
    history = said.get('history') or {}
    if history.get('checks') or history.get('replacements'):
        text = (f'{counted(history["checks"], "check")} and '
                f'{counted(history["replacements"], "accepted replacement")} moved to another '
                'account\'s copy of the same channel, so health scores carry on')
        if history.get('checks_left') or history.get('replacements_left'):
            text += (f'. {counted(history["checks_left"], "check")} and '
                     f'{counted(history["replacements_left"], "replacement")} were on channels no '
                     'account has and are gone')
        out.append(_line(text + '.'))

    out += _search_lines(said, before, after)
    if said.get('always_hide'):
        n = said['always_hide']
        by = (' by hand or by a hide rule written for the account alone'
              if said.get('hide_rules') else ' by hand')
        out.append(_line(f'{counted(n, "channel")} hidden or shown{by} {plural(n, "keeps", "keep")} '
                         'that answer in the lineup.'))
    rules, off = said.get('hide_rules') or [], said.get('hide_rules_off') or []
    if rules:
        n = len(rules)
        out.append(_line(f'{counted(n, "hide rule")} written for the account alone '
                         f'{plural(n, "is", "are")} gone: a lineup takes no rule of one account. What '
                         f'{plural(n, "it", "they")} hid is set to always hide, and channels the '
                         'lineup adds later are not.', rules))
    if off:
        n = len(off)
        out.append(_line(f'{counted(n, "hide rule")} written for the account alone, turned off, '
                         f'{plural(n, "is", "are")} gone with it.', off))
    for key, what in (('adjusted', 'health adjustment'), ('kept_off', '"this copy only" answer')):
        if said.get(key):
            n = len(said[key])
            out.append(_line(f'{counted(n, what)} {plural(n, "was", "were")} about the account\'s own '
                             f'copy of a channel and went with it.', said[key]))
    for key, one, many in (
            ('recordings', 'scheduled recording is', 'scheduled recordings are'),
            ('guide_rows', 'channel lost its own TV Guide row', 'channels lost their own TV Guide rows'),
            ('on_output', 'channel left the IPTV output', 'channels left the IPTV output'),
            ('pictures', 'picture-in-picture picture has no channel now',
             'picture-in-picture pictures have no channel now')):
        if said.get(key):
            n = len(said[key])
            text = f'{n:,} {plural(n, one, many)}'
            text += (' on a channel none of your accounts has, and cannot record unless an account '
                     'lists it by then.' if key == 'recordings' else ', because no account has '
                     f'{plural(n, "it", "them")}.')
            out.append(_line(text, said[key]))
    if said.get('members_gone'):
        n = len(said['members_gone'])
        out.append(_line(f'{counted(n, "channel")} left a channel collection, because no account '
                         f'has {plural(n, "it", "them")}.', said['members_gone']))
    if said.get('output'):
        out.append(_line(f'The account was taken out of {join_labels(said["output"])}.'))
    if said.get('sync_off'):
        out.append(_line(f'The account\'s automatic sync was off. The lineup refreshes every '
                         f'{lineup.refresh_interval_hours} hours; turn off Use or change that in its '
                         'settings.'))
    logins = said.get('logins') or []
    text = f'The account "{conv.account_name}" is gone, with its sync history.'
    if logins:
        text += (f' It no longer shares {plural(len(logins), "the login", "the logins")} '
                 f'{join_labels(logins)}, which {plural(len(logins), "stays", "stay")} with '
                 f'{on}\'s accounts.')
    if conv.started_by == LINEUP_CONVERSION_BY_UPGRADE:
        text += ' There is no undo; the way back is a backup from before the upgrade.'
    out.append(_line(text))
    return out


def _search_lines(said: dict, before: dict, after: dict) -> list:
    out = []
    what = {'rule': 'Auto-record rule', 'category': 'IPTV output category', 'collection': 'Channel collection',
            'saved': 'Saved search'}
    for s in said.get('searches') or ():
        parts = []
        if s['categories']:
            parts.append(f'also looks in {join_labels([chr(34) + c + chr(34) for c in s["categories"]])} '
                         'now, the lineup\'s name for channels it already found')
        if s['account']:
            parts.append('looked at this account and looks at the provider\'s other accounts now')
        out.append(_line(f'{what[s["kind"]]} "{s["name"]}" {join_labels(parts)}.'))
    titles = {'categories': _category_names(),
              'collections': dict(db.session.query(ChannelCollection.id, ChannelCollection.name)),
              'rules': dict(db.session.query(AutoRule.id, AutoRule.name))}
    for kind, label in (('categories', 'IPTV output category'), ('collections', 'Channel collection'),
                        ('rules', 'Auto-record rule')):
        for key, had in (before.get(kind) or {}).items():
            now = set((after.get(kind) or {}).get(key, ()))
            lost, gained = set(had) - now, now - set(had)
            title = titles[kind].get(int(key))
            if gained and title is not None:
                names = _channel_names(gained)
                out.append(_line(
                    f'{label} "{title}" finds {counted(len(gained), "channel")} it did not find '
                    'before. Edit its search to leave any of them out.',
                    [names.get(pc, f'channel {pc}') for pc in gained]))
            if lost and title is not None:
                names = _channel_names(lost)
                out.append(_line(
                    f'{label} "{title}" no longer finds {counted(len(lost), "channel")} it found '
                    'before: the lineup lists '
                    + plural(len(lost), 'it', 'them') + ' under another category, or not at all. '
                    'Edit its search to bring any of them back.',
                    [names.get(pc, f'channel {pc}') for pc in lost]))
    return out


def report_for(lineup_id: int) -> Optional[dict]:
    """The report of the conversion that made a lineup, for its page: {'account', 'at',
    'lines'}, or None for a lineup that was added as one."""
    conv = LineupConversion.query.filter_by(lineup_id=lineup_id,
                                            phase=LINEUP_CONVERSION_DONE).first()
    if conv is None:
        return None
    return {'account': conv.account_name, 'at': conv.finished_at,
            'lines': _report(conv).get('lines', [])}
