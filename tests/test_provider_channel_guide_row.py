"""A channel's own guide row, and its place in the guide, are held once on the provider
channel (app/channel_answers.py, app/channel_groups.py::own_guide_row_expr();
dev/docs/DESIGN-provider-lineups.md 3.2 and 12, dev/changelog/2043).

What is pinned here:

  - a guide row given or taken on one account's row is the stream's: the provider channel
    holds it, every row of the stream holds a copy, and the hide pass protects each of them;
  - the guide, the IPTV output and the counts draw one row per provider channel, its lead
    carrier, whichever account's row the person asked on;
  - a row that comes to carry a guide channel takes the row with it, two channels that merge
    are in the guide when either was, and a channel left with no row at all leaves it;
  - the upgrade's backfill folds two rows of one stream that were each a guide row into one
    and names the disagreement on the channel's timeline;
  - the fold's keep rule no longer ranks a guide row above its stream's other rows;
  - Add to Guide asks only about a different channel playing the same address;
  - the two answers have one writer.

No network, no real ffmpeg - see CLAUDE.md, Testing.
Run standalone:
  python3 -m unittest tests.test_provider_channel_guide_row
"""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func, select, text  # noqa: E402

from app import channel_answers, channel_groups, db, duplicate_streams, output_feed  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    CHANNEL_ADDED_TO_GUIDE, CHANNEL_ANSWERS, CHANNEL_ANSWERS_MERGED, CHANNEL_REMOVED_FROM_GUIDE,
    Channel, ChannelEvent, ProviderChannel,
)
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402

SHARED = 'http://streams.example/live/u/p/501.ts'
OTHER = 'http://streams.example/live/u/p/9.ts'


class _Case(unittest.TestCase):
    """One stream on two accounts (`a` and `b`, one stream URL) and a channel of account A's
    own (`solo`), every row as a sync inserts it until the first recompute."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.acct_a = seed.make_account(name='harbor-one')
        self.acct_b = seed.make_account(name='harbor-two')
        self.a = self.row(self.acct_a, 'Harbor News', SHARED)
        self.b = self.row(self.acct_b, 'Harbor News HD', SHARED)
        self.solo = self.row(self.acct_a, 'Harbor Weather', OTHER)
        db.session.commit()
        self.a_id, self.b_id, self.solo_id = self.a.id, self.b.id, self.solo.id
        self.recompute()
        self.cfg = load_config()

    def tearDown(self):
        self.t.cleanup()

    def row(self, account, name, url, **kw):
        ch = seed.make_channel(account, name=name, provider_channel=False, **kw)
        ch.stream_url = ch.raw_stream_url = url
        db.session.flush()
        return ch

    def recompute(self):
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()

    def get(self, channel_id):
        db.session.expire_all()
        return db.session.get(Channel, channel_id)

    def pc(self, channel_id):
        return db.session.get(ProviderChannel, self.get(channel_id).provider_channel_id)

    def lead_id(self, channel_id):
        return self.pc(channel_id).lead_channel_id

    def drawn(self):
        """The ids of the channel rows the guide draws a row for, in the guide's order."""
        db.session.expire_all()
        return [obj.id for kind, obj, _serving in channel_groups.guide_row_targets()
                if kind == 'channel']

    def disagreeing(self):
        return db.session.execute(
            select(func.count(Channel.id)).where(channel_answers.disagreeing_expr())).scalar()

    def events(self, event_type):
        return ChannelEvent.query.filter_by(event_type=event_type).all()


