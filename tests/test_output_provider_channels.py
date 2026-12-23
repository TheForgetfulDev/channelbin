"""The IPTV output lists and plays provider channels, never one account's row of a stream
(dev/docs/DESIGN-provider-lineups.md 3.2, 9.4 and 12 stage 3 (d), dev/changelog/2036).

What this file pins:

  - FeedIdTests: a plain channel's feed id is twice its provider channel's id; two rows of
    one stream that are both guide rows are one channel on the output; a row's id is not a
    feed id.
  - AccountTests: a channel is offered while any account that carries it is on the list
    (the output's and a login's own), and the play comes from an allowed carrier and says
    why; with no allowed carrier it is left out and refused.
  - SwitchTests: the On the output switch is the provider channel's, written by
    set_on_output() alone, with its event on the row the channel shows as.
  - DynamicTests: a dynamic member names a provider channel, stays when one account's row
    goes and another still carries it, and goes with the last row.
  - PictureTests: a picture-in-picture channel source names a provider channel.
  - ChangedTests: a provider merge moves the item, the login lists, the member and the
    picture; a removed provider channel takes them down.
  - SuccessorTests: a replaced channel's feed id is answered by its successor's.
  - BackfillTests: migration 179's obligation re-keys the switch, the items, the login
    lists, the past plays, the dynamic members and the pictures, folds copies of one stream,
    drops what named a row that is gone, and is done once.
  - StepTests: migration 179 registers before it changes anything, keeps the old members
    aside, and carries the AUTOINCREMENT high-water mark.

No network and no ffmpeg. Throwaway temp SQLite DB.

    python3 -m unittest tests.test_output_provider_channels
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_collections as cc  # noqa: E402

from tests.support.output_feed import FeedCase, feed_cfg  # noqa: E402
from tests.support import seed  # noqa: E402
import app.output_feed as feed  # noqa: E402
from app import db, migrations, output_arrangement, pip_channels as pip  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ChannelEvent, DYNAMIC_CHANGE_LEFT, DYNAMIC_IN, DYNAMIC_NO_MATCH, FEED_PLAY_ENDED,
    OUTPUT_CATEGORY_MADE, OUTPUT_FEED_SWITCHED, OUTPUT_ITEM_FEED, OutputCategory,
    OutputCategoryChangeRow, OutputDynamicMember, OutputFeedLogin, OutputFeedPlay, OutputItem,
    PIP_SOURCE_CHANNEL, PipChannel, ProviderChannel, detach_channel_references)
from sqlalchemy import text  # noqa: E402


class _Case(FeedCase):
    """The feed rig (Alpha and Beta in the guide on `account`, a group on `other`) plus Twin:
    `other`'s row of Alpha's stream, the copy the fold does not keep. Alpha's guide row is the
    stream's, so Twin holds a copy of it."""

    def setUp(self):
        super().setUp()
        self.twin = seed.make_channel(self.other, name='Alpha (other)')
        seed.one_stream(self.alpha, self.twin)
        self.twin.is_duplicate_loser = True
        db.session.commit()
        self.pc = self.alpha.provider_channel_id
        self.fid = feed.feed_id_for_channel(self.pc)

    def category(self, name='Made'):
        cat = OutputCategory(origin=OUTPUT_CATEGORY_MADE, name=name)
        db.session.add(cat)
        db.session.flush()
        return cat

    def coll(self, cat):
        """The id of the channel collection `cat` is built on (dev/changelog/2262), made with
        its settings row on first use."""
        from app.database import ChannelCollection, OutputDynamicCategory
        dyn = OutputDynamicCategory.query.filter_by(category_id=cat.id).first()
        if dyn is None:
            held = ChannelCollection(name=f'{cat.name} channels', created_at=datetime.utcnow())
            db.session.add(held)
            db.session.flush()
            dyn = OutputDynamicCategory(category_id=cat.id, collection_id=held.id)
            db.session.add(dyn)
            db.session.flush()
        return dyn.collection_id

    def dyn(self, cat, ch, state=DYNAMIC_IN, **kw):
        m = OutputDynamicMember(collection_id=self.coll(cat), provider_channel_id=ch.provider_channel_id,
                                state=state, sent=state == DYNAMIC_IN, **kw)
        db.session.add(m)
        db.session.flush()
        return m

    def catalog(self, **kw):
        from app.config import load_config
        return {r.feed_id: r for r in feed.catalog(load_config(), **kw)}


