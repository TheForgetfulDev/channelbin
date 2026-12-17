"""Warning before an IPTV subscription ends, by the date its provider reports
(dev/changelog/2002, app/account_expiry.py).

An Xtream account's provider sends its end date with every sync and nothing said anything
when it came near: an account a day from ending looked like any other on
any page. These tests pin:

  - StateTests: expiry_state()'s boundaries, read in the display timezone, and the words.
  - NoticeTests: which accounts carry a notice - their own subscription, and a login they
    use that is another Xtream account's own - and which do not.
  - AlertTests: ACCOUNT_EXPIRING / ACCOUNT_EXPIRED - raised, refreshed without coming back
    unread, cleared by a renewal or the heads-up giving way, a person's Dismiss held for that
    date, the other accounts using the login named.
  - CheckTests: the hourly pass and the sync's call, and an alert left by a deleted account.
  - SyncTests: a real sync against the simulator raises and clears them, the refused
    (expired) sync included.
  - PageTests: the Accounts list's banner and border, the account page's notice, Expires row
    and Logins line, and Home's account row.

No network.
  python3 -m unittest tests.test_account_expiry
"""
import dataclasses
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import account_expiry as ax  # noqa: E402
from app import db  # noqa: E402
from app.alerts import ALERT_TYPES, SELF_CLEARING_ALERT_TYPES  # noqa: E402
from app.database import Account, AccountLogin, Alert, Login, XtreamAccount  # noqa: E402
from app.epg_sources import EXPIRY_LATER, EXPIRY_PASSED, EXPIRY_SOON  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.sim_sync import SimSyncCase  # noqa: E402

NY = ZoneInfo('America/New_York')
# Noon in New York on Dec 12, 2026.
NOW = datetime(2026, 12, 12, 17, 0)
# 6 PM in New York (23:00 UTC), the shape a real provider's dates take.
TOMORROW_6PM = datetime(2026, 12, 13, 23, 0)
EXPIRING, EXPIRED = ax.ACCOUNT_EXPIRING, ax.ACCOUNT_EXPIRED


class StateTests(unittest.TestCase):

    def test_boundaries(self):
        cases = [(None, None),
                 (datetime(2026, 12, 20, 23, 0), EXPIRY_LATER),     # 8 days out
                 (datetime(2026, 12, 19, 23, 0), EXPIRY_SOON),      # 7 days out
                 (TOMORROW_6PM, EXPIRY_SOON),
                 (NOW + timedelta(minutes=1), EXPIRY_SOON),
                 (NOW, EXPIRY_PASSED),                              # the instant itself
                 (NOW - timedelta(days=30), EXPIRY_PASSED)]
        for exp, want in cases:
            self.assertEqual(ax.expiry_state(exp, NOW, NY), want, exp)

    def test_days_count_in_the_display_timezone(self):
        # 03:00 UTC on Dec 20 is still Dec 19 in New York: seven days, not eight.
        self.assertEqual(ax.expiry_state(datetime(2026, 12, 20, 3, 0), NOW, NY), EXPIRY_SOON)
        self.assertEqual(ax.expiry_state(datetime(2026, 12, 20, 3, 0), NOW, ZoneInfo('UTC')),
                         EXPIRY_LATER)

    def test_the_words(self):
        v = ax.expiry_view(TOMORROW_6PM, NOW, NY, False)
        self.assertEqual(v, {'state': EXPIRY_SOON, 'tone': 'warn',
                             'text': 'Expires tomorrow at 6:00 PM',
                             'short': 'tomorrow at 6:00 PM'})
        self.assertEqual(ax.expiry_view(datetime(2026, 12, 12, 23, 0), NOW, NY, True)['text'],
                         'Expires today at 18:00')
        self.assertEqual(ax.expiry_view(datetime(2026, 12, 19, 23, 0), NOW, NY, False)['text'],
                         'Expires in 7 days, Dec 19 at 6:00 PM')
        passed = ax.expiry_view(datetime(2026, 12, 11, 23, 0), NOW, NY, False)
        self.assertEqual((passed['tone'], passed['text'], passed['short']),
                         ('bad', 'Expired Dec 11, 2026 at 6:00 PM',
                          'Dec 11, 2026 at 6:00 PM (ended)'))
        later = ax.expiry_view(datetime(2027, 4, 22, 22, 0), NOW, NY, False)
        self.assertEqual((later['tone'], later['text'], later['short']),
                         (None, 'Expires Apr 22, 2027', 'Apr 22, 2027'))
        self.assertIsNone(ax.expiry_view(None, NOW, NY, False))