class WriterTests(_Case):
    def test_a_guide_row_given_on_one_accounts_row_is_the_streams(self):
        self.assertTrue(channel_answers.give_guide_row(self.get(self.b_id), 7))
        db.session.commit()
        for holder in (self.pc(self.a_id), self.get(self.a_id), self.get(self.b_id)):
            self.assertIs(holder.in_guide, True)
            self.assertEqual(holder.guide_sort_order, 7)
        self.assertIs(self.get(self.solo_id).in_guide, False)
        self.assertIs(self.pc(self.solo_id).in_guide, False)
        self.assertEqual(self.disagreeing(), 0)
        added = self.events(CHANNEL_ADDED_TO_GUIDE)
        self.assertEqual([e.channel_id for e in added], [self.b_id])
        self.assertIn('position 7', added[0].detail)

    def test_giving_it_twice_writes_nothing_the_second_time(self):
        channel_answers.give_guide_row(self.get(self.a_id), 3)
        db.session.commit()
        self.assertFalse(channel_answers.give_guide_row(self.get(self.b_id), 9))
        db.session.commit()
        self.assertEqual(self.pc(self.a_id).guide_sort_order, 3)
        self.assertEqual(len(self.events(CHANNEL_ADDED_TO_GUIDE)), 1)

    def test_taking_it_on_the_other_accounts_row_takes_it_from_the_stream(self):
        channel_answers.give_guide_row(self.get(self.a_id), 3)
        db.session.commit()
        self.assertTrue(channel_answers.take_guide_row(self.get(self.b_id)))
        db.session.commit()
        for holder in (self.pc(self.a_id), self.get(self.a_id), self.get(self.b_id)):
            self.assertIs(holder.in_guide, False)
        removed = self.events(CHANNEL_REMOVED_FROM_GUIDE)
        self.assertEqual([e.channel_id for e in removed], [self.b_id])
        self.assertIn('was position 3', removed[0].detail)
        self.assertFalse(channel_answers.take_guide_row(self.get(self.a_id)))

    def test_a_guide_row_protects_every_row_of_the_stream_from_hiding(self):
        """A hide the person asked for is deferred on every account's row while the stream
        is a guide row, and takes effect on each when the row is taken away."""
        db.session.execute(text('UPDATE channels SET hidden_override = 1 WHERE id IN (:a, :b)'),
                           {'a': self.a_id, 'b': self.b_id})
        from app import channel_hiding
        channel_hiding.recompute([self.a_id, self.b_id])
        db.session.commit()
        self.assertTrue(self.get(self.a_id).hidden and self.get(self.b_id).hidden)
        channel_answers.give_guide_row(self.get(self.a_id), 1)
        db.session.commit()
        for cid in (self.a_id, self.b_id):
            self.assertIs(self.get(cid).hidden, False, 'a guide row keeps the stream visible')
            self.assertIs(self.get(cid).hidden_deferred, True)
        channel_answers.take_guide_row(self.get(self.b_id))
        db.session.commit()
        self.assertTrue(self.get(self.a_id).hidden and self.get(self.b_id).hidden)

    def test_the_routes_write_the_stream(self):
        r = self.client.post(f'/api/guide/channels/{self.b_id}/add', json={})
        self.assertTrue(r.get_json()['success'], r.get_data(as_text=True))
        db.session.remove()
        self.assertIs(self.get(self.a_id).in_guide, True)
        # The same channel on the other account is no clash and no second row.
        r = self.client.post(f'/api/guide/channels/{self.a_id}/add', json={})
        self.assertTrue(r.get_json()['success'], r.get_data(as_text=True))
        db.session.remove()
        self.assertEqual(len(self.drawn()), 1)
        r = self.client.post('/api/guide/channels/remove', json={'channel_ids': [self.a_id, self.b_id]})
        self.assertEqual(len(r.get_json()['removed']), 1, 'two rows of one stream are one guide row')
        db.session.remove()
        self.assertIs(self.pc(self.a_id).in_guide, False)
        self.assertIs(self.get(self.b_id).in_guide, False)
        self.assertEqual(self.disagreeing(), 0)

    def test_the_channel_pages_toggle_writes_the_stream(self):
        r = self.client.post(f'/channels/{self.b_id}/toggle', data={'confirm': '1'})
        self.assertEqual(r.status_code, 302)
        db.session.remove()
        self.assertIs(self.get(self.a_id).in_guide, True)
        r = self.client.post(f'/channels/{self.a_id}/toggle', data={})
        self.assertEqual(r.status_code, 302)
        db.session.remove()
        self.assertIs(self.get(self.b_id).in_guide, False)
        self.assertIs(self.pc(self.a_id).in_guide, False)

    def test_the_two_answers_are_among_the_ones_with_one_writer(self):
        """tests/test_provider_channel_health.py holds every name in CHANNEL_ANSWERS to the
        one writer; a guide row left out of the tuple would be written past it unseen."""
        self.assertIn('in_guide', CHANNEL_ANSWERS)
        self.assertIn('guide_sort_order', CHANNEL_ANSWERS)
        with self.assertRaises(ValueError):
            channel_answers.store(self.get(self.a_id), on_output=False)