class FeedIdTests(_Case):
    def test_a_plain_channels_feed_id_is_its_provider_channels(self):
        self.assertNotEqual(self.pc, self.alpha.id, 'the premise: the two ids differ')
        ids = {s['name']: s['stream_id'] for s in self.streams()}
        self.assertEqual(ids['Alpha'], 2 * self.pc)
        self.assertEqual(feed.decode_feed_id(ids['Alpha']), (feed.KIND_CHANNEL, self.pc))
        self.assertEqual(feed.resolve_play(self.fid).member.id, self.alpha.id)

    def test_a_rows_id_is_not_a_feed_id(self):
        self.assertIsNone(feed.resolve_play(2 * self.alpha.id))
        self.assertEqual(self.client.get(f'/live/tv/sofa/{2 * self.alpha.id}.ts').status_code, 404)

    def test_two_guide_rows_of_one_stream_are_one_channel_shown_as_the_kept_copy(self):
        self.twin.in_guide = True
        self.twin.guide_sort_order = 0      # first in the guide's order, and still not the one shown
        db.session.commit()
        rows = [r for r in feed.guide_rows(feed.feed_config(feed_cfg())) if r.kind == feed.KIND_CHANNEL]
        self.assertEqual(sorted(r.name for r in rows), ['Alpha', 'Beta'])
        alpha = next(r for r in rows if r.name == 'Alpha')
        self.assertEqual((alpha.feed_id, alpha.row.id), (self.fid, self.alpha.id))
        self.alpha.is_duplicate_loser, self.twin.is_duplicate_loser = True, False
        db.session.commit()
        self.assertEqual(feed.guide_row_of(self.pc).id, self.twin.id, 'the copy the fold keeps')

    def test_a_row_the_fold_has_not_stamped_is_not_listed_and_breaks_nothing(self):
        late = seed.make_channel(self.account, name='Late', in_guide=True, provider_channel=False)
        db.session.commit()
        self.assertIsNone(feed.feed_id_of(late))
        self.assertNotIn('Late', [s['name'] for s in self.streams()])

    def test_the_feed_id_holds_when_the_row_it_showed_as_is_deleted(self):
        """The reason for the change: one account's row going no longer ends the id."""
        self.twin.in_guide = True
        db.session.commit()
        output_arrangement.reconcile()
        item_id = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=self.fid).one().id
        detach_channel_references([self.alpha.id])
        db.session.delete(self.alpha)
        self.twin.is_duplicate_loser = False        # as the delete's recompute leaves it
        db.session.commit()
        self.assertEqual(db.session.get(OutputItem, item_id).item_id, self.fid)
        self.assertEqual(feed.resolve_play(self.fid).member.id, self.twin.id)


class AccountTests(_Case):
    def test_a_channel_is_offered_while_any_account_that_carries_it_is_on_the_list(self):
        self.t.sandbox_config(feed_cfg(accounts=[self.other.id]))
        names = [s['name'] for s in self.streams()]
        self.assertIn('Alpha', names, 'other carries Alpha')
        self.assertNotIn('Beta', names, 'only the account left off carries Beta')
        play = feed.resolve_play(self.fid)
        self.assertEqual(play.member.id, self.twin.id)
        self.assertIn('Acct is not one the IPTV output is allowed to play from', play.copy_why)

    def test_with_no_allowed_carrier_it_is_left_out_and_refused_by_name(self):
        third = seed.make_account('Third')
        self.t.sandbox_config(feed_cfg(accounts=[third.id]))
        row = self.catalog(everything=True)[self.fid]
        self.assertEqual(row.left_out, feed.LEFT_OUT_ACCOUNT)
        play = feed.resolve_play(self.fid)
        self.assertIsNone(play.member)
        self.assertIn('no account that carries it', play.why_none)

    def test_a_logins_own_accounts_are_asked_the_same_way(self):
        own = feed.LoginAccounts({self.other.id})
        row = self.catalog(everything=True)[self.fid]
        self.assertEqual(row.accounts, frozenset({self.account.id, self.other.id}))
        self.assertEqual(feed.left_out_for_login(row, own), '')
        beta = self.catalog(everything=True)[feed.feed_id_of(self.beta)]
        self.assertEqual(feed.left_out_for_login(beta, own), feed.LEFT_OUT_LOGIN_ACCOUNT)
        play = feed.resolve_play(self.fid, accounts=own)
        self.assertEqual(play.member.id, self.twin.id)
        refused = feed.resolve_play(feed.feed_id_of(self.beta), accounts=own)
        self.assertIsNone(refused.member)
        self.assertTrue(refused.own_accounts)

    def test_a_copy_the_provider_stopped_listing_is_not_a_carrier(self):
        now = datetime.utcnow()
        self.other.last_sync_at = now
        self.twin.last_seen_at = now - timedelta(days=30)
        db.session.commit()
        self.t.sandbox_config(feed_cfg(accounts=[self.other.id]))
        self.assertNotIn('Alpha', [s['name'] for s in self.streams()])


