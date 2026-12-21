"""A guide is its provider channel's, and every reader outside the resolver reads it that way
(dev/changelog/2039): the TV Guide grid, a group's listings pin, the IPTV output's xmltv.php
and a recording made from a listing. Two accounts' rows of one stream share one set of
listings, and none of these readers may ask for a listing by one account's row.

DB-backed against a make_test_app() temp DB. The sports matcher's half of the same change is
in tests/test_sports_match.py::OneGuidePerStreamTests, on that module's own fixture.

  python3 -m unittest tests.test_guide_readers_provider_channels
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db, output_feed  # noqa: E402
from app.channel_groups import (  # noqa: E402
    clear_guide_listings_pins_on, guide_listings_member, guide_listings_pin_is_stale,
    set_guide_listings_member)
from app.database import (  # noqa: E402
    Channel, ChannelGroup, ChannelGroupEvent, EPGEntry, GROUP_GUIDE_LISTINGS_SET, Recording)
from app.tz_utils import local_input_value  # noqa: E402


def _iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S')


class _TwoCarriers(unittest.TestCase):
    """One stream on two accounts: `lead` is the copy the fold keeps, `copy` the other
    account's row. The listing is stored once, on their provider channel."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.anchor = (datetime.utcnow().replace(minute=0, second=0, microsecond=0)
                       + timedelta(hours=2))
        self.one, self.two = seed.make_account(name='One'), seed.make_account(name='Two')
        self.lead = seed.make_channel(self.one, stream_id=1, name='News One')
        self.copy = seed.make_channel(self.two, stream_id=1, name='News One HD')
        self.pc = seed.one_stream(self.lead, self.copy)
        self.copy.is_duplicate_loser = True
        self.entry = seed.make_epg_entry(self.lead, title='Evening News', start_time=self.anchor)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def window(self, **params):
        query = '&'.join(f'{k}={v}' for k, v in params.items())
        resp = self.client.get(f'/api/guide/epg?start={_iso(self.anchor - timedelta(hours=1))}'
                               f'&end={_iso(self.anchor + timedelta(hours=3))}&{query}')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()['channels']


