"""When an IPTV subscription ends, by the date its provider reports (dev/changelog/2002).

An Xtream account's provider sends the day its subscription ends with every sync
(`Account.provider_exp_date`, an instant in naive UTC). A week before it, the account says
so on the Accounts list, on its own page and in an ACCOUNT_EXPIRING alert; from the moment
itself, ACCOUNT_EXPIRED. Nothing stops using the account: an expired login is refused by
the provider, and the refusal has its own alert.

A login listed on another account (app/account_links.py) is the same subscription when its
username and password are an Xtream account's own, which is how a playlist's login shared
through a provider arrives. Its date is that account's, so the account holding the login
warns too, while the alert stays on the account whose provider reported the date. A login
typed by hand that is no account's own is asked about at each sync of its home account
(`Login.provider_exp_date`, accounts.read_login_subscriptions(), dev/changelog/2241) and
warns under its own name.

A person may give an account or a login its own end date (`exp_date_override`, a day in the
display timezone, dev/changelog/2240), for a provider that reports a wrong date or none. It
is used in place of the provider's while set and is over once that day begins, as an EPG
source's expiration date is; pages show both, so a stale one is seen. Every page and alert
gets the date in force from account_end() / login_subscriptions() / login_end(), never from
a column. The Home Assistant sensor and the MCP tool carry the provider's own date, as
their field names say.

The week is the EPG source expiration date's (`epg_sources.EXPIRY_NOTICE_DAYS`), and so
are the state names, so one subscription's heads-up and another's start on the same day.
"""
import logging
from datetime import date, datetime
from typing import Iterable, NamedTuple, Optional

from . import db
from .alerts import ACCOUNT_EXPIRED, ACCOUNT_EXPIRING
from .database import Account, AccountLogin, Alert, Login
from .fmt_utils import join_labels
from .epg_sources import EXPIRY_LATER, EXPIRY_NOTICE_DAYS, EXPIRY_PASSED, EXPIRY_SOON
from .tz_utils import (format_local, full_date_label, get_display_tz, is_24h, to_local,
                       to_naive_utc)

log = logging.getLogger(__name__)

ALERT_TYPES = (ACCOUNT_EXPIRING, ACCOUNT_EXPIRED)

#: The tone a page draws each state in; LATER is drawn plain.
TONES = {EXPIRY_SOON: 'warn', EXPIRY_PASSED: 'bad', EXPIRY_LATER: None}


class End(NamedTuple):
    """The end date in force. `exp` is an instant in naive UTC; `by_hand` says it is the
    person's date, which is a day with no time of its own; `provider` is what the provider
    reports, whichever is in force, for a page that shows both."""
    exp: datetime
    by_hand: bool = False
    provider: Optional[datetime] = None


def hand_instant(day: date, tz) -> datetime:
    """The instant a date typed by hand ends at: the start of that day in the display
    timezone, as naive UTC."""
    return to_naive_utc(datetime(day.year, day.month, day.day, tzinfo=tz))


def parse_override(raw) -> Optional[date]:
    """A form's date field as a day, None for blank. Raises ValueError for anything else."""
    text = str(raw or '').strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError('The end date must be a date like 2027-01-31.')


def end_of(provider_exp: Optional[datetime], override: Optional[date], tz) -> Optional[End]:
    if override is not None:
        return End(hand_instant(override, tz), True, provider_exp)
    if provider_exp is not None:
        return End(provider_exp, False, provider_exp)
    return None


def account_end(account, tz) -> Optional[End]:
    """An account's end date in force. Only an Xtream account's provider reports one; any
    account may be given one by hand."""
    if account is None:
        return None
    provider = account.provider_exp_date if account.account_type == 'xtream' else None
    return end_of(provider, account.exp_date_override, tz)


def expiry_state(exp: Optional[datetime], now: datetime, tz) -> Optional[str]:
    """None when the provider reported no date, else one EXPIRY_*. Passed from the instant
    itself; soon while the date, read in the display timezone, is at most
    EXPIRY_NOTICE_DAYS days after today there."""
    if exp is None:
        return None
    if now >= exp:
        return EXPIRY_PASSED
    if days_left(exp, now, tz) <= EXPIRY_NOTICE_DAYS:
        return EXPIRY_SOON
    return EXPIRY_LATER