class SwitchTests(_Case):
    def test_the_switch_is_the_provider_channels_and_the_event_is_on_the_shown_row(self):
        row, moved = self.switch(feed.KIND_CHANNEL, self.pc, False)
        self.assertTrue(moved)
        self.assertEqual(row.id, self.alpha.id)
        self.assertFalse(db.session.get(ProviderChannel, self.pc).on_output)
        self.assertFalse(feed.channel_on_output(self.pc))
        self.assertEqual(ChannelEvent.query.filter_by(event_type=OUTPUT_FEED_SWITCHED).one().channel_id,
                         self.alpha.id)
        self.assertNotIn('Alpha', [s['name'] for s in self.streams()])
        self.assertEqual(feed.resolve_play(self.fid).why_none, feed.WHY_TAKEN_OFF)

    def test_a_rows_id_names_no_switch(self):
        self.assertEqual(self.switch(feed.KIND_CHANNEL, self.alpha.id, False), (None, False))

    def test_the_switch_outlives_the_row_it_was_set_through(self):
        self.switch(feed.KIND_CHANNEL, self.pc, False)
        self.twin.in_guide = True
        detach_channel_references([self.alpha.id])
        db.session.delete(self.alpha)
        self.twin.is_duplicate_loser = False        # as the delete's recompute leaves it
        db.session.commit()
        row = {r.name: r for r in feed.guide_rows(feed.feed_config(feed_cfg()))}['Alpha (other)']
        self.assertFalse(row.on_output)


class DynamicTests(_Case):
    def test_a_member_shows_as_the_lead_carrier_and_plays_through_any_account(self):
        cat = self.category()
        m = self.dyn(cat, self.alpha)
        db.session.commit()
        self.assertEqual(db.session.get(OutputDynamicMember, m.id).channel_id, self.alpha.id)
        self.t.sandbox_config(feed_cfg(accounts=[self.other.id]))
        play = feed.resolve_play(feed.feed_id_for_dynamic(m.id))
        self.assertEqual(play.member.id, self.twin.id)

    def test_a_member_takes_no_channel_row_id(self):
        with self.assertRaises(TypeError):
            OutputDynamicMember(collection_id=1, channel_id=self.alpha.id, state=DYNAMIC_IN)

    def test_it_stays_when_one_accounts_row_goes_and_another_still_carries_it(self):
        cat = self.category()
        m = self.dyn(cat, self.alpha)
        db.session.add(OutputCategoryChangeRow(change_id=1, channel_id=self.alpha.id, name='Alpha',
                                               kind=DYNAMIC_CHANGE_LEFT))
        db.session.commit()
        detach_channel_references([self.alpha.id])
        db.session.delete(self.alpha)
        self.twin.is_duplicate_loser = False        # as the delete's recompute leaves it
        db.session.commit()
        self.assertIsNotNone(db.session.get(OutputDynamicMember, m.id))
        self.assertIsNone(OutputCategoryChangeRow.query.one().channel_id,
                          'channels.id is reused, so a history row gives up the id either way')

    def test_it_goes_with_the_last_row_and_the_history_names_it(self):
        cat = self.category()
        m = self.dyn(cat, self.beta)
        db.session.commit()
        member_id = m.id
        detach_channel_references([self.beta.id])
        db.session.delete(self.beta)
        db.session.commit()
        self.assertIsNone(db.session.get(OutputDynamicMember, member_id))
        row = OutputCategoryChangeRow.query.one()
        self.assertEqual((row.kind, row.name, row.reason), (DYNAMIC_CHANGE_LEFT, 'Beta', cc.REASON_DELETED))

    def test_a_delete_in_chunks_still_sees_a_streams_last_rows_go(self):
        """An account's delete tears down a chunk at a time before any row has gone, so each
        chunk is told every id the delete takes."""
        cat = self.category()
        m = self.dyn(cat, self.alpha)
        db.session.commit()
        member_id, going = m.id, [self.alpha.id, self.twin.id]
        detach_channel_references([self.alpha.id])
        self.assertIsNotNone(db.session.get(OutputDynamicMember, member_id), 'a chunk alone sees a row left')
        detach_channel_references([self.alpha.id], going=going)
        db.session.commit()
        self.assertIsNone(db.session.get(OutputDynamicMember, member_id))

    def test_the_second_net_takes_a_member_no_row_carries(self):
        cat = self.category()
        m = self.dyn(cat, self.beta)
        db.session.commit()
        member_id = m.id
        Channel.query.filter_by(id=self.beta.id).delete()
        db.session.commit()
        with self.assertLogs('app.channel_collections', level='WARNING'):
            self.assertEqual(cc.sweep_gone(), 1)
        db.session.commit()
        self.assertIsNone(db.session.get(OutputDynamicMember, member_id))

    def test_a_categorys_check_is_asked_of_the_provider_channel(self):
        from app.database import OD_JOB_STATUS_SCHEDULED, OnDemandTestJob
        cat = self.category()
        self.dyn(cat, self.alpha)
        db.session.add(OnDemandTestJob(name='c', collection_id=self.coll(cat), status=OD_JOB_STATUS_SCHEDULED))
        db.session.commit()
        self.assertEqual(len(cc.check_jobs_for_channel(self.twin)), 1, 'another account\'s row of it')
        self.assertEqual(cc.check_jobs_for_channel(self.beta), [])


