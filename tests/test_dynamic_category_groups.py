"""A channel group in a dynamic category on the IPTV output (DESIGN-output-feed.md 17.13,
dev/changelog/1874): one the category's search returns as a row and one the owner adds by hand,
served as one channel under a feed id from the group range, played and failed over through
channel_groups.serving_member(), judged against the bar and checked by the channel it would play
from, and taken out with its group. No dev/docs/BUGS.md entry: a feature.
Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_dynamic_category_groups
"""
import json
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_collections as cc  # noqa: E402

from tests.support.seed import make_channel, make_channel_test, make_group  # noqa: E402
from tests.test_dynamic_categories import _Case, MOVIES, PASS, USER, coll_of  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, dynamic_categories as dc, output_arrangement  # noqa: E402
from app.database import (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_WAITING,  # noqa: E402
                          DYNAMIC_IN, DYNAMIC_NO_MATCH, DYNAMIC_TRIGGER_DELETED, DYNAMIC_TRIGGER_SYNC,
                          DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED,
                          Channel, ChannelGroup, ChannelGroupMember, OutputCategory, OutputCategoryChangeRow,
                          OutputDynamicMember, OutputFeedLogin)

NOW = datetime(2026, 12, 3, 12, 0)
#: The Movies search with "Show group members as their own rows" off: a channel in a group that
#: has no guide row of its own is answered by its group's row.
FOLDED = 'f.cat=Movies&standing=shownoepg&standing=showuntested'


class _GroupCase(_Case):
    """_Case's account (Cinema, Action and Drama in Movies, News in the guide) plus two groups,
    neither in the TV Guide: "HBO", whose channels Cinema (score 90) and Action (score 50) are
    in Movies, and "Locals", whose two channels are in a category no test searches for."""

    def setUp(self):
        super().setUp()
        for name, score in (('Cinema', 90), ('Action', 50)):
            db.session.get(Channel, self.ids[name]).health_score = score
        for name, score in (('Local 1', 80), ('Local 2', 40)):
            self.ids[name] = make_channel(self.account, name=name, category_name='Local', health_score=score).id
        hbo = make_group('HBO', [db.session.get(Channel, self.ids[n]) for n in ('Cinema', 'Action')], in_guide=False)
        locals_ = make_group('Locals', [db.session.get(Channel, self.ids[n]) for n in ('Local 1', 'Local 2')],
                             in_guide=False)
        self.hbo_id, self.locals_id = hbo.id, locals_.id
        db.session.commit()
        output_arrangement.reconcile()
        feed.forget_answers()

    def make(self, name='Films', params=FOLDED):
        return super().make(name, params)

    def group_member(self, cat_id, group_id):
        db.session.remove()
        return OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id), group_id=group_id).first()

    def group_feed_id(self, cat_id, group_id):
        return feed.feed_id_for_dynamic(self.group_member(cat_id, group_id).id, group=True)

    def seed_check(self, name, status, at=NOW, **kw):
        ch = db.session.get(Channel, self.ids[name])
        make_channel_test(ch, status=status, test_started_at=at - timedelta(seconds=30), test_ended_at=at, **kw)
        db.session.commit()


