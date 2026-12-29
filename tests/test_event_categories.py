"""Which categories are PPV, event or team channels: a person's answer, else the name, else the guide
(app/event_categories.py, dev/docs/DESIGN-sports-data.md 20.2, dev/changelog/2449)."""
import json
import sqlite3
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import text

from app import admission, db, event_categories, event_channels, output_arrangement
from app.database import (
    CHANNEL_HEALTH_RECOMPUTED, Channel, ChannelEvent, ChannelTest, EPGEntry, EventCategory, OutputCategory,
    SportsEvent, SportsMatch, TEST_NOT_COUNTED_OUTSIDE_GAME, TEST_STATUS_COMPLETED)
from tests.support import seed
from tests.test_event_channel_game_time import PPV, _Case

PLAIN = 'UK | Harbor Sports+'


class _Categories(_Case):
    """_Case's channels, with the network channel's category PLAIN: the name test misses it."""

    def setUp(self):
        super().setUp()
        self.plain = db.session.get(Channel, self.net.id)
        self.plain.category_name = PLAIN
        db.session.commit()

    def check_row(self, test_id):
        db.session.expire_all()
        return db.session.get(ChannelTest, test_id)

    def stored(self, name):
        db.session.expire_all()
        return EventCategory.query.filter_by(category_name=name).first()

    def in_sql(self, name):
        return bool(db.session.execute(text('SELECT is_event_category(:n)'), {'n': name}).scalar())

    def guide(self, channel, *titles):
        pc = db.session.get(Channel, channel.id).provider_channel_id
        for i, title in enumerate(titles):
            start = self.now + timedelta(hours=6 * i)
            db.session.add(EPGEntry(provider_channel_id=pc, title=title, start_time=start,
                                    stop_time=start + timedelta(hours=6)))
        db.session.commit()


class AnswerTests(_Categories):

    def test_a_persons_answer_beats_the_name_both_ways_in_python_and_sql(self):
        self.assertEqual((event_channels.is_event_category(PPV), event_channels.is_event_category(PLAIN)),
                         (True, False))
        event_categories.answer([PLAIN], True)
        event_categories.answer([PPV], False)
        for name, is_one in ((PLAIN, True), (PPV, False)):
            with self.subTest(name=name):
                self.assertIs(event_channels.is_event_category(name), is_one)
                self.assertIs(self.in_sql(name), is_one)
        # Another account's category of the same name reads the same; another name is untouched.
        self.assertFalse(event_channels.is_event_category(PLAIN + ' 2'))

    def test_a_no_beats_the_guide(self):
        self.guide(self.plain, 'Next Game: Gulls @ Bears')
        event_categories.run()
        self.assertTrue(event_channels.is_event_category(PLAIN))
        event_categories.answer([PLAIN], False)
        event_categories.run()
        self.assertFalse(event_channels.is_event_category(PLAIN))
        self.assertTrue(self.stored(PLAIN).by_guide)

    def test_saying_what_the_name_says_keeps_no_answer(self):
        event_categories.answer([PPV], False)
        self.assertIs(self.stored(PPV).answer, False)
        event_categories.answer([PPV], True)
        self.assertIsNone(self.stored(PPV).answer)
        self.assertTrue(event_channels.is_event_category(PPV))
        event_categories.run()
        self.assertIsNone(self.stored(PPV), 'a row that says only what the name does is done with')

    def test_put_back_keeps_no_answer_when_the_guide_has_dropped_it_since(self):
        self.guide(self.plain, 'Next Game: Gulls @ Bears')
        event_categories.run()
        event_categories.answer([PLAIN], False)
        EPGEntry.query.delete()
        db.session.commit()
        event_categories.run()
        event_categories.answer([PLAIN], None)
        self.assertIsNone(self.stored(PLAIN).answer)
        self.assertFalse(event_channels.is_event_category(PLAIN))

    def test_a_name_no_account_has_is_not_taken(self):
        self.assertEqual(event_categories.answer(['Nobody has this'], True), [])
        self.assertIsNone(self.stored('Nobody has this'))

    def test_a_restart_reads_the_answers_again(self):
        event_categories.answer([PLAIN], True)
        event_channels.set_answers({})
        self.assertFalse(event_channels.is_event_category(PLAIN))
        event_categories.reload()
        self.assertTrue(event_channels.is_event_category(PLAIN))

    def test_everything_that_picks_ahead_of_time_looks_again(self):
        with patch('app.game_auto_check.forget_looks') as looked, \
                patch('app.sports_match.queue_rule_checks') as rules, \
                patch('app.scheduler.queue_event_categories') as queued:
            event_categories.answer([PLAIN], True)
        looked.assert_called_once()
        rules.assert_called_once()
        queued.assert_called_once()

    def test_channelbin_tv_hides_by_the_same_answer(self):
        cat = OutputCategory(name=PLAIN, source_name=PLAIN)
        self.assertFalse(output_arrangement.tv_hides_by_itself(cat))
        event_categories.answer([PLAIN], True)
        self.assertTrue(output_arrangement.tv_hides_by_itself(cat))