class PictureTests(_Case):
    def spec(self, ref):
        return pip.clean({'name': 'PiP', 'main': {'kind': PIP_SOURCE_CHANNEL, 'ref': ref, 'query': ''},
                          'inset': {'kind': 'search', 'ref': None, 'query': 'Beta'}})

    def test_a_channel_picture_names_a_provider_channel(self):
        from app.config import load_config
        pip.check_sources(self.spec(self.pc), load_config())
        with self.assertRaises(pip.PipRefused):
            pip.check_sources(self.spec(self.alpha.id), load_config())
        pane = pip.resolve_source(pip.Source(PIP_SOURCE_CHANNEL, self.pc), load_config(), feed_id=0,
                                  label='a picture')
        self.assertEqual((pane.state, pane.play.member.id), (pip.PANE_LIVE, self.alpha.id))

    def test_the_picker_offers_a_channel_by_its_provider_channel(self):
        picked = {c['name']: c['ref'] for c in pip.picker_data(feed_cfg())['channels'] if c['kind'] == feed.KIND_CHANNEL}
        self.assertEqual(picked['Alpha'], self.pc)

    def test_a_picture_is_unlinked_only_with_the_last_row_of_its_stream(self):
        row = PipChannel(name='P', main_kind=PIP_SOURCE_CHANNEL, main_ref=self.pc,
                         inset_kind=PIP_SOURCE_CHANNEL, inset_ref=self.beta.provider_channel_id)
        db.session.add(row)
        db.session.commit()
        touched = set()
        detach_channel_references([self.alpha.id, self.beta.id], touched)
        db.session.commit()
        self.assertEqual(touched, {row.id})
        self.assertEqual((row.main_ref, row.inset_ref), (self.pc, None))