class SearchMatchTests(_GroupCase):
    def test_with_group_members_shown_each_channel_is_in_by_itself_and_no_group_joins_unasked(self):
        cat_id = self.make(params=MOVIES)
        held = {(m.channel_id, m.group_id) for m in OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id))}
        self.assertEqual(held, {(self.ids['Drama'], None), (self.ids['Cinema'], None), (self.ids['Action'], None)})
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertIsNone(self.group_member(cat_id, self.hbo_id))
        # How its search treats groups is said on the collection's page (dev/changelog/2262).
        html = self.client.get(f'/channel-collections/{coll_of(cat_id)}?tab=settings').get_data(as_text=True)
        self.assertIn('>Only the ones you add<', html)
        folded = self.make('Folded')
        self.assertIn('is listed as that merged channel',
                      self.client.get(f'/channel-collections/{coll_of(folded)}?tab=settings').get_data(as_text=True))
        # By hand it still comes in, beside its channels.
        cc.add_group(dc.owner_of_category(cat_id), self.hbo_id)
        self.assertEqual(self.group_member(cat_id, self.hbo_id).state, DYNAMIC_IN)
        films = db.session.get(OutputCategory, cat_id).id
        mine = sorted(s['name'] for s in self.streams() if s['category_id'] == str(films))
        self.assertEqual(mine, ['Action', 'Cinema', 'Drama', 'HBO'])

    def test_a_group_the_search_returns_is_one_member_and_its_folded_channels_are_not(self):
        cat_id = self.make()
        member = self.group_member(cat_id, self.hbo_id)
        self.assertIsNotNone(member)
        self.assertEqual((member.state, member.channel_id, member.added_at, member.sent),
                         (DYNAMIC_IN, None, None, True))
        held = {(m.channel_id, m.group_id) for m in OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id))}
        # Cinema and Action have no guide row of their own, so the search answers them with
        # their group's row; Drama is in no group.
        self.assertEqual(held, {(None, self.hbo_id), (self.ids['Drama'], None)})
        self.assertIsNone(self.group_member(cat_id, self.locals_id))

    def test_a_player_gets_the_group_once_under_an_id_from_the_group_range(self):
        cat_id = self.make()
        fid = self.group_feed_id(cat_id, self.hbo_id)
        self.assertGreaterEqual(fid, feed.DYNAMIC_GROUP_FEED_BASE)
        self.assertEqual(feed.decode_feed_id(fid), (feed.KIND_DYNAMIC_GROUP, self.group_member(cat_id, self.hbo_id).id))
        films = [s for s in self.streams() if s['name'] in ('HBO', 'Drama', 'Cinema', 'Action')]
        self.assertEqual(sorted(s['name'] for s in films), ['Drama', 'HBO'])
        self.assertEqual({s['name']: s['stream_id'] for s in films}['HBO'], fid)
        self.assertEqual(len({s['category_id'] for s in films}), 1)

    def test_the_history_line_names_the_group_as_a_group(self):
        cat_id = self.make()
        line = self.lines(cat_id)[0]
        self.assertEqual(line.joined, 2)
        row = OutputCategoryChangeRow.query.filter_by(change_id=line.id, name='HBO').one()
        self.assertEqual((row.kind, row.group_id, row.channel_id), (DYNAMIC_CHANGE_JOINED, self.hbo_id, None))
        body = self.client.get(f'/api/channel-collections/changes/{line.id}').get_json()
        self.assertEqual({r['name']: r['group'] for r in body['rows']}, {'HBO': True, 'Drama': False})

    def test_a_group_the_search_stops_returning_leaves_and_keeps_its_row_and_feed_id(self):
        cat_id = self.make()
        fid = self.group_feed_id(cat_id, self.hbo_id)
        for name in ('Cinema', 'Action'):
            db.session.get(Channel, self.ids[name]).category_name = 'Series'
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        member = self.group_member(cat_id, self.hbo_id)
        self.assertEqual((member.state, member.reason, member.sent),
                         (DYNAMIC_NO_MATCH, cc.REASON_GROUP_NO_MATCH, False))
        self.assertEqual(self.rows_of(self.lines(cat_id)[-1]),
                         [(DYNAMIC_CHANGE_LEFT, 'HBO', cc.REASON_GROUP_NO_MATCH)])
        self.assertNotIn('HBO', self.names())
        db.session.get(Channel, self.ids['Cinema']).category_name = 'Movies'
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.group_feed_id(cat_id, self.hbo_id), fid)
        self.assertEqual(self.group_member(cat_id, self.hbo_id).state, DYNAMIC_IN)

    def found(self, value):
        """(the rows Search Channels shows for a history line's link, as (kind, name), and what
        its count line is told)."""
        from werkzeug.datastructures import MultiDict
        from app.channel_search import SearchState, catchange_parts, catchange_url_params, search
        db.session.remove()
        state = SearchState.from_params(MultiDict(catchange_url_params(*catchange_parts(value))))
        rows = sorted((type(r).__name__, r.name) for r in search(state, want_counts=False, want_facets=False).rows)
        html = self.client.get(f'/channels?f.catchange={value}').get_data(as_text=True)
        labels = json.loads(html.split('catchangeLabels: ', 1)[1].split('\n', 1)[0].rstrip(','))
        return rows, labels[value]

    def test_the_search_link_of_a_history_line_lists_its_channel_groups_too(self):
        """dev/changelog/1927: the line names Drama and the group HBO, and the link shows both.
        Locals, which the line does not name, is not brought in."""
        cat_id = self.make()
        rows, label = self.found(f'{self.lines(cat_id)[0].id}.joined')
        self.assertEqual(rows, [('Channel', 'Drama'), ('ChannelGroup', 'HBO')])
        self.assertEqual((label['total'], label['gone']), (2, 0))
        self.assertNotIn('groups', label)

    def test_a_group_one_of_the_lines_channels_is_in_is_not_listed(self):
        """The line names channels and groups, never a group through one of its channels."""
        cat_id = self.make()
        make_group('Drama feeds', [db.session.get(Channel, self.ids['Drama'])], in_guide=False)
        db.session.commit()
        rows, _label = self.found(f'{self.lines(cat_id)[0].id}.joined')
        self.assertEqual(rows, [('Channel', 'Drama'), ('ChannelGroup', 'HBO')])

    def searched(self, *params):
        from werkzeug.datastructures import MultiDict
        from app.channel_search import SearchState, search
        db.session.remove()
        shown = [('standing', s) for s in ('shownoepg', 'showuntested', 'showmembers')]
        state = SearchState.from_params(MultiDict(list(params) + shown))
        return sorted((type(r).__name__, r.name) for r in search(state, want_counts=False, want_facets=False).rows)

    def test_what_is_typed_still_narrows_a_lines_groups_and_an_excluded_line_brings_none_in(self):
        """A named group is a way into the results; an excluded line only takes one out, and
        never lists every other group in the app."""
        cat_id = self.make()
        value = f'{self.lines(cat_id)[0].id}.joined'
        self.assertEqual(self.searched(('f.catchange', value), ('q', 'hbo')), [('ChannelGroup', 'HBO')])
        self.assertEqual(self.searched(('f.catchange', value), ('q', 'drama')), [('Channel', 'Drama')])
        groups = [name for kind, name in self.searched(('x.catchange', value), ('q', 'drama')) if kind == 'ChannelGroup']
        self.assertEqual(groups, [], 'Locals does not match what was typed')

    def test_a_group_handed_a_deleted_groups_id_is_never_listed_for_it(self):
        """A history row keeps a group's id only as a mark (17.13): the group that was HBO is
        gone, and another made later under the same id is not the one the line names."""
        cat_id = self.make()
        value = f'{self.lines(cat_id)[0].id}.joined'
        line_at = self.lines(cat_id)[0].at
        old = db.session.get(ChannelGroup, self.hbo_id)
        cc.forget_groups([old.id])
        db.session.delete(old)
        db.session.commit()
        again = ChannelGroup(id=self.hbo_id, name='Not HBO', created_at=line_at + timedelta(minutes=5))
        db.session.add(again)
        db.session.commit()
        rows, label = self.found(value)
        self.assertEqual(rows, [('Channel', 'Drama')])
        self.assertEqual((label['total'], label['gone']), (2, 1), 'the count line says one is gone')