class ReaderTests(_Case):
    def test_the_guide_draws_one_row_as_the_lead_carrier(self):
        channel_answers.give_guide_row(self.get(self.b_id), 2)
        channel_answers.give_guide_row(self.get(self.solo_id), 1)
        db.session.commit()
        lead = self.lead_id(self.a_id)
        self.assertEqual(self.drawn(), [self.solo_id, lead])
        # And when the other account's row comes to lead, the row is drawn as that one.
        other = self.b_id if lead == self.a_id else self.a_id
        db.session.execute(text('UPDATE channels SET is_duplicate_loser = (id != :o) '
                                'WHERE id IN (:a, :b)'), {'o': other, 'a': self.a_id, 'b': self.b_id})
        db.session.commit()
        self.assertEqual(self.drawn(), [self.solo_id, other])

    def test_the_output_lists_it_once_as_the_lead_carrier(self):
        channel_answers.give_guide_row(self.get(self.b_id), 2)
        db.session.commit()
        pc_id = self.get(self.a_id).provider_channel_id
        self.assertEqual(output_feed.guide_row_of(pc_id).id, self.lead_id(self.a_id))
        self.assertIsNone(output_feed.guide_row_of(self.get(self.solo_id).provider_channel_id))
        rows = [r for r in output_feed.guide_rows(output_feed.feed_config())
                if r.kind == output_feed.KIND_CHANNEL]
        self.assertEqual([r.feed_id for r in rows], [output_feed.feed_id_for_channel(pc_id)])

    def test_the_counts_count_the_channel_once(self):
        from app import account_stats
        channel_answers.give_guide_row(self.get(self.a_id), 2)
        db.session.commit()
        self.assertEqual(db.session.query(func.count(Channel.id))
                         .filter(channel_groups.own_guide_row_expr()).scalar(), 1)
        stats = account_stats.current_stats([self.acct_a.id, self.acct_b.id], self.cfg)
        for aid in (self.acct_a.id, self.acct_b.id):
            self.assertEqual(stats[aid]['guide_rows_total'], 1)
            self.assertEqual(stats[aid]['guide_rows_fed'], 1, 'each account can feed the row')

    def test_scope_holds_every_row_of_the_stream(self):
        channel_answers.give_guide_row(self.get(self.b_id), 2)
        db.session.commit()
        scope = {cid for (cid,) in db.session.query(Channel.id).filter(
            Channel.id.in_(channel_groups.guide_scope_channel_ids()))}
        self.assertEqual(scope, {self.a_id, self.b_id})