class GridTests(_TwoCarriers):
    def test_the_listing_is_stored_once(self):
        self.assertEqual(EPGEntry.query.filter_by(provider_channel_id=self.pc).count(), 1)

    def test_another_accounts_row_reads_the_same_guide(self):
        """The channel page's guide strip asks for one row; the row that is not the lead has
        no listing of its own and shows the stream's."""
        rows = self.window(channel_id=self.copy.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual([p['title'] for p in rows[0]['programs'] if p.get('id')], ['Evening News'])
        self.assertEqual([p['id'] for p in rows[0]['programs'] if p.get('id')], [self.entry.id])

    def test_two_flagged_rows_of_one_stream_are_one_guide_row(self):
        self.lead.in_guide = self.copy.in_guide = True
        db.session.commit()
        rows = self.window()
        self.assertEqual([r['id'] for r in rows], [self.lead.id],
                         'one row per provider channel, shown as the copy the fold keeps')
        self.assertIn('Evening News', [p['title'] for p in rows[0]['programs']])

    def test_a_row_given_on_the_other_accounts_row_is_the_streams(self):
        """A guide row is its provider channel's (dev/changelog/2043): asked for on the
        other account's row, it is the one row of the stream, drawn as its lead carrier."""
        from app import channel_answers
        channel_answers.give_guide_row(self.copy, 1)
        db.session.commit()
        rows = self.window()
        self.assertEqual([r['id'] for r in rows], [self.lead.id])
        self.assertIn('Evening News', [p['title'] for p in rows[0]['programs']])

    def test_the_line_about_it_is_on_every_accounts_page_of_the_channel(self):
        """dev/changelog/2149: the line is written on the row a person asked on, and the
        channel's page on another account reads it from there, saying where it came from."""
        from app import channel_answers
        from app.database import CHANNEL_ADDED_TO_GUIDE, CHANNEL_REMOVED_FROM_GUIDE
        from app.routes.channels import _build_channel_timeline
        channel_answers.give_guide_row(self.copy, 1)
        db.session.commit()
        channel_answers.take_guide_row(db.session.get(type(self.copy), self.copy.id))
        db.session.commit()

        def lines(channel):
            return sorted((e['obj'].event_type, e.get('via_account'))
                          for e in _build_channel_timeline(channel.id)
                          if e['kind'] == 'channel_event' and e['obj'].event_type in (
                              CHANNEL_ADDED_TO_GUIDE, CHANNEL_REMOVED_FROM_GUIDE))

        asked_on = self.copy.account.name
        self.assertEqual(lines(self.copy), [(CHANNEL_ADDED_TO_GUIDE, None),
                                            (CHANNEL_REMOVED_FROM_GUIDE, None)])
        self.assertEqual(lines(self.lead), [(CHANNEL_ADDED_TO_GUIDE, asked_on),
                                            (CHANNEL_REMOVED_FROM_GUIDE, asked_on)])
        html = self.t.client.get(f'/channels/{self.lead.id}').get_data(as_text=True)
        self.assertIn(f'from this channel on {asked_on}', html)

    def test_a_group_row_fills_from_its_members_streams(self):
        """The serving member's guide first, a second member's filling the time it lacks."""
        other = seed.make_channel(self.one, stream_id=2, name='News Two')
        later = self.anchor + timedelta(hours=1)
        seed.make_epg_entry(other, title='Late News', start_time=later)
        seed.make_epg_entry(other, title='Overlaps', start_time=self.anchor)
        group = seed.make_group(name='News', members=[self.lead, other])
        db.session.commit()
        row = next(r for r in self.window() if r.get('group_id') == group.id)
        titles = [p['title'] for p in row['programs'] if p.get('id')]
        self.assertEqual(titles, ['Evening News', 'Late News'])
        self.assertEqual(row['listings_from'], ['News Two'])


class ListingsPinTests(_TwoCarriers):
    def setUp(self):
        super().setUp()
        self.other = seed.make_channel(self.one, stream_id=2, name='News Two')
        self.group = seed.make_group(name='News', members=[self.other, self.lead])
        db.session.commit()
        self.gid = self.group.id

    def group_now(self):
        db.session.expire_all()
        return db.session.get(ChannelGroup, self.gid)

    def test_the_pin_names_the_provider_channel_whichever_row_it_was_given_through(self):
        self.assertTrue(set_guide_listings_member(self.group, self.copy))
        db.session.commit()
        g = self.group_now()
        self.assertEqual(g.guide_listings_provider_channel_id, self.pc)
        self.assertEqual(guide_listings_member(g).id, self.lead.id,
                         'shown as the member\'s lead carrier')
        self.assertFalse(set_guide_listings_member(g, self.lead),
                         'the same pin through the other row moves nothing')

    def test_the_route_takes_either_row(self):
        r = self.client.post(f'/api/channel-groups/{self.gid}/guide-listings',
                             json={'channel_id': self.copy.id})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()['moved'])
        self.assertEqual(self.group_now().guide_listings_provider_channel_id, self.pc)

    def test_deleting_one_accounts_row_leaves_the_pin(self):
        set_guide_listings_member(self.group, self.lead)
        db.session.commit()
        self.assertEqual(clear_guide_listings_pins_on([self.copy.id]), 0)
        db.session.commit()
        g = self.group_now()
        self.assertEqual(g.guide_listings_provider_channel_id, self.pc)
        self.assertFalse(guide_listings_pin_is_stale(g))

    def test_deleting_the_last_row_clears_it_and_says_why(self):
        set_guide_listings_member(self.group, self.lead)
        db.session.commit()
        self.assertEqual(clear_guide_listings_pins_on([self.copy.id, self.lead.id]), 1)
        db.session.commit()
        self.assertIsNone(self.group_now().guide_listings_provider_channel_id)
        last = (ChannelGroupEvent.query.filter_by(group_id=self.gid,
                                                  event_type=GROUP_GUIDE_LISTINGS_SET)
                .order_by(ChannelGroupEvent.id.desc()).first())
        self.assertIn('"News One" was deleted', last.detail)

    def test_a_merge_of_provider_channels_carries_the_pin(self):
        """Two channels of two groups turn out to be one stream. Whichever of each pair the
        fold keeps, the group pinned to the other still names its channel: the pin follows
        the merge with the member (dev/changelog/2039), never left naming a channel that is
        no member of the group."""
        from app import duplicate_streams, provider_channels
        pairs = []
        for n, pick in ((7, 0), (9, 1)):
            x = seed.make_channel(self.one, stream_id=n, name=f'X{n}')
            y = seed.make_channel(self.two, stream_id=n + 1, name=f'Y{n}')
            pairs.append((x.id, y.id, pick))
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        groups = []
        for x_id, y_id, pick in pairs:
            x, y = db.session.get(Channel, x_id), db.session.get(Channel, y_id)
            group = seed.make_group(name=f'G{x_id}', members=[x, y])
            set_guide_listings_member(group, (x, y)[pick])
            db.session.commit()
            groups.append((group.id, group.guide_listings_provider_channel_id, x_id, y_id))
            y.stream_url = x.stream_url
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        moved = 0
        for gid, pinned, x_id, y_id in groups:
            now = db.session.get(Channel, x_id).provider_channel_id
            self.assertEqual(db.session.get(Channel, y_id).provider_channel_id, now)
            g = db.session.get(ChannelGroup, gid)
            self.assertEqual(g.guide_listings_provider_channel_id, now)
            self.assertEqual(provider_channels.resolve(pinned), now)
            self.assertFalse(guide_listings_pin_is_stale(g))
            moved += pinned != now
        self.assertEqual(moved, 1, 'one of the two pins named the channel that was merged away')

    def test_a_delete_in_pieces_counts_every_row_it_takes(self):
        """A delete working a chunk at a time names all it will take, so the last row of a
        stream is seen going even when its rows fall in two chunks."""
        set_guide_listings_member(self.group, self.lead)
        db.session.commit()
        self.assertEqual(clear_guide_listings_pins_on(
            [self.copy.id], going=[self.copy.id, self.lead.id]), 1)

    def test_the_pinned_members_guide_fills_the_row_first(self):
        seed.make_epg_entry(self.other, title='Other Show', start_time=self.anchor)
        set_guide_listings_member(self.group, self.copy)
        db.session.commit()
        row = next(r for r in self.window() if r.get('group_id') == self.gid)
        self.assertEqual([p['title'] for p in row['programs'] if p.get('id')], ['Evening News'])
        self.assertEqual(row['listings_pinned_name'], 'News One')