def days_left(exp: datetime, now: datetime, tz) -> int:
    """Calendar days from today to the expiry date, both in the display timezone."""
    return (to_local(exp, tz).date() - to_local(now, tz).date()).days


def expiry_view(exp, now: datetime, tz, h24: bool) -> Optional[dict]:
    """{state, tone, text, short, by_hand, provider} for an End (or a bare instant the
    provider reported), or None for no date. `text` is a sentence's predicate ("Expires
    tomorrow at 6:00 PM"), `short` the value for a cell already labeled Expires ("tomorrow at
    6:00 PM"). Both lead with how soon while it is soon, since that is what a page is read
    for, and are a plain date otherwise. A date set by hand is a day and names no time;
    `provider` is then what the provider reports, in words, or None when it reports nothing."""
    end = exp if isinstance(exp, End) or exp is None else End(exp, False, exp)
    state = expiry_state(end.exp if end else None, now, tz)
    if state is None:
        return None
    day = to_local(end.exp, tz).date()
    at = '' if end.by_hand else f' at {format_local(end.exp, "clock", tz=tz, h24=h24)}'
    if state == EXPIRY_PASSED:
        text = f'Expired {full_date_label(day)}{at}'
        short = f'{full_date_label(day)}{at} (ended)'
    elif state == EXPIRY_SOON:
        days = days_left(end.exp, now, tz)
        if days == 0:
            short = f'today{at}'
        elif days == 1:
            short = f'tomorrow{at}'
        else:
            short = f'in {days} days, {day.strftime("%b")} {day.day}{at}'
        text = f'Expires {short}'
    elif state == EXPIRY_LATER:
        short = full_date_label(day)
        text = f'Expires {short}'
    else:
        raise ValueError(f'unknown expiry state {state!r}')
    provider = None
    if end.by_hand and end.provider is not None:
        provider = (f'{full_date_label(to_local(end.provider, tz).date())} at '
                    f'{format_local(end.provider, "clock", tz=tz, h24=h24)}')
    return {'state': state, 'tone': TONES[state], 'text': text, 'short': short,
            'by_hand': end.by_hand, 'provider': provider}


class Subscription(NamedTuple):
    """Whose end date a login's is. `own` False: the Xtream account its credentials belong
    to, named. `own` True: the login's own date, set by hand or read from the provider for
    a login typed by hand, and `account_id` / `account_name` are None."""
    account_id: Optional[int]
    account_name: Optional[str]
    end: End
    own: bool = False

    @property
    def exp(self) -> datetime:
        return self.end.exp


def _subscriptions_by_pair(tz) -> dict:
    """{(username, password): [Subscription, ...]} over every Xtream account's own login:
    the accounts with an end date in force, newest sync first, and an empty list for a pair
    whose accounts have none (the pair is still an account's own). A list, not one row: two
    accounts may hold one login (two hosts of one provider), and nothing in the schema
    makes a pair unique."""
    out = {}
    rows = db.session.query(Account.id, Account.name, Account.username, Account.password,
                            Account.provider_exp_date, Account.exp_date_override,
                            Account.last_sync_at).filter(
        Account.account_type == 'xtream',
        Account.username.isnot(None), Account.username != '')
    for aid, name, user, pw, exp, override, synced in rows:
        dated = out.setdefault((user, pw), [])
        end = end_of(exp, override, tz)
        if end is not None:
            dated.append((synced or datetime.min, Subscription(aid, name, end)))
    return {pair: [s for _synced, s in sorted(subs, key=lambda x: x[0], reverse=True)]
            for pair, subs in out.items()}


def _subscription_for(login, by_pair: dict, holder_id: Optional[int], tz
                      ) -> Optional[Subscription]:
    """The subscription a login is, every case named: the date the person gave the login;
    else the account its credentials are the own login of (the account holding it when that
    is one of the candidates, else the one whose playlist listed it, else the one synced
    most recently); else what the provider said about a login typed by hand."""
    subs = by_pair.get((login.username, login.password))
    if login.exp_date_override is not None:
        provider = subs[0].end.provider if subs else login.provider_exp_date
        return Subscription(None, None, end_of(provider, login.exp_date_override, tz), True)
    if subs:
        for want in (holder_id, login.playlist_account_id):
            if want is not None:
                hit = next((s for s in subs if s.account_id == want), None)
                if hit is not None:
                    return hit
        return subs[0]
    # A date read for a login typed by hand counts only while the pair is no account's
    # own: once it is, that account's sync is what reads it (login_end() asks the same).
    if (login.provider_exp_date is not None and login.playlist_account_id is None
            and (login.username, login.password) not in by_pair):
        return Subscription(None, None, end_of(login.provider_exp_date, None, tz), True)
    return None