class ConflictTests(_Case):
    def test_another_accounts_row_of_the_channel_is_no_clash(self):
        from app.routes.channels import _guide_conflicts
        channel_answers.give_guide_row(self.get(self.a_id), 2)
        db.session.commit()
        self.assertEqual(_guide_conflicts(self.get(self.b_id)), [])

    def _twin_on_the_shared_address(self):
        """A provider channel of its own on the shared stream's exact address (in the app, a
        row on a provider beside rows on none)."""
        acct_c = seed.make_account(name='harbor-three')
        twin = seed.make_channel(acct_c, name='Harbor News alt')
        twin.stream_url = twin.raw_stream_url = SHARED
        db.session.commit()
        return twin

    def test_the_address_may_be_on_a_row_that_is_not_the_lead(self):
        """Every row holding the guide row is asked, and the channel is named once."""
        from app.routes.channels import _guide_conflicts, _guide_duplicate_groups
        channel_answers.give_guide_row(self.get(self.a_id), 2)
        twin = self._twin_on_the_shared_address()
        lead = self.lead_id(self.a_id)
        loser = self.b_id if lead == self.a_id else self.a_id
        db.session.execute(text('UPDATE channels SET stream_url = :u WHERE id = :i'),
                           {'u': 'http://elsewhere.example/live/1.ts', 'i': lead})
        db.session.commit()
        self.assertEqual([c.id for c in _guide_conflicts(twin)], [loser])
        self.assertEqual(_guide_duplicate_groups(), [], 'the twin is not a guide row yet')
        channel_answers.give_guide_row(twin, 3)
        db.session.commit()
        groups = [[c.id for c in g] for g in _guide_duplicate_groups()]
        self.assertEqual(groups, [[lead, twin.id]], 'one row per channel, its lead, never both accounts\' rows')

    def test_one_channel_on_two_accounts_is_no_duplicate_group(self):
        from app.routes.channels import _guide_duplicate_groups
        channel_answers.give_guide_row(self.get(self.a_id), 2)
        db.session.commit()
        self.assertEqual(_guide_duplicate_groups(), [])

    def test_remove_duplicates_takes_the_row_from_a_stream_another_account_carries(self):
        """The dedup surface is asked to remove the channel's guide row, so it goes from the
        stream even while a second account carries it; a replacement would leave it."""
        channel_answers.give_guide_row(self.get(self.a_id), 2)
        twin = self._twin_on_the_shared_address()
        channel_answers.give_guide_row(twin, 3)
        db.session.commit()
        twin_id = twin.id
        r = self.client.post('/api/guide/channels/remove-duplicates', json={
            'removals': [{'channel_id': self.a_id, 'keep_channel_id': twin_id}], 'transfer': True})
        body = r.get_json()
        self.assertEqual(body.get('transferred'), [self.a_id], body)
        db.session.remove()
        self.assertIs(self.pc(self.a_id).in_guide, False)
        self.assertIs(self.get(self.b_id).in_guide, False)
        self.assertIs(self.get(twin_id).in_guide, True)
        self.assertEqual(self.drawn(), [twin_id])

    def test_a_different_channel_on_the_same_address_still_asks(self):
        """Two provider channels can play one address (a row on a provider beside a row on
        none): that is still two guide rows of one stream, and the person is asked."""
        from app.routes.channels import _guide_conflicts
        channel_answers.give_guide_row(self.get(self.solo_id), 2)
        acct_c = seed.make_account(name='harbor-three')
        twin = seed.make_channel(acct_c, name='Harbor Weather UK')
        twin.stream_url = twin.raw_stream_url = OTHER
        db.session.commit()
        self.assertNotEqual(twin.provider_channel_id, self.get(self.solo_id).provider_channel_id)
        self.assertEqual([c.id for c in _guide_conflicts(twin)], [self.solo_id])
        r = self.client.post(f'/api/guide/channels/{twin.id}/add', json={})
        self.assertTrue(r.get_json().get('duplicate_warning'), r.get_data(as_text=True))


class MergeRuleTests(unittest.TestCase):
    def _answers(self, **kw):
        return dict(channel_answers.DEFAULTS, **kw)

    def test_the_place_is_the_first_copys_that_is_a_guide_row(self):
        chosen, differing = channel_answers.merge([
            self._answers(), self._answers(in_guide=True, guide_sort_order=8),
            self._answers(in_guide=True, guide_sort_order=5)])
        self.assertIs(chosen['in_guide'], True)
        self.assertEqual(chosen['guide_sort_order'], 8)
        self.assertEqual(differing, ['in_guide', 'guide_sort_order'])

    def test_a_place_left_on_a_row_with_no_guide_row_is_not_read(self):
        class Row:
            notes = default_profile_id = pace_realtime = None
            test_enabled, in_guide, guide_sort_order = True, False, 3
        self.assertEqual(channel_answers.answers_of(Row())['guide_sort_order'], 0)


