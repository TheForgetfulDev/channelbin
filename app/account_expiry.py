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
that is no account's own has no date here: nothing asks the provider about it.

The week is the EPG source expiration date's (`epg_sources.EXPIRY_NOTICE_DAYS`), and so
are the state names, so one subscription's heads-up and another's start on the same day.
"""
import logging
from datetime import datetime
from typing import Iterable, NamedTuple, Optional

from . import db
from .alerts import ACCOUNT_EXPIRED, ACCOUNT_EXPIRING
from .database import Account, AccountLogin, Alert, Login
from .db_utils import retry_on_locked
from .fmt_utils import join_labels
from .epg_sources import EXPIRY_LATER, EXPIRY_NOTICE_DAYS, EXPIRY_PASSED, EXPIRY_SOON
from .tz_utils import format_local, full_date_label, get_display_tz, is_24h, to_local

log = logging.getLogger(__name__)

ALERT_TYPES = (ACCOUNT_EXPIRING, ACCOUNT_EXPIRED)

#: The tone a page draws each state in; LATER is drawn plain.
TONES = {EXPIRY_SOON: 'warn', EXPIRY_PASSED: 'bad', EXPIRY_LATER: None}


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


def expiry_view(exp: Optional[datetime], now: datetime, tz, h24: bool) -> Optional[dict]:
    """{state, tone, text, short} for a date the provider reported, or None for no date.
    `text` is a sentence's predicate ("Expires tomorrow at 6:00 PM"), `short` the value for a
    cell already labeled Expires ("tomorrow at 6:00 PM"). Both lead with how soon while it
    is soon, since that is what a page is read for, and are a plain date otherwise."""
    state = expiry_state(exp, now, tz)
    if state is None:
        return None
    day = to_local(exp, tz).date()
    clock = format_local(exp, 'clock', tz=tz, h24=h24)
    if state == EXPIRY_PASSED:
        text = f'Expired {full_date_label(day)} at {clock}'
        short = f'{full_date_label(day)} at {clock} (ended)'
    elif state == EXPIRY_SOON:
        days = days_left(exp, now, tz)
        if days == 0:
            short = f'today at {clock}'
        elif days == 1:
            short = f'tomorrow at {clock}'
        else:
            short = f'in {days} days, {day.strftime("%b")} {day.day} at {clock}'
        text = f'Expires {short}'
    elif state == EXPIRY_LATER:
        short = full_date_label(day)
        text = f'Expires {short}'
    else:
        raise ValueError(f'unknown expiry state {state!r}')
    return {'state': state, 'tone': TONES[state], 'text': text, 'short': short}


class Subscription(NamedTuple):
    """The Xtream account a login's credentials belong to, and its reported end."""
    account_id: int
    account_name: str
    exp: datetime


def _subscriptions_by_pair() -> dict:
    """{(username, password): [Subscription, ...]} over every Xtream account whose provider
    reported an end date. A list, not one row: two accounts may hold one login (two hosts of
    one provider), and nothing in the schema makes a pair unique."""
    out = {}
    rows = db.session.query(Account.id, Account.name, Account.username, Account.password,
                            Account.provider_exp_date, Account.last_sync_at).filter(
        Account.account_type == 'xtream', Account.provider_exp_date.isnot(None),
        Account.username.isnot(None), Account.username != '')
    for aid, name, user, pw, exp, synced in rows:
        out.setdefault((user, pw), []).append((synced or datetime.min, Subscription(aid, name, exp)))
    return {pair: [s for _synced, s in sorted(subs, key=lambda x: x[0], reverse=True)]
            for pair, subs in out.items()}


def _subscription_for(login, by_pair: dict,
                      holder_id: Optional[int] = None) -> Optional[Subscription]:
    """The subscription a login is: the account holding it when that account is one of the
    candidates (its own login, listed by hand), else the account whose playlist listed it,
    else the one synced most recently."""
    subs = by_pair.get((login.username, login.password))
    if not subs:
        return None
    for want in (holder_id, login.playlist_account_id):
        if want is not None:
            hit = next((s for s in subs if s.account_id == want), None)
            if hit is not None:
                return hit
    return subs[0]


def login_subscriptions(logins: Iterable, holder_id: Optional[int] = None) -> dict:
    """{login_id: Subscription} for the logins given that are an Xtream account's own, as
    seen from the account `holder_id` holding them."""
    logins = list(logins)
    if not logins:
        return {}
    by_pair = _subscriptions_by_pair()
    out = {}
    for login in logins:
        sub = _subscription_for(login, by_pair, holder_id)
        if sub is not None:
            out[login.id] = sub
    return out


