"""A recording and a play of one game pick their channel the same way: the league's recording
quality is applied where a recording's channel is chosen, as the play applies its own
(dev/docs/BUGS.md 2026-12-22 @ 12:05:48 PM, dev/changelog/2186).

On prod a CBS game's check page starred two channels: a recording would start on a 720p30 station
first in the guide's order, and the sports channel would play a 1080p60 one, under one setting
(Highest resolution) on both sides, because the play judged the quality at its pick and the
recording only at the check before the game.

Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_game_record_quality
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.game_rig import GameCase  # noqa: E402
from tests.support.seed import make_channel_test  # noqa: E402

from app import auto_rules, db, recorder  # noqa: E402


class RecordQualityTests(GameCase):
    """One listing of the game on three channels: the healthiest measured 720p, the next two
    1080p."""

    def setUp(self):
        super().setUp()
        self.small = self.channel('CBS 4', 100)
        self.big = self.channel('CBS 8', 90)
        self.big2 = self.channel('CBS 12', 80)
        for ch, res in ((self.small, '1280x720'), (self.big, '1920x1080'), (self.big2, '1920x1080')):
            make_channel_test(ch, all_null=False, status='COMPLETED', resolution=res, fps=59.94,
                              bitrate_kbps=4000)
            self.lists(ch, self.lead_start, hours=3.5)
        db.session.commit()

    def quality(self, **answers):
        from datetime import timedelta
        from app import sports_feed
        self.t.sandbox_config({'sports_data': {'game_times': answers},
                               'integrations': {'output_feed': {'enabled': True, 'username': 'u',
                                                                'password': 'p', 'mode': 'redirect'}}})
        self.assertTrue(sports_feed.set_league_channels(self.league.id, True, timedelta(days=1)))
        db.session.commit()

    def found(self):
        db.session.expire_all()
        return auto_rules.game_sources(self.event.id, self.now)

    def test_record_starts_on_a_channel_the_recording_quality_keeps(self):
        self.quality(record_quality='highest_resolution')
        found = self.found()
        self.assertEqual(found.pick.showing.channel_id, self.big.id)
        self.assertIn("not measured in another format than 1920x1080 @ 60, the league's recording quality", found.why.channel_text)
        self.assertIn('1 other channel measured another format and goes after it', found.why.channel_text)

    def test_the_game_s_list_puts_the_channels_the_quality_passes_over_last(self):
        self.quality(record_quality='highest_resolution')
        listed = recorder.event_failover_channels(self.event, now=self.now)
        self.assertEqual([c.id for c in listed.channels], [self.big.id, self.big2.id, self.small.id])

    def test_with_no_preference_the_order_is_health(self):
        found = self.found()
        self.assertEqual(found.pick.showing.channel_id, self.small.id)

    def test_one_setting_on_both_sides_stars_one_channel(self):
        self.quality(record_quality='highest_resolution', output_quality='highest_resolution')
        body = self.t.client.get(f'/api/sports/events/{self.event.id}/channel-now').get_json()
        self.assertEqual(body['record']['channel']['id'], self.big.id)
        self.assertEqual(body['play']['channel']['id'], self.big.id)
        self.assertTrue(body['same'])
        self.assertEqual(body['play']['differs'], '')

    def test_two_settings_pick_apart_and_the_play_s_row_says_why(self):
        self.quality(record_quality='highest_resolution')
        body = self.t.client.get(f'/api/sports/events/{self.event.id}/channel-now').get_json()
        self.assertEqual(body['record']['channel']['id'], self.big.id)
        self.assertEqual(body['play']['channel']['id'], self.small.id,
                         'the IPTV output quality (no preference) takes the healthiest')
        self.assertIn("IPTV output quality (Healthiest channel) is not its recording quality (Highest resolution)", body['play']['differs'])

    def test_a_rule_naming_the_league_records_where_record_would(self):
        from app.database import Recording
        self.quality(record_quality='highest_resolution')
        rid = auto_rules.create_rule(auto_rules.read_rule_values(
            {'name': 'Racing', 'search': 'grain=airings&q=PFL', 'sports_league_id': self.league.id}))
        auto_rules.evaluate_now(rid)
        db.session.expire_all()
        [rec] = Recording.query.filter_by(rule_id=rid).all()
        self.assertEqual(rec.channel_id, self.big.id)


class PassedOverLeadTests(GameCase):
    """The picked listing's channels all measured another format, while another listing of the game
    carries the league's: the picked listing keeps its health order, and its words do not count the
    lead out of its own tie (dev/docs/BUGS.md 2026-12-22 @ 12:05:48 PM)."""

    def setUp(self):
        from datetime import timedelta
        super().setUp()
        self.a1 = self.channel('KAAA', 50)
        self.a2 = self.channel('KBBB', 50)
        self.b = self.channel('KCCC', 50)
        for ch, res, start in ((self.a1, '1280x720', self.lead_start), (self.a2, '1280x720', self.lead_start),
                               (self.b, '1920x1080', self.lead_start + timedelta(minutes=5))):
            make_channel_test(ch, all_null=False, status='COMPLETED', resolution=res, fps=59.94,
                              bitrate_kbps=4000)
            self.lists(ch, start, hours=3.5)
        db.session.commit()
        self.t.sandbox_config({'sports_data': {'game_times': {'record_quality': 'highest_resolution'}}})

    def test_a_lead_the_quality_passed_over_still_counts_its_tie(self):
        db.session.expire_all()
        found = auto_rules.game_sources(self.event.id, self.now)
        self.assertIn(found.pick.showing.channel_id, (self.a1.id, self.a2.id),
                      'the listing on more channels is picked')
        self.assertNotIn(' 0 share', found.why.channel_text)
        self.assertIn('2 share the best health score (50)', found.why.channel_text)
        self.assertNotIn('measured another format and', found.why.channel_text)

if __name__ == '__main__':
    unittest.main()