def login_subscriptions(logins: Iterable, holder_id: Optional[int] = None, tz=None) -> dict:
    """{login_id: Subscription} for the logins given that have an end date, as seen from
    the account `holder_id` holding them."""
    logins = list(logins)
    if not logins:
        return {}
    tz = tz or get_display_tz()
    by_pair = _subscriptions_by_pair(tz)
    out = {}
    for login in logins:
        sub = _subscription_for(login, by_pair, holder_id, tz)
        if sub is not None:
            out[login.id] = sub
    return out


def account_notices(account_ids: Iterable[int], now: Optional[datetime] = None, tz=None,
                    h24: Optional[bool] = None) -> dict:
    """{account_id: [notice, ...]} for every account whose own subscription, or a login it
    uses, expires within the week or has expired. A notice is {kind: 'own' | 'login' |
    'login_own', state, tone, text, short, line (the sentence a page shows), rest (`text`
    as the end of one), login (the login's name), subscription (the account it is the login
    of), subscription_id}; the account's own comes first, then its logins in their order.
    'login' is a login whose date is another account's; 'login_own' one with a date of its
    own, where `subscription` and `subscription_id` are None.

    A login turned off on the account is left out (nothing on the account uses it), and so
    is one that is the account's own login, which its own notice already covers. A fixed
    number of queries for any number of accounts."""
    account_ids = list(account_ids)
    if not account_ids:
        return {}
    now = now or datetime.utcnow()
    tz = tz or get_display_tz()
    h24 = is_24h() if h24 is None else h24
    out = {}
    from sqlalchemy import or_
    for acc in db.session.query(Account.id, Account.account_type, Account.provider_exp_date,
                                Account.exp_date_override).filter(
            Account.id.in_(account_ids),
            or_(Account.provider_exp_date.isnot(None), Account.exp_date_override.isnot(None))):
        aid = acc.id
        view = expiry_view(account_end(acc, tz), now, tz, h24)
        if view and view['state'] in (EXPIRY_SOON, EXPIRY_PASSED):
            out.setdefault(aid, []).append(
                {'kind': 'own', **view, 'login': None, 'subscription': None,
                 'subscription_id': aid, 'rest': _lower(view['text']),
                 'line': f'IPTV subscription {_lower(view["text"])}'})
    held = (db.session.query(AccountLogin.account_id, Login)
            .join(Login, Login.id == AccountLogin.login_id)
            .filter(AccountLogin.account_id.in_(account_ids), AccountLogin.enabled.is_(True))
            .order_by(AccountLogin.account_id, AccountLogin.position, Login.id).all())
    if not held:
        return out
    by_pair = _subscriptions_by_pair(tz)
    for aid, login in held:
        sub = _subscription_for(login, by_pair, aid, tz)
        if sub is None or (not sub.own and sub.account_id == aid):
            continue
        view = expiry_view(sub.end, now, tz, h24)
        if not view or view['state'] not in (EXPIRY_SOON, EXPIRY_PASSED):
            continue
        if sub.own:
            out.setdefault(aid, []).append(
                {'kind': 'login_own', **view, 'login': login.name, 'subscription': None,
                 'subscription_id': None, 'rest': _lower(view['text']),
                 'line': f'Login "{login.name}" {_lower(view["text"])}'})
        else:
            out.setdefault(aid, []).append(
                {'kind': 'login', **view, 'login': login.name,
                 'subscription': sub.account_name, 'subscription_id': sub.account_id,
                 'rest': _lower(view['text']),
                 'line': f'Login "{login.name}", from {sub.account_name}, '
                         f'{_lower(view["text"])}'})
    return out


def _lower(text: str) -> str:
    return text[:1].lower() + text[1:]


def _alert_source(scope: str, row_id: int, alert_type: str, exp: datetime) -> str:
    """The alert's key carries the date it warns about: a person who dismissed the heads-up
    for this date is not asked again every hour, and a renewal that moves the date is a new
    question (update_alerts()). `scope` is 'account' or 'login'."""
    suffix = 'expiring' if alert_type == ACCOUNT_EXPIRING else 'expired'
    return f'{scope}:{row_id}:{suffix}:{exp.isoformat(timespec="minutes")}'