class FoldTests(_Case):
    def test_a_row_that_comes_to_carry_a_guide_channel_takes_the_row(self):
        channel_answers.give_guide_row(self.get(self.a_id), 4)
        db.session.commit()
        acct_c = seed.make_account(name='harbor-three')
        late = self.row(acct_c, 'Harbor News UK', SHARED)
        late.hidden_override = True
        db.session.commit()
        late_id = late.id
        self.recompute()
        self.assertIs(self.get(late_id).in_guide, True)
        self.assertEqual(self.get(late_id).guide_sort_order, 4)
        self.assertIs(self.get(late_id).hidden, False, 'the hide pass is asked about the row')
        self.assertEqual(self.drawn(), [self.lead_id(self.a_id)])
        self.assertEqual(self.disagreeing(), 0)

    def test_two_channels_that_merge_are_in_the_guide_when_either_was(self):
        """The solo channel's address becomes the shared one: its provider channel merges
        into the other, or the other into it, and the guide row survives either way."""
        channel_answers.give_guide_row(self.get(self.solo_id), 6)
        db.session.commit()
        self.get(self.solo_id).stream_url = SHARED
        db.session.commit()
        self.recompute()
        self.assertEqual(self.get(self.solo_id).provider_channel_id,
                         self.get(self.a_id).provider_channel_id)
        kept = self.pc(self.a_id)
        self.assertIs(kept.in_guide, True)
        self.assertEqual(kept.guide_sort_order, 6)
        for cid in (self.a_id, self.b_id, self.solo_id):
            self.assertIs(self.get(cid).in_guide, True)
        self.assertEqual(len(self.drawn()), 1)
        self.assertEqual(self.disagreeing(), 0)
        merged = self.events(CHANNEL_ANSWERS_MERGED)
        self.assertEqual(len(merged), 1)
        self.assertIn('Its own TV Guide row is now yes', merged[0].detail)

    def test_a_channel_left_with_no_row_leaves_the_guide(self):
        """Kept alive by something that points at it, a channel whose last row was deleted
        must not come back into the guide by itself when a sync lists the stream again."""
        channel_answers.give_guide_row(self.get(self.solo_id), 6)
        db.session.commit()
        pc_id = self.get(self.solo_id).provider_channel_id
        db.session.execute(text('DELETE FROM channels WHERE id = :i'), {'i': self.solo_id})
        db.session.commit()
        group = seed.make_group(name='Keeps it', members=[])
        from app.database import ChannelGroupMember
        db.session.add(ChannelGroupMember(group_id=group.id, provider_channel_id=pc_id))
        channel_answers.give_guide_row(self.get(self.a_id), 6)
        db.session.commit()
        self.recompute()
        kept = db.session.get(ProviderChannel, pc_id)
        self.assertIsNotNone(kept, 'the member keeps the provider channel')
        self.assertIs(kept.in_guide, False)
        self.assertEqual(kept.guide_sort_order, 0)
        self.assertIs(self.pc(self.a_id).in_guide, True, 'one with a row is left alone')

    def test_the_keep_rule_does_not_rank_a_guide_row(self):
        """Every row of a stream holds the same copy of the answer, so it decides nothing:
        the kept copy is the healthier one whichever row the person asked on."""
        db.session.execute(text('UPDATE channels SET health_score = 90 WHERE id = :i'),
                           {'i': self.b_id})
        db.session.execute(text('UPDATE channels SET health_score = 20 WHERE id = :i'),
                           {'i': self.a_id})
        db.session.commit()
        channel_answers.give_guide_row(self.get(self.a_id), 1)
        db.session.commit()
        self.recompute()
        self.assertEqual(self.lead_id(self.a_id), self.b_id)
        self.assertEqual(self.drawn(), [self.b_id])
        self.assertNotIn('in_guide', duplicate_streams._RANK_INPUTS)


