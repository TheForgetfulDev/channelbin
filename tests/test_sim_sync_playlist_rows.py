"""A real sync over loopback HTTP lists the playlist's own host and login as rows, changes
nothing about the account while every switch is on, and leaves a switch the user turned off
where it was (dev/changelog/1670, DESIGN-account-providers.md §13).

Sync tier: ChannelBin's real `_do_sync` against the simulator (tests/support/sim_sync.py).
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.sim_sync import SimSyncCase  # noqa: E402
from app import account_links as links  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app import db  # noqa: E402
from app.database import AccountHost, AccountLogin, Alert, Login  # noqa: E402


class PlaylistRowsSyncTests(SimSyncCase):

    def setUp(self):
        super().setUp()
        connlim._holders.clear()
        connlim._seat_of.clear()
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)

    def test_a_sync_lists_the_rows_and_changes_nothing_else(self):
        account_id = self.add_xtream('north-tv')
        self.sync(account_id)
        urls = [c.stream_url for c in self.channels(account_id)]
        facts = links.playlist_facts(account_id)
        host = AccountHost.query.filter_by(account_id=account_id, from_playlist=True).one()
        self.assertEqual((host.host, host.enabled), (facts['host'], True))
        login = Login.query.filter_by(playlist_account_id=account_id).one()
        self.assertEqual(login.username, self.login('north-tv'))
        self.assertIsNone(login.max_connections)
        self.assertEqual(self.account(account_id).stream_host, facts['stream_host'])

        self.sync(account_id)
        self.assertEqual([c.stream_url for c in self.channels(account_id)], urls,
                         'listing the rows rewrote no stream URL')
        self.assertEqual(AccountHost.query.filter_by(account_id=account_id).count(), 1)
        self.assertEqual(Login.query.filter_by(playlist_account_id=account_id).count(), 1)
        self.assertNoAlert('ACCOUNT_PLAYLIST_CHANGED')
        self.assertNoAlert('ACCOUNT_PLAYLIST_CHANGED_UNUSED')

    def test_a_switch_turned_off_stays_off_across_a_sync(self):
        account_id = self.add_xtream('north-tv')
        self.sync(account_id)
        login = Login.query.filter_by(playlist_account_id=account_id).one()
        links.set_login_enabled(account_id, login.id, False)
        self.sync(account_id)
        db.session.expire_all()
        self.assertFalse(db.session.get(AccountLogin, (account_id, login.id)).enabled)
        self.assertFalse(connlim.try_acquire(account_id, 'recording', 1),
                         'its only login is off, and the sync did not turn it back on')
        self.assertEqual(Alert.query.filter_by(alert_type='ACCOUNT_PLAYLIST_CHANGED').count(), 0)

    def test_a_login_listing_the_old_playlist_host_follows_a_renewal(self):
        """dev/docs/BUGS.md 2026-12-23 09:34: a renewed account's playlist came back on a new
        host. The account's row was renamed; the playlist login's own list, copied from the
        account's hosts earlier, stayed on the old one and so did every new stream."""
        account_id = self.add_xtream('north-tv')
        self.sync(account_id)
        login = Login.query.filter_by(playlist_account_id=account_id).one()
        old = links.playlist_facts(account_id)['host']
        self.assertEqual(links.copy_account_hosts_to_login(account_id, login.id), [old])

        self.sim.inject('url_drift', 'north-tv', to='host')
        self.sync(account_id)
        new = links.playlist_facts(account_id)['host']
        self.assertNotEqual(new, old)
        own = links.login_hosts_for_logins([login.id])[login.id]
        self.assertEqual([(h.host, h.is_active) for h in own], [(new, True)])
        url = self.channels(account_id)[0].stream_url
        launched, _lid = links._render_login_host(url, account_id, login.id)
        self.assertEqual(links.host_of(launched), new)
        alert = Alert.query.filter_by(alert_type='ACCOUNT_PLAYLIST_CHANGED').one()
        self.assertEqual(alert.title,
                         f"north-tv: The playlist's host changed from {old} to {new}.")
        self.assertIn(f'that list now names {new}.', alert.body)

    def test_adding_the_playlists_own_login_says_which_row_holds_it(self):
        """dev/docs/BUGS.md 2026-12-23 09:34: the refusal read as "that username is taken" and
        named no row and nothing to do. A username alone was never the refusal: the same
        username with another password is added."""
        account_id = self.add_xtream('north-tv')
        self.sync(account_id)
        view = self.sim.account('north-tv')
        login = Login.query.filter_by(playlist_account_id=account_id).one()
        client = self.t.app.test_client()
        from tests.support.csrf import csrf_token
        headers = {'X-CSRFToken': csrf_token(client)}

        def add(password, name='mine'):
            return client.post(f'/api/accounts/{account_id}/logins', headers=headers,
                               json={'name': name, 'username': view.username,
                                     'password': password, 'max_connections': 1})

        on = add(view.password)
        self.assertEqual(on.status_code, 400)
        self.assertIn("the playlist's own login", on.get_json()['error'])
        self.assertIn('turned on, so streams already use it', on.get_json()['error'])

        links.set_login_enabled(account_id, login.id, False)
        off = add(view.password)
        self.assertEqual(off.status_code, 400)
        said = off.get_json()['error']
        self.assertIn('"From the playlist"', said)
        self.assertIn('it is turned off. Turn it on there', said)
        self.assertNotIn(view.password, said)

        other = add('a-different-password')
        self.assertEqual(other.status_code, 200, other.get_json())
        pairs = [(lg.username, lg.password) for lg in links.logins_for_account(account_id)]
        self.assertEqual(sorted(pairs), sorted([(view.username, view.password),
                                                (view.username, 'a-different-password')]))


if __name__ == '__main__':
    unittest.main()
