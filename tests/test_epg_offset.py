"""A person moves one source's listings for one channel earlier or later
(EpgChannelOffset, dev/changelog/2289).

  - SetTests: the listings held move at once, both tables, one source, one channel; clearing
    puts them back; an event says so; a recording keeps its times.
  - ImportTests: a refresh writes at the offset, neither losing nor doubling a listing at the
    edges of the import window, and a channel sharing the id is not moved.
  - CopyAndMergeTests: a copy from another channel, a merge, a deleted source and a channel
    that goes.
  - FillTests: a source at the wrong hours continues the guide once it is put right.
  - RouteTests: the API, the suggestion and the page.

No network: runs import_source against a throwaway temp SQLite DB.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.accounts import import_source  # noqa: E402
from app.database import (Channel, ChannelEvent, EPGEntry, EpgChannelOffset,  # noqa: E402
                          EpgChannelStretch, EpgSource, Recording,
                          CHANNEL_EPG_OFFSET_CHANGED, EPG_STRETCH_FILLS, EPG_STRETCH_OFFSET)
from app.epg_sources import (_fold_merged, forget_provider_channels,  # noqa: E402
                             delete_url_source, set_channel_key, set_channel_offset,
                             suggest_offset)
from app.search_index import (SEARCH_INDEX_PROGRAMS, rebuild_search_indexes,  # noqa: E402
                              search_index_readiness)
from tests.support import seed  # noqa: E402
from tests.support.guide import pc  # noqa: E402
from tests.test_epg_sources import CFG, _Fixture  # noqa: E402

SHOWS = [f'Show {chr(65 + i)}' for i in range(12)]


class _Case(_Fixture):

    def setUp(self):
        super().setUp()
        self.t.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.t.app.test_client()
        self.base = datetime.utcnow().replace(second=0, microsecond=0)
        self.ch = self._channel('One', 'one.test')
        self.twin = self._channel('Twin', 'one.test')

    def _feed(self, xml_id, titles, start=0, minutes=60):
        """Back to back listings, the first starting `start` minutes from self.base."""
        out = []
        for i, title in enumerate(titles):
            a = self.base + timedelta(minutes=start + i * minutes)
            out.append(f'<programme start="{a:%Y%m%d%H%M%S} +0000" '
                       f'stop="{a + timedelta(minutes=minutes):%Y%m%d%H%M%S} +0000" '
                       f'channel="{xml_id}"><title>{title}</title></programme>')
        return ''.join(out)

    def _import(self, source, *feeds):
        out = import_source(db.session.get(EpgSource, source.id),
                            ('<?xml version="1.0" encoding="UTF-8"?><tv>' + ''.join(feeds)
                             + '</tv>').encode(), epg_days=3, cfg=CFG)
        db.session.expire_all()
        self.assertIsNone(out[1])
        return out[0]

    def _offset(self, ch, source, minutes):
        out = set_channel_offset(db.session.get(Channel, ch.id),
                                 db.session.get(EpgSource, source.id), minutes,
                                 case_sensitive=False)
        db.session.commit()
        db.session.expire_all()
        return out

    def _at(self, ch, source=None, model=EPGEntry):
        """[(minutes from self.base, title)] the channel holds of `source`."""
        q = model.query.filter_by(provider_channel_id=pc(ch))
        if source is not None:
            q = q.filter_by(source_id=source.id)
        return sorted((int((e.start_time - self.base).total_seconds() // 60), e.title) for e in q)

    def _want(self, by=0, titles=SHOWS):
        return [(60 * i + by, t) for i, t in enumerate(titles)]


class SetTests(_Case):

    def test_the_listings_held_move_at_once_for_this_channel_only(self):
        self._import(self.src, self._feed('one.test', SHOWS))
        ids = {e.id for e in EPGEntry.query.filter_by(provider_channel_id=pc(self.ch))}
        text = self._offset(self.ch, self.src, -90)
        self.assertEqual(self._at(self.ch), self._want(-90))
        self.assertEqual(self._at(self.twin), self._want())
        self.assertEqual({e.id for e in EPGEntry.query.filter_by(provider_channel_id=pc(self.ch))},
                         ids, 'a moved listing is the same listing')
        self.assertIn('1 hour 30 minutes earlier', text)
        ev = ChannelEvent.query.filter_by(channel_id=self.ch.id,
                                          event_type=CHANNEL_EPG_OFFSET_CHANGED).one()
        self.assertEqual(ev.detail, text)

    def test_a_moved_listing_reads_back_as_a_whole_time(self):
        self._import(self.src, self._feed('one.test', SHOWS))
        self._offset(self.ch, self.src, 60)
        first = EPGEntry.query.filter_by(provider_channel_id=pc(self.ch)).order_by(
            EPGEntry.start_time).first()
        self.assertEqual((first.start_time, first.stop_time),
                         (self.base + timedelta(hours=1), self.base + timedelta(hours=2)))
        # Stored as every other listing is, or a text comparison would sort it wrong.
        lengths = {n for (n,) in db.session.query(db.func.length(EPGEntry.start_time)).distinct()}
        self.assertEqual(len(lengths), 1, lengths)

    def test_changing_and_clearing_go_from_the_source_s_own_times(self):
        self._import(self.src, self._feed('one.test', SHOWS))
        self._offset(self.ch, self.src, 60)
        self._offset(self.ch, self.src, 180)
        self.assertEqual(self._at(self.ch), self._want(180))
        self.assertIsNone(self._offset(self.ch, self.src, 180), 'nothing changed')
        self._offset(self.ch, self.src, 0)
        self.assertEqual(self._at(self.ch), self._want())
        self.assertEqual(EpgChannelOffset.query.count(), 0)

    def test_a_recording_already_scheduled_keeps_its_times(self):
        self._import(self.src, self._feed('one.test', SHOWS))
        rec = seed.make_recording(channel_id=self.ch.id, start_time=self.base + timedelta(hours=3),
                                  stop_time=self.base + timedelta(hours=4))
        db.session.commit()
        rec_id, before = rec.id, rec.start_time
        self._offset(self.ch, self.src, 60)
        self.assertEqual(db.session.get(Recording, rec_id).start_time, before)


    def test_a_program_that_is_ahead_again_makes_the_search_index_out_of_date(self):
        """The index holds only what has not ended, and the highest id is how it is told."""
        self._import(self.src, self._feed('one.test', SHOWS, start=-300))
        ended = EPGEntry.query.filter_by(provider_channel_id=pc(self.ch)).filter(
            EPGEntry.stop_time < datetime.utcnow()).count()
        rebuild_search_indexes('test')
        self.assertTrue(search_index_readiness(SEARCH_INDEX_PROGRAMS)[0])
        self.assertGreater(ended, 0)
        rows = EPGEntry.query.count()
        self._offset(self.ch, self.src, 180)
        self.assertFalse(search_index_readiness(SEARCH_INDEX_PROGRAMS)[0])
        self.assertEqual(EPGEntry.query.count(), rows)


class ImportTests(_Case):

    def test_a_refresh_writes_at_the_offset_and_only_there(self):
        self._offset(self.ch, self.src, 60)
        self._import(self.src, self._feed('one.test', SHOWS))
        self.assertEqual(self._at(self.ch), self._want(60))
        self.assertEqual(self._at(self.twin), self._want())

    def test_refreshing_twice_doubles_nothing_and_loses_nothing(self):
        """The file still lists what ended up to four hours ago, so moving three hours either
        way carries programs across the start of the import window (an hour ago)."""
        feed = self._feed('one.test', SHOWS, start=-240)
        for minutes in (180, -180, 45):
            with self.subTest(minutes=minutes):
                self._offset(self.ch, self.src, minutes)
                self._import(self.src, feed)
                once = self._at(self.ch)
                inside = [(o, t) for o, t in ((60 * i - 240 + minutes, t)
                                              for i, t in enumerate(SHOWS)) if o + 60 > -60]
                self.assertEqual([x for x in once if x[0] + 60 > -60], inside)
                self._import(self.src, feed)
                self.assertEqual(self._at(self.ch), once)

    def test_the_far_end_of_the_window_is_read_by_the_moved_times(self):
        feed = self._feed('one.test', ['Far'], start=3 * 24 * 60 + 120)
        self._offset(self.ch, self.src, -180)
        self._import(self.src, self._feed('one.test', SHOWS), feed)
        self.assertIn((3 * 24 * 60 - 60, 'Far'), self._at(self.ch))
        self.assertNotIn('Far', [t for _o, t in self._at(self.twin)])


class CopyAndMergeTests(_Case):

    def test_a_key_change_copies_a_donor_s_listings_at_this_channel_s_offset(self):
        donor = self._channel('Donor', 'two.test')
        self._import(self.src, self._feed('one.test', SHOWS),
                     self._feed('two.test', ['Two ' + t for t in SHOWS]))
        self._offset(donor, self.src, 30)
        self._offset(self.ch, self.src, 120)
        set_channel_key(db.session.get(Channel, self.ch.id),
                        db.session.get(EpgSource, self.src.id), 'two.test', case_sensitive=False)
        db.session.commit()
        self.assertEqual(self._at(self.ch), self._want(120, ['Two ' + t for t in SHOWS]))

    def test_a_merge_keeps_the_answer_and_the_listings_together(self):
        self._import(self.src, self._feed('one.test', SHOWS))
        self._offset(self.ch, self.src, 60)
        old, new = pc(self.ch), pc(self.twin)
        _fold_merged(old, new)
        db.session.commit()
        self.assertEqual([(o.provider_channel_id, o.minutes) for o in EpgChannelOffset.query],
                         [(new, 60)])
        self.assertEqual(self._at(self.twin), self._want(60))

    def test_a_merge_into_a_channel_with_its_own_offset_keeps_that_one(self):
        self._import(self.src, self._feed('one.test', SHOWS))
        self._offset(self.ch, self.src, 60)
        self._offset(self.twin, self.src, -30)
        _fold_merged(pc(self.ch), pc(self.twin))
        db.session.commit()
        self.assertEqual([o.minutes for o in EpgChannelOffset.query], [-30])
        self.assertEqual(self._at(self.twin), self._want(-30))

    def test_the_answer_goes_with_its_channel_or_its_source(self):
        ext = self._second_source()
        self._offset(self.ch, self.src, 60)
        self._offset(self.twin, ext, 60)
        forget_provider_channels([pc(self.ch)], keep_answers=True)
        db.session.commit()
        self.assertEqual(EpgChannelOffset.query.count(), 2, 'a hidden channel keeps its answers')
        forget_provider_channels([pc(self.ch)])
        db.session.commit()
        self.assertEqual([o.source_id for o in EpgChannelOffset.query], [ext.id])
        delete_url_source(ext.id, False)
        self.assertEqual(EpgChannelOffset.query.count(), 0)


class FillTests(_Case):

    def test_a_source_put_right_continues_the_guide(self):
        ext = self._second_source()
        self._import(self.src, self._feed('one.test', SHOWS[:8]))
        self._import(ext, self._feed('one.test', SHOWS, start=60))     # an hour late

        def outcome():
            return EpgChannelStretch.query.filter_by(
                provider_channel_id=pc(self.ch), source_id=ext.id).one().outcome

        self.assertEqual(outcome(), EPG_STRETCH_OFFSET)
        self.assertEqual(self._at(self.ch), self._want(titles=SHOWS[:8]))
        self._offset(self.ch, ext, -60)
        self.assertEqual(outcome(), EPG_STRETCH_FILLS)
        self.assertEqual(self._at(self.ch), self._want())
        self._offset(self.ch, ext, 0)
        self.assertEqual(outcome(), EPG_STRETCH_OFFSET)
        self.assertEqual(self._at(self.ch), self._want(titles=SHOWS[:8]))


class RouteTests(_Case):

    def _post(self, **body):
        r = self.client.post(f'/api/channels/{self.ch.id}/epg-offset', json=body)
        db.session.expire_all()
        return r

    def test_set_change_nothing_and_clear(self):
        self._import(self.src, self._feed('one.test', SHOWS))
        r = self._post(source_id=self.src.id, minutes=-180)
        self.assertEqual((r.status_code, r.get_json()['changed']), (200, True))
        self.assertIn('3 hours earlier', r.get_json()['message'])
        self.assertEqual(self._at(self.ch), self._want(-180))
        self.assertFalse(self._post(source_id=self.src.id, minutes=-180).get_json()['changed'])
        self.assertTrue(self._post(source_id=self.src.id, minutes=0).get_json()['changed'])

    def test_what_it_refuses(self):
        other = seed.make_account(name='Elsewhere')
        foreign = seed.make_epg_source(other)
        db.session.commit()
        for body in ({'source_id': self.src.id, 'minutes': 'x'},
                     {'source_id': self.src.id, 'minutes': True},
                     {'source_id': self.src.id, 'minutes': 24 * 60 + 1},
                     {'source_id': foreign.id, 'minutes': 60}):
            self.assertEqual(self._post(**body).status_code, 400, body)
        db.session.get(EpgSource, self.src.id).refresh_started_at = datetime.utcnow()
        db.session.commit()
        self.assertEqual(self._post(source_id=self.src.id, minutes=60).status_code, 409)
        self.assertEqual(EpgChannelOffset.query.count(), 0)

    def test_the_suggestion_lines_the_two_up_from_either_side(self):
        ext = self._second_source()
        self._import(self.src, self._feed('one.test', SHOWS))
        self._import(ext, self._feed('one.test', SHOWS, start=180))
        ch = db.session.get(Channel, self.ch.id)
        self.assertEqual(suggest_offset(ch, ext.id),
                         {'minutes': -180, 'gap': 180, 'against': self.src.name})
        self.assertEqual(suggest_offset(ch, self.src.id),
                         {'minutes': 180, 'gap': -180, 'against': ext.name})
        r = self.client.get(f'/api/channels/{self.ch.id}/epg-offset?source_id={ext.id}').get_json()
        self.assertEqual(r['suggestion']['words'], '3 hours earlier')
        self.assertEqual(EpgChannelOffset.query.count(), 0, 'pointed out, never set')
        self._offset(self.ch, ext, -180)
        self.assertIsNone(suggest_offset(db.session.get(Channel, self.ch.id), ext.id))

    def test_the_pages_say_so(self):
        ext = self._second_source()
        self._import(self.src, self._feed('one.test', SHOWS))
        self._import(ext, self._feed('one.test', SHOWS, start=180))
        html = self.client.get(f'/channels/{self.ch.id}/guide-compare').get_data(as_text=True)
        self.assertIn('about 3 hours later', html)
        self.assertIn('set a time offset on it', html)
        self._offset(self.ch, ext, -180)
        html = self.client.get(f'/channels/{self.ch.id}?tab=guide').get_data(as_text=True)
        self.assertIn('Times moved 3 hours earlier, by you.', html)
        self.assertIn('data-act="epg-offset-clear"', html)


if __name__ == '__main__':
    unittest.main()