class ByHandTests(_GroupCase):
    def test_a_group_added_by_hand_is_in_whatever_the_search_says(self):
        cat_id = self.make()
        done = cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        self.assertEqual((done['group'], done['refresh']['joined']), ('Locals', 1))
        member = self.group_member(cat_id, self.locals_id)
        self.assertEqual((member.state, member.sent), (DYNAMIC_IN, True))
        self.assertIsNotNone(member.added_at)
        added = member.added_at
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        member = self.group_member(cat_id, self.locals_id)
        # The refresh keeps it and never writes the owner's column.
        self.assertEqual((member.state, member.added_at), (DYNAMIC_IN, added))
        self.assertIn('Locals', self.names())
        self.assertEqual(self.rows_of(self.lines(cat_id)[-1]), [(DYNAMIC_CHANGE_JOINED, 'Locals', None)])

    def test_adding_it_twice_and_a_missing_group_are_refused(self):
        cat_id = self.make()
        cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        with self.assertRaises(output_arrangement.Refused) as again:
            cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        self.assertEqual(again.exception.status, 409)
        with self.assertRaises(output_arrangement.Refused) as missing:
            cc.add_group(dc.owner_of_category(cat_id), 999_999)
        self.assertEqual(missing.exception.status, 404)

    def test_taking_it_out_leaves_the_row_and_adding_it_again_gives_the_same_feed_id(self):
        cat_id = self.make()
        cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        member_id = self.group_member(cat_id, self.locals_id).id
        done = cc.remove_group(member_id)
        self.assertIs(done['stays'], False)
        member = self.group_member(cat_id, self.locals_id)
        self.assertEqual((member.id, member.state, member.added_at, member.reason),
                         (member_id, DYNAMIC_NO_MATCH, None, cc.REASON_GROUP_NO_MATCH))
        self.assertNotIn('Locals', self.names())
        cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        self.assertEqual(self.group_member(cat_id, self.locals_id).id, member_id)
        self.assertIn('Locals', self.names())

    def test_one_the_search_finds_too_stays_when_taken_out_and_cannot_be_taken_out_twice(self):
        cat_id = self.make()
        member_id = self.group_member(cat_id, self.hbo_id).id
        with self.assertRaises(output_arrangement.Refused):
            cc.remove_group(member_id)          # the search put it there
        cc.add_group(dc.owner_of_category(cat_id), self.hbo_id)
        self.assertIsNotNone(self.group_member(cat_id, self.hbo_id).added_at)
        done = cc.remove_group(member_id)
        self.assertTrue(done['stays'])
        self.assertEqual(self.group_member(cat_id, self.hbo_id).state, DYNAMIC_IN)

    def test_taking_one_out_while_the_refresh_is_held_back_does_not_say_whether_it_stays(self):
        from app import admission
        cat_id = self.make()
        cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        member_id = self.group_member(cat_id, self.locals_id).id
        ticket = admission.try_start(admission.KIND_SYNC, 'a sync')
        self.assertTrue(ticket.granted)
        try:
            done = cc.remove_group(member_id)
        finally:
            admission.release(ticket)
        self.assertTrue(done['refresh']['queued'])
        self.assertIsNone(done['stays'])
        self.assertIsNone(self.group_member(cat_id, self.locals_id).added_at)

    def test_adding_a_group_that_was_left_out_puts_it_back(self):
        cat_id = self.make()
        member_id = self.group_member(cat_id, self.hbo_id).id
        cc.set_left_out(member_id, True)
        self.assertNotIn('HBO', self.names())
        cc.add_group(dc.owner_of_category(cat_id), self.hbo_id)
        self.assertIsNone(self.group_member(cat_id, self.hbo_id).left_out_at)
        self.assertIn('HBO', self.names())

    def test_a_channel_member_cannot_be_taken_out_as_a_group(self):
        cat_id = self.make()
        with self.assertRaises(output_arrangement.Refused) as refused:
            cc.remove_group(self.member(cat_id, 'Drama').id)
        self.assertEqual(refused.exception.status, 404)


