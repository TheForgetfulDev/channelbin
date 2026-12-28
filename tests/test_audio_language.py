"""The language a person wants (`channel_choice.language`, dev/changelog/2424): a channel measured in
another one goes after the working channels and before the failing ones and those set to be tried
last, wherever a channel is picked, and is never left out.

A game's channels had no idea of language: a healthy one with the wrong commentary was tried before a
lower-scored one in the right one. Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_audio_language
"""
import json
import unittest
from types import SimpleNamespace

from app import audio_language, auto_rules, channel_groups as groups, db, game_check, recorder, seat_moves
from app.config import load_config
from app.database import ChannelTest, Recording
from app.game_quality import Choice, judge
from tests.support.app import make_test_app
from tests.support.seed import make_channel_test, make_group
from tests.test_tried_last_order import BIG, SMALL, _Case

ENGLISH = {'channel_choice': {'language': 'eng'}}


class TagTests(unittest.TestCase):
    def test_a_language_is_one_whatever_its_spelling(self):
        for tag, code in (('eng', 'eng'), ('en', 'eng'), ('EN-us', 'eng'), ('en"', 'eng'), ('fre', 'fra'),
                          ('fra', 'fra'), ('ger', 'deu'), ('nob', 'nor')):
            self.assertEqual(audio_language.canonical(tag), code, tag)

    def test_what_names_no_language_is_never_held_against_a_channel(self):
        for tag in (None, '', 'und', 'mis', 'qaa', '12'):
            self.assertFalse(audio_language.in_another(SimpleNamespace(audio_language=tag, extra_tracks=None), 'eng'), tag)
        self.assertFalse(audio_language.in_another(None, 'eng'))

    def test_a_second_track_in_the_wanted_language_counts(self):
        def test(*langs):
            return SimpleNamespace(audio_language='spa', extra_tracks=json.dumps(
                [{'type': 'audio', 'language': x} for x in langs] + [{'type': 'subtitle', 'language': 'eng'}]))
        self.assertFalse(audio_language.in_another(test('fra', 'en'), 'eng'))
        self.assertTrue(audio_language.in_another(test('fra'), 'eng'))

    def test_every_choice_has_one_code_and_no_spelling_means_two(self):
        spelled = [s for code, _n, also in audio_language._LANGUAGES for s in (code, *also)]
        self.assertEqual(len(spelled), len(set(spelled)))

    def test_a_value_that_is_no_choice_is_no_preference(self):
        for value in (None, 'any', 'klingon', 7):
            self.assertEqual(audio_language.wanted({'channel_choice': {'language': value}}), '', value)


class _LanguageCase(_Case):
    def setUp(self):
        super().setUp()
        self.want('eng')

    def want(self, language):
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'},
                               'channel_choice': {'language': language}})

    def say(self, channel, tag):
        ChannelTest.query.filter_by(channel_id=channel.id).update({'audio_language': tag})
        db.session.commit()
        return channel


class GameTests(_LanguageCase):
    def setUp(self):
        super().setUp()
        self.spanish = self.say(self.ch('A', 100), 'spa')
        self.good = self.say(self.ch('B', 60), 'en')
        self.unknown = self.ch('C', 50)
        self.failing = self.ch('D', 40, passed=False)
        self.marked = self.ch('E', 90, last=True)
        self.order = [self.good.id, self.unknown.id, self.spanish.id, self.failing.id, self.marked.id]

    def test_record_and_a_rule_put_it_after_the_working_ones(self):
        self.assertEqual(self.ids(self.found().sources), self.order)
        self.assertEqual(self.found().pick.showing.channel_id, self.good.id)
        rid = auto_rules.create_rule(auto_rules.read_rule_values(
            {'name': 'Racing', 'search': 'grain=airings&q=PFL', 'sports_league_id': self.league.id}))
        auto_rules.evaluate_now(rid)
        db.session.expire_all()
        self.assertEqual([r.channel_id for r in Recording.query.filter_by(rule_id=rid)], [self.good.id])

    def test_a_play_takes_them_in_the_same_order(self):
        for n, cid in enumerate(self.order):
            self.assertEqual(self.play(self.order[:n])[0], cid)

    def test_a_recording_that_fails_over_takes_them_in_the_same_order(self):
        rid = self.recording(self.good)
        got = []
        for _ in range(4):
            moved, rec = self.fail_over(rid)
            self.assertTrue(moved)
            got.append(rec.channel_id)
            recorder._active[rid].failed_member_ids.add(rec.channel_id)
        self.assertEqual(got, self.order[1:])

    def test_a_recording_leaving_a_full_account_takes_them_in_the_same_order(self):
        rec = db.session.get(Recording, self.recording(self.good))
        self.assertEqual([c.id for c, _t in seat_moves.start_candidates(rec, self.good.account_id, load_config())],
                         self.order[1:])

    def test_with_no_language_chosen_nothing_moves(self):
        self.want('any')
        self.assertEqual(self.ids(self.found().sources)[0], self.spanish.id)
        self.assertEqual(self.play()[0], self.spanish.id)

    def test_it_is_used_when_nothing_else_is_left(self):
        self.assertEqual(self.play([c for c in self.order if c != self.spanish.id])[0], self.spanish.id)