class BackfillTests(_Case):
    def _owe(self, also_181=False):
        from app import migrations
        db.session.execute(text(migrations._BACKFILL_LEDGER_DDL))
        for name in [migrations._BF_GUIDE_ROWS] + ([migrations._BF_CHANNEL_ANSWERS] if also_181 else []):
            db.session.execute(
                text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) '
                     'VALUES (:n, :t)'), {'n': name, 't': '2026-12-15 00:00:00'})
        db.session.commit()
        return migrations

    def _rows_as_before_the_upgrade(self):
        """Guide flags on the rows alone, as a database that has just gained the provider
        channel's columns holds them: both accounts' rows of the stream are guide rows at
        different places, and the lone channel was one and is not any more."""
        db.session.execute(text('UPDATE channels SET in_guide = 1, guide_sort_order = 5 '
                                'WHERE id = :i'), {'i': self.a_id})
        db.session.execute(text('UPDATE channels SET in_guide = 1, guide_sort_order = 8 '
                                'WHERE id = :i'), {'i': self.b_id})
        db.session.execute(text('UPDATE channels SET in_guide = 0, guide_sort_order = 3 '
                                'WHERE id = :i'), {'i': self.solo_id})
        db.session.commit()
        db.session.expire_all()

    def test_two_guide_rows_of_one_stream_become_one_and_it_is_said(self):
        self._rows_as_before_the_upgrade()
        migrations = self._owe()
        lead = self.lead_id(self.a_id)
        channel_answers.backfill(self.cfg)
        self.assertFalse(migrations.obligation_pending(migrations._BF_GUIDE_ROWS))
        shared = self.pc(self.a_id)
        self.assertIs(shared.in_guide, True)
        self.assertEqual(shared.guide_sort_order, 5 if lead == self.a_id else 8,
                         'the place of the copy the fold keeps')
        self.assertIs(self.pc(self.solo_id).in_guide, False)
        self.assertEqual(self.pc(self.solo_id).guide_sort_order, 0,
                         'a place left behind by a row that was removed is nobody\'s answer')
        self.assertEqual(len(self.drawn()), 1)
        self.assertEqual(self.disagreeing(), 0)
        events = self.events(CHANNEL_ANSWERS_MERGED)
        self.assertEqual(len(events), 1)
        self.assertIn('position 5', events[0].detail)
        self.assertIn('position 8', events[0].detail)

    def test_one_flagged_row_gives_the_row_to_every_account(self):
        db.session.execute(text('UPDATE channels SET in_guide = 1, guide_sort_order = 5 '
                                'WHERE id = :i'), {'i': self.b_id})
        db.session.execute(text('UPDATE channels SET hidden_override = 1, hidden = 1 '
                                'WHERE id = :i'), {'i': self.a_id})
        db.session.commit()
        self._owe()
        channel_answers.backfill(self.cfg)
        self.assertIs(self.get(self.a_id).in_guide, True)
        self.assertIs(self.get(self.a_id).hidden, False, 'the stream\'s guide row protects it')
        self.assertEqual(self.pc(self.a_id).guide_sort_order, 5)
        # The account whose row gains the guide row is told so on the channel's timeline.
        events = self.events(CHANNEL_ANSWERS_MERGED)
        self.assertEqual(len(events), 1)
        self.assertIn('Its own TV Guide row is now yes', events[0].detail)

    def test_the_outputs_backfill_reads_the_rows_before_the_guide_row_is_copied(self):
        """A database crossing 179 and 182 in one upgrade: the output's switch was on the
        guide row's own row, and the other account's row holds the column's default of on.
        Read after the guide row is copied to every row, "on for any copy" would turn a
        channel a person took off the output back on. So create_app() runs the output's
        backfill first."""
        import app as app_pkg
        from app import migrations
        with open(app_pkg.__file__, encoding='utf-8') as fh:
            source = fh.read()
        self.assertLess(source.index('output_feed.backfill_provider_channels()'),
                        source.index('channel_answers.backfill(cfg)'))
        db.session.execute(text('UPDATE channels SET in_guide = 1, guide_sort_order = 5, '
                                'on_output = 0 WHERE id = :i'), {'i': self.b_id})
        db.session.execute(text('UPDATE channels SET on_output = 1 WHERE id = :i'),
                           {'i': self.a_id})
        db.session.commit()
        self._owe()
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) '
                 'VALUES (:n, :t)'),
            {'n': migrations._BF_OUTPUT_PROVIDER_CHANNELS, 't': '2026-12-15 00:00:00'})
        db.session.commit()
        output_feed.backfill_provider_channels()
        channel_answers.backfill(self.cfg)
        self.assertIs(self.pc(self.a_id).on_output, False)
        self.assertIs(self.pc(self.a_id).in_guide, True)

    def test_the_folds_hook_leaves_the_rows_alone_until_the_backfill_has_run(self):
        """While the obligation is pending the flag is only on the rows: copying a provider
        channel's empty column over a row that joins it would take the guide row away."""
        self._rows_as_before_the_upgrade()
        self._owe()
        acct_c = seed.make_account(name='harbor-three')
        self.row(acct_c, 'Harbor News UK', SHARED)
        db.session.commit()
        self.recompute()
        self.assertIs(self.get(self.a_id).in_guide, True)
        self.assertIs(self.get(self.b_id).in_guide, True)
        self.assertEqual(self.get(self.b_id).guide_sort_order, 8)

    def test_a_database_that_discharged_181_keeps_its_other_answers(self):
        """182's run reads the answers again; the ones 181 already stored come out the same
        and are not reported twice."""
        channel_answers.store(self.get(self.a_id), notes='Kept')
        db.session.commit()
        self._rows_as_before_the_upgrade()
        self._owe()
        channel_answers.backfill(self.cfg)
        self.assertEqual(self.pc(self.a_id).notes, 'Kept')
        self.assertEqual(self.get(self.b_id).notes, 'Kept')
        self._owe()
        channel_answers.backfill(self.cfg)
        self.assertEqual(len(self.events(CHANNEL_ANSWERS_MERGED)), 1)

    def test_without_an_obligation_it_does_nothing(self):
        self._rows_as_before_the_upgrade()
        channel_answers.backfill(self.cfg)
        self.assertIs(self.pc(self.a_id).in_guide, False)

    def test_the_step_registers_before_it_adds_a_column(self):
        """A crash between the two must leave an obligation with no column, never a column
        with no obligation (dev/changelog/686)."""
        from app import migrations
        conn = sqlite3.connect(':memory:')
        cur = conn.cursor()
        cur.execute('CREATE TABLE provider_channels (id INTEGER PRIMARY KEY)')
        seen = []
        real = migrations._register_backfill

        def _spy(conn_, cur_, name):
            cols = {r[1] for r in cur_.execute('PRAGMA table_info(provider_channels)').fetchall()}
            seen.append((name, 'in_guide' in cols))
            return real(conn_, cur_, name)

        migrations._register_backfill = _spy
        try:
            migrations._m182_guide_rows(conn, cur)
            migrations._m182_guide_rows(conn, cur)        # re-runnable from the top
        finally:
            migrations._register_backfill = real
        self.assertEqual(seen[0], (migrations._BF_GUIDE_ROWS, False))
        cols = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
        self.assertTrue({'in_guide', 'guide_sort_order'} <= cols)
        self.assertTrue(migrations._backfill_pending(cur, migrations._BF_GUIDE_ROWS))
        conn.close()


