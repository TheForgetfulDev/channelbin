"""What the scan of 2026-12-24 fixed that is not a wrong-typed field (those are in
tests/test_malformed_input_routes.py). Guards dev/docs/BUGS.md 2026-12-24.

  - a lineup's refresh stores against the row as it stands after the download;
  - a sync and a conversion do not start on an account whose delete is taking its channels;
  - a pruned game's finished checks do not pass to the next game given its id;
  - a first tune-in that raises something unexpected is not left live with no ffmpeg, and
    move_offer() answers for a play that ended under it;
  - a pasted scheme built from YAML aliases is read without writing them out.

  python3 -m unittest tests.test_scan_2026_12_24
"""
import types
import unittest
from datetime import datetime
from unittest import mock

import app.output_feed as feed
from app import account_links as links
from app import accounts, check_line, db, duplicate_streams, themes
from app import lineup_conversion as lc
from app import provider_lineups as pl
from app.database import (LINEUP_CONVERSION_OFF, AccountLogin, ChannelTest, LineupConversion, Login,
                          ProviderLineup)
from app.migrations import register_obligation
from tests.support import make_test_app, seed
from tests.support.lineups import line
from tests.support.output_feed import PASS, USER, FeedCase, feed_cfg


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.now = datetime.utcnow()


class LineupRefreshReadsAgainTests(_Case):
    def test_a_lineup_switched_off_during_the_download_is_stored_as_off(self):
        account = seed.make_account(name='alpha', last_sync_at=self.now)
        db.session.commit()
        provider = links.create_provider('Northwind', [account.id])[0]
        lineup = pl.add(pl.provider_owner(provider.id), 'Curated', 'https://lists.example/x')
        db.session.commit()
        lineup_id = lineup.id
        self.assertTrue(db.session.get(ProviderLineup, lineup_id).enabled)

        def download(*_args, **_kwargs):
            # Another request's commit, on a connection of its own.
            with db.engine.connect() as conn:
                conn.exec_driver_sql('UPDATE provider_lineups SET enabled = 0 WHERE id = ?', (lineup_id,))
                conn.commit()
            return [line(10, 'Sports One')]

        seen = []
        real = pl.store_lines

        def store(current, lines, **kw):
            seen.append(current.enabled)
            return real(current, lines, **kw)

        with mock.patch.object(pl, 'fetch_lines', download), mock.patch.object(pl, 'store_lines', store), \
                mock.patch.object(pl, '_update_alert'):
            pl.refresh(lineup_id)
        self.assertEqual(seen, [False])


class DeleteInProgressTests(_Case):
    def owed(self, account_id):
        register_obligation(f'account_delete.{account_id}')
        db.session.commit()

    def test_a_sync_does_not_start_while_the_accounts_delete_is_taking_its_channels(self):
        account = seed.make_account(name='going')
        db.session.commit()
        with mock.patch.object(accounts, '_do_sync') as ran:
            accounts.sync_account(self.t.app, account.id)
            self.assertEqual(ran.call_count, 1, 'the rig syncs an account nothing is deleting')
            self.owed(account.id)
            accounts.sync_account(self.t.app, account.id)
            self.assertEqual(ran.call_count, 1)

    def test_sync_now_says_why_it_did_not_start(self):
        from app.routes import accounts as routes
        account = seed.make_account(name='going')
        db.session.commit()
        self.owed(account.id)
        with self.t.app.test_request_context(), mock.patch.object(routes.threading, 'Thread') as thread:
            started, message, _ = routes._start_sync(account, force=True)
        self.assertFalse(started)
        self.assertIn('A delete of "going" has begun', message)
        thread.assert_not_called()

    def test_a_conversion_does_not_make_its_lineup_from_an_account_being_deleted(self):
        alpha = seed.make_account(name='alpha', last_sync_at=self.now)
        curated = seed.make_account(name='curated', last_sync_at=self.now)
        curated.m3u_url = 'https://lists.example/nw/secret'
        db.session.commit()
        links.create_provider('Northwind', [alpha.id, curated.id])
        logins = []
        for account, name in ((alpha, 'alpha-login'), (curated, 'list-login')):
            login = Login(name=name, username=name, password='pw', max_connections=1,
                          playlist_account_id=account.id, home_account_id=account.id,
                          created_at=self.now, updated_at=self.now)
            db.session.add(login)
            db.session.flush()
            db.session.add(AccountLogin(account_id=account.id, login_id=login.id, position=0))
            logins.append(login)
        # A list: it plays through alpha's login and its own is off.
        db.session.add(AccountLogin(account_id=curated.id, login_id=logins[0].id, position=1))
        AccountLogin.query.filter_by(account_id=curated.id, login_id=logins[1].id).one().enabled = False
        ch = seed.make_channel(curated, name='One', last_seen_at=self.now, provider_channel=False)
        ch.stream_url = ch.raw_stream_url = 'http://c.example/live/u/p/10.ts'
        ch.provider_stream_id = '10'
        duplicate_streams.recompute()
        db.session.commit()
        self.assertTrue(lc.is_list(lc.facts_for(curated.id)), 'the rig did not make a list')
        lc.start(curated.id)
        self.owed(curated.id)
        lc.run_pending(self.t.app)
        db.session.expire_all()
        self.assertEqual(LineupConversion.query.one().phase, LINEUP_CONVERSION_OFF)
        self.assertEqual(ProviderLineup.query.count(), 0)