class PlayTests(_GroupCase):
    def setUp(self):
        super().setUp()
        self.cat_id = self.make()
        self.fid = self.group_feed_id(self.cat_id, self.hbo_id)
        self.login = feed.feed_login_for(feed.feed_config(), USER, PASS)

    def test_it_plays_the_groups_best_channel_though_the_group_is_not_in_the_guide(self):
        group = db.session.get(ChannelGroup, self.hbo_id)
        self.assertFalse(group.in_guide)
        play = feed.resolve_play(self.fid)
        self.assertEqual((play.member.id, play.group.id), (self.ids['Cinema'], self.hbo_id))

    def test_it_plays_whatever_the_groups_own_output_switch_says(self):
        db.session.get(ChannelGroup, self.hbo_id).on_output = False
        db.session.commit()
        self.assertEqual(feed.resolve_play(self.fid).member.id, self.ids['Cinema'])

    def test_a_failover_moves_to_the_next_channel_and_then_says_every_one_failed(self):
        play = feed.resolve_play(self.fid, exclude_ids=frozenset({self.ids['Cinema']}))
        self.assertEqual(play.member.id, self.ids['Action'])
        play = feed.resolve_play(self.fid, exclude_ids=frozenset({self.ids['Cinema'], self.ids['Action']}))
        self.assertIsNone(play.member)
        self.assertIn('already failed this play', play.why_none)

    def test_a_group_with_no_channel_that_records_says_why_it_has_nothing(self):
        ChannelGroupMember.query.filter_by(group_id=self.hbo_id).update({'recording_enabled': False})
        db.session.commit()
        play = feed.resolve_play(self.fid)
        self.assertIsNone(play.member)
        self.assertTrue(play.why_none)

    def test_mixed_mode_relays_it_and_the_ids_of_the_two_ranges_do_not_cross(self):
        fcfg = dict(feed.feed_config(), mode=feed.MODE_MIXED)
        self.assertTrue(feed.relays(fcfg, self.fid))
        member_id = self.group_member(self.cat_id, self.hbo_id).id
        # The group's row under the channel range, and a channel's row under the group range,
        # name nothing.
        self.assertIsNone(feed.resolve_play(feed.feed_id_for_dynamic(member_id)))
        self.assertIsNone(feed.resolve_play(feed.feed_id_for_dynamic(self.member(self.cat_id, 'Drama').id, group=True)))

    def test_a_group_left_out_is_refused_once_the_player_has_a_list_without_it(self):
        self.streams()
        self.assertEqual(feed.head_status(self.fid, None, self.login), 200)
        cc.set_left_out(self.group_member(self.cat_id, self.hbo_id).id, True)
        db.session.remove()
        self.assertEqual(feed.head_status(self.fid, None, self.login), 200)
        self.streams()
        db.session.remove()
        self.assertEqual(feed.head_status(self.fid, None, self.login), 409)

    def test_the_logo_of_a_channel_in_the_group_may_be_served(self):
        # Action is in the category only through its group; Local 2 is in no category.
        self.assertIsNone(OutputDynamicMember.query.filter_by(channel_id=self.ids['Action']).first())
        self.assertIsNotNone(feed.logo_channel(self.ids['Action']))
        self.assertIsNone(feed.logo_channel(self.ids['Local 2']))

    def test_a_login_with_only_the_group_in_its_list_gets_its_channels_logo(self):
        login = db.session.get(OutputFeedLogin, self.login_id)
        login.lineup = f'[{self.fid}]'
        db.session.commit()
        narrowed = feed.feed_login_for(feed.feed_config(), USER, PASS)
        self.assertTrue(narrowed.narrowed)
        self.assertTrue(feed.logo_in_lineup(narrowed, self.ids['Action']))
        self.assertFalse(feed.logo_in_lineup(narrowed, self.ids['Local 2']))

    def test_a_pick_of_the_category_whole_covers_the_group(self):
        self.assertIn(self.fid, feed.members_by_category([self.cat_id])[self.cat_id])


