"""Tier 2 - the TV Guide's "already in the guide" warning reads the stream, not the URL.

Two accounts on one provider carry one stream under two different URLs. The add-to-guide
warning (`routes/channels.py::_guide_conflicts`), a guide row's "Duplicate of" tooltip and the
channel search's Review Duplicates (`accounts.duplicate_groups_within`) all matched on the
stream URL only, so none of them said anything about the copies that matter most. They now
read the stored fold: the same URL or the same `duplicate_cluster_id`
(`duplicate_streams.stream_sets()`, dev/docs/DESIGN-provider-streams.md section 10). Two rows
of one name on one account that are different provider streams are never merged.

And the channel page's form post, on a conflict, redirected with query parameters nothing
had read since the channel search was rebuilt, so Add to Guide did nothing and said nothing;
it now says why and adds nothing until it is confirmed.

dev/docs/BUGS.md 2026-12-05 @ 07:48:05 PM (the match) and @ 07:48:23 PM (the form post).
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.accounts import duplicate_groups_within, duplicates_within  # noqa: E402
from app.database import Channel  # noqa: E402
from app.routes.channels import _guide_conflicts  # noqa: E402


def _iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S')


class _TwoAccountsOneStream(unittest.TestCase):
    """Strong A's TSN 2 is a guide row; Strong B carries the same provider stream under its
    own URL. Strong A also has a second "TSN 2" that is a different provider stream."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.acc_a = seed.make_account(name='Strong A')
        self.acc_b = seed.make_account(name='Strong B')
        self.a = seed.make_channel(self.acc_a, stream_id=101, name='TSN 2', in_guide=True)
        self.b = seed.make_channel(self.acc_b, stream_id=202, name='TSN 2')
        self.other = seed.make_channel(self.acc_a, stream_id=303, name='TSN 2')
        self.a.stream_url = 'http://a.example.test/live/u/p/101'
        self.b.stream_url = 'http://b.example.test/live/v/q/202'
        self.other.stream_url = 'http://a.example.test/live/u/p/303'
        seed.one_stream(self.a, self.b)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()


class GuideConflictTests(_TwoAccountsOneStream):

    def test_another_accounts_copy_of_an_in_guide_stream_conflicts(self):
        self.assertEqual([c.id for c in _guide_conflicts(self.b)], [self.a.id])

    def test_a_different_stream_of_the_same_name_does_not(self):
        self.assertEqual(_guide_conflicts(self.other), [])

    def test_the_same_url_still_conflicts_without_a_cluster(self):
        self.other.stream_url = self.a.stream_url
        db.session.commit()
        self.assertEqual([c.id for c in _guide_conflicts(self.other)], [self.a.id])

    def test_the_add_route_warns_and_names_the_account(self):
        r = self.t.client.post(f'/api/guide/channels/{self.b.id}/add')
        data = r.get_json()
        self.assertTrue(data['duplicate_warning'], data)
        self.assertEqual(data['conflicting_channels'],
                         [{'id': self.a.id, 'name': 'TSN 2', 'account': 'Strong A'}])
        db.session.expire_all()
        self.assertFalse(db.session.get(Channel, self.b.id).in_guide)

    def test_add_anyway_still_adds_it(self):
        """Two guide rows of one stream stay allowed: in_guide is a person's answer."""
        r = self.t.client.post(f'/api/guide/channels/{self.b.id}/add?force=1')
        self.assertTrue(r.get_json()['success'])
        db.session.expire_all()
        self.assertTrue(db.session.get(Channel, self.b.id).in_guide)


class ChannelPageFormTests(_TwoAccountsOneStream):

    def _flashes(self, client):
        with client.session_transaction() as s:
            return list(s.get('_flashes', []))

    def test_a_conflicting_post_says_why_and_adds_nothing(self):
        c = self.t.app.test_client()
        r = c.post(f'/channels/{self.b.id}/toggle', data={'next': f'/channels/{self.b.id}'})
        self.assertEqual(r.status_code, 302)
        self.assertNotIn('dup_block', r.headers['Location'])
        flashes = self._flashes(c)
        self.assertEqual(len(flashes), 1, flashes)
        category, message = flashes[0]
        self.assertEqual(category, 'warning')
        self.assertIn('same stream as TSN 2 (Strong A)', message)
        db.session.expire_all()
        self.assertFalse(db.session.get(Channel, self.b.id).in_guide)

    def test_a_confirmed_post_adds_it(self):
        c = self.t.app.test_client()
        c.post(f'/channels/{self.b.id}/toggle',
               data={'next': f'/channels/{self.b.id}', 'confirm': '1'})
        db.session.expire_all()
        self.assertTrue(db.session.get(Channel, self.b.id).in_guide)

    def test_the_page_hands_its_conflicts_to_the_script(self):
        html = self.t.client.get(f'/channels/{self.b.id}').get_data(as_text=True)
        self.assertIn('guideConflicts: [{"account": "Strong A", "name": "TSN 2"}]', html)
        self.assertIn('data-guide-add', html)
        clean = self.t.client.get(f'/channels/{self.other.id}').get_data(as_text=True)
        self.assertIn('guideConflicts: []', clean)


class DuplicateGroupsTests(_TwoAccountsOneStream):

    def test_copies_on_two_accounts_are_one_group(self):
        groups = duplicate_groups_within([self.a, self.b, self.other])
        self.assertEqual([[c.id for c in g] for g in groups], [[self.a.id, self.b.id]])

    def test_the_tooltip_names_the_other_accounts_copy(self):
        titles = duplicates_within([self.a, self.b, self.other])
        self.assertEqual(titles[self.b.id], 'Duplicate of: TSN 2 (Strong A)')
        self.assertNotIn(self.other.id, titles)

    def test_review_duplicates_offers_in_guide_copies(self):
        self.b.in_guide = True
        db.session.commit()
        html = self.t.client.get('/channels').get_data(as_text=True)
        self.assertIn('id="review-dup-btn"', html)

    def test_one_stream_in_the_guide_through_two_accounts_is_one_row(self):
        """Both accounts' rows of one stream switched into the guide are one provider channel
        and so one row of the grid (dev/changelog/2039), with no other row to be a duplicate
        of. Until dev/changelog/2042 this fixture gave the two rows a cluster id and a
        provider channel each, a state the fold never stores, and the grid drew both."""
        self.b.in_guide = True
        db.session.commit()
        start = datetime.utcnow().replace(microsecond=0)
        r = self.t.client.get(f'/api/guide/epg?start={_iso(start)}'
                              f'&end={_iso(start + timedelta(hours=3))}')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        rows = {row['id']: row for row in r.get_json()['channels']}
        shown = [cid for cid in rows if cid in (self.a.id, self.b.id)]
        self.assertEqual(len(shown), 1, rows)
        self.assertIsNone(rows[shown[0]]['duplicate_title'])


if __name__ == '__main__':
    unittest.main()