class ChangedTests(_Case):
    def _held(self, ch):
        """An item, a login list, a member and a picture, all of `ch`."""
        output_arrangement.reconcile()
        cat = self.category()
        m = self.dyn(cat, ch)
        fid = feed.feed_id_of(ch)
        login = OutputFeedLogin.query.one()
        login.lineup = json.dumps([fid, feed.feed_id_for_group(self.group.id)])
        picture = PipChannel(name='P', main_kind=PIP_SOURCE_CHANNEL, main_ref=ch.provider_channel_id)
        db.session.add(picture)
        db.session.commit()
        return m.id, picture.id, OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=fid).one().id

    def test_a_merge_moves_what_the_output_holds_to_the_channel_it_became(self):
        loose_pc = self.loose.provider_channel_id
        member_id, picture_id, item_id = self._held(self.beta)
        beta_pc = self.beta.provider_channel_id
        feed.provider_channels_changed({beta_pc: loose_pc}, [beta_pc])
        db.session.commit()
        new_fid = feed.feed_id_for_channel(loose_pc)
        self.assertEqual(db.session.get(OutputItem, item_id).item_id, new_fid)
        self.assertEqual(json.loads(OutputFeedLogin.query.one().lineup),
                         sorted([new_fid, feed.feed_id_for_group(self.group.id)]))
        self.assertEqual(db.session.get(OutputDynamicMember, member_id).provider_channel_id, loose_pc)
        self.assertEqual(db.session.get(PipChannel, picture_id).main_ref, loose_pc)

    def test_a_merge_into_a_channel_the_category_already_has_keeps_that_one(self):
        cat = self.category()
        kept = self.dyn(cat, self.alpha)
        going = self.dyn(cat, self.beta)
        db.session.commit()
        kept_id, going_id = kept.id, going.id
        feed.provider_channels_changed({self.beta.provider_channel_id: self.pc}, [])
        db.session.commit()
        self.assertIsNone(db.session.get(OutputDynamicMember, going_id))
        self.assertIsNotNone(db.session.get(OutputDynamicMember, kept_id))
        row = OutputCategoryChangeRow.query.one()
        self.assertEqual((row.kind, row.reason), (DYNAMIC_CHANGE_LEFT, cc.REASON_MERGED))

    def test_a_merge_the_fold_makes_reaches_the_output_and_the_history_names_the_channel(self):
        """The whole path: two rows that were streams of their own come to share a URL, the
        recompute merges their provider channels, and what the output held for the one that
        went is on the one that stayed. By then the merged channel has no row to be named
        by, so the history line names the channel it became."""
        from app import duplicate_streams
        self.loose.stream_url = self.beta.stream_url
        cat = self.category()
        mine = {ch.id: self.dyn(cat, ch).id for ch in (self.beta, self.loose)}
        pictures = {ch.id: PipChannel(name=ch.name, main_kind=PIP_SOURCE_CHANNEL, main_ref=ch.provider_channel_id)
                    for ch in (self.beta, self.loose)}
        db.session.add_all(pictures.values())
        db.session.commit()
        before = {self.beta.id: self.beta.provider_channel_id, self.loose.id: self.loose.provider_channel_id}
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()
        kept_pc = self.beta.provider_channel_id
        self.assertEqual(self.loose.provider_channel_id, kept_pc, 'the premise: the fold made them one')
        self.assertIn(kept_pc, before.values())
        gone_row = next(cid for cid, pc in before.items() if pc != kept_pc)
        kept_row = next(cid for cid, pc in before.items() if pc == kept_pc)
        self.assertIsNone(db.session.get(OutputDynamicMember, mine[gone_row]))
        self.assertEqual(db.session.get(OutputDynamicMember, mine[kept_row]).provider_channel_id, kept_pc)
        self.assertEqual({p.main_ref for p in PipChannel.query.all()}, {kept_pc})
        row = OutputCategoryChangeRow.query.one()
        self.assertEqual((row.kind, row.reason), (DYNAMIC_CHANGE_LEFT, cc.REASON_MERGED))
        self.assertIn(row.name, ('Beta', 'Not in the guide'))

    def test_nothing_moves_while_the_upgrade_has_not_re_keyed_the_output(self):
        """Until migration 179's backfill has run the output's numbers are channel row ids,
        and reading them as provider channel ids would take down the wrong things."""
        member_id, picture_id, item_id = self._held(self.beta)
        db.session.execute(text(migrations._BACKFILL_LEDGER_DDL))
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) VALUES (:n, :t)'),
            {'n': migrations._BF_OUTPUT_PROVIDER_CHANNELS, 't': '2026-12-15 00:00:00'})
        db.session.commit()
        feed.provider_channels_changed({}, [self.beta.provider_channel_id])
        db.session.commit()
        self.assertIsNotNone(db.session.get(OutputItem, item_id))
        self.assertIsNotNone(db.session.get(OutputDynamicMember, member_id))

    def test_a_removed_provider_channel_takes_them_down(self):
        member_id, picture_id, item_id = self._held(self.beta)
        feed.provider_channels_changed({}, [self.beta.provider_channel_id])
        db.session.commit()
        self.assertIsNone(db.session.get(OutputItem, item_id))
        self.assertIsNone(db.session.get(OutputDynamicMember, member_id))
        self.assertIsNone(db.session.get(PipChannel, picture_id).main_ref)
        self.assertEqual(json.loads(OutputFeedLogin.query.one().lineup), [feed.feed_id_for_group(self.group.id)])

    def test_the_folds_recompute_reports_the_channels_it_removed(self):
        """The hook's input: a row deleted with nothing else of its stream takes its provider
        channel, and the output's pointers at it, in the same recompute."""
        from app import duplicate_streams
        member_id, picture_id, item_id = self._held(self.beta)
        Channel.query.filter_by(id=self.beta.id).delete()
        db.session.commit()
        duplicate_streams.recompute()
        db.session.commit()
        self.assertIsNone(db.session.get(OutputItem, item_id))
        self.assertIsNone(db.session.get(OutputDynamicMember, member_id))
        self.assertIsNone(db.session.get(PipChannel, picture_id).main_ref)