def _holders_elsewhere(account_id: int, username: str, password: str) -> list:
    """The other accounts that use this subscription's login, turned on, by name."""
    if not username:
        return []
    return sorted({name for (name,) in db.session.query(Account.name)
                   .join(AccountLogin, AccountLogin.account_id == Account.id)
                   .join(Login, Login.id == AccountLogin.login_id)
                   .filter(Login.username == username, Login.password == password,
                           AccountLogin.enabled.is_(True), Account.id != account_id)})


def _settle(scope: str, row_id: int, want: Optional[str], source: Optional[str],
            title: str, body: str) -> None:
    """Raise, refresh or clear the one expiry alert of an account or a login."""
    from .alerts import settle_dated_alert
    settle_dated_alert((ACCOUNT_EXPIRING, ACCOUNT_EXPIRED), f'{scope}:{row_id}:', want, source,
                       title, body)


def _when(end: End, tz, h24: bool) -> str:
    day = full_date_label(to_local(end.exp, tz).date())
    return day if end.by_hand else f'{day} at {format_local(end.exp, "clock", tz=tz, h24=h24)}'


def update_alerts(account_id: int, now: Optional[datetime] = None, *, tz=None,
                  h24: Optional[bool] = None) -> None:
    """Raise, refresh or clear ACCOUNT_EXPIRING and ACCOUNT_EXPIRED for one account against
    its end date in force. At most one stands, for the current date; one standing for an
    earlier date (the subscription was renewed, or the person moved their date) or for an
    account that no longer has one is cleared. Called after every sync, after a save of the
    account's settings and by the hourly check_all()."""
    now = now or datetime.utcnow()
    tz = tz or get_display_tz()
    h24 = is_24h() if h24 is None else h24
    account = db.session.get(Account, account_id)
    end = account_end(account, tz)
    state = expiry_state(end.exp if end else None, now, tz)
    want = {EXPIRY_SOON: ACCOUNT_EXPIRING, EXPIRY_PASSED: ACCOUNT_EXPIRED}.get(state)
    source = _alert_source('account', account_id, want, end.exp) if want else None
    title = body = ''
    if want:
        name = account.name
        day = to_local(end.exp, tz).date()
        when = _when(end, tz, h24)
        others = _holders_elsewhere(account_id, account.username, account.password)
        also = (f' Its login is also used on {join_labels(others)}, so streams there that use it '
                f'{"stop" if want == ACCOUNT_EXPIRING else "stopped"} too.' if others else '')
        if end.by_hand:
            renewal = ('This is the end date you set in the account\'s settings, used in '
                       'place of what the provider reports. Change or clear it there once '
                       'it is renewed, and this alert clears itself.')
        elif account.sync_enabled:
            renewal = ('Once it is renewed, the next sync reads the new date and this alert '
                       'clears itself; Sync now on the account reads it at once.')
        else:
            renewal = ('Automatic sync is off for this account, so once it is renewed, Sync '
                       'now on the account reads the new date and this alert clears itself.')
        says = (f'You set the IPTV subscription of account "{name}" to end'
                if end.by_hand else
                f'The IPTV provider of account "{name}" says its subscription')
        if want == ACCOUNT_EXPIRING:
            title = f'IPTV subscription "{name}" expires {full_date_label(day)}'
            body = (f'{says}{"" if end.by_hand else " ends"} on {when}. After that the '
                    f'provider will refuse its recordings, health checks and previews.'
                    f'{also} {renewal}')
        else:
            title = f'IPTV subscription "{name}" expired {full_date_label(day)}'
            body = (f'{says}{"" if end.by_hand else " ended"} on {when}. Recordings, health '
                    f'checks and previews on it will be refused until it is renewed.'
                    f'{also} {renewal}')
    _settle('account', account_id, want, source, title, body)


