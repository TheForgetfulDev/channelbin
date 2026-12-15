"""A playlist that comes back with every channel under a new id, over real HTTP
(dev/docs/DESIGN-channel-successors.md sections 11 and 12, dev/changelog/1794).

The `renumber` fault keeps each channel's name and the id inside its stream URL and gives it a
new playlist id - what a playlist-rewriting service did to two prod accounts when it expired
(dev/changelog/1788). ChannelBin's unmodified `_do_sync` then makes a new row for every
channel and leaves the group members on rows no sync updates. These tests run that sync and
then the replacement: every stranded member is proposed, accepting moves it into the old one's
place with its switches, and the variant that moves the URL id too proposes nothing.

No network: the simulator listens on loopback and netguard allows in-process sockets there.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_successors as successors  # noqa: E402
from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (ChannelGroup, ChannelGroupEvent, ChannelGroupMember,  # noqa: E402
                          ChannelReplacement, GROUP_MEMBER_REPLACED)
from tests.support import seed  # noqa: E402
from tests.support.sim_sync import SimSyncCase  # noqa: E402


class RenumberTests(SimSyncCase):
    def _grouped(self, aid, n=6):
        """A synced account and one recording group of `n` of its channels, the third one's
        Recording switch off so a moved switch is visible."""
        self.assertEqual(self.sync(aid).status, 'SUCCESS')
        picks = [c for c in self.channels(aid) if c.provider_stream_id is not None][:n]
        group = seed.make_group(name='Sports', members=picks, disabled={picks[2].id})
        db.session.commit()
        return group.id, [c.id for c in picks]

    def _members(self, gid):
        return {m.channel_id: (m.position, m.recording_enabled, m.test_enabled)
                for m in ChannelGroupMember.query.filter_by(group_id=gid).all()}

    def test_a_renumbered_playlist_leaves_a_groups_channels_in_place(self):
        """A group's member is the stream, not one row of it (dev/changelog/2032): a sync
        through the fault lists every stream under a new row, and each of the group's
        channels shows as that row at once, at its old position with its switches. Nothing is
        stranded and nothing has to be accepted. (It used to strand every member until each
        proposal was accepted, DESIGN-channel-successors.md section 12.)"""
        aid = self.add_xtream()
        gid, old_ids = self._grouped(aid)
        before = self._members(gid)

        self.sim.inject('renumber', 'north-tv')
        self.assertEqual(self.sync(aid).status, 'SUCCESS')
        db.session.expire_all()

        after = self._members(gid)
        self.assertFalse(set(after) & set(old_ids),
                         'a channel still shows as a row the sync did not list')
        self.assertEqual(sorted(after.values()), sorted(before.values()))
        self.assertEqual(successors.stranded_channels(group_id=gid), [])
        self.assertEqual(ChannelGroupMember.query.filter_by(group_id=gid).count(), len(old_ids))
        self.assertIsNotNone(db.session.get(ChannelGroup, gid))

    def test_accepting_a_renumbered_rows_replacement_names_the_group_and_moves_nothing(self):
        """The old rows are still proposed (their history and guide rows are theirs to carry).
        Accepting one changes no membership: the group's timeline says the row changed."""
        aid = self.add_xtream()
        gid, old_ids = self._grouped(aid)
        before = sorted(self._members(gid).values())
        self.sim.inject('renumber', 'north-tv')
        self.assertEqual(self.sync(aid).status, 'SUCCESS')
        from app.database import Channel
        olds = [db.session.get(Channel, cid) for cid in old_ids]
        props = successors.proposals(olds)
        pairs = successors.single_match_pairs(props, olds, 'own')
        done, skipped = successors.accept_many(pairs, successors.CARRY_PIECES, cfg=load_config())
        db.session.expire_all()
        self.assertEqual((len(done), skipped), (len(old_ids), []))
        self.assertEqual(sorted(self._members(gid).values()), before)
        events = ChannelGroupEvent.query.filter_by(group_id=gid, event_type=GROUP_MEMBER_REPLACED).all()
        self.assertEqual(len(events), len(old_ids))
        self.assertIn('the same channel', events[0].detail)
        self.assertEqual(ChannelReplacement.query.count(), len(old_ids))

    def test_a_renumber_that_moves_the_url_id_too_proposes_nothing(self):
        """The fault's `url_id: new` variant: nothing on the account still names the stream,
        so each stranded member is listed with no replacement rather than guessed at."""
        aid = self.add_xtream()
        _gid, old_ids = self._grouped(aid, n=3)
        self.sim.inject('renumber', 'north-tv', url_id='new')
        self.assertEqual(self.sync(aid).status, 'SUCCESS')
        stranded = successors.stranded_channels()
        self.assertEqual(sorted(c.id for c in stranded), sorted(old_ids))
        props = successors.proposals(stranded)
        self.assertTrue(all(props[c.id] == [] for c in stranded))
        self.assertEqual(successors.single_match_pairs(props, stranded, 'own'), [])

    def test_an_m3u_panel_renumbered_through_its_cuid(self):
        """On an M3U panel the playlist's id is its CUID; a renumber there leaves a group's
        channels in place the same way: each shows as its stream's new row, none stranded."""
        aid = self.add_m3u()
        gid, old_ids = self._grouped(aid, n=3)
        self.sim.inject('renumber', 'vale-m3u')
        self.assertEqual(self.sync(aid).status, 'SUCCESS')
        db.session.expire_all()
        self.assertFalse(set(self._members(gid)) & set(old_ids))
        self.assertEqual(len(self._members(gid)), 3)
        self.assertEqual(successors.stranded_channels(), [])


if __name__ == '__main__':
    unittest.main()