class SuccessorTests(_Case):
    def test_a_replaced_channels_feed_id_is_answered_by_its_successors(self):
        from app import channel_successors
        new = seed.make_channel(self.account, name='Beta HD')
        db.session.commit()
        old_fid, new_pc = feed.feed_id_of(self.beta), new.provider_channel_id
        self.assertEqual(feed.successor_feed_id(old_fid), old_fid, 'its own guide row answers')
        self.beta.in_guide, new.in_guide = False, True
        db.session.commit()
        with mock.patch.object(channel_successors, 'guide_successor_id',
                                        side_effect=lambda cid: new.id if cid == self.beta.id else None):
            self.assertEqual(feed.successor_feed_id(old_fid), feed.feed_id_for_channel(new_pc))
        self.assertEqual(feed.successor_feed_id(feed.feed_id_for_group(self.group.id)),
                         feed.feed_id_for_group(self.group.id))

    def _replace(self, old, new):
        from app import channel_successors
        from app.config import load_config
        result = channel_successors.replace(
            old, new, {channel_successors.CARRY_GUIDE, channel_successors.CARRY_PIP}, 'test', cfg=load_config())
        db.session.commit()
        return result

    def test_replacing_one_accounts_row_leaves_a_channel_another_account_still_shows(self):
        """Alpha is carried by two accounts and both rows are guide rows. Replacing the first
        account's row must not move Alpha's place, member or picture to the new channel:
        Alpha is still on the output through the other account."""
        self.twin.in_guide = True
        output_arrangement.reconcile()
        cat = self.category()
        member_id = self.dyn(cat, self.alpha).id
        picture = PipChannel(name='P', main_kind=PIP_SOURCE_CHANNEL, main_ref=self.pc)
        db.session.add(picture)
        new = seed.make_channel(self.account, name='Alpha HD')
        db.session.commit()
        item_id = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=self.fid).one().id
        result = self._replace(self.alpha, new)
        self.assertEqual(db.session.get(OutputItem, item_id).item_id, self.fid)
        self.assertEqual(db.session.get(OutputDynamicMember, member_id).provider_channel_id, self.pc)
        self.assertEqual(db.session.get(PipChannel, picture.id).main_ref, self.pc)
        self.assertEqual(result['old_feed_ids'], [], 'no play of Alpha is ended')

    def test_replacing_a_channels_only_row_carries_its_place_member_and_picture(self):
        output_arrangement.reconcile()
        cat = self.category()
        member_id = self.dyn(cat, self.beta).id
        beta_pc = self.beta.provider_channel_id
        picture = PipChannel(name='P', main_kind=PIP_SOURCE_CHANNEL, main_ref=beta_pc)
        db.session.add(picture)
        new = seed.make_channel(self.account, name='Beta HD')
        db.session.commit()
        new_pc = new.provider_channel_id
        item_id = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED,
                                             item_id=feed.feed_id_for_channel(beta_pc)).one().id
        result = self._replace(self.beta, new)
        self.assertEqual(db.session.get(OutputItem, item_id).item_id, feed.feed_id_for_channel(new_pc))
        self.assertEqual(db.session.get(OutputDynamicMember, member_id).provider_channel_id, new_pc)
        self.assertEqual(db.session.get(PipChannel, picture.id).main_ref, new_pc)
        self.assertEqual(result['old_feed_ids'], [beta_pc])