class PrunedGameChecksTests(_Case):
    def test_a_finished_check_loses_the_stamp_of_a_game_that_is_going(self):
        ch = seed.make_channel(seed.make_account(name='a'), name='One')
        gone = seed.make_channel_test(ch, game_check_event_id=41)
        kept = seed.make_channel_test(ch, game_check_event_id=42)
        db.session.commit()
        check_line.forget_events([41])
        db.session.commit()
        db.session.expire_all()
        self.assertIsNone(db.session.get(ChannelTest, gone.id).game_check_event_id)
        self.assertEqual(db.session.get(ChannelTest, kept.id).game_check_event_id, 42)


class SchemeAliasTests(unittest.TestCase):
    def test_a_scheme_of_nested_aliases_is_read_without_writing_them_out(self):
        bomb = ['a: &a ["x","x","x","x","x","x","x","x","x"]']
        for prev, name in zip('abcdefgh', 'bcdefghi'):
            bomb.append(f'{name}: &{name} [{",".join(["*" + prev] * 9)}]')
        bomb += ['name: *i', 'author: *i']
        bomb += [f'base0{k}: "1d1f21"' for k in '0123456789ABCDEF']
        got = themes.parse_scheme('\n'.join(bomb))
        self.assertEqual((got['name'], got['author']), ('', ''))
        with self.assertRaises(themes.SchemeError):
            themes.parse_scheme('x' * (themes.SCHEME_TEXT_MAX + 1))


class FirstLaunchTests(FeedCase):
    def test_a_tune_in_that_raises_something_else_is_not_left_live_with_no_ffmpeg(self):
        login = feed.feed_login_for(feed.feed_config(feed_cfg()), USER, PASS)
        fid = feed.feed_id_of(self.alpha)
        with mock.patch.object(feed, '_launch', side_effect=RuntimeError('the database was busy')), \
                self.assertLogs('app.output_feed', level='ERROR'), self.assertRaises(RuntimeError):
            feed.start_session(fid, 'tv', login=login)
        with feed._lock:
            stranded = [s for s in feed._sessions.values() if s.live]
            ended = [s.reason for s in feed._sessions.values() if not s.live]
        self.assertEqual(stranded, [])
        self.assertEqual(ended, [feed.REASON_LAUNCH_FAILED])

    def test_move_offer_answers_for_a_play_that_ended_between_its_two_looks(self):
        play = types.SimpleNamespace(live=True, own_picture=False, combined=None,
                                     state=feed.STATE_STOPPED, fails_over=True)
        self.assertEqual(feed.move_offer(play), feed.MOVE_NO_CHANNEL)


if __name__ == '__main__':
    unittest.main()