class BarAndCheckTests(_GroupCase):
    def test_the_bar_judges_the_group_by_the_channel_it_would_play_from(self):
        cat_id = self.make()
        self.seed_check('Cinema', TEST_STATUS_FAILED)
        self.seed_check('Action', TEST_STATUS_COMPLETED)
        serving_id = cc.serving_channels([self.hbo_id])[self.hbo_id].id
        dc.set_bar(cat_id, True, None, None)
        member = self.group_member(cat_id, self.hbo_id)
        last = {self.ids['Cinema']: TEST_STATUS_FAILED, self.ids['Action']: TEST_STATUS_COMPLETED}[serving_id]
        self.assertEqual(member.state, DYNAMIC_IN if last == TEST_STATUS_COMPLETED else DYNAMIC_UNDER_BAR)

    def test_a_score_part_reads_the_serving_channels_score(self):
        cat_id = self.make()
        self.seed_check('Cinema', TEST_STATUS_COMPLETED)
        self.seed_check('Action', TEST_STATUS_COMPLETED)
        self.assertEqual(cc.serving_channels([self.hbo_id])[self.hbo_id].id, self.ids['Cinema'])
        dc.set_bar(cat_id, False, 95, None)
        member = self.group_member(cat_id, self.hbo_id)
        self.assertEqual(member.state, DYNAMIC_UNDER_BAR)
        self.assertIn('the bar is 95', member.reason)
        dc.set_bar(cat_id, False, 60, None)
        self.assertEqual(self.group_member(cat_id, self.hbo_id).state, DYNAMIC_IN)

    def test_a_group_never_checked_or_with_nothing_to_play_waits(self):
        cat_id = self.make()
        cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        dc.set_bar(cat_id, True, None, None)
        member = self.group_member(cat_id, self.locals_id)
        self.assertEqual((member.state, member.reason), (DYNAMIC_WAITING, dc.REASON_NEVER_CHECKED))
        ChannelGroupMember.query.filter_by(group_id=self.locals_id).update({'recording_enabled': False})
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        member = self.group_member(cat_id, self.locals_id)
        self.assertEqual((member.state, member.reason), (DYNAMIC_WAITING, dc.REASON_GROUP_NOTHING))

    def test_a_held_back_group_added_by_hand_is_a_waiting_line_not_a_joined_one(self):
        cat_id = self.make()
        dc.set_bar(cat_id, True, None, None)
        done = cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        self.assertEqual((done['refresh']['joined'], done['refresh']['waiting']), (0, 1))
        self.assertEqual(self.rows_of(self.lines(cat_id)[-1]),
                         [(DYNAMIC_CHANGE_WAITING, 'Locals', dc.REASON_NEVER_CHECKED)])

    def test_the_categorys_check_tests_the_channel_the_group_would_play_from(self):
        cat_id = self.make()
        cc.add_group(dc.owner_of_category(cat_id), self.locals_id)
        db.session.remove()
        channels, skipped = cc.check_targets(dc.owner_of_category(cat_id))
        serving = {gid: ch.id for gid, ch in cc.serving_channels([self.hbo_id, self.locals_id]).items()}
        self.assertEqual({ch.id for ch in channels}, {self.ids['Drama'], serving[self.hbo_id], serving[self.locals_id]})
        self.assertEqual(skipped, set())
        self.assertEqual(cc.check_target_count(dc.owner_of_category(cat_id)), 3)
        self.assertEqual(set(cc.check_target_ids(dc.owner_of_category(cat_id))), {ch.id for ch in channels})
        job = dc.check_job(cat_id)
        playing = db.session.get(Channel, serving[self.hbo_id])
        other = db.session.get(Channel, self.ids['Action' if playing.id == self.ids['Cinema'] else 'Cinema'])
        self.assertEqual([j.id for j in cc.check_jobs_for_channel(playing)], [job.id])
        self.assertEqual(cc.check_jobs_for_channel(other), [])

    def test_the_groups_own_health_check_switch_is_kept_to(self):
        cat_id = self.make()
        self.seed_check('Cinema', TEST_STATUS_COMPLETED)
        self.seed_check('Action', TEST_STATUS_COMPLETED)
        serving_id = cc.serving_channels([self.hbo_id])[self.hbo_id].id
        ChannelGroupMember.query.filter_by(group_id=self.hbo_id, channel_id=serving_id).update({'test_enabled': False})
        db.session.commit()
        channels, skipped = cc.check_targets(dc.owner_of_category(cat_id))
        self.assertIn(serving_id, {ch.id for ch in channels})
        self.assertIn(serving_id, skipped)
        self.assertEqual(cc.check_target_count(dc.owner_of_category(cat_id)), 1)
        self.assertEqual(cc.check_jobs_for_channel(db.session.get(Channel, serving_id)), [])
        dc.set_bar(cat_id, True, None, None)
        member = self.group_member(cat_id, self.hbo_id)
        self.assertEqual((member.state, member.reason), (DYNAMIC_WAITING, dc.REASON_CHECKS_OFF))

    def test_a_group_left_out_is_not_checked(self):
        cat_id = self.make()
        cc.set_left_out(self.group_member(cat_id, self.hbo_id).id, True)
        db.session.remove()
        self.assertEqual({ch.id for ch in cc.check_targets(dc.owner_of_category(cat_id))[0]}, {self.ids['Drama']})