class _Fixture(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def xtream(self, name, exp, user=None, password='pw', synced=None):
        acc = XtreamAccount(name=name, account_type='xtream', base_url='http://x.test',
                            username=user or f'u-{name}', password=password, status='OK',
                            provider_exp_date=exp, last_sync_at=synced)
        db.session.add(acc)
        db.session.commit()
        return acc.id

    def login(self, holder_id, user, password='pw', playlist_of=None, enabled=True,
              name=None, position=0):
        row = Login(name=name or user, username=user, password=password,
                    playlist_account_id=playlist_of)
        db.session.add(row)
        db.session.flush()
        db.session.add(AccountLogin(account_id=holder_id, login_id=row.id, position=position,
                                    enabled=enabled))
        db.session.commit()
        return row.id

    def open_alerts(self):
        db.session.expire_all()
        return Alert.query.filter(Alert.alert_type.in_(ax.ALERT_TYPES),
                                  Alert.dismissed_at.is_(None)).all()


class NoticeTests(_Fixture):

    def notices(self, ids):
        return ax.account_notices(ids, NOW, NY, False)

    def test_own_subscription_within_the_week(self):
        soon = self.xtream('Soon', TOMORROW_6PM)
        week = self.xtream('Week', datetime(2026, 12, 19, 23, 0))
        later = self.xtream('Later', datetime(2026, 12, 24, 23, 0))
        gone = self.xtream('Gone', datetime(2026, 12, 1, 23, 0))
        undated = self.xtream('Undated', None)
        out = self.notices([soon, week, later, gone, undated])
        self.assertEqual(set(out), {soon, week, gone})
        self.assertEqual(out[soon], [{
            'kind': 'own', 'state': EXPIRY_SOON, 'tone': 'warn',
            'text': 'Expires tomorrow at 6:00 PM', 'short': 'tomorrow at 6:00 PM',
            'rest': 'expires tomorrow at 6:00 PM', 'login': None, 'subscription': None,
            'subscription_id': soon, 'line': 'IPTV subscription expires tomorrow at 6:00 PM'}])
        self.assertEqual(out[gone][0]['tone'], 'bad')

    def test_an_m3u_account_has_no_date_of_its_own(self):
        acc = seed.make_account(name='Playlist', provider_exp_date=TOMORROW_6PM)
        db.session.commit()
        self.assertEqual(self.notices([acc.id]), {})

    def test_a_login_that_is_another_accounts_own_carries_its_date(self):
        # An Xtream account's playlist login, shared to an M3U account through a provider.
        src = self.xtream('Gold Mike', TOMORROW_6PM, user='mike')
        m3u = seed.make_account(name='Guide service').id
        db.session.commit()
        self.login(m3u, 'mike', playlist_of=src, name='spare-1')
        out = self.notices([m3u, src])
        self.assertEqual([n['kind'] for n in out[m3u]], ['login'])
        n = out[m3u][0]
        self.assertEqual((n['login'], n['subscription'], n['subscription_id'], n['tone']),
                         ('spare-1', 'Gold Mike', src, 'warn'))
        self.assertEqual(n['line'],
                         'Login "spare-1", from Gold Mike, expires tomorrow at 6:00 PM')
        self.assertEqual([x['kind'] for x in out[src]], ['own'])

    def test_a_login_turned_off_on_the_account_says_nothing_there(self):
        src = self.xtream('Src', TOMORROW_6PM, user='mike')
        m3u = seed.make_account(name='Reader').id
        db.session.commit()
        self.login(m3u, 'mike', playlist_of=src, enabled=False)
        self.assertNotIn(m3u, self.notices([m3u]))

    def test_the_accounts_own_login_is_not_said_twice(self):
        src = self.xtream('Src', TOMORROW_6PM, user='mike')
        self.login(src, 'mike', playlist_of=src)
        self.assertEqual([n['kind'] for n in self.notices([src])[src]], ['own'])

    def test_the_password_must_match_too(self):
        self.xtream('Src', TOMORROW_6PM, user='mike', password='right')
        m3u = seed.make_account(name='Reader').id
        db.session.commit()
        self.login(m3u, 'mike', password='wrong')
        self.assertEqual(self.notices([m3u]), {})

    def test_a_login_typed_by_hand_with_no_account_says_nothing(self):
        m3u = seed.make_account(name='Reader').id
        db.session.commit()
        self.login(m3u, 'spare')
        self.assertEqual(self.notices([m3u]), {})

    def test_two_accounts_with_one_login_take_the_playlists_then_the_newest(self):
        a = self.xtream('A', datetime(2027, 3, 1), user='mike', synced=datetime(2026, 12, 12))
        b = self.xtream('B', TOMORROW_6PM, user='mike', synced=datetime(2026, 12, 1))
        reader = seed.make_account(name='Reader').id
        db.session.commit()
        by_playlist = self.login(reader, 'mike', playlist_of=b)
        rows = Login.query.filter(Login.id == by_playlist).all()
        self.assertEqual(ax.login_subscriptions(rows)[by_playlist].account_id, b)
        row = rows[0]
        row.playlist_account_id = None
        db.session.commit()
        self.assertEqual(ax.login_subscriptions([row])[by_playlist].account_id, a)

    def test_an_xtream_accounts_own_login_listed_by_hand_is_its_own(self):
        # A and B share one login (two hosts of one provider), B synced more recently, and A
        # lists the login by hand: on A it is A's own subscription, said once.
        a = self.xtream('A', TOMORROW_6PM, user='mike', synced=datetime(2026, 12, 1))
        b = self.xtream('B', TOMORROW_6PM, user='mike', synced=datetime(2026, 12, 12))
        lid = self.login(a, 'mike')
        self.assertEqual([n['kind'] for n in self.notices([a])[a]], ['own'])
        row = db.session.get(Login, lid)
        self.assertEqual(ax.login_subscriptions([row], a)[lid].account_id, a)
        self.assertEqual(ax.login_subscriptions([row], b)[lid].account_id, b)

    def test_a_fixed_number_of_queries(self):
        from sqlalchemy import event
        ids = []
        for i in range(2):
            ids.append(self.xtream(f'S{i}', TOMORROW_6PM, user=f's{i}'))
        reader = seed.make_account(name='Reader').id
        db.session.commit()
        self.login(reader, 's0')
        counts = []
        for extra in (0, 6):
            for i in range(extra):
                sid = self.xtream(f'More{extra}-{i}', TOMORROW_6PM, user=f'm{extra}-{i}')
                self.login(reader, f'm{extra}-{i}', position=i + 1)
                ids.append(sid)
            n = [0]

            def _count(*_a, **_k):
                n[0] += 1
            event.listen(db.engine, 'before_cursor_execute', _count)
            try:
                self.notices(ids + [reader])
            finally:
                event.remove(db.engine, 'before_cursor_execute', _count)
            counts.append(n[0])
        self.assertEqual(counts[0], counts[1])


class AlertTests(_Fixture):

    def update(self, aid, now=NOW):
        ax.update_alerts(aid, now, tz=NY, h24=False)

    def set_exp(self, aid, exp):
        db.session.get(Account, aid).provider_exp_date = exp
        db.session.commit()

    def test_types_are_registered_and_clear_themselves(self):
        self.assertEqual(ALERT_TYPES[EXPIRING]['severity'], 'WARN')
        self.assertEqual(ALERT_TYPES[EXPIRED]['severity'], 'ERROR')
        self.assertIn(EXPIRING, SELF_CLEARING_ALERT_TYPES)
        self.assertIn(EXPIRED, SELF_CLEARING_ALERT_TYPES)

    def test_far_off_or_undated_says_nothing(self):
        far = self.xtream('Far', datetime(2027, 1, 30))
        none = self.xtream('None', None)
        self.update(far)
        self.update(none)
        self.assertEqual(self.open_alerts(), [])

    def test_within_the_week_raises_the_heads_up(self):
        aid = self.xtream('Gold Mike', TOMORROW_6PM)
        self.update(aid)
        [a] = self.open_alerts()
        self.assertEqual(a.alert_type, EXPIRING)
        self.assertEqual(a.severity, 'WARN')
        self.assertEqual(a.source, f'account:{aid}:expiring:2026-12-13T23:00')
        self.assertEqual(a.title, 'IPTV subscription "Gold Mike" expires Dec 13, 2026')
        self.assertIn('ends on Dec 13, 2026 at 6:00 PM', a.body)
        self.assertIn('clears itself', a.body)

    def test_the_moment_itself_raises_expired_and_clears_the_heads_up(self):
        aid = self.xtream('A', TOMORROW_6PM)
        self.update(aid)
        self.update(aid, TOMORROW_6PM)
        [a] = self.open_alerts()
        self.assertEqual((a.alert_type, a.severity), (EXPIRED, 'ERROR'))
        self.assertIn('ended on Dec 13, 2026 at 6:00 PM', a.body)
        db.session.expire_all()
        cleared = Alert.query.filter(Alert.alert_type == EXPIRING,
                                     Alert.cleared_by_app.is_(True)).count()
        self.assertEqual(cleared, 1)

    def test_a_renewal_clears_it(self):
        aid = self.xtream('A', TOMORROW_6PM)
        self.update(aid)
        self.set_exp(aid, datetime(2027, 1, 13, 23, 0))
        self.update(aid)
        self.assertEqual(self.open_alerts(), [])
        db.session.expire_all()
        self.assertTrue(Alert.query.filter_by(alert_type=EXPIRING).one().cleared_by_app)

    def test_a_short_renewal_still_in_the_week_is_a_new_alert(self):
        aid = self.xtream('A', TOMORROW_6PM)
        self.update(aid)
        self.set_exp(aid, datetime(2026, 12, 15, 23, 0))
        self.update(aid)
        [a] = self.open_alerts()
        self.assertEqual(a.source, f'account:{aid}:expiring:2026-12-15T23:00')

    def test_a_recheck_keeps_the_rows_time_and_read_state(self):
        aid = self.xtream('A', TOMORROW_6PM)
        self.update(aid)
        [a] = self.open_alerts()
        created, read_at = a.created_at, datetime(2026, 12, 12, 18, 0)
        a.read_at = read_at
        db.session.commit()
        self.update(aid, NOW + timedelta(hours=5))
        [a] = self.open_alerts()
        self.assertEqual((a.created_at, a.read_at), (created, read_at))
        self.assertEqual(Alert.query.filter_by(alert_type=EXPIRING).count(), 1)

    def test_a_persons_dismiss_holds_for_that_date(self):
        aid = self.xtream('A', TOMORROW_6PM)
        self.update(aid)
        [a] = self.open_alerts()
        a.dismissed_at = datetime(2026, 12, 12, 18, 0)
        db.session.commit()
        for hours in (1, 2, 12):
            self.update(aid, NOW + timedelta(hours=hours))
            self.assertEqual(self.open_alerts(), [], hours)
        self.assertEqual(Alert.query.filter_by(alert_type=EXPIRING).count(), 1)
        # ...but the expired alert is a new question.
        self.update(aid, TOMORROW_6PM)
        self.assertEqual([x.alert_type for x in self.open_alerts()], [EXPIRED])

    def test_a_date_the_app_cleared_is_raised_again_when_it_comes_back(self):
        aid = self.xtream('A', TOMORROW_6PM)
        self.update(aid)
        self.set_exp(aid, datetime(2027, 6, 1))
        self.update(aid)
        self.assertEqual(self.open_alerts(), [])
        self.set_exp(aid, TOMORROW_6PM)
        self.update(aid)
        [a] = self.open_alerts()
        self.assertEqual(a.source, f'account:{aid}:expiring:2026-12-13T23:00')

    def test_with_automatic_sync_off_the_body_says_to_sync_by_hand(self):
        aid = self.xtream('A', TOMORROW_6PM)
        db.session.get(Account, aid).sync_enabled = False
        db.session.commit()
        self.update(aid)
        [a] = self.open_alerts()
        self.assertIn('Automatic sync is off for this account', a.body)
        self.assertNotIn('the next sync reads', a.body)

    def test_the_body_names_the_other_accounts_using_the_login(self):
        aid = self.xtream('Gold Mike', TOMORROW_6PM, user='mike')
        reader = seed.make_account(name='Guide service').id
        off = seed.make_account(name='switched-off').id
        db.session.commit()
        lid = self.login(reader, 'mike', playlist_of=aid)
        db.session.add(AccountLogin(account_id=off, login_id=lid, enabled=False))
        db.session.commit()
        self.update(aid)
        [a] = self.open_alerts()
        self.assertIn('Its login is also used on Guide service, so streams there', a.body)
        self.assertNotIn('switched-off', a.body)

    def test_an_m3u_account_raises_nothing(self):
        acc = seed.make_account(name='Playlist', provider_exp_date=TOMORROW_6PM)
        db.session.commit()
        self.update(acc.id)
        self.assertEqual(self.open_alerts(), [])


class CheckTests(_Fixture):

    def test_the_hourly_pass_covers_every_dated_account(self):
        soon = self.xtream('Soon', datetime.utcnow() + timedelta(days=2))
        self.xtream('Far', datetime.utcnow() + timedelta(days=60))
        self.xtream('Undated', None)
        self.assertEqual(ax.check_all(), 2)
        self.assertEqual([a.source.split(':')[1] for a in self.open_alerts()], [str(soon)])

    def test_a_deleted_accounts_alert_is_cleared(self):
        aid = self.xtream('Doomed', datetime.utcnow() + timedelta(days=2))
        ax.check_all()
        self.assertEqual(len(self.open_alerts()), 1)
        db.session.delete(db.session.get(Account, aid))
        db.session.commit()
        ax.check_all()
        self.assertEqual(self.open_alerts(), [])

    def test_the_scheduled_job_runs_the_pass(self):
        from app import scheduler as sched
        self.xtream('Soon', datetime.utcnow() + timedelta(days=2))
        with mock.patch.object(sched, '_app', self.t.app):
            sched._account_expiry_job()
        self.assertEqual(len(self.open_alerts()), 1)
        self.assertIn(sched.ACCOUNT_EXPIRY_JOB_ID, sched.RUN_NOW_SYSTEM_JOBS)

    def test_a_sync_asks_and_never_fails_on_it(self):
        from app import accounts
        aid = self.xtream('Soon', datetime.utcnow() + timedelta(days=2))
        accounts._update_expiry_alerts(aid)
        self.assertEqual(len(self.open_alerts()), 1)
        with mock.patch('app.account_expiry.update_alerts', side_effect=RuntimeError('boom')), \
                self.assertLogs('app.accounts', 'ERROR'):
            accounts._update_expiry_alerts(aid)

    def test_a_failure_that_leaves_the_session_dirty_is_rolled_back(self):
        """The sync writes again after this call, so a session left needing a rollback would
        fail the finished sync."""
        from app import accounts
        aid = self.xtream('Soon', datetime.utcnow() + timedelta(days=2))

        def _break(_aid):
            db.session.add(Alert(alert_type=None, severity='WARN', title='x'))
            db.session.flush()   # NOT NULL: raises and leaves the transaction needing a rollback

        with mock.patch('app.account_expiry.update_alerts', side_effect=_break), \
                self.assertLogs('app.accounts', 'ERROR'):
            accounts._update_expiry_alerts(aid)
        db.session.get(Account, aid).name = 'Still writable'
        db.session.commit()

    def test_one_accounts_failure_leaves_the_rest_checked(self):
        a = self.xtream('A', datetime.utcnow() + timedelta(days=2))
        b = self.xtream('B', datetime.utcnow() + timedelta(days=2))
        real = ax.update_alerts

        def _flaky(aid, *args, **kw):
            if aid == a:
                raise RuntimeError('boom')
            return real(aid, *args, **kw)
        with mock.patch.object(ax, 'update_alerts', side_effect=_flaky), \
                self.assertLogs('app.account_expiry', 'ERROR'):
            self.assertEqual(ax.check_all(), 2)
        self.assertEqual([x.source.split(':')[1] for x in self.open_alerts()], [str(b)])


class SyncTests(SimSyncCase):
    """A real sync over loopback against the simulator (tests/support/sim_sync.py)."""

    def open_expiry(self):
        db.session.expire_all()
        return [(a.alert_type, a.source.split(':')[2]) for a in Alert.query.filter(
            Alert.alert_type.in_(ax.ALERT_TYPES), Alert.dismissed_at.is_(None))]

    def test_a_finished_sync_raises_the_heads_up_and_a_renewal_clears_it(self):
        aid = self.add_xtream()
        self.assertEqual(self.sync(aid).status, 'SUCCESS')   # the simulator's year ahead
        self.assertEqual(self.open_expiry(), [])
        user = self.login()
        logins = self.world.logins
        login = logins[user]
        logins[user] = dataclasses.replace(login, exp_date=self.now + timedelta(days=2))
        self.assertEqual(self.sync(aid).status, 'SUCCESS')
        self.assertEqual(self.open_expiry(), [(EXPIRING, 'expiring')])
        logins[user] = dataclasses.replace(login, exp_date=self.now + timedelta(days=200))
        self.assertEqual(self.sync(aid).status, 'SUCCESS')
        self.assertEqual(self.open_expiry(), [])

    def test_a_sync_the_provider_refuses_as_expired_raises_the_expired_alert(self):
        aid = self.add_xtream()
        self.sim.inject('account_status', self.login(), status='Expired')
        self.assertEqual(self.sync(aid).status, 'ERROR')
        self.assertEqual(self.open_expiry(), [(EXPIRED, 'expired')])


class PageTests(_Fixture):

    def setUp(self):
        super().setUp()
        self.src = self.xtream('Gold Mike', datetime.utcnow() + timedelta(days=2),
                               user='mike')
        self.reader = seed.make_account(name='Guide service').id
        self.calm = self.xtream('Calm one', datetime.utcnow() + timedelta(days=60))
        db.session.commit()
        self.lid = self.login(self.reader, 'mike', playlist_of=self.src, name='spare-1')

    def _row(self, html, name):
        """One row of the Accounts list (templates/_account_row.html, dev/changelog/2073)."""
        start = html.index(f'data-name="{name}"')
        row_start = html.rfind('<div class="band-row ac-row"', 0, start)
        end = html.find('<div class="band-row ac-row"', start)
        return html[row_start:end if end != -1 else html.index('id="acct-no-results"')]

    def test_accounts_list_says_it_on_the_row_and_draws_the_banner(self):
        html = self.client.get('/accounts').get_data(as_text=True)
        row = self._row(html, 'Gold Mike')
        self.assertIn('data-attn="1"', row)
        self.assertIn('<span class="text-warning">IPTV subscription expires', row)
        row = self._row(html, 'Guide service')
        self.assertIn('data-attn="1"', row)
        self.assertIn('Login &#34;spare-1&#34;, from Gold Mike, expires', row)
        row = self._row(html, 'Calm one')
        self.assertIn('data-attn="0"', row)
        self.assertNotIn('expires', row)
        banner = html[html.index('id="acct-banners"'):html.index('id="acct-tabs"')]
        self.assertIn('Gold Mike</a>: expires', banner)
        self.assertNotIn('Guide service', banner, 'the banner is for own subscriptions')

    def test_an_ended_subscription_is_drawn_bad(self):
        db.session.get(Account, self.src).provider_exp_date = datetime.utcnow() - timedelta(hours=1)
        db.session.commit()
        html = self.client.get('/accounts').get_data(as_text=True)
        row = self._row(html, 'Gold Mike')
        self.assertIn('<span class="text-danger">IPTV subscription expired', row)

    def test_the_account_page_says_it(self):
        html = self.client.get(f'/accounts/{self.src}').get_data(as_text=True)
        self.assertIn('id="acct-expiry"', html)
        self.assertIn("This account&#39;s IPTV subscription ends soon", html)
        self.assertIn('<span class="sk">Expires</span><span class="sv warn', html)
        reader = self.client.get(f'/accounts/{self.reader}').get_data(as_text=True)
        self.assertIn('An IPTV subscription this account uses ends soon', reader)
        self.assertIn(f'href="/accounts/{self.src}">Gold Mike</a>, whose IPTV subscription expires',
                      reader)
        # The Logins card gives the login its date; the playlist line above it already
        # names whose subscription it is.
        self.assertRegex(reader, r'<div class="small text-warning">Expires (tomorrow|in \d days)[^<]*</div>')
        self.assertNotIn("(Gold Mike's IPTV subscription)", reader)
        lg = db.session.get(Login, self.lid)
        lg.playlist_account_id = None
        db.session.commit()
        db.session.remove()
        reader = self.client.get(f'/accounts/{self.reader}').get_data(as_text=True)
        self.assertIn("(Gold Mike's IPTV subscription)", reader)
        calm = self.client.get(f'/accounts/{self.calm}').get_data(as_text=True)
        self.assertNotIn('id="acct-expiry"', calm)

    def test_home_names_it_on_the_account_row(self):
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('<span class="text-warning">IPTV subscription expires', html)
        self.assertIn('Login &#34;spare-1&#34;, from Gold Mike, expires', html)


if __name__ == '__main__':
    unittest.main()