def account_notices(account_ids: Iterable[int], now: Optional[datetime] = None, tz=None,
                    h24: Optional[bool] = None) -> dict:
    """{account_id: [notice, ...]} for every account whose own subscription, or a login it
    uses, expires within the week or has expired. A notice is {kind: 'own' | 'login',
    state, tone, text, short, line (the sentence a page shows), rest (`text` as the end of
    one), login (the login's name), subscription (the account it is the login of),
    subscription_id}; the account's own comes first, then its logins in their order.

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
    for aid, exp in db.session.query(Account.id, Account.provider_exp_date).filter(
            Account.id.in_(account_ids), Account.account_type == 'xtream',
            Account.provider_exp_date.isnot(None)):
        view = expiry_view(exp, now, tz, h24)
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
    by_pair = _subscriptions_by_pair()
    for aid, login in held:
        sub = _subscription_for(login, by_pair, aid)
        if sub is None or sub.account_id == aid:
            continue
        view = expiry_view(sub.exp, now, tz, h24)
        if view and view['state'] in (EXPIRY_SOON, EXPIRY_PASSED):
            out.setdefault(aid, []).append(
                {'kind': 'login', **view, 'login': login.name,
                 'subscription': sub.account_name, 'subscription_id': sub.account_id,
                 'rest': _lower(view['text']),
                 'line': f'Login "{login.name}", from {sub.account_name}, '
                         f'{_lower(view["text"])}'})
    return out


def _lower(text: str) -> str:
    return text[:1].lower() + text[1:]


def _alert_source(account_id: int, alert_type: str, exp: datetime) -> str:
    """The alert's key carries the date it warns about: a person who dismissed the heads-up
    for this date is not asked again every hour, and a renewal that moves the date is a new
    question (update_alerts())."""
    suffix = 'expiring' if alert_type == ACCOUNT_EXPIRING else 'expired'
    return f'account:{account_id}:{suffix}:{exp.isoformat(timespec="minutes")}'


def _holders_elsewhere(account_id: int, username: str, password: str) -> list:
    """The other accounts that use this subscription's login, turned on, by name."""
    if not username:
        return []
    return sorted({name for (name,) in db.session.query(Account.name)
                   .join(AccountLogin, AccountLogin.account_id == Account.id)
                   .join(Login, Login.id == AccountLogin.login_id)
                   .filter(Login.username == username, Login.password == password,
                           AccountLogin.enabled.is_(True), Account.id != account_id)})


def update_alerts(account_id: int, now: Optional[datetime] = None, *, tz=None,
                  h24: Optional[bool] = None) -> None:
    """Raise, refresh or clear ACCOUNT_EXPIRING and ACCOUNT_EXPIRED for one account against
    the date its provider reported. At most one stands, for the current date; one standing
    for an earlier date (the subscription was renewed) or for an account that no longer
    reports one is cleared. Called after every sync and by the hourly check_all()."""
    from .alerts import create_alert, mark_cleared
    now = now or datetime.utcnow()
    tz = tz or get_display_tz()
    h24 = is_24h() if h24 is None else h24
    account = db.session.get(Account, account_id)
    exp = account.provider_exp_date if account and account.account_type == 'xtream' else None
    state = expiry_state(exp, now, tz)
    want = {EXPIRY_SOON: ACCOUNT_EXPIRING, EXPIRY_PASSED: ACCOUNT_EXPIRED}.get(state)
    source = _alert_source(account_id, want, exp) if want else None
    title = body = ''
    if want:
        name = account.name
        day = to_local(exp, tz).date()
        when = f'{full_date_label(day)} at {format_local(exp, "clock", tz=tz, h24=h24)}'
        others = _holders_elsewhere(account_id, account.username, account.password)
        also = (f' Its login is also used on {join_labels(others)}, so streams there that use it '
                f'{"stop" if want == ACCOUNT_EXPIRING else "stopped"} too.' if others else '')
        renewal = ('Once it is renewed, the next sync reads the new date and this alert clears '
                   'itself; Sync now on the account reads it at once.' if account.sync_enabled
                   else 'Automatic sync is off for this account, so once it is renewed, Sync '
                   'now on the account reads the new date and this alert clears itself.')
        if want == ACCOUNT_EXPIRING:
            title = f'IPTV subscription "{name}" expires {full_date_label(day)}'
            body = (f'The IPTV provider of account "{name}" says its subscription ends on '
                    f'{when}. After that the provider will refuse its recordings, health '
                    f'checks and previews.{also} {renewal}')
        else:
            title = f'IPTV subscription "{name}" expired {full_date_label(day)}'
            body = (f'The IPTV provider of account "{name}" says its subscription ended on '
                    f'{when}. Recordings, health checks and previews on it will be refused '
                    f'until it is renewed.{also} {renewal}')

    # duplicated from app/accounts.py::_raise_or_resolve_standing_alert - that helper keys a
    # condition on one source and raises again whenever no row is open, so a person's Dismiss
    # lasts an hour; this key carries the date, and a dismissed row for it is an answer.
    @retry_on_locked()
    def _clear_others_and_refresh():
        rows = Alert.query.filter(Alert.alert_type.in_(ALERT_TYPES),
                                  Alert.source.like(f'account:{account_id}:%')).all()
        stale = [a for a in rows if a.dismissed_at is None and a.source != source]
        # A row the app cleared (the date moved away and came back) is no answer; one a
        # person dismissed is.
        current = [a for a in rows if a.source == source and a.alert_type == want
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


def check_all() -> int:
    """The hourly pass: every Xtream account with a reported date, and every account still
    holding an expiry alert (a deleted account, or one whose date went away). Returns how
    many accounts it looked at. A few rows and no bulk work, so it takes no admission
    ticket (background-jobs rule; the EPG source expiry check is the same)."""
    held = set()
    for (src,) in db.session.query(Alert.source).filter(
            Alert.alert_type.in_(ALERT_TYPES), Alert.dismissed_at.is_(None)):
        try:
            held.add(int(src.split(':')[1]))
        except (AttributeError, IndexError, ValueError):
            log.warning('Account expiry alert with an unreadable source %r', src)
    dated = {aid for (aid,) in db.session.query(Account.id).filter(
        Account.account_type == 'xtream', Account.provider_exp_date.isnot(None))}
    tz, h24 = get_display_tz(), is_24h()
    now = datetime.utcnow()
    ids = sorted(dated | held)
    for aid in ids:
        # One account's failure leaves the others to be checked; it is logged and retried
        # next hour.
        try:
            update_alerts(aid, now, tz=tz, h24=h24)
        except Exception:
            db.session.rollback()
            log.exception('Account %d: the subscription expiry check failed', aid)
    return len(ids)