class BackfillTests(_Case):
    """The rows as an upgrade finds them: every pointer still names an account's row."""

    def _owe(self):
        db.session.execute(text(migrations._BACKFILL_LEDGER_DDL))
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) VALUES (:n, :t)'),
            {'n': migrations._BF_OUTPUT_PROVIDER_CHANNELS, 't': '2026-12-15 00:00:00'})
        db.session.commit()

    def _old_members(self, cat, rows):
        """Member rows as migration 179 leaves them: copied with no provider channel, and the
        old table kept aside naming each one's channel row."""
        kept = migrations.OUTPUT_DYNAMIC_MEMBERS_BEFORE_179
        db.session.execute(text(f'CREATE TABLE {kept} (id INTEGER PRIMARY KEY, category_id INTEGER, '
                                'channel_id INTEGER, group_id INTEGER)'))
        made = []
        for channel_id, fields in rows:
            m = OutputDynamicMember(collection_id=self.coll(cat), state=fields.pop('state', DYNAMIC_IN), **fields)
            m.sent = m.state == DYNAMIC_IN and m.left_out_at is None
            db.session.add(m)
            db.session.flush()
            db.session.execute(text(f'INSERT INTO {kept} (id, category_id, channel_id) VALUES (:i, :c, :ch)'),
                               {'i': m.id, 'c': cat.id, 'ch': channel_id})
            made.append(m.id)
        return made

    def test_everything_is_re_keyed_folded_or_dropped_and_it_runs_once(self):
        cat = self.category('Home')
        gone_row = 99999
        for n, row_id in enumerate((self.alpha.id, self.twin.id, self.beta.id, gone_row)):
            db.session.add(OutputItem(item_kind=OUTPUT_ITEM_FEED, item_id=2 * row_id, category_id=cat.id,
                                      home_category_id=cat.id, position=n,
                                      name='Mine' if row_id == self.alpha.id else None))
        group_fid = feed.feed_id_for_group(self.group.id)
        login = OutputFeedLogin.query.one()
        login.lineup = json.dumps([2 * self.twin.id, 2 * gone_row, group_fid, feed.league_pick(4)])
        login.lineup_except = json.dumps([2 * gone_row])
        self.beta.on_output = False
        self.alpha.on_output, self.twin.on_output, self.twin.in_guide = False, True, True
        now = datetime.utcnow()
        early = now - timedelta(days=3)
        ids = self._old_members(cat, [
            (self.alpha.id, {'state': DYNAMIC_NO_MATCH, 'first_matched_at': early, 'left_out_at': now}),
            (self.twin.id, {'first_matched_at': now}),
            (self.beta.id, {}),
            (gone_row, {})])
        picture = PipChannel(name='P', main_kind=PIP_SOURCE_CHANNEL, main_ref=self.beta.id,
                             inset_kind=PIP_SOURCE_CHANNEL, inset_ref=gone_row)
        db.session.add(picture)
        for row_id in (self.beta.id, gone_row):
            db.session.add(OutputFeedPlay(kind=FEED_PLAY_ENDED, at=now, first_at=now, feed_id=2 * row_id,
                                          label='a channel'))
        db.session.add(OutputFeedPlay(kind=FEED_PLAY_ENDED, at=now, first_at=now, feed_id=group_fid, label='g'))
        db.session.commit()
        self._owe()

        with self.assertLogs('app.output_feed', level='WARNING') as logs:
            feed.backfill_provider_channels()
        db.session.expire_all()
        beta_pc = self.beta.provider_channel_id

        # The switch: off only where every guide row of the stream was off.
        self.assertFalse(db.session.get(ProviderChannel, beta_pc).on_output)
        self.assertTrue(db.session.get(ProviderChannel, self.pc).on_output)
        self.assertTrue(any('"Alpha"' in line and 'ON now' in line for line in logs.output))
        # Items: Alpha's and its twin's are one, the kept copy's; the gone row's is gone.
        items = {i.item_id: i for i in OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED)}
        self.assertEqual(sorted(items), sorted([self.fid, feed.feed_id_for_channel(beta_pc)]))
        self.assertEqual(items[self.fid].name, 'Mine')
        # Login lists: re-keyed, the gone row dropped, every other key kept.
        login = OutputFeedLogin.query.one()
        self.assertEqual(json.loads(login.lineup), sorted([self.fid, group_fid, feed.league_pick(4)]))
        self.assertIsNone(login.lineup_except)
        # Members: Alpha's two are one row, the one a player was sent, with the earliest match
        # and not left out, since one copy was not; the gone row's is removed.
        members = {m.id: m for m in OutputDynamicMember.query.all()}
        self.assertEqual(sorted(members), sorted([ids[1], ids[2]]))
        self.assertEqual(members[ids[1]].provider_channel_id, self.pc)
        self.assertEqual(members[ids[1]].first_matched_at, early)
        self.assertIsNone(members[ids[1]].left_out_at)
        self.assertEqual(members[ids[2]].provider_channel_id, beta_pc)
        self.assertIsNone(db.session.execute(text(
            "SELECT 1 FROM sqlite_master WHERE name = :n"),
            {'n': migrations.OUTPUT_DYNAMIC_MEMBERS_BEFORE_179}).fetchone())
        # Pictures: named, and unlinked from the row that is gone.
        picture = PipChannel.query.one()
        self.assertEqual((picture.main_ref, picture.inset_ref), (beta_pc, None))
        # Past plays: re-keyed, and one whose row is gone names nothing.
        self.assertEqual(sorted(p.feed_id for p in OutputFeedPlay.query.all()),
                         sorted([feed.feed_id_for_channel(beta_pc), 0, group_fid]))

        self.assertFalse(migrations.obligation_pending(migrations._BF_OUTPUT_PROVIDER_CHANNELS))
        feed.backfill_provider_channels()
        self.assertEqual(sorted(i.item_id for i in OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED)),
                         sorted(items))

    def test_a_member_left_out_in_every_copy_stays_left_out(self):
        cat = self.category()
        now = datetime.utcnow()
        ids = self._old_members(cat, [(self.alpha.id, {'left_out_at': now}), (self.twin.id, {'left_out_at': now})])
        db.session.commit()
        self._owe()
        feed.backfill_provider_channels()
        db.session.expire_all()
        self.assertIsNotNone(OutputDynamicMember.query.one().left_out_at)
        self.assertEqual(OutputDynamicMember.query.one().id, ids[0])

    def test_a_login_that_had_only_the_folded_copy_gets_the_kept_one(self):
        cat = self.category()
        now = datetime.utcnow()
        ids = self._old_members(cat, [(self.alpha.id, {'first_matched_at': now - timedelta(days=1)}),
                                      (self.twin.id, {'first_matched_at': now})])
        login = OutputFeedLogin.query.one()
        login.lineup = json.dumps([feed.feed_id_for_dynamic(ids[1])])
        db.session.commit()
        self._owe()
        feed.backfill_provider_channels()
        db.session.expire_all()
        self.assertEqual(json.loads(OutputFeedLogin.query.one().lineup), [feed.feed_id_for_dynamic(ids[0])])

    def test_without_an_obligation_nothing_moves(self):
        cat = self.category()
        db.session.add(OutputItem(item_kind=OUTPUT_ITEM_FEED, item_id=2 * self.alpha.id, category_id=cat.id,
                                  home_category_id=cat.id))
        db.session.commit()
        feed.backfill_provider_channels()
        self.assertEqual(OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED).one().item_id, 2 * self.alpha.id)


