"""A channel group's member is a provider channel, not one account's row of it
(dev/changelog/2032, DESIGN-provider-lineups.md 3.2 and 12).

What these hold down:

  * a member names a stream, so any account's row of it answers as that member, and adding
    a second account's row of a stream the group holds adds nothing;
  * "this group does not use this account for this channel" is an answer stored on the
    member, read where a row is chosen, and it never moves the member's own switches;
  * a delete a person asks for removes a member only when it deletes the last row of its
    stream, and a member another account still carries stays;
  * the upgrade folds a group's rows of one stream into one member without changing which
    accounts the group records through, and says so on the group's timeline;
  * two provider channels that become one fold the members a group held for each.

  python3 -m unittest tests.test_group_provider_members
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import account_links as links  # noqa: E402
from app import channel_groups as cg  # noqa: E402
from app import channel_hiding, db, duplicate_streams, recording_copies  # noqa: E402
from app import migrations as M  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ChannelGroup, ChannelGroupEvent, ChannelGroupMember,
    ChannelGroupMemberAccountOff, ProviderChannel,
    GROUP_MEMBER_ACCOUNT_SWITCH, GROUP_MEMBER_PARTICIPATION, GROUP_MEMBERS_MERGED)


class _Case(unittest.TestCase):
    """Three accounts on one provider. Stream 501 is on all three (`a1` scores 90, `a2`
    70, `a3` 60), stream 777 on accounts one and two (`b1`, `b2`), and `c` is account
    three's alone."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.one = seed.make_account(name='harbor-one', max_connections=1)
        self.two = seed.make_account(name='harbor-two', max_connections=1)
        self.three = seed.make_account(name='harbor-three', max_connections=1)
        self.a1 = self._row(self.one, 'Harbor News', '501', 90)
        self.a2 = self._row(self.two, 'Harbor News HD', '501', 70)
        self.a3 = self._row(self.three, 'Harbor News (3)', '501', 60)
        self.b1 = self._row(self.one, 'Harbor Two', '777', 80)
        self.b2 = self._row(self.two, 'Harbor Two HD', '777', 75)
        self.c = self._row(self.three, 'Harbor Weather', '900', 50)
        db.session.commit()
        links.create_provider('Harbor', [self.one.id, self.two.id, self.three.id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.assertEqual(len({ch.provider_channel_id for ch in (self.a1, self.a2, self.a3)}), 1)

    @staticmethod
    def _row(account, name, stream, score):
        ch = seed.make_channel(account, name=name)
        ch.stream_url = ch.raw_stream_url = (
            f'http://h{account.id}.example/live/u{account.id}/p/{stream}.ts')
        ch.provider_stream_id = stream
        ch.health_score = score
        return ch

    def group(self, *members, **kw):
        grp = seed.make_group(name='Harbor', members=members, **kw)
        db.session.commit()
        return grp

    def members(self, grp):
        db.session.expire_all()
        return ChannelGroupMember.query.filter_by(group_id=grp.id).order_by(
            ChannelGroupMember.position).all()

    def post(self, grp, path, **body):
        return self.t.client.post(f'/api/channel-groups/{grp.id}/{path}', json=body)


class MemberIsTheStreamTests(_Case):

    def test_any_accounts_row_of_the_stream_is_the_member(self):
        grp = self.group(self.a1, self.c)
        [first, _second] = self.members(grp)
        for row in (self.a1, self.a2, self.a3):
            self.assertIs(cg.member_of(grp, row), first)
        self.assertFalse(cg.is_member(grp, self.b1))
        self.assertEqual(first.channel.id, self.a1.id, 'it shows as its lead carrier')

    def test_adding_another_accounts_row_of_a_held_stream_adds_nothing_and_says_so(self):
        grp = self.group(self.a1)
        resp = self.post(grp, 'members', channel_ids=[self.a2.id, self.b1.id, self.b2.id],
                         force=True)
        body = resp.get_json()
        self.assertEqual(body['added'], [self.b1.id])
        self.assertEqual(sorted(body['already']), [self.a2.id, self.b2.id])
        self.assertEqual(len(self.members(grp)), 2)

    def test_a_new_group_counts_one_channel_per_stream(self):
        grp = cg.build_group_with_members('Built', [self.a1.id, self.a2.id, self.c.id])
        db.session.commit()
        self.assertEqual(cg.channel_counts([grp.id])[grp.id].channels, 2)

    def test_a_switch_is_moved_through_any_row_of_the_stream(self):
        grp = self.group(self.a1, self.c, recording=False)
        resp = self.post(grp, 'members/participation', channel_id=self.a3.id,
                         field='test_enabled', enabled=False)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertFalse(self.members(grp)[0].test_enabled)

    def test_membership_protects_every_accounts_row_from_hiding(self):
        self.group(self.a1)
        self.assertEqual(
            channel_hiding.channels_in_any_group([self.a1.id, self.a2.id, self.a3.id, self.c.id]),
            {self.a1.id, self.a2.id, self.a3.id})

    def test_the_constructor_refuses_a_channel_row(self):
        with self.assertRaises(TypeError):
            ChannelGroupMember(group_id=1, channel_id=self.a1.id)


class AccountOffTests(_Case):

    def off(self, grp, ch, off=True):
        return self.post(grp, 'members/account', channel_id=ch.id, off=off)

    def test_off_is_stored_on_the_member_and_logged_and_moves_no_switch(self):
        grp = self.group(self.a1)
        self.assertEqual(self.off(grp, self.a2).status_code, 200)
        [member] = self.members(grp)
        self.assertEqual(member.off_account_ids, frozenset({self.two.id}))
        self.assertEqual((member.recording_enabled, member.test_enabled), (True, True))
        [event] = ChannelGroupEvent.query.filter_by(
            group_id=grp.id, event_type=GROUP_MEMBER_ACCOUNT_SWITCH).all()
        self.assertEqual(json.loads(event.extra_data)['account_id'], self.two.id)
        self.assertIn('harbor-two', event.detail)
        self.assertEqual(ChannelGroupEvent.query.filter_by(
            group_id=grp.id, event_type=GROUP_MEMBER_PARTICIPATION).count(), 0)

    def test_an_account_turned_off_is_never_brought_or_allowed(self):
        grp = self.group(self.a1)
        self.off(grp, self.a2)
        grp = db.session.get(ChannelGroup, grp.id)
        cfg = load_config()
        brought = cg.stream_candidates(grp, cg.recording_members(grp.memberships), {}, cfg)
        self.assertEqual({ch.id for ch in brought.channels}, {self.a1.id, self.a3.id})
        allows = recording_copies.group_allows(grp, cfg)
        self.assertEqual([allows(ch) for ch in (self.a1, self.a2, self.a3)], [True, False, True])

    def test_turned_back_on_it_is_brought_again(self):
        grp = self.group(self.a1)
        self.off(grp, self.a2)
        self.off(grp, self.a2, off=False)
        grp = db.session.get(ChannelGroup, grp.id)
        brought = cg.stream_candidates(grp, cg.recording_members(grp.memberships), {},
                                       load_config())
        self.assertIn(self.a2.id, {ch.id for ch in brought.channels})
        self.assertEqual(ChannelGroupMemberAccountOff.query.count(), 0)

    def test_the_shown_rows_own_account_off_starts_on_the_next_best_row(self):
        grp = self.group(self.a1)
        self.off(grp, self.a1)
        grp = db.session.get(ChannelGroup, grp.id)
        self.assertEqual([ch.id for ch in cg.recording_members(grp.memberships)], [self.a2.id])
        self.assertEqual(grp.memberships[0].channel.id, self.a1.id, 'the row shown did not move')

    def test_the_last_usable_account_of_a_recording_channel_is_refused(self):
        grp = self.group(self.c)
        resp = self.off(grp, self.c)
        self.assertEqual(resp.status_code, 409)
        self.assertIn('Turn Recording off for the channel instead', resp.get_json()['error'])
        self.assertEqual(ChannelGroupMemberAccountOff.query.count(), 0)

    def test_the_page_lists_an_account_turned_off_so_it_can_be_turned_back_on(self):
        grp = self.group(self.a1)
        self.off(grp, self.a2)
        data = self.t.client.get(f'/api/channel-groups/{grp.id}/detail-rows').get_json()
        lines = {c['channel_id']: c['off']
                 for c in data['others'][str(duplicate_streams.row_key(self.a1))]}
        self.assertEqual(lines, {self.a2.id: True, self.a3.id: False})

    def test_with_copies_turned_off_a_group_uses_the_one_row_it_starts_from(self):
        grp = self.group(self.a1)
        allows = recording_copies.group_allows(grp, {'recording': {'use_stream_copies': False}})
        self.assertEqual([allows(ch) for ch in (self.a1, self.a2, self.a3)], [True, False, False])


class DeleteTests(_Case):

    def delete_account(self, account):
        from app.routes.accounts import _delete_account_and_jobs
        ok, _name = _delete_account_and_jobs(account.id)
        self.assertTrue(ok)
        db.session.expire_all()

    def test_deleting_one_account_keeps_a_member_another_account_carries(self):
        grp = self.group(self.a1, self.b1)
        self.delete_account(self.one)
        members = self.members(grp)
        self.assertEqual(len(members), 2)
        self.assertEqual({m.channel.account_id for m in members}, {self.two.id})

    def test_deleting_the_last_account_that_carries_it_removes_the_member(self):
        grp = self.group(self.a1, self.c)
        self.delete_account(self.three)
        [member] = self.members(grp)
        self.assertEqual(member.provider_channel_id, self.a1.provider_channel_id)

    def test_an_accounts_off_answers_go_with_it(self):
        grp = self.group(self.a1)
        self.post(grp, 'members/account', channel_id=self.a2.id, off=True)
        self.delete_account(self.two)
        self.assertEqual(ChannelGroupMemberAccountOff.query.count(), 0)
        self.assertEqual(len(self.members(grp)), 1)

    def test_deleting_rows_removes_a_member_only_with_its_last_row(self):
        from app.routes.channels import _delete_channel_rows
        grp = self.group(self.a1, self.c)
        _delete_channel_rows([self.a1.id, self.a2.id], set())
        db.session.commit()
        self.assertEqual(len(self.members(grp)), 2, 'account three still carries stream 501')
        _delete_channel_rows([self.a3.id], set())
        db.session.commit()
        [member] = self.members(grp)
        self.assertEqual(member.channel.id, self.c.id)

    def test_the_account_delete_confirm_counts_what_goes_and_what_stays(self):
        self.group(self.a1, self.c)
        facts = self.t.client.get(f'/api/accounts/{self.three.id}/epg-readers').get_json()
        self.assertEqual((facts['group_channels_removed'], facts['group_channels_kept']), (1, 1))


class ShownRowAfterDeleteTests(_Case):
    """A member reads the row its provider channel shows as. Deleting that row with
    another account's still there must leave the member on a row at once, not at the
    recompute that ends the delete's job."""

    def test_the_member_shows_the_next_row_before_any_recompute(self):
        from app.routes.channels import _delete_channel_rows
        grp = self.group(self.a1)
        _delete_channel_rows([self.a1.id], set())
        db.session.flush()
        [member] = self.members(grp)
        self.assertEqual(member.channel.id, self.a2.id)
        self.assertEqual(cg.uncarried_members([member]), [])

    def test_a_member_showing_no_row_is_not_uncarried_while_a_row_exists(self):
        grp = self.group(self.a1)
        ProviderChannel.query.filter_by(id=self.a1.provider_channel_id).update(
            {'lead_channel_id': None}, synchronize_session=False)
        db.session.commit()
        [member] = self.members(grp)
        self.assertIsNone(member.channel)
        self.assertEqual(cg.uncarried_members([member]), [])
        self.assertEqual(self.post(grp, 'members/remove-uncarried').get_json()['removed'], 0)
        self.assertEqual(len(self.members(grp)), 1)


class GuideInvariantReadsAccountAnswersTests(_Case):
    """A Recording switch that is on for a channel whose every account was turned off
    for it records nothing, so the guide invariant does not count it."""

    def strand(self, grp, ch):
        # The route refuses the last usable account; an account delete elsewhere, or a
        # stream that lost its other carriers, leaves the same state.
        member = cg.member_of(grp, ch)
        member.account_offs.append(ChannelGroupMemberAccountOff(account_id=ch.account_id))
        db.session.commit()
        db.session.expire_all()
        return db.session.get(ChannelGroup, grp.id)

    def test_a_guide_group_with_only_such_a_member_is_reported(self):
        grp = self.strand(self.group(self.c), self.c)
        broken, total = cg.guide_groups_missing_recording_member()
        self.assertEqual(([g.id for g in broken], total), ([grp.id], 1))
        self.assertEqual(cg.report_orphaned_guide_groups([grp.id]), [grp.id])

    def test_removing_the_one_usable_member_breaches(self):
        grp = self.strand(self.group(self.a1, self.c), self.c)
        check = cg.guide_invariant_check(grp, {self.a1.id})
        self.assertTrue(check['breaches'])
        self.assertEqual(check['remaining'], 0)

    def test_a_group_with_a_usable_member_is_not_reported(self):
        grp = self.group(self.a1, self.c)
        self.post(grp, 'members/account', channel_id=self.a1.id, off=True)
        broken, _total = cg.guide_groups_missing_recording_member()
        self.assertEqual(broken, [])
        self.assertEqual(cg.report_orphaned_guide_groups([grp.id]), [])


class ReplacementMergeTests(_Case):

    def test_a_replacement_into_a_channel_the_group_holds_keeps_the_account_answers(self):
        from app import channel_successors as successors
        grp = self.group(self.a1, self.c)
        self.post(grp, 'members/account', channel_id=self.a2.id, off=True)
        old = db.session.get(Channel, self.a1.id)
        new = db.session.get(Channel, self.c.id)
        result = successors.replace(old, new, successors.DEDUP_PIECES,
                                    successors.SURFACE_DEDUP, cfg=load_config())
        db.session.commit()
        self.assertTrue(result['groups'][0]['merged'])
        [member] = self.members(grp)
        self.assertEqual(member.provider_channel_id, self.c.provider_channel_id)
        self.assertEqual(member.off_account_ids, frozenset({self.two.id}))


class LogoScopeTests(_Case):

    def test_every_accounts_row_of_a_members_stream_is_eligible(self):
        from app import logo_cache
        for ch in Channel.query.all():
            ch.in_guide = False  # guide-flag-read-ok: a fixture write
        self.group(self.a1, in_guide=False)
        db.session.commit()
        self.assertEqual({ch.id for ch in logo_cache._eligible_channel_ids_query()},
                         {self.a1.id, self.a2.id, self.a3.id})


class UncarriedTests(_Case):
    """A member whose stream no account carries is kept, counted and removable."""

    def strand(self, grp):
        # What a conversion of a list account leaves: the member, and no row of its stream.
        member = cg.member_of(grp, self.c)
        Channel.query.filter_by(id=self.c.id).delete(synchronize_session=False)
        ProviderChannel.query.filter_by(id=member.provider_channel_id).update(
            {'lead_channel_id': None, 'carried': False}, synchronize_session=False)
        db.session.commit()
        db.session.expire_all()

    def test_it_is_kept_counted_and_never_a_candidate(self):
        grp = self.group(self.a1, self.c)
        self.strand(grp)
        grp = db.session.get(ChannelGroup, grp.id)
        self.assertEqual(len(grp.memberships), 2)
        self.assertEqual(len(cg.uncarried_members(grp.memberships)), 1)
        self.assertEqual([ch.id for ch in cg.recording_members(grp.memberships)], [self.a1.id])
        self.assertEqual([ch.id for ch in cg.member_channels(grp.memberships)], [self.a1.id])
        data = self.t.client.get(f'/api/channel-groups/{grp.id}/detail-rows').get_json()
        self.assertEqual(data['uncarried_count'], 1)
        self.assertEqual([r['channel_id'] for r in data['rows']], [self.a1.id])

    def test_the_fold_keeps_its_provider_channel_while_the_member_points_at_it(self):
        grp = self.group(self.a1, self.c)
        stream = cg.member_of(grp, self.c).provider_channel_id
        self.strand(grp)
        duplicate_streams.recompute_and_commit()
        self.assertIsNotNone(db.session.get(ProviderChannel, stream))

    def test_remove_takes_them_out(self):
        grp = self.group(self.a1, self.c)
        self.strand(grp)
        resp = self.post(grp, 'members/remove-uncarried')
        self.assertEqual(resp.get_json()['removed'], 1)
        self.assertEqual(len(self.members(grp)), 1)

    def test_the_pages_still_load_with_one(self):
        grp = self.group(self.a1, self.c)
        self.strand(grp)
        for url in (f'/channel-groups/{grp.id}', '/channel-groups', '/guide',
                    f'/api/channel-groups/{grp.id}/record-context'):
            self.assertEqual(self.t.client.get(url).status_code, 200, url)


class MergedChannelsTests(_Case):

    def test_two_members_whose_channels_became_one_are_folded(self):
        grp = self.group(self.a1, self.c, disabled={self.c.id})
        keep, gone = self.members(grp)
        gone.test_enabled = False
        # The fold merged c's provider channel into stream 501's.
        ProviderChannel.query.filter_by(id=gone.provider_channel_id).update(
            {'merged_into_id': keep.provider_channel_id}, synchronize_session=False)
        db.session.commit()
        self.assertEqual(cg.repoint_merged_members(), 1)
        db.session.commit()
        [member] = self.members(grp)
        self.assertEqual(member.id, keep.id)
        self.assertTrue(member.recording_enabled)
        self.assertEqual(ChannelGroupEvent.query.filter_by(
            group_id=grp.id, event_type=GROUP_MEMBERS_MERGED).count(), 1)

    def test_a_switch_on_for_the_merged_member_is_carried_and_logged(self):
        grp = self.group(self.a1, self.c, disabled={self.a1.id})
        keep, gone = self.members(grp)
        ProviderChannel.query.filter_by(id=gone.provider_channel_id).update(
            {'merged_into_id': keep.provider_channel_id}, synchronize_session=False)
        db.session.commit()
        cg.repoint_merged_members()
        db.session.commit()
        [member] = self.members(grp)
        self.assertTrue(member.recording_enabled)
        [move] = ChannelGroupEvent.query.filter_by(
            group_id=grp.id, event_type=GROUP_MEMBER_PARTICIPATION).all()
        self.assertEqual(json.loads(move.extra_data)['surface'], 'merged')

    def test_a_member_alone_on_a_merged_channel_follows_it(self):
        grp = self.group(self.c)
        [member] = self.members(grp)
        ProviderChannel.query.filter_by(id=member.provider_channel_id).update(
            {'merged_into_id': self.a1.provider_channel_id}, synchronize_session=False)
        db.session.commit()
        cg.repoint_merged_members()
        db.session.commit()
        [member] = self.members(grp)
        self.assertEqual(member.provider_channel_id, self.a1.provider_channel_id)


class UpgradeBackfillTests(_Case):
    """channel_groups.backfill_member_channels(), over the table migration 177 keeps."""

    def before(self, rows):
        """A group whose members are as migration 177 leaves them: copied with no provider
        channel, the old rows kept aside. `rows` is [(channel, recording, test)]."""
        grp = ChannelGroup(name='Upgraded', in_guide=False)
        db.session.add(grp)
        db.session.flush()
        conn = db.session.connection()
        conn.exec_driver_sql(
            f'CREATE TABLE {M.GROUP_MEMBERS_BEFORE_177} (id INTEGER PRIMARY KEY, group_id INTEGER, '
            'channel_id INTEGER, position INTEGER, recording_enabled BOOLEAN, '
            'test_enabled BOOLEAN, created_at DATETIME)')
        for pos, (ch, rec, test) in enumerate(rows):
            member = ChannelGroupMember(group_id=grp.id, position=pos, recording_enabled=rec,
                                        test_enabled=test)
            db.session.add(member)
            db.session.flush()
            conn.exec_driver_sql(
                f'INSERT INTO {M.GROUP_MEMBERS_BEFORE_177} VALUES (?, ?, ?, ?, ?, ?, NULL)',
                (member.id, grp.id, ch.id if ch is not None else 999999, pos, rec, test))
        conn.exec_driver_sql(M._BACKFILL_LEDGER_DDL)
        conn.exec_driver_sql(
            'INSERT OR REPLACE INTO migration_backfills (name, registered_at, completed_at) '
            'VALUES (?, ?, NULL)', (M._BF_GROUP_MEMBER_CHANNELS, 'then'))
        db.session.commit()
        return grp

    def test_rows_of_one_stream_become_one_member_and_the_group_says_so(self):
        grp = self.before([(self.a1, True, True), (self.c, False, True), (self.a2, True, False)])
        cg.backfill_member_channels()
        first, second = self.members(grp)
        self.assertEqual(first.provider_channel_id, self.a1.provider_channel_id)
        self.assertEqual((first.recording_enabled, first.test_enabled, first.position),
                         (True, True, 0))
        self.assertEqual(second.provider_channel_id, self.c.provider_channel_id)
        self.assertEqual(first.off_account_ids, frozenset())
        [event] = ChannelGroupEvent.query.filter_by(
            group_id=grp.id, event_type=GROUP_MEMBERS_MERGED).all()
        self.assertIn('2 copies of one channel', event.detail)
        self.assertIn('harbor-one', event.detail)
        self.assertIn('harbor-two', event.detail)

    def test_a_copy_with_recording_off_beside_one_with_it_on_keeps_its_account_off(self):
        grp = self.before([(self.a1, False, True), (self.a2, True, True)])
        cg.backfill_member_channels()
        [member] = self.members(grp)
        self.assertTrue(member.recording_enabled)
        self.assertEqual(member.off_account_ids, frozenset({self.one.id}))
        allows = recording_copies.group_allows(db.session.get(ChannelGroup, grp.id), load_config())
        self.assertEqual([allows(ch) for ch in (self.a1, self.a2, self.a3)], [False, True, True])
        [event] = ChannelGroupEvent.query.filter_by(
            group_id=grp.id, event_type=GROUP_MEMBERS_MERGED).all()
        self.assertIn('still does not record this channel through it', event.detail)

    def test_copies_that_are_all_off_fold_with_no_account_turned_off(self):
        grp = self.before([(self.a1, False, True), (self.a2, False, True)])
        cg.backfill_member_channels()
        [member] = self.members(grp)
        self.assertFalse(member.recording_enabled)
        self.assertEqual(ChannelGroupMemberAccountOff.query.count(), 0)

    def test_a_member_whose_row_is_gone_is_removed_and_the_kept_table_dropped(self):
        grp = self.before([(self.a1, True, True), (None, True, True)])
        cg.backfill_member_channels()
        self.assertEqual(len(self.members(grp)), 1)
        self.assertFalse(M.obligation_pending(M._BF_GROUP_MEMBER_CHANNELS))
        kept = db.session.connection().exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE name = ?", (M.GROUP_MEMBERS_BEFORE_177,)).first()
        self.assertIsNone(kept)

    def test_it_runs_once(self):
        grp = self.before([(self.a1, True, True), (self.a2, True, True)])
        cg.backfill_member_channels()
        (member,) = self.members(grp)
        # The kept table back, naming the surviving member on a row that is gone: a
        # second pass that read it would remove the member. The ledger says it is done.
        conn = db.session.connection()
        conn.exec_driver_sql(
            f'CREATE TABLE {M.GROUP_MEMBERS_BEFORE_177} (id INTEGER PRIMARY KEY, '
            'group_id INTEGER, channel_id INTEGER, position INTEGER, '
            'recording_enabled BOOLEAN, test_enabled BOOLEAN, created_at DATETIME)')
        conn.exec_driver_sql(
            f'INSERT INTO {M.GROUP_MEMBERS_BEFORE_177} VALUES (?, ?, 999999, 0, 1, 1, NULL)',
            (member.id, grp.id))
        db.session.commit()
        self.addCleanup(lambda: db.session.connection().exec_driver_sql(
            f'DROP TABLE IF EXISTS {M.GROUP_MEMBERS_BEFORE_177}'))
        cg.backfill_member_channels()
        db.session.expire_all()
        self.assertEqual([m.id for m in self.members(grp)], [member.id])
        self.assertEqual(ChannelGroupEvent.query.filter_by(
            group_id=grp.id, event_type=GROUP_MEMBERS_MERGED).count(), 1)


OLD_MEMBERS_DDL = """
    CREATE TABLE channel_group_members (
        id INTEGER NOT NULL, group_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
        position INTEGER NOT NULL, recording_enabled BOOLEAN DEFAULT 0 NOT NULL,
        test_enabled BOOLEAN DEFAULT 1 NOT NULL, created_at DATETIME,
        PRIMARY KEY (id), CONSTRAINT uq_group_member UNIQUE (group_id, channel_id))"""


class Migration177Tests(unittest.TestCase):
    """The step itself, on a bare database in the old shape."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, self.path)
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()
        self.cur.execute(OLD_MEMBERS_DDL)
        self.cur.execute('CREATE INDEX ix_channel_group_members_channel_id '
                         'ON channel_group_members (channel_id)')
        self.cur.executemany(
            'INSERT INTO channel_group_members VALUES (?, ?, ?, ?, ?, ?, NULL)',
            [(1, 5, 100, 0, 1, 1), (2, 5, 200, 1, 0, 0)])
        self.conn.commit()

    def columns(self, table):
        return [r[1] for r in self.cur.execute(f'PRAGMA table_info({table})')]

    def test_every_member_is_copied_and_the_old_rows_are_kept_for_the_backfill(self):
        M._m177_group_member_channels(self.conn, self.cur)
        self.assertNotIn('channel_id', self.columns('channel_group_members'))
        self.assertIn('provider_channel_id', self.columns('channel_group_members'))
        self.assertEqual(
            self.cur.execute('SELECT id, group_id, provider_channel_id, position, '
                             'recording_enabled, test_enabled FROM channel_group_members '
                             'ORDER BY id').fetchall(),
            [(1, 5, None, 0, 1, 1), (2, 5, None, 1, 0, 0)])
        self.assertEqual(
            self.cur.execute(f'SELECT id, channel_id FROM {M.GROUP_MEMBERS_BEFORE_177} '
                             'ORDER BY id').fetchall(), [(1, 100), (2, 200)])
        self.assertTrue(M._backfill_pending(self.cur, M._BF_GROUP_MEMBER_CHANNELS))

    def test_a_second_run_changes_nothing(self):
        M._m177_group_member_channels(self.conn, self.cur)
        self.cur.execute('UPDATE channel_group_members SET provider_channel_id = 7 WHERE id = 1')
        self.conn.commit()
        M._m177_group_member_channels(self.conn, self.cur)
        self.assertEqual(self.cur.execute(
            'SELECT provider_channel_id FROM channel_group_members ORDER BY id').fetchall(),
            [(7,), (None,)])


if __name__ == '__main__':
    unittest.main()