class GuideTests(_Categories):

    def test_more_than_half_and_not_half(self):
        second = seed.make_channel(self.plain.account, name='Harbor 5', category_name=PLAIN)
        db.session.commit()
        from app import duplicate_streams
        duplicate_streams.recompute_and_commit()
        self.guide(self.plain, 'Tonight @ 7:00 PM EST')
        self.guide(second, 'Harbor News')
        self.assertEqual(event_categories.guide_categories(), set())
        self.guide(second, 'No event')
        self.assertEqual(event_categories.guide_categories(), {PLAIN})

    def test_a_hidden_channel_is_in_neither_count(self):
        hidden = seed.make_channel(self.plain.account, name='Harbor 5', category_name=PLAIN)
        hidden.hidden = True
        db.session.commit()
        self.guide(self.plain, 'Game Has Ended')
        self.assertEqual(event_categories.guide_categories(), {PLAIN})

    def test_what_is_and_is_not_a_marker(self):
        for title, is_one in (('Tonight @ 7:00 PM EST', True), ('  Today @ noon', True), ('NEXT GAME: Gulls', True),
                              ('No Event Today', True), ('Game Has Ended', True), ('Tonight with Harbor', False),
                              ('The Next Gamers', False), ('No Eventful Day', False), ('Live Tonight @ 7', False)):
            with self.subTest(title=title):
                EPGEntry.query.delete()
                self.guide(self.plain, title)
                self.assertEqual(event_categories.guide_categories(), {PLAIN} if is_one else set())

    def test_a_category_that_drops_back_stops_counting(self):
        early = self.observe(self.plain, at=self.now)
        self.guide(self.plain, 'Next Game: Gulls @ Bears')
        event_categories.run()
        self.assertTrue(event_channels.is_event_category(PLAIN))
        self.assertEqual(self.check_row(early.id).not_counted, TEST_NOT_COUNTED_OUTSIDE_GAME)
        EPGEntry.query.delete()
        db.session.commit()
        event_categories.run()
        self.assertFalse(event_channels.is_event_category(PLAIN))
        self.assertIsNone(self.check_row(early.id).not_counted)
        self.assertIsNone(self.stored(PLAIN))

    def test_a_category_the_name_catches_keeps_no_row(self):
        self.guide(self.a, 'Next Game: Gulls @ Bears')
        event_categories.run()
        self.assertEqual(EventCategory.query.count(), 0)