class TeardownTests(_GroupCase):
    def test_deleting_the_group_takes_it_out_of_the_category_with_a_line_and_its_lineup_id(self):
        from app.routes.channel_groups import dissolve_group
        cat_id = self.make()
        fid = self.group_feed_id(cat_id, self.hbo_id)
        login = db.session.get(OutputFeedLogin, self.login_id)
        login.lineup_except = f'[{fid}]'
        db.session.commit()
        dissolve_group(self.hbo_id)
        db.session.remove()
        self.assertIsNone(self.group_member(cat_id, self.hbo_id))
        line = self.lines(cat_id)[-1]
        self.assertEqual((line.trigger, line.left), (DYNAMIC_TRIGGER_DELETED, 1))
        self.assertEqual(self.rows_of(line), [(DYNAMIC_CHANGE_LEFT, 'HBO', cc.REASON_DELETED)])
        self.assertIsNone(db.session.get(OutputFeedLogin, self.login_id).lineup_except)
        self.assertIsNone(feed.resolve_play(fid))
        self.assertNotIn('HBO', self.names())

    def test_reconcile_takes_out_a_member_whose_group_was_deleted_behind_its_back(self):
        cat_id = self.make()
        ChannelGroupMember.query.filter_by(group_id=self.hbo_id).delete()
        ChannelGroup.query.filter_by(id=self.hbo_id).delete()
        db.session.commit()
        with self.assertLogs('app.channel_collections', level='WARNING') as logged:
            output_arrangement.reconcile()
        self.assertIn(f'merged channel {self.hbo_id}', ' '.join(logged.output))
        self.assertIsNone(self.group_member(cat_id, self.hbo_id))

    def test_a_group_deleted_behind_its_back_is_not_sent_before_reconcile_runs(self):
        self.make()
        ChannelGroupMember.query.filter_by(group_id=self.hbo_id).delete()
        ChannelGroup.query.filter_by(id=self.hbo_id).delete()
        db.session.commit()
        self.assertNotIn('HBO', self.names())

    def test_deleting_the_category_takes_the_group_members_lineup_id(self):
        cat_id = self.make()
        fid = self.group_feed_id(cat_id, self.hbo_id)
        login = db.session.get(OutputFeedLogin, self.login_id)
        login.lineup_except = f'[{fid}]'
        db.session.commit()
        collection_id = coll_of(cat_id)
        output_arrangement.delete_category(cat_id)
        db.session.remove()
        # The group stays in the collection (dev/changelog/2262); only its place in the logins'
        # lists goes with the category.
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=collection_id, group_id=self.hbo_id).count(), 1)
        self.assertIsNone(db.session.get(OutputFeedLogin, self.login_id).lineup_except)
        self.assertIsNotNone(db.session.get(ChannelGroup, self.hbo_id))