class FormatTests(_LanguageCase):
    def test_it_does_not_decide_the_format_a_game_is_taken_at(self):
        spanish, good = self.say(self.ch('A', 100, res=BIG), 'spa'), self.say(self.ch('B', 60, res=SMALL), 'eng')
        latest = {t.channel_id: t for t in ChannelTest.query.all()}
        verdict = judge(Choice('output', 'highest_resolution'), [spanish, good], latest)
        self.assertFalse(verdict.passes(good.id))
        self.assertEqual(self.play()[0], good.id)


class MergedChannelTests(_LanguageCase):
    def test_it_goes_after_the_working_ones_and_before_the_failing_ones(self):
        spanish, good = self.say(self.ch('A', 100), 'spa'), self.say(self.ch('B', 60), 'eng')
        failing = self.ch('C', 40)
        failing.consecutive_test_failures = 9
        db.session.commit()
        latest = {t.channel_id: t for t in ChannelTest.query.all()}
        self.assertEqual([c.id for c in groups.rank_members([spanish, failing, good], latest)],
                         [good.id, spanish.id, failing.id])

    def test_a_game_goes_to_its_other_channels_first(self):
        good, spanish = self.say(self.ch('A', 60), 'eng'), self.say(self.ch('B', 100), 'spa')
        single = self.say(self.ch('C', 50), 'eng')
        group = make_group('Racing HD', members=[good, spanish])
        db.session.commit()
        self.assertEqual(self.play()[0], good.id)
        self.assertEqual(self.play([good.id])[0], single.id)
        self.assertEqual(self.play([good.id, single.id])[0], spanish.id)
        rid = self.recording(good, group)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, single.id))
        recorder._active[rid].failed_member_ids.add(single.id)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, spanish.id))


    def test_a_recording_takes_it_before_a_game_channel_that_failed_its_check_as_a_play_does(self):
        good, spanish = self.say(self.ch('A', 60), 'eng'), self.say(self.ch('B', 100), 'spa')
        self.ch('C', 50, passed=False)
        group = make_group('Racing HD', members=[good, spanish])
        db.session.commit()
        self.assertEqual(self.play([good.id])[0], spanish.id)
        moved, rec = self.fail_over(self.recording(good, group))
        self.assertEqual((moved, rec.channel_id), (True, spanish.id))


class CheckedNowTests(_LanguageCase):
    def test_what_the_pass_itself_measured_counts(self):
        own, new, good = (self.channel(n, 50) for n in 'ABC')
        spanish = make_channel_test(new, all_null=False, status='COMPLETED', audio_language='spa')
        db.session.commit()
        self.assertEqual(spanish.audio_language, 'spa')

        def turn(ch, outcome, rank):
            return game_check.Turn(game_check.Candidate(ch.id, ch.name, ch.account_id, ''), outcome, rank=rank)
        got = game_check.move_target(game_check.Pass([
            turn(own, game_check.OUTCOME_FAILED, 0), turn(new, game_check.OUTCOME_PASSED, 1),
            turn(good, game_check.OUTCOME_PASSED, 2)]), own.id)
        self.assertEqual(got.candidate.channel_id, good.id)


class CheckTests(unittest.TestCase):
    def test_the_check_before_a_game_leaves_it_after_the_rest(self):
        def turn(cid, outcome, language=False):
            return game_check.Turn(game_check.Candidate(cid, f'C{cid}', cid, '', language=language), outcome, rank=cid)
        failed, other = turn(1, game_check.OUTCOME_FAILED), turn(2, game_check.OUTCOME_PASSED, True)
        good = turn(3, game_check.OUTCOME_PASSED)
        self.assertEqual(game_check.move_target(game_check.Pass([failed, other, good]), 1), good)
        self.assertEqual(game_check.move_target(game_check.Pass([failed, other]), 1), other)


class SettingTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({})

    def test_the_settings_page_offers_the_languages_and_refuses_one_it_does_not_know(self):
        html = self.t.client.get('/settings').get_data(as_text=True)
        self.assertIn('data-path="channel_choice.language"', html)
        self.assertIn('>English</option>', html)
        self.assertNotIn('\\&#39;', html)
        ok = self.t.client.post('/api/settings/field', json={'path': 'channel_choice.language', 'value': 'eng'})
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True))
        self.assertEqual(audio_language.wanted(load_config()), 'eng')
        bad = self.t.client.post('/api/settings/field', json={'path': 'channel_choice.language', 'value': 'klingon'})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(audio_language.wanted(load_config()), 'eng')


if __name__ == '__main__':
    unittest.main()
