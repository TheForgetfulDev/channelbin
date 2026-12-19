"""A channel guided by a key the user set has a guide (dev/docs/BUGS.md 2026-12-02).

A playlist entry with no tvg-id can still have a full guide: the user set a key for it, or
accepted a name match (dev/changelog/1105). Every "does this channel have a guide" question
is asked of the listings held and of the channel's keys (epg_sources.channel_key() over
key_answers()), never of `Channel.epg_channel_id` alone:

  - KeyedChannelPageTests: the channel page shows What's On, loads the guide row's script,
    names the key in use on the stream card, and offers "Always use this source" rather
    than "Use this source" on the source already in use.
  - KeyedGapTests: un-hiding a keyed channel reports the empty guide it is left with, on the
    channel page and through both hide doors; a provider id the user stopped using is not
    a key, so it reports none.

No network: every feed is a local byte string (CLAUDE.md §Testing).
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.accounts import import_source  # noqa: E402
from app.database import Channel, EpgSource, EPG_KEY_ORIGIN_NAME_MATCH  # noqa: E402
from app.epg_sources import keyed_channel_ids, set_channel_key  # noqa: E402
from tests.test_epg_sources import CFG, REAL, _Fixture, _schedule, _xmltv  # noqa: E402

NO_ID_NOTE = 'No source read by an account that carries this channel has a key for it'


class _Keyed(_Fixture):
    """`keyed` has no tvg-id and an accepted name-match key, `hornets.test`, with listings;
    `bare` has no tvg-id and no key."""

    def setUp(self):
        super().setUp()
        self.t.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.t.app.test_client()
        self.keyed = self._channel('NBA: CHARLOTTE HORNETS', '')
        self.bare = self._channel('No Guide', '')
        self._set_key(self.keyed, 'hornets.test')
        import_source(self.src, _xmltv(_schedule('hornets.test', REAL)), epg_days=3, cfg=CFG)
        db.session.expire_all()

    def _set_key(self, ch, key, **kw):
        set_channel_key(db.session.get(Channel, ch.id), db.session.get(EpgSource, self.src.id),
                        key, case_sensitive=False, **kw)
        db.session.commit()

    def _page(self, ch):
        channel_id = ch.id
        db.session.remove()
        r = self.client.get(f'/channels/{channel_id}')
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)


class KeyedChannelPageTests(_Keyed):

    def test_whats_on_shows_the_guide_for_a_channel_with_no_tvg_id(self):
        html = self._page(self.keyed)
        self.assertNotIn(NO_ID_NOTE, html)
        self.assertNotIn('No EPG channel ID', html)
        self.assertIn('id="guide-toolbar"', html)
        self.assertIn('const GUIDE_CONFIG', html,
                      "the guide row's script loads whenever the channel has listings")

    def test_the_stream_card_names_the_key_in_use_and_the_count(self):
        html = self._page(self.keyed)
        self.assertIn('Guide key: <code>hornets.test</code> in', html)
        self.assertIn('3 programs in database', html)

    def test_a_channel_with_no_key_anywhere_still_says_so(self):
        html = self._page(self.bare)
        self.assertIn(NO_ID_NOTE, html)
        self.assertIn('No guide key', html)
        self.assertNotIn('const GUIDE_CONFIG', html)

    def test_a_keyed_channel_waiting_for_listings_says_it_is_matched(self):
        self._set_key(self.bare, 'later.test', origin=EPG_KEY_ORIGIN_NAME_MATCH)
        html = self._page(self.bare)
        self.assertNotIn(NO_ID_NOTE, html)
        self.assertIn('This channel is matched', html)

    def test_the_active_source_offers_to_pin_it_not_to_use_it(self):
        html = self._page(self.keyed)
        self.assertIn('Always use this source', html)
        self.assertNotIn('>Use this source<', html,
                         'the source already in use is never offered as a step to take')

    def test_another_covering_source_still_offers_use_this_source(self):
        ext = self._second_source()
        set_channel_key(db.session.get(Channel, self.keyed.id), db.session.get(EpgSource, ext.id),
                        'hornets.test', case_sensitive=False)
        db.session.commit()
        import_source(ext, _xmltv(_schedule('hornets.test', ['A', 'B', 'C'])),
                      epg_days=3, cfg=CFG)
        html = self._page(self.keyed)
        self.assertIn('Always use this source', html)
        self.assertIn('>Use this source<', html)

    def test_each_source_row_offers_its_actions_in_its_menu(self):
        """The Guide tab's rows carry what their buttons did in one menu each, a key's Set key
        included (mockup 102, dev/changelog/2103)."""
        html = self._page(self.keyed)
        card = html[html.index('id="cd-guide"'):]
        card = card[:card.index('</section>')]
        menus = re.findall(r'<div class="menu pop-left">(.*?)</div>', card, re.S)
        self.assertTrue(menus)
        self.assertIn('data-act="epg-override"', menus[0])
        self.assertIn('>Always use this source</button>', menus[0])
        self.assertIn('data-act="epg-key-set"', menus[0])
        self.assertIn('Set key&hellip;</button>', menus[0])
        self.assertNotIn('class="btn btn-sm" data-act="epg-', card)


class KeyedGapTests(_Keyed):

    def test_keyed_channel_ids_reads_keys_not_the_column(self):
        provider = self._channel('Provider Id', 'provider.test')
        self.assertEqual(keyed_channel_ids([self.keyed, self.bare, provider]),
                         {self.keyed.id, provider.id})

    def test_the_single_door_reports_the_gap_for_a_keyed_channel(self):
        self.client.post(f'/channels/{self.keyed.id}/hide', json={'override': True})
        body = self.client.post(f'/channels/{self.keyed.id}/hide',
                                json={'override': None}).get_json()
        self.assertFalse(body['hide']['hidden'])
        self.assertTrue(body['hide']['epg_gap'],
                        'a keyed channel is filled in by its next sync, so its gap is reported')
        self.assertIn('No guide data is stored for this channel', self._page(self.keyed))

    def test_the_bulk_door_counts_a_keyed_channel(self):
        ids = [self.keyed.id, self.bare.id]
        self.client.post('/api/channels/hide', json={'channel_ids': ids, 'override': True})
        body = self.client.post('/api/channels/hide',
                                json={'channel_ids': ids, 'override': None}).get_json()
        self.assertEqual(body['epg_gap'], 1, 'the keyed channel counts; the bare one has no key')

    def test_a_provider_id_the_user_stopped_using_is_no_gap_on_the_single_door(self):
        ch = self._channel('Ignored', 'ignored.test')
        self._set_key(ch, None, ignore_provider_id=True)
        body = self.client.post(f'/channels/{ch.id}/hide',
                                json={'override': False}).get_json()
        self.assertFalse(body['hide']['epg_gap'], 'no sync fills in a channel with no key')
        self.assertEqual(keyed_channel_ids([db.session.get(Channel, ch.id)]), set())


if __name__ == '__main__':
    unittest.main()