class PageTests(_GroupCase):
    API = '/api/iptv-output/arrange'

    def boot(self, cat_id):
        import re
        html = self.client.get(f'/iptv-output/arrange/{cat_id}').get_data(as_text=True)
        found = re.search(r'<script type="application/json" id="ct-boot">(.*?)</script>', html, re.S)
        return json.loads(found.group(1)), html

    def test_the_page_draws_a_group_as_a_group_with_the_channel_it_plays_from(self):
        cat_id = self.make()
        boot, html = self.boot(cat_id)
        rows = {r['name']: r for r in boot['items']}
        hbo = rows['HBO']
        self.assertEqual((hbo['is_group'], hbo['by_hand'], hbo['kind'], hbo['status']),
                         (True, False, feed.KIND_DYNAMIC_GROUP, 'in'))
        self.assertEqual(hbo['url'], f'/channel-groups/{self.hbo_id}')
        self.assertEqual(hbo['plays']['channel']['name'], 'Cinema')
        self.assertEqual(hbo['score'], 90)
        self.assertEqual(hbo['previews'], [{'name': 'HBO', 'feed': hbo['feed_id'], 'channel': None, 'why': ''}])
        self.assertFalse(rows['Drama']['is_group'])
        # Adding a group is the collection's page's (dev/changelog/2262); here the group has the
        # category's own switch like any channel of it.
        self.assertNotIn('groups', boot)
        self.assertNotIn('Add a merged channel...', html)
        self.assertEqual((hbo['switch']['can'], hbo['switch']['on'], hbo['out_off']), (True, True, False))

    def test_a_group_added_to_the_collection_is_in_the_category_and_has_its_switch(self):
        """dev/changelog/2262: a group joins through the collection, by its routes; the
        category's page shows it and turns it off for players without taking it out."""
        cat_id = self.make()
        collection_id = coll_of(cat_id)
        res = self.client.post(f'/api/channel-collections/{collection_id}/groups', json={'group_id': self.locals_id})
        self.assertEqual(res.status_code, 200, res.get_json())
        boot, _html = self.boot(cat_id)
        row = next(r for r in boot['items'] if r['name'] == 'Locals')
        self.assertEqual((row['by_hand'], row['kind_text']), (True, 'Merged channel, added by you'))
        self.assertIn('Locals', self.names())
        off = self.client.post(f"{self.API}/members/{row['member']}/on-output", json={'on': False})
        self.assertEqual(off.status_code, 200, off.get_json())
        self.assertNotIn('Locals', self.names())
        self.assertIsNotNone(self.group_member(cat_id, self.locals_id))
        for gone in (f'/categories/{cat_id}/groups', f"/members/{row['member']}/taken-out"):
            self.assertEqual(self.client.post(f'{self.API}{gone}', json={'group_id': self.locals_id}).status_code, 404)

    def test_the_switch_is_everyones_alone(self):
        cat_id = self.make()
        member_id = self.group_member(cat_id, self.hbo_id).id
        res = self.client.post(f'{self.API}/members/{member_id}/on-output', json={'on': False, 'login': self.login_id})
        self.assertEqual(res.status_code, 409)

    def test_a_group_cannot_be_switched_on_the_output_from_its_category(self):
        cat_id = self.make()
        fid = self.group_feed_id(cat_id, self.hbo_id)
        res = self.client.post(f'/api/iptv-output/rows/{fid}', json={'on': False})
        self.assertEqual(res.status_code, 400)
        self.assertIn('come from a channel collection', res.get_json()['error'])

    def test_the_list_page_and_the_iptv_output_page_load_with_a_group_in_a_category(self):
        self.make()
        for path in ('/iptv-output/arrange', '/iptv-output'):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_a_sort_by_score_puts_the_group_by_its_best_channels_score(self):
        cat_id = self.make()
        db.session.get(Channel, self.ids['Drama']).health_score = 70
        db.session.commit()
        dc.set_sort(cat_id, 'score', -1)
        films = [n for n in self.names() if n in ('HBO', 'Drama')]
        self.assertEqual(films, ['HBO', 'Drama'])
        dc.set_sort(cat_id, 'score', 1)
        self.assertEqual([n for n in self.names() if n in ('HBO', 'Drama')], ['Drama', 'HBO'])


if __name__ == '__main__':
    import unittest
    unittest.main()