class ChecksOnRecordTests(_Categories):

    def test_an_added_category_leaves_its_early_checks_out_and_replays(self):
        early = self.observe(self.plain, at=self.now)
        late = self.observe(self.plain, status=TEST_STATUS_COMPLETED, at=self.now + timedelta(hours=4))
        self.assertEqual(self.row(self.plain).health_score_sample_count, 2)
        event_categories.answer([PLAIN], True)
        event_categories.run()
        self.assertEqual(self.check_row(early.id).not_counted, TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.assertIsNone(self.check_row(late.id).not_counted)
        self.assertEqual(self.row(self.plain).health_score_sample_count, 1)
        said = ChannelEvent.query.filter_by(channel_id=self.plain.id, event_type=CHANNEL_HEALTH_RECOMPUTED).one()
        self.assertIn(f'"{PLAIN}" now counts as PPV, event or team channels', said.detail)
        self.assertEqual(event_categories.owed(), [])

    def test_a_removed_category_counts_them_again_on_every_copy(self):
        early = self.observe(self.a, placeholder=True)
        self.assertEqual(early.not_counted, TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.assertIsNone(self.row(self.b).health_score)
        event_categories.answer([PPV], False)
        event_categories.run()
        self.assertIsNone(self.check_row(early.id).not_counted)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        # The offline clip is a fact about the stream, so the other account's copy reads it too.
        self.assertIsNotNone(self.row(self.b).health_score)

    def test_putting_one_back_restores_the_mark_of_a_game_since_pruned(self):
        early = self.observe(self.a, placeholder=True)
        event_categories.answer([PPV], False)
        event_categories.run()
        SportsMatch.query.delete()
        SportsEvent.query.delete()
        db.session.commit()
        event_categories.answer([PPV], True)
        event_categories.run()
        self.assertEqual(self.check_row(early.id).not_counted, TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.assertIsNone(self.row(self.a).health_score)

    def test_a_stop_between_the_marks_and_the_scores_is_finished_by_the_next_run(self):
        self.observe(self.a, placeholder=True)
        event_categories.answer([PPV], False)
        with patch.object(event_channels, 'replay_channels', side_effect=RuntimeError('stopped')):
            with self.assertRaises(RuntimeError):
                event_categories.run()
        self.assertEqual(admission.active_kinds(), set())
        self.assertIsNone(self.row(self.a).health_score)
        self.assertEqual([o[:2] for o in event_categories.owed()], [(PPV, False)])
        with patch('app.scheduler.queue_event_categories') as queued, \
                self.assertLogs('app.event_categories', 'WARNING') as logs:
            event_categories.queue_at_startup(self.t.app)
        queued.assert_called_once()
        self.assertIn(PPV, logs.output[0])
        event_categories.run()
        self.assertIsNotNone(self.row(self.a).health_score)
        self.assertEqual(event_categories.owed(), [])

    def test_an_answer_given_while_the_checks_are_marked_is_still_owed(self):
        self.observe(self.a, placeholder=True)
        event_categories.answer([PPV], False)
        real = event_channels.replay_channels

        def answered_meanwhile(*args):
            event_categories.answer([PPV], True)
            return real(*args)
        with patch.object(event_channels, 'replay_channels', side_effect=answered_meanwhile):
            event_categories.run()
        self.assertEqual([o[:2] for o in event_categories.owed()], [(PPV, True)])
        event_categories.run()
        self.assertEqual(event_categories.owed(), [])
        self.assertIsNone(self.row(self.a).health_score)

    def test_an_answer_given_and_taken_back_still_owes_the_checks_made_between(self):
        for name, channel, first, back in ((PLAIN, self.plain, True, False), (PPV, self.a, False, None)):
            with self.subTest(name=name):
                event_categories.answer([name], first)
                between = self.observe(channel, placeholder=True)
                marked = self.check_row(between.id).not_counted
                event_categories.answer([name], back)
                self.assertEqual([o[0] for o in event_categories.owed()], [name])
                event_categories.run()
                self.assertNotEqual(self.check_row(between.id).not_counted, marked)
                self.assertIsNone(self.stored(name))

    def test_two_changes_while_the_checks_are_marked_are_still_owed(self):
        self.observe(self.a, placeholder=True)
        event_categories.answer([PPV], False)
        real = event_channels.replay_channels

        def answered_twice(*args):
            event_categories.answer([PPV], None)
            event_categories.answer([PPV], False)
            return real(*args)
        with patch.object(event_channels, 'replay_channels', side_effect=answered_twice):
            event_categories.run()
        self.assertEqual([o[:2] for o in event_categories.owed()], [(PPV, False)])

    def test_every_write_reads_its_rows_under_the_write_lock(self):
        # Without it an answer committed between the read and the delete goes with the row.
        event_categories.answer([PPV], False)
        event_categories.answer([PPV], None)
        event_categories.settle({})
        path = db.engine.url.database
        real = event_categories.take_write_lock
        refused = []

        def then_someone_answers():
            real()
            other = sqlite3.connect(path, timeout=0)
            try:
                other.execute('UPDATE event_categories SET answer = 0')
                other.commit()
            except sqlite3.OperationalError as exc:
                refused.append(str(exc))
            finally:
                other.close()
        for write in (event_categories._clear_done, event_categories._store_guide,
                      lambda: event_categories.answer([PPV], False), lambda: event_categories._settled(PPV, 0)):
            refused.clear()
            with patch.object(event_categories, 'take_write_lock', side_effect=then_someone_answers):
                write()
            self.assertEqual(refused, ['database is locked'])

    def test_a_refused_run_asks_again(self):
        ticket = admission.try_start(admission.KIND_SYNC, 'a sync')
        self.addCleanup(admission.release, ticket)
        event_categories.answer([PPV], False)
        with patch('app.scheduler.queue_event_categories') as queued:
            self.assertIn('Tries again', event_categories.run())
        queued.assert_called_once()
        self.assertEqual([o[:2] for o in event_categories.owed()], [(PPV, False)])


class RouteTests(_Categories):

    def put(self, body):
        return self.t.client.put('/api/sports/event-categories', json=body)

    def by_name(self, response):
        return {c['name']: c for c in response.get_json()['categories']}

    def test_the_list_says_what_each_counts_by(self):
        seed.make_channel(self.plain.account, name='Quiet', category_name='LIVE | Quay Hub')
        db.session.commit()
        from app import duplicate_streams
        duplicate_streams.recompute_and_commit()
        self.guide(Channel.query.filter_by(name='Quiet').one(), 'No event')
        event_categories.run()
        r = self.put({'names': [PLAIN], 'counts': True})
        self.assertEqual(r.status_code, 200)
        got = self.by_name(r)
        self.assertEqual({n: (c['counts'], c['why'], c['removed']) for n, c in got.items()},
                         {PPV: (True, 'name', False), PLAIN: (True, 'person', False),
                          'LIVE | Quay Hub': (True, 'guide', False)})
        self.assertEqual((got[PPV]['channels'], len(got[PPV]['accounts'])), (2, 2))
        self.assertEqual(self.by_name(self.t.client.get('/api/sports/event-categories')), got)

    def test_a_removed_one_stays_listed_when_no_account_has_it_any_more(self):
        self.put({'names': [PPV], 'counts': False})
        Channel.query.filter_by(category_name=PPV).update({'category_name': 'Other'})
        db.session.commit()
        got = self.by_name(self.t.client.get('/api/sports/event-categories'))[PPV]
        self.assertEqual((got['counts'], got['removed'], got['channels'], got['why']), (False, True, 0, None))
        # Put back still reaches it.
        self.assertEqual(self.put({'names': [PPV], 'counts': True}).status_code, 200)

    def test_what_it_refuses(self):
        for body in ({}, [], {'names': PPV, 'counts': True}, {'names': [], 'counts': True}, {'names': [1], 'counts': True},
                     {'names': [PPV]}, {'names': [PPV], 'counts': 1}):
            with self.subTest(body=json.dumps(body)):
                self.assertEqual(self.put(body).status_code, 400)
        self.assertEqual(self.put({'names': ['Nobody has this'], 'counts': True}).status_code, 404)
        self.assertEqual(EventCategory.query.count(), 0)


if __name__ == '__main__':
    unittest.main()
