"""Group suggestions do not read a shared or ignored provider guide id as "the same channel".

dev/docs/BUGS.md 2026-12-07 (dev/changelog/1937). suggest_candidates() scored two channels
carrying the same non-empty epg_channel_id as a strong match, so the unrelated channels a
provider put on one id (BBC 3, ITV London and HGTV +1 on `TS`, dev/changelog/1716) all
suggested each other as copies of one channel, and went on doing so after the user stopped
using that id for them.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
    python3 -m unittest tests.test_group_suggest_shared_ids
"""
import unittest
from datetime import datetime

from sqlalchemy import event

from app import db, epg_sources
from app.channel_groups import suggest_candidates
from app.database import (EPG_FINDING_SHARED_ID, EPG_KEY_IGNORED, EPG_KEY_ORIGIN_MANUAL,
                          EpgChannelKey, EpgFinding)
from tests.support import seed
from tests.support.app import make_test_app


class _Base(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.acct = seed.make_account(name='Shared Co')
        self.other = seed.make_account(name='Elsewhere')
        self.src = seed.make_epg_source(self.acct)
        self.other_src = seed.make_epg_source(self.other)

        def ch(acct, name, epg):
            c = seed.make_channel(acct, name=name)
            c.epg_channel_id = epg
            return c

        self.bbc = ch(self.acct, 'BBC Three', 'TS')
        self.itv = ch(self.acct, 'ITV London', 'TS')
        self.hgtv = ch(self.acct, 'HGTV +1', 'TS')
        # Another account's channel on the same spelling: its id was never found shared.
        self.far = ch(self.other, 'Tennis Station', 'TS')
        self.fs1 = ch(self.acct, 'Fox Sports 1', 'fs1.us')
        self.fs1_alt = ch(self.acct, 'FS1 Alternate', 'fs1.us')
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _find_shared(self):
        db.session.add(EpgFinding(account_id=self.acct.id, source_id=self.src.id,
                                  kind=EPG_FINDING_SHARED_ID, subject='TS', count=3,
                                  found_at=datetime.utcnow()))
        db.session.commit()

    def _ignore(self, channel):
        db.session.add(EpgChannelKey(provider_channel_id=seed.stream_of(channel), source_id=self.src.id,
                                     key=channel.epg_channel_id, origin=EPG_KEY_ORIGIN_MANUAL,
                                     status=EPG_KEY_IGNORED))
        db.session.commit()

    def _all(self):
        return [self.bbc, self.itv, self.hgtv, self.far, self.fs1, self.fs1_alt]

    def _suggested(self, channel):
        data = self.t.client.get(f'/api/channel-groups/suggest?channel_id={channel.id}').get_json()
        return {r['channel_id']: r['reason'] for r in data['results']}


class NotIdentityTests(_Base):

    def test_no_finding_and_no_ignore_flags_nothing(self):
        self.assertEqual(epg_sources.provider_ids_not_identity(self._all(), False), set())

    def test_an_id_found_shared_flags_that_accounts_channels_on_it(self):
        self._find_shared()
        self.assertEqual(epg_sources.provider_ids_not_identity(self._all(), False),
                         {self.bbc.id, self.itv.id, self.hgtv.id})

    def test_an_ignored_id_flags_the_channel_that_ignored_it(self):
        self._ignore(self.fs1_alt)
        self.assertEqual(epg_sources.provider_ids_not_identity(self._all(), False),
                         {self.fs1_alt.id})

    def test_an_ignore_of_an_id_the_provider_has_since_changed_is_not_in_force(self):
        self._ignore(self.fs1_alt)
        self.fs1_alt.epg_channel_id = 'fs1.alt'
        db.session.commit()
        self.assertEqual(epg_sources.provider_ids_not_identity(self._all(), False), set())

    def test_it_costs_the_same_queries_for_two_channels_or_six(self):
        self._find_shared()
        self._ignore(self.fs1_alt)

        def count(channels):
            seen = []

            def _on(conn, cursor, statement, *_):
                seen.append(statement)
            event.listen(db.engine, 'before_cursor_execute', _on)
            try:
                epg_sources.provider_ids_not_identity(channels, False)
            finally:
                event.remove(db.engine, 'before_cursor_execute', _on)
            return len(seen)

        rows = self._all()
        for r in rows:
            r.epg_channel_id, r.account_id, r.id  # loaded before the count
        self.assertEqual(count(rows[:2]), count(rows))


class PureMatchTests(_Base):

    def test_neither_side_of_an_id_match_may_be_flagged(self):
        got = suggest_candidates(self.bbc, self._all(), {})
        self.assertEqual({c.id for c, _r, _s in got}, {self.itv.id, self.hgtv.id, self.far.id})
        got = suggest_candidates(self.bbc, self._all(), {}, epg_id_not_identity={self.itv.id})
        self.assertEqual({c.id for c, _r, _s in got}, {self.hgtv.id, self.far.id})
        got = suggest_candidates(self.bbc, self._all(), {}, epg_id_not_identity={self.bbc.id})
        self.assertEqual(got, [])

    def test_a_flagged_pair_still_matches_by_name(self):
        twin = seed.make_channel(self.other, name='BBC Three')
        twin.epg_channel_id = 'TS'
        db.session.commit()
        got = suggest_candidates(self.bbc, [self.bbc, twin], {},
                                 epg_id_not_identity={self.bbc.id, twin.id})
        self.assertEqual([(c.id, r) for c, r, _s in got], [(twin.id, 'name')])


class SuggestRouteTests(_Base):

    def test_before_the_check_finds_it_a_shared_id_still_suggests(self):
        """Characterization: nothing has judged the id yet, so it is read as any id is."""
        self.assertEqual(set(self._suggested(self.bbc)), {self.itv.id, self.hgtv.id, self.far.id})

    def test_a_shared_id_suggests_none_of_its_channels(self):
        self._find_shared()
        self.assertEqual(self._suggested(self.bbc), {})
        self.assertEqual(self._suggested(self.far), {})

    def test_an_ordinary_id_still_suggests(self):
        self._find_shared()
        self.assertEqual(self._suggested(self.fs1), {self.fs1_alt.id: 'epg_id'})

    def test_a_channel_that_stopped_using_its_id_is_not_suggested_by_it(self):
        self._ignore(self.fs1_alt)
        self.assertEqual(self._suggested(self.fs1), {})
        self.assertEqual(self._suggested(self.fs1_alt), {})

    def test_a_group_seed_reads_the_same_answer(self):
        self._find_shared()
        grp = seed.make_group(name='Brits', members=[self.bbc], in_guide=False)
        db.session.commit()
        data = self.t.client.get(f'/api/channel-groups/suggest?group_id={grp.id}').get_json()
        self.assertEqual(data['results'], [])


del _Base

if __name__ == '__main__':
    unittest.main()
