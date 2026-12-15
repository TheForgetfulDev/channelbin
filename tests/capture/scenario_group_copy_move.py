"""A channel group's member whose account's stream server starts refusing its login is
recorded through another account's copy of the same provider stream, before the group moves
to its next member (dev/docs/DESIGN-provider-streams.md 8.1, dev/changelog/1891).

One backend, two accounts on it, each with its own login and its own stream host. The group
holds two channels of the first account and nothing of the second. The connection to the
group's best member closes, and its host then refuses the first account's login (401) while
the same stream goes on playing for the second account on the other host. A refusal is the
account's trouble, never the stream's, so the group does not move to its other member, a
different channel: it takes the second account's row of the same stream, which is the same
member carried by another account (a member is a provider channel, dev/changelog/2032), and
the file is one channel from start to finish.

A characterization of the move, not a guard for one past defect.
"""
import json
import unittest

from app import account_links as links
from app import db, duplicate_streams
from app.database import (CHANNEL_FAILOVER_HEALTH_OBSERVATION, GROUP_FAILOVER,
                          REC_STATUS_COMPLETED, SCOPE_ACCOUNT, Channel, ChannelEvent)
from sim import answer_key as ak

from .support import BURST, CAPTURE_LOOPS, CHANNEL_LOOP, KEYFRAME_SECONDS, CaptureCase, Chan, at

# The provider behavior this scenario injects, read by dev/tools/testbench.py's scenario list.
PROVIDER_BEHAVIORS = ('wrong_reseller_login',)

REED, FERN = ('reeduser', 'reedpass1'), ('fernuser', 'fernpass1')

ONE_PROVIDER_TWO_ACCOUNTS = {
    'seed': 37,
    'backends': [
        {'name': 'cove', 'channels': 8, 'stream_hosts': 2, 'content': CHANNEL_LOOP,
         'burst_seconds': 4.0, 'radio_share': 0.0, 'no_id_share': 0.0},
    ],
    'panels': [
        {'name': 'cove-tv', 'backend': 'cove', 'url_shape': {'bare': 1.0}},
        {'name': 'cove-two', 'backend': 'cove', 'url_shape': {'bare': 1.0}},
    ],
    'logins': [
        {'backend': 'cove', 'username': REED[0], 'password': REED[1],
         'panels': ['cove-tv'], 'max_connections': 1},
        {'backend': 'cove', 'username': FERN[0], 'password': FERN[1],
         'panels': ['cove-two'], 'max_connections': 1},
    ],
}


class GroupCopyMoveScenario(CaptureCase):
    world_source = ONE_PROVIDER_TWO_ACCOUNTS
    loops = CAPTURE_LOOPS

    def _rows(self):
        """(the member, its copy on the second account, the group's other member, the
        first stream host). Each account's rows are put on its own stream host, with the
        accounts on one provider so the duplicate fold makes the two rows of a stream one."""
        h1, h2 = self.world.backends['cove'].stream_host_names()
        member, copy = self.channel('cove-tv'), self.channel('cove-two')
        other = self.channel('cove-tv', 1)
        self.assertEqual(member.stream_id, copy.stream_id)
        self.assertNotEqual(member.stream_id, other.stream_id)

        def _place():
            for chan, host, (user, password) in ((member, h1, REED), (copy, h2, FERN),
                                                 (other, h1, REED)):
                row = db.session.get(Channel, chan.id)
                row.stream_url = row.raw_stream_url = self.sim.url(
                    host, f'/{user}/{password}/{chan.stream_id}')
                row.provider_stream_id = str(chan.stream_id)
            db.session.commit()

        _place()
        links.create_provider('Cove', [member.account_id, copy.account_id])
        duplicate_streams.recompute_and_commit()
        db.session.remove()
        rows = [db.session.get(Channel, c.id) for c in (member, copy, other)]
        self.assertIsNotNone(rows[0].duplicate_cluster_id)
        self.assertEqual(rows[0].duplicate_cluster_id, rows[1].duplicate_cluster_id,
                         'the two rows are not one stream, so the scenario proves nothing')
        return [Chan(r.id, r.stream_id, r.stream_url, r.account_id) for r in rows], h1

    def test_a_refused_login_moves_the_group_to_its_members_copy_on_another_account(self):
        (member, copy, other), h1 = self._rows()
        group = self.group([member, other])
        label = self.label(member.id)
        # The first connection closes 3 MB in, and from then the first host serves only the
        # second account's login: every reopen by the first account is a 401, on the
        # group's other member too. A connection fault reaches only connections opened
        # after it, so the close is set before the start and the refusal once the capture
        # is under way.
        self.sim.inject('close_mid_stream', label, after_bytes=3_000_000, times=1)
        rid = self.record(group=group, seconds=45)
        self.wait_capturing(rid, 30, min_bytes=300_000)
        self.sim.inject('wrong_reseller_login', h1, accepts=[FERN[0]], start=at(-1),
                        end=at(600))
        rec = self.finish(rid, 180)

        self.assertEqual(rec.status, REC_STATUS_COMPLETED, self.event_types(rid))
        self.assertEqual(rec.channel_id, copy.id,
                         'the group did not record its member through the other account')
        self.assertEqual(rec.group_id, group.id)
        move = self.assertEvent(rid, GROUP_FAILOVER)
        extra = json.loads(move.extra_data)
        self.assertTrue(extra.get('stream_copy'), move.detail)
        self.assertEqual(extra['scope'], SCOPE_ACCOUNT, move.detail)
        self.assertIs(extra['to_member'], True, move.detail)
        self.assertIn("That is the account's trouble, not the stream's", move.detail)
        self.assertNotIn('not a channel of the group', move.detail)
        # The member is scored for its account alone, and the copy takes nothing from it.
        db.session.remove()
        [obs] = ChannelEvent.query.filter_by(
            channel_id=member.id, event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION).all()
        self.assertEqual(json.loads(obs.extra_data)['scope'], SCOPE_ACCOUNT)
        self.assertEqual(ChannelEvent.query.filter_by(
            channel_id=copy.id, event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION).count(), 0)

        answer = self.answer(rid)
        self.assertNoProblems(answer)
        self.assertAgrees(answer, self.claims(rid))
        # One provider stream from start to finish, through two accounts: never the
        # group's other member.
        self.assertEqual(set(answer.channels), {label})
        self.assertLessEqual({x.reason for x in answer.lost},
                             {ak.REASON_REFUSED, ak.REASON_NOT_SENT, ak.REASON_NOT_RECORDED},
                             answer.describe())
        self.assertLessEqual(answer.repeated_seconds, BURST + KEYFRAME_SECONDS,
                             answer.describe())
        segment_channels = [s.channel_id for s in self.segments(rid)]
        self.assertEqual(segment_channels[0], member.id)
        self.assertEqual(segment_channels[-1], copy.id)
        self.assertNotIn(other.id, segment_channels)

        joined = self.answer_joined(rid)
        self.assertNoProblems(joined)
        self.assertEqual(set(joined.channels), {label})


if __name__ == '__main__':
    unittest.main()