class XmltvTests(_TwoCarriers):
    def lines(self, row):
        feed_row = output_feed.FeedRow(
            feed_id=output_feed.feed_id_of(row), kind=output_feed.KIND_CHANNEL, num=1,
            name=row.name, category='News', logo_channel_id=None, row=row,
            listings_provider_channel_id=row.provider_channel_id)
        return ''.join(output_feed.xmltv_lines([feed_row], now=self.anchor - timedelta(hours=1)))

    def test_a_row_shown_as_the_other_account_carries_the_streams_listings(self):
        body = self.lines(self.copy)
        self.assertEqual(body.count('<programme '), 1)
        self.assertIn('<title>Evening News</title>', body)
        self.assertIn(f'channel="{output_feed.feed_id_for_channel(self.pc)}"', body)

    def test_the_catalog_rows_name_the_provider_channel(self):
        from app import channel_answers
        channel_answers.give_guide_row(self.copy, 1)
        db.session.commit()
        rows = [r for r in output_feed.guide_rows(output_feed.feed_config()) if r.kind == output_feed.KIND_CHANNEL]
        self.assertEqual([r.listings_provider_channel_id for r in rows], [self.pc])


class RecordFromListingTests(_TwoCarriers):
    def save(self, channel_id):
        with mock.patch('app.routes.recordings.schedule_recording'):
            r = self.client.post('/recordings/new-json', data={
                'name': 'Evening News', 'url': 'http://example.test/live/1',
                'start_time': local_input_value(self.entry.start_time),
                'stop_time': local_input_value(self.entry.stop_time),
                'channel_id': str(channel_id), 'source_epg_id': str(self.entry.id), 'force': '1'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json().get('success'), r.get_data(as_text=True))
        return Recording.query.order_by(Recording.id.desc()).first()

    def test_recorded_from_the_other_accounts_row_it_keeps_that_row_and_the_program(self):
        rec = self.save(self.copy.id)
        self.assertEqual(rec.channel_id, self.copy.id)
        self.assertEqual(rec.source_provider_channel_id, self.pc,
                         'the listing it was made from is the provider channel\'s')
        self.assertEqual(rec.provider_channel_id, self.pc)
        self.assertEqual(rec.program_title, 'Evening News')
        self.assertEqual(rec.program_start_time, self.entry.start_time)

    def test_the_listing_is_found_again_from_either_row(self):
        from app.recording_metadata import find_program_entry
        for row in (self.lead, self.copy):
            rec = self.save(row.id)
            self.assertEqual(find_program_entry(rec).id, self.entry.id)

    def test_the_listing_is_found_once_its_row_is_gone(self):
        """A recording keeps what it is of when its row is deleted: the listing is still its
        provider channel's."""
        from app.recording_metadata import find_program_entry
        rec = self.save(self.copy.id)
        rec.channel_id = None
        Channel.query.filter_by(id=self.copy.id).delete()
        db.session.commit()
        self.assertEqual(rec.provider_channel_id, self.pc)
        self.assertEqual(find_program_entry(rec).id, self.entry.id)

    def test_a_bulk_plan_schedules_the_listing_on_the_lead_row(self):
        from app.routes.recordings import _plan_bulk_schedule
        from app.config import load_config
        plans = _plan_bulk_schedule([(self.entry.id, None)], None, load_config())
        self.assertEqual(plans[0]['channel_name'], 'News One')
        self.assertEqual(plans[0]['_create']['channel_id'], self.lead.id)

    def test_another_channels_same_program_is_offered_as_its_lead_row_only(self):
        """seat_moves.same_program_channel_ids(): never another row of the recording's own
        stream, and one row for a stream two accounts carry."""
        from app.seat_moves import same_program_channel_ids
        third = seed.make_account(name='Three')
        far_lead = seed.make_channel(third, stream_id=7, name='News West')
        far_copy = seed.make_channel(self.two, stream_id=7, name='News West HD')
        seed.one_stream(far_lead, far_copy)
        far_copy.is_duplicate_loser = True
        seed.make_epg_entry(far_lead, title='Evening News', start_time=self.anchor)
        db.session.commit()
        rec = self.save(self.lead.id)
        self.assertEqual(same_program_channel_ids(rec), {far_lead.id})


if __name__ == '__main__':
    unittest.main()