def login_end(login, tz) -> Optional[End]:
    """A login's own end date in force, for its own alert: the person's date, else what the
    provider said about a login typed by hand. None for a login whose date is an account's
    (that account's alert covers it) and for one with no date."""
    if login is None:
        return None
    if login.exp_date_override is not None:
        return end_of(login.provider_exp_date, login.exp_date_override, tz)
    if login.provider_exp_date is None or login.playlist_account_id is not None:
        return None
    is_an_accounts = db.session.query(Account.id).filter(
        Account.account_type == 'xtream', Account.username == login.username,
        Account.password == login.password).first() is not None
    return None if is_an_accounts else end_of(login.provider_exp_date, None, tz)


def update_login_alerts(login_id: int, now: Optional[datetime] = None, *, tz=None,
                        h24: Optional[bool] = None) -> None:
    """update_alerts() for a login with an end date of its own, while an account uses it.
    A login turned off everywhere, deleted, or with no date of its own holds no alert."""
    now = now or datetime.utcnow()
    tz = tz or get_display_tz()
    h24 = is_24h() if h24 is None else h24
    login = db.session.get(Login, login_id)
    users = [] if login is None else sorted(
        name for (name,) in db.session.query(Account.name)
        .join(AccountLogin, AccountLogin.account_id == Account.id)
        .filter(AccountLogin.login_id == login_id, AccountLogin.enabled.is_(True)))
    end = login_end(login, tz) if users else None
    state = expiry_state(end.exp if end else None, now, tz)
    want = {EXPIRY_SOON: ACCOUNT_EXPIRING, EXPIRY_PASSED: ACCOUNT_EXPIRED}.get(state)
    source = _alert_source('login', login_id, want, end.exp) if want else None
    title = body = ''
    if want:
        day = to_local(end.exp, tz).date()
        on = f'on {join_labels(users)}'
        if end.by_hand:
            says, renewal = (f'You set login "{login.name}" ({on}) to end', (
                'This is the end date you set in the login\'s Edit dialog. Change or clear '
                'it there once it is renewed, and this alert clears itself.'))
        else:
            says, renewal = (f'The IPTV provider says login "{login.name}" ({on})', (
                'Once it is renewed, the next sync of its account reads the new date and '
                'this alert clears itself.'))
        if want == ACCOUNT_EXPIRING:
            title = f'Login "{login.name}" expires {full_date_label(day)}'
            body = (f'{says}{"" if end.by_hand else " ends"} on {_when(end, tz, h24)}. After '
                    f'that the provider will refuse the recordings, health checks and previews '
                    f'that use it. {renewal}')
        else:
            title = f'Login "{login.name}" expired {full_date_label(day)}'
            body = (f'{says}{"" if end.by_hand else " ended"} on {_when(end, tz, h24)}. '
                    f'Recordings, health checks and previews that use it will be refused '
                    f'until it is renewed. {renewal}')
    _settle('login', login_id, want, source, title, body)


def check_all() -> int:
    """The hourly pass: every account and login with an end date, and every one still
    holding an expiry alert (a deleted row, or one whose date went away). Returns how many
    it looked at. A few rows and no bulk work, so it takes no admission ticket
    (background-jobs rule; the EPG source expiry check is the same)."""
    from sqlalchemy import or_
    held = {'account': set(), 'login': set()}
    for (src,) in db.session.query(Alert.source).filter(
            Alert.alert_type.in_(ALERT_TYPES), Alert.dismissed_at.is_(None)):
        try:
            scope, row_id = src.split(':')[:2]
            held[scope].add(int(row_id))
        except (AttributeError, KeyError, ValueError):
            log.warning('Subscription expiry alert with an unreadable source %r', src)
    dated = {aid for (aid,) in db.session.query(Account.id).filter(or_(
        Account.provider_exp_date.isnot(None), Account.exp_date_override.isnot(None)))}
    dated_logins = {lid for (lid,) in db.session.query(Login.id).filter(or_(
        Login.provider_exp_date.isnot(None), Login.exp_date_override.isnot(None)))}
    tz, h24 = get_display_tz(), is_24h()
    now = datetime.utcnow()
    work = ([(update_alerts, 'Account', i) for i in sorted(dated | held['account'])]
            + [(update_login_alerts, 'Login', i) for i in sorted(dated_logins | held['login'])])
    for update, what, row_id in work:
        # One row's failure leaves the others to be checked; it is logged and retried
        # next hour.
        try:
            update(row_id, now, tz=tz, h24=h24)
        except Exception:
            db.session.rollback()
            log.exception('%s %d: the subscription expiry check failed', what, row_id)
    return len(work)