class ReplacementTests(_Case):
    def _replace(self, old, new):
        from app import channel_successors
        result = channel_successors.replace(old, new, {channel_successors.CARRY_GUIDE}, 'test',
                                            cfg=self.cfg)
        db.session.commit()
        return result

    def test_a_channels_only_row_hands_its_guide_row_to_the_replacement(self):
        channel_answers.give_guide_row(self.get(self.solo_id), 6)
        new = self.row(self.acct_a, 'Harbor Weather HD', 'http://streams.example/live/u/p/10.ts')
        db.session.commit()
        new_id = new.id
        self.recompute()
        self._replace(self.get(self.solo_id), self.get(new_id))
        self.assertIs(self.pc(self.solo_id).in_guide, False)
        self.assertIs(self.pc(new_id).in_guide, True)
        self.assertEqual(self.pc(new_id).guide_sort_order, 6)
        self.assertEqual(self.drawn(), [new_id])

    def test_a_stream_another_account_carries_keeps_its_guide_row(self):
        channel_answers.give_guide_row(self.get(self.a_id), 6)
        new = self.row(self.acct_a, 'Harbor News Two', 'http://streams.example/live/u/p/11.ts')
        db.session.commit()
        new_id = new.id
        self.recompute()
        self._replace(self.get(self.a_id), self.get(new_id))
        self.assertIs(self.pc(self.b_id).in_guide, True, 'account B still carries the stream')
        self.assertIs(self.pc(new_id).in_guide, True)
        self.assertEqual(self.disagreeing(), 0)

    def test_replacing_a_row_with_another_row_of_its_stream_moves_nothing(self):
        channel_answers.give_guide_row(self.get(self.a_id), 6)
        db.session.commit()
        self._replace(self.get(self.a_id), self.get(self.b_id))
        self.assertIs(self.pc(self.a_id).in_guide, True)
        self.assertEqual(self.events(CHANNEL_REMOVED_FROM_GUIDE), [])


if __name__ == '__main__':
    unittest.main()