class StepTests(unittest.TestCase):
    OLD = """
        CREATE TABLE output_dynamic_members (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL,
            channel_id INTEGER,
            group_id INTEGER,
            state VARCHAR(16) NOT NULL,
            reason VARCHAR(255),
            state_since DATETIME NOT NULL,
            first_matched_at DATETIME NOT NULL,
            last_matched_at DATETIME,
            left_out_at DATETIME,
            sent BOOLEAN NOT NULL DEFAULT 0,
            added_at DATETIME,
            CONSTRAINT uq_output_dynamic_member_channel UNIQUE (category_id, channel_id),
            CONSTRAINT uq_output_dynamic_member_group UNIQUE (category_id, group_id)
        )"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = sqlite3.connect(os.path.join(self.tmp.name, 'm.db'))
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()
        self.cur.execute('CREATE TABLE provider_channels (id INTEGER PRIMARY KEY AUTOINCREMENT, key_kind TEXT)')
        self.cur.execute(self.OLD)
        self.cur.execute('CREATE INDEX ix_output_dynamic_members_channel ON output_dynamic_members (channel_id)')
        for member_id, channel_id, group_id in ((1, 11, None), (2, None, 5), (9, 12, None)):
            self.cur.execute(
                'INSERT INTO output_dynamic_members (id, category_id, channel_id, group_id, state, state_since, '
                "first_matched_at) VALUES (?, 1, ?, ?, 'in', '2026-12-01', '2026-12-01')",
                (member_id, channel_id, group_id))
        # The highest id ever issued is above the highest row left: a member that was deleted.
        self.cur.execute('DELETE FROM output_dynamic_members WHERE id = 9')
        self.conn.commit()

    def test_the_members_are_rebuilt_with_the_old_table_kept_and_no_id_is_ever_issued_twice(self):
        migrations._m179_output_provider_channels(self.conn, self.cur)
        cols = {r[1] for r in self.cur.execute('PRAGMA table_info(output_dynamic_members)')}
        # As the step leaves it: migration 201 takes category_id away and adds output_off_at.
        self.assertEqual(cols, {c.name for c in OutputDynamicMember.__table__.columns} - {'output_off_at'} | {'category_id'})
        self.assertIn('on_output', {r[1] for r in self.cur.execute('PRAGMA table_info(provider_channels)')})
        rows = self.cur.execute('SELECT id, provider_channel_id, group_id FROM output_dynamic_members ORDER BY id').fetchall()
        self.assertEqual(rows, [(1, None, None), (2, None, 5)])
        kept = self.cur.execute(
            f'SELECT id, channel_id FROM {migrations.OUTPUT_DYNAMIC_MEMBERS_BEFORE_179} ORDER BY id').fetchall()
        self.assertEqual(kept, [(1, 11), (2, None)])
        self.cur.execute("INSERT INTO output_dynamic_members (category_id, group_id, state, state_since, "
                         "first_matched_at) VALUES (1, 6, 'in', '2026-12-01', '2026-12-01')")
        self.assertEqual(self.cur.lastrowid, 10, 'one past the highest id the old table ever issued')

    def test_it_registers_before_it_changes_anything_and_runs_twice(self):
        seen = []
        real = migrations._register_backfill

        def _spy(conn, cur, name):
            cols = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
            seen.append((name, 'on_output' in cols))
            return real(conn, cur, name)

        migrations._register_backfill = _spy
        self.addCleanup(setattr, migrations, '_register_backfill', real)
        migrations._m179_output_provider_channels(self.conn, self.cur)
        self.assertEqual(seen[0], (migrations._BF_OUTPUT_PROVIDER_CHANNELS, False))
        migrations._m179_output_provider_channels(self.conn, self.cur)
        self.assertEqual(self.cur.execute('SELECT COUNT(*) FROM output_dynamic_members').fetchone()[0], 2)
        self.assertEqual(self.cur.execute(
            f'SELECT COUNT(*) FROM {migrations.OUTPUT_DYNAMIC_MEMBERS_BEFORE_179}').fetchone()[0], 2,
            'a second run does not rebuild again and lose the rows kept aside')


if __name__ == '__main__':
    unittest.main()
