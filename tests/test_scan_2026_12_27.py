"""What the scan of 2026-12-27 fixed in a TV's Record press, the account delete and move_offer().
Guards dev/docs/BUGS.md 2026-12-27. The same scan's other guards sit with their subjects:
tests/test_output_feed.py (a first play left live, the clean-play credit),
tests/test_capture_readers.py (recording playback's starts) and tests/test_restart_notice.py.

  python3 -m unittest tests.test_scan_2026_12_27
"""
import threading
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

import app.output_feed as feed
from app import accounts, db, player_recordings, preview
from app.database import OutputFeedLogin, Recording, SportsEvent, SportsLeague
from app.migrations import register_obligation
from tests.support import make_test_app, seed
from tests.support.player_api import PlayerCase
from tests.support.seed import make_epg_entry, make_guide_match

V1 = '/api/player/v1'


class _TvCase(PlayerCase):
    def setUp(self):
        super().setUp()
        preview.reset_for_tests()
        self.addCleanup(preview.reset_for_tests)
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.can_record, row.max_streams = True, 1
        db.session.commit()
        self.fid = feed.feed_id_of(self.alpha)
        armed = mock.patch('app.record_plan.schedule_recording')
        armed.start()
        self.addCleanup(armed.stop)

    def listing(self, channel, title, offset=-10):
        entry = make_epg_entry(channel, title=title, offset_minutes=offset, duration_minutes=60)
        db.session.commit()
        return entry


class RecordPressTests(_TvCase):
    def test_an_option_id_too_long_for_the_database_is_a_400(self):
        self.listing(self.alpha, 'Evening News')
        for digits in ('9' * 30, '9' * 5000):
            resp = self.send('/record', {'id': 'p:' + digits, 'feed_id': self.fid})
            self.assertEqual(resp.status_code, 400, len(digits))
        self.assertEqual(Recording.query.count(), 0)

    def test_presses_sent_together_are_counted_one_after_the_other(self):
        """A login that plays one stream may have one of its own recordings at a time. Two
        presses for two programs in the same hour, the second landing after the first was
        counted and before it was made, were both let through."""
        one = self.listing(self.alpha, 'Evening News')
        two = self.listing(self.beta, 'The Late Game')
        two_fid = feed.feed_id_of(self.beta)
        app, auth, answers = self.t.app, self.auth(), []
        real = player_recordings._limit_problem

        def press_two():
            with app.app_context():
                answers.append(app.test_client().post(
                    V1 + '/record', json={'id': f'p:{two.id}', 'feed_id': two_fid}, headers=auth).status_code)
                db.session.remove()

        other = threading.Thread(target=press_two)

        def counted(login, option):
            said = real(login, option)
            if not other.ident:
                other.start()
                other.join(1.0)     # with the fix it waits its turn, and this times out
            return said

        with mock.patch.object(player_recordings, '_limit_problem', side_effect=counted):
            first = self.send('/record', {'id': f'p:{one.id}', 'feed_id': self.fid})
            other.join(10)
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(answers, [409])
        db.session.remove()
        self.assertEqual(Recording.query.count(), 1)

    def test_a_game_offered_for_a_later_program_can_be_recorded(self):
        """record-options with `program` offers the game a later listing is matched to; the
        press names the game alone, and was checked against what is on now."""
        league = SportsLeague(tsdb_id=9801, name='Pretend League', sport='Soccer', match_terms='[]')
        db.session.add(league)
        db.session.flush()
        start = datetime.utcnow().replace(microsecond=0) + timedelta(hours=3)
        game = SportsEvent(tsdb_id=8801, league_id=league.id, name='Pretend Final', start_at=start,
                           local_date=start.date())
        db.session.add(game)
        db.session.flush()
        make_guide_match(game, self.alpha, start=start)
        self.listing(self.alpha, 'Evening News')
        db.session.commit()
        not_now = 'That game is not on this channel now.'
        later = self.send('/record', {'id': f'g:{game.id}', 'feed_id': self.fid})
        self.assertEqual(later.status_code, 200, later.get_json())
        self.assertEqual(Recording.query.count(), 1)
        # A game no listing of this channel is matched to is still refused by its id.
        elsewhere = self.send('/record', {'id': f'g:{game.id}', 'feed_id': feed.feed_id_of(self.beta)})
        self.assertEqual((elsewhere.status_code, elsewhere.get_json()['error']), (409, not_now))
        self.assertEqual(self.send('/record', {'id': f'g:{game.id + 50}', 'feed_id': self.fid})
                         .get_json()['error'], not_now)


class SourceRefreshUnderADeleteTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)

    def test_a_refresh_does_not_start_on_a_source_whose_account_is_being_deleted(self):
        account = seed.make_account(name='alpha')
        db.session.commit()
        source = seed.make_epg_source(account)
        db.session.commit()
        with mock.patch.object(accounts, 'refresh_source') as ran, \
                mock.patch.object(accounts.threading, 'Thread') as thread:
            register_obligation(f'{accounts.DELETE_OBLIGATION}{account.id}')
            db.session.commit()
            started, said = accounts.start_source_refresh(self.t.app, source.id)
            self.assertEqual((started, said), (False, '"alpha url" was not refreshed. Its account is being deleted.'))
            thread.assert_not_called()
            # The interval job and a queued retry go straight to this one.
            self.assertIsNone(accounts.refresh_source_standalone(self.t.app, source.id))
            ran.assert_not_called()


class MoveOfferTests(unittest.TestCase):
    def test_it_answers_for_a_play_that_went_to_its_own_picture_between_two_looks(self):
        for state in (feed.STATE_WAITING, feed.STATE_SHOWING, feed.STATE_CARD, feed.STATE_STOPPED):
            play = types.SimpleNamespace(live=True, own_picture=False, combined=None, state=state,
                                         fails_over=True)
            self.assertEqual(feed.move_offer(play), feed.MOVE_NO_CHANNEL, state)


if __name__ == '__main__':
    unittest.main()
