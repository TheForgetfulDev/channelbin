"""The IPTV Output page and its actions (dev/changelog/1526, mockup 53).

What the page shows in each state of the output, that the password never reaches the page's
source, and that each action is enforced by its route: taking a channel off cuts the play of
it, an account switched off cuts the plays on it and the last one cannot go off, a number of
connections above the account's own is refused. The logins themselves, the owner's own
included, are tests/test_output_feed_logins.py and tests/test_output_feed_main_login.py.
No dev/docs/BUGS.md entry: a feature.
"""
import os
import re
import sys
import unittest
from unittest import mock
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.output_pages import output_items  # noqa: E402
from tests.support.output_feed import FeedCase as _Case, feed_cfg as _cfg  # noqa: E402
from tests.support import seed  # noqa: E402

import app.output_feed as feed  # noqa: E402
import app.output_feed_view as view  # noqa: E402
from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (ChannelEvent, EPGEntry, FEED_PICTURE_CARD, FEED_PLAY_ENDED, FEED_PLAY_PICTURE,  # noqa: E402
                          FEED_PLAY_REDIRECTED, FEED_PLAY_REFUSED, OUTPUT_FEED_SWITCHED, OutputFeedPlay)

SECRET = 'sofa-remote-42'


def _region(html: str, element_id: str) -> str:
    """The markup of one card, from its id to the next card's."""
    start = html.index(f'id="{element_id}"')
    nxt = re.search(r'<(?:div|section) class="card[^"]*" id="of-', html[start + 1:])
    return html[start:start + 1 + nxt.start()] if nxt else html[start:]


class _PageCase(_Case):
    PASSWORD = SECRET

    def page(self, query=''):
        resp = self.client.get('/iptv-output' + query)
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def streams(self):
        return self.get('/player_api.php', action='get_live_streams', password=SECRET).get_json()

    def feed_cfg(self):
        return feed.feed_config(load_config())

    def post(self, path, body):
        return self.client.post(path, json=body)

    def items(self):
        return output_items(self.client)


class PageStateTests(_PageCase):
    def test_on_shows_every_card_and_its_numbers(self):
        html = self.page()
        self.assertIn('data-state="on"', html)
        self.assertIn('Channels on the output</div><div class="m-v">3</div>', html)
        self.assertIn('Nobody is watching', html)
        for card in ('of-stats', 'of-recent-short', 'of-watching', 'of-logins-short', 'of-accounts',
                     'of-connect', 'of-logins', 'of-pip', 'of-watching-all', 'of-recent', 'of-settings'):
            self.assertIn(f'id="{card}"', html)
        self.assertNotIn(' inert', html[html.index('id="of-stats"'):].split('>')[0])
        # On is a chip in the header that opens the Settings tab, where it is turned off.
        self.assertRegex(html, r'<a class="badge b-done tip-plain of-power" href="/iptv-output\?tab=settings" data-tab-go="settings"')
        self.assertNotIn('data-act="power" data-to="off"', html)

    def test_off_is_a_banner_and_what_is_offered_goes_inert(self):
        self.t.sandbox_config(_cfg(password=SECRET, enabled=False))
        html = self.page()
        self.assertIn('The IPTV output is off', html)
        self.assertIn('data-act="power" data-to="on"', html)
        self.assertNotIn('id="of-watching-all"', html)
        self.assertIn('Nobody can watch while the IPTV output is off.', _region(html, 'of-watching'))
        self.assertIn('Channels it will offer', html)
        self.assertIn(' inert', _region(html, 'of-accounts').split('>')[0])
        # What it will offer can be arranged before anything reads it (16.10).
        self.assertNotIn(' inert', html[html.index('id="of-stats"'):].split('>')[0])
        # The logins can still be changed while the output is off.
        self.assertNotIn(' inert', _region(html, 'of-logins').split('>')[0])
        self.assertNotIn(' inert', _region(html, 'of-settings'))

    def test_not_set_up_offers_a_login_and_hides_the_connection_details(self):
        from app.database import OutputFeedLogin
        OutputFeedLogin.query.delete()
        db.session.commit()
        self.t.sandbox_config(_cfg(enabled=False))
        html = self.page()
        self.assertIn('The IPTV output is not set up yet', html)
        self.assertIn('<button class="btn btn-primary" data-act="login-add">Add a login</button>', html)
        self.assertIn('id="of-logins"', html)
        self.assertNotIn('id="of-connect"', html)
        # Its plays stay listed after the last login is deleted (deleteLogin's promise).
        self.assertIn('id="of-recent"', html)

    def test_redirect_mode_says_what_it_cannot_see_and_offers_the_held_connections(self):
        self.t.sandbox_config(_cfg(password=SECRET, mode='redirect'))
        html = self.page()
        self.assertIn('In redirect mode ChannelBin cannot see who is watching a channel sent '
                      'straight to your provider.', _region(html, 'of-watching'))
        accounts = _region(html, 'of-accounts')
        self.assertIn('Recordings leave alone', accounts)
        self.assertIn('>The only one</option>', accounts)
        self.assertNotIn('Nothing records from this account', accounts)
        self.t.sandbox_config(_cfg(password=SECRET, mode='redirect', held_seats={str(self.account.id): 1}))
        self.assertEqual(_region(self.page(), 'of-accounts').count('Nothing records from this account'), 1)
        self.assertNotIn(' playing</span>', accounts)
        self.assertNotIn('IPTV players at once', _region(html, 'of-settings'))

    def test_the_menu_has_the_page_first_under_output(self):
        """The sidebar's Output group is IPTV Output, then Sports (design/standard.md §5.1,
        dev/changelog/1964), and the page lights its link."""
        html = self.page()
        side = html[html.index('<aside class="sidebar">'):html.index('</aside>')]
        group = side[side.index('data-grp="output"'):side.index('data-grp="admin"')]
        self.assertLess(group.index('>IPTV Output<'), group.index('>Sports<'))
        self.assertIn('<a class="nav-link active" href="/iptv-output">', group)


class SecretTests(_PageCase):
    def test_the_password_is_never_in_the_page_source(self):
        for block in ({}, {'mode': 'redirect'}, {'enabled': False}):
            self.t.sandbox_config(_cfg(password=SECRET, **block))
            self.assertNotIn(SECRET, self.page())

    def test_the_playlist_addresses_carry_a_slot_where_the_password_goes(self):
        html = self.page()
        self.assertIn('/get.php?username=tv&amp;password={password}&amp;type=m3u_plus', html)
        self.assertIn('/xmltv.php?username=tv&amp;password={password}', html)
        self.assertIn('data-secret-text="{password}">********</span>', html)

    def test_the_address_is_the_setting_when_one_is_set(self):
        self.t.sandbox_config(dict(_cfg(password=SECRET), flask={'public_url': 'http://192.168.1.40:5000/'}))
        html = self.page()
        self.assertIn('<span class="v" data-copy-value>http://192.168.1.40:5000</span>', html)
        self.assertNotIn("ChannelBin's address is not set", html)

    def test_no_address_set_and_opened_on_localhost_is_a_warning(self):
        self.assertIn('this page was opened at localhost', self.page())


class BehindProxyTests(_PageCase):
    """dev/docs/BUGS.md 2026-11-12: behind a reverse proxy with flask.behind_proxy off, the
    page showed http for an https address and the proxy's address for every IPTV player, and
    said nothing about why."""
    PROXIED = {'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '192.168.1.50'}

    def proxied_page(self):
        return self.client.get('/iptv-output', headers=self.PROXIED).get_data(as_text=True)

    def test_a_proxy_the_app_was_not_told_about_is_named_with_the_fix(self):
        connect = _region(self.proxied_page(), 'of-connect')
        self.assertIn('behind a reverse proxy and has not been told so', connect)
        self.assertIn('turn on "The web UI is behind a reverse proxy" in Settings', connect)
        self.assertIn('q=flask.behind_proxy', connect)
        # Named, never believed: the address is still the one the app itself can vouch for.
        self.assertIn('http://localhost', connect)
        self.assertNotIn('https://localhost', connect)

    def test_no_proxy_headers_no_notice(self):
        self.assertNotIn('reverse proxy', _region(self.page(), 'of-connect'))

    def test_a_proxy_the_app_trusts_is_not_a_problem(self):
        from app import proxy_trust
        self.t.app.config[proxy_trust.CONFIG_KEY] = proxy_trust.Policy(web=True)
        self.assertNotIn('reverse proxy', _region(self.proxied_page(), 'of-connect'))

    def test_turned_on_in_the_file_and_not_restarted_says_restart(self):
        self.t.sandbox_config(dict(_cfg(password=SECRET), flask={'behind_proxy': True}))
        connect = _region(self.proxied_page(), 'of-connect')
        self.assertIn('waits for a restart', connect)
        self.assertNotIn('has not been told so', connect)

    def test_the_app_factory_records_that_it_trusts_the_proxy(self):
        from app import proxy_trust
        self.assertFalse(proxy_trust.wired(self.t.app).web)
        self.assertEqual(view.proxy_state({}, self.PROXIED, True, True), '')
        self.assertEqual(view.proxy_state({}, self.PROXIED, False, False), view.PROXY_UNSEEN)
        self.assertEqual(view.proxy_state({'flask': {'behind_proxy': True}}, self.PROXIED, False,
                                          False), view.PROXY_RESTART)
        # On, and this request's proxy was not believed: it is not on the list.
        self.assertEqual(view.proxy_state({}, self.PROXIED, True, False), view.PROXY_UNLISTED)
        self.assertEqual(view.proxy_state({}, {}, False, False), '')


class AddressSettingTests(_PageCase):
    def save(self, value):
        return self.post('/api/settings/field', {'path': 'flask.public_url', 'value': value})

    def test_a_whole_address_is_saved_and_shown(self):
        for value in ('https://channelbin.example.com', 'http://192.168.1.1:5000', ''):
            self.assertEqual(self.save(value).status_code, 200, value)
        self.save('https://channelbin.example.com/')
        self.assertIn('https://channelbin.example.com/get.php', self.page())

    def test_an_address_with_no_scheme_or_host_is_refused_with_the_examples(self):
        for value in ('channelbin.example.com', '192.168.1.1:5000', 'ftp://channelbin.example.com',
                      'https://'):
            resp = self.save(value)
            self.assertEqual(resp.status_code, 400, value)
            self.assertIn('https://channelbin.example.com or http://192.168.1.1:5000',
                          resp.get_json()['error'])
        self.assertEqual(load_config()['flask']['public_url'], '')

    def test_both_settings_rows_show_how_to_type_it(self):
        for path in ('/settings', '/settings/notifications'):
            html = self.client.get(path).get_data(as_text=True)
            self.assertIn('https://channelbin.example.com', html, path)
            self.assertIn('http://192.168.1.1:5000', html, path)


class AddressNoticeHideTests(_PageCase):
    """dev/changelog/1648: the "ChannelBin's address is not set" notice can be hidden, by
    version, and the localhost one cannot. No dev/docs/BUGS.md entry: a feature."""
    LAN = 'http://192.168.1.40:5000'

    def lan_page(self):
        resp = self.client.get('/iptv-output', base_url=self.LAN)
        self.assertEqual(resp.status_code, 200)
        return _region(resp.get_data(as_text=True), 'of-connect')

    def hide(self, version):
        self.assertEqual(self.post(f'/api/user-prefs/{view.ADDRESS_NOTICE_PREF}',
                                   {'value': version}).status_code, 200)

    def test_the_notice_offers_hide_with_the_pref_and_version_it_stores(self):
        connect = self.lan_page()
        self.assertIn("ChannelBin's address is not set.", connect)
        self.assertIn('data-act="hide-address-notice"', connect)
        self.assertIn(f'data-pref="{view.ADDRESS_NOTICE_PREF}"', connect)
        self.assertIn(f'data-version="{view.ADDRESS_NOTICE_VERSION}"', connect)
        # The two buttons sit together at the notice's right edge (style.css .notice-btns).
        self.assertRegex(connect, r'<div class="notice-btns"><button[^>]*data-act="hide-address-notice"')

    def test_hidden_at_this_version_it_is_gone_and_the_foot_says_which_address(self):
        self.hide(view.ADDRESS_NOTICE_VERSION)
        connect = self.lan_page()
        self.assertNotIn("ChannelBin's address is not set.", connect)
        self.assertEqual(connect.count('The address is the one this page was opened on'), 1)
        self.assertIn(f'<span class="v" data-copy-value>{self.LAN}</span>', connect)

    def test_a_new_version_shows_it_again(self):
        self.hide(view.ADDRESS_NOTICE_VERSION - 1)
        self.assertIn("ChannelBin's address is not set.", self.lan_page())
        with mock.patch.object(view, 'ADDRESS_NOTICE_VERSION', view.ADDRESS_NOTICE_VERSION + 1):
            self.hide(view.ADDRESS_NOTICE_VERSION - 1)
            self.assertIn("ChannelBin's address is not set.", self.lan_page())

    def test_a_stored_value_that_is_not_a_version_shows_it(self):
        for stored in ('soon', [1]):
            self.hide(stored)
            self.assertIn("ChannelBin's address is not set.", self.lan_page(), repr(stored))

    def test_a_stored_infinity_is_not_a_version_either(self):
        # Infinity is stored as such, and int() overflows on it. The pref route refuses it now
        # (dev/changelog/2178), so the row is written as an earlier save left it.
        from app.database import UserPref
        db.session.add(UserPref(key=view.ADDRESS_NOTICE_PREF, value='Infinity'))
        db.session.commit()
        self.assertIn("ChannelBin's address is not set.", self.lan_page())

    def test_a_notice_button_sits_at_the_right_edge(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               'static', 'css', 'style.css'), encoding='utf-8') as f:
            css = f.read()
        # Grows to take the width; its basis only decides when a narrow notice wraps the
        # button under it (dev/docs/BUGS.md 2026-11-29 @ 05:14:26 PM).
        self.assertRegex(css, r'\.notice-act > :first-child \{ flex: 1( 1 [\d.]+rem)?;')

    def test_the_localhost_warning_is_never_hidden(self):
        self.hide(view.ADDRESS_NOTICE_VERSION)
        connect = _region(self.page(), 'of-connect')
        self.assertIn('this page was opened at localhost', connect)
        self.assertNotIn('hide-address-notice', connect)
        self.assertNotIn('The address is the one this page was opened on', connect)

    def test_a_set_address_has_no_notice_and_no_hidden_foot(self):
        self.hide(view.ADDRESS_NOTICE_VERSION)
        self.t.sandbox_config(dict(_cfg(password=SECRET), flask={'public_url': 'https://cb.example.com'}))
        connect = self.lan_page()
        self.assertNotIn('hide-address-notice', connect)
        self.assertNotIn('The address is the one this page was opened on', connect)
        self.assertIn("The address is ChannelBin's address from Settings.", connect)


class ChannelRowTests(_PageCase):
    def test_every_guide_row_is_listed_with_its_number_and_what_it_plays_from(self):
        expected = sorted([(feed.feed_id_of(self.alpha), 'in'),
                           (feed.feed_id_for_group(self.group.id), 'in'),
                           (feed.feed_id_of(self.beta), 'in')])
        group = self.group.name
        items = self.items()
        self.assertEqual(sorted((it['feed_id'], it['status']) for it in items.values()), expected)
        plays = items[group]['plays']
        self.assertEqual(plays['text'], 'The best of 1 channel it can play right now, of 1 in the merged channel')
        self.assertEqual(plays['channel']['name'], 'Member')
        self.assertIn('Channels on the output</div><div class="m-v">3</div>', self.page())

    def test_taking_a_row_off_is_stored_evented_and_drawn(self):
        fid = feed.feed_id_of(self.alpha)
        resp = self.post(f'/api/iptv-output/rows/{fid}', {'on': False})
        self.assertEqual(resp.get_json(), {'success': True, 'name': 'Alpha', 'on': False, 'cut': 0})
        self.assertFalse(feed.channel_on_output(self.alpha.provider_channel_id))
        self.assertEqual(ChannelEvent.query.filter_by(event_type=OUTPUT_FEED_SWITCHED).count(), 1)
        self.assertNotIn('Alpha', [s['name'] for s in self.streams()])
        html = self.page()
        self.assertEqual(self.items()['Alpha']['status'], 'off')
        self.assertIn('1 category · 1 hidden</div>', html)
        self.assertIn('Channels on the output</div><div class="m-v">2</div>', html)
        back = self.post(f'/api/iptv-output/rows/{fid}', {'on': True}).get_json()
        self.assertTrue(back['on'])
        self.assertIn('Alpha', [s['name'] for s in self.streams()])

    def test_taking_a_watched_row_off_cuts_that_play_by_name(self):
        fid = feed.feed_id_of(self.alpha)
        s = self.session(fid)
        self.assertEqual(self.items()['Alpha']['watching'], 1)
        resp = self.post(f'/api/iptv-output/rows/{fid}', {'on': False})
        self.assertEqual(resp.get_json()['cut'], 1)
        self.assertEqual((s.live, s.reason), (False, feed.REASON_TAKEN_OFF))

    def test_the_row_route_refuses_what_it_cannot_switch(self):
        fid = feed.feed_id_of(self.alpha)
        self.assertEqual(self.post(f'/api/iptv-output/rows/{fid}', {'on': 'no'}).status_code, 400)
        self.assertEqual(self.post(f'/api/iptv-output/rows/{fid}', {}).status_code, 400)
        loose = feed.feed_id_of(self.loose)
        self.assertEqual(self.post(f'/api/iptv-output/rows/{loose}', {'on': False}).status_code, 404)
        sports = feed.feed_id_for_sports(1)
        resp = self.post(f'/api/iptv-output/rows/{sports}', {'on': False})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Sports', resp.get_json()['error'])


class BlockedAccountTests(_PageCase):
    def test_a_channel_on_a_blocked_account_says_it_cannot_play(self):
        with mock.patch('app.channel_groups.blocked_account_ids_now',
                        return_value=frozenset({self.account.id})):
            html = self.page()
            items = self.items()
        self.assertEqual(items['Alpha']['status'], 'problem')
        self.assertIn('Nothing to play: its account is blocked right now.', items['Alpha']['why'])
        self.assertIn('<div class="m-v">2</div><div class="m-s">2 can\'t play · 0 low score</div>', html)
        self.assertRegex(html, r'<div class="mtile warn tip-plain"[^>]*>[^\n]*Needs attention')


class NeedsAttentionTests(_PageCase):
    """The Overview's fourth number (dev/changelog/1978): the channels a
    player gets that cannot play right now, and those that would play from a channel whose
    health score is in the failing band (health_bands.failing_threshold). No dev/docs/BUGS.md
    entry: a feature."""

    def test_a_channel_scoring_in_the_failing_band_needs_attention(self):
        html = self.page()
        self.assertIn('<div class="m-v">0</div><div class="m-s">Every channel can play</div>', html)
        self.assertNotRegex(html, r'<div class="mtile warn')
        type(self.alpha).query.filter_by(id=self.alpha.id).update({'health_score': 20.0})
        db.session.commit()
        html = self.page()
        self.assertIn('<div class="m-v">1</div><div class="m-s">0 can\'t play · 1 low score</div>', html)
        self.assertRegex(html, r'<div class="mtile warn tip-plain"[^>]*>[^\n]*Needs attention')

    def test_a_channel_never_measured_or_above_the_band_is_not_low(self):
        type(self.alpha).query.filter_by(id=self.alpha.id).update({'health_score': 50.0})
        db.session.commit()
        self.assertIn('<div class="m-s">Every channel can play</div>', self.page())
        type(self.alpha).query.filter_by(id=self.alpha.id).update({'health_score': None})
        db.session.commit()
        self.assertIn('<div class="m-s">Every channel can play</div>', self.page())

    def test_the_score_is_the_one_every_page_shows_with_its_manual_adjustment(self):
        Channel = type(self.alpha)
        Channel.query.filter_by(id=self.alpha.id).update({'health_score': 40.0, 'manual_health_adjustment': 30})
        db.session.commit()
        self.assertIn('<div class="m-s">Every channel can play</div>', self.page())
        Channel.query.filter_by(id=self.alpha.id).update({'health_score': 70.0, 'manual_health_adjustment': -40})
        db.session.commit()
        self.assertIn('0 can\'t play · 1 low score</div>', self.page())

    def test_a_channel_that_cannot_play_is_never_also_counted_low(self):
        type(self.alpha).query.filter_by(id=self.alpha.id).update({'health_score': 5.0})
        db.session.commit()
        with mock.patch('app.channel_groups.blocked_account_ids_now',
                        return_value=frozenset({self.account.id})):
            html = self.page()
        self.assertIn('2 can\'t play · 0 low score</div>', html)


class WatchingTests(_PageCase):
    def test_a_play_is_listed_with_the_program_its_guide_lists_now(self):
        now = datetime.utcnow()
        db.session.add(EPGEntry(provider_channel_id=seed.stream_of(self.alpha), title='Evening News',
                                start_time=now - timedelta(minutes=10),
                                stop_time=now + timedelta(minutes=20)))
        db.session.add(EPGEntry(provider_channel_id=seed.stream_of(self.alpha), title='Later Show',
                                start_time=now + timedelta(minutes=20),
                                stop_time=now + timedelta(minutes=80)))
        db.session.commit()
        self.session(feed.feed_id_of(self.alpha))
        html = self.page()
        watching = _region(html, 'of-watching-all')
        self.assertIn('192.168.1.23', watching)
        self.assertIn('Evening News', watching)
        self.assertNotIn('Later Show', watching)
        self.assertIn('192.168.1.23', _region(html, 'of-watching'))
        self.assertIn('Watching now</div><div class="m-v">1</div>', html)

    def test_at_the_limit_the_page_says_the_next_one_is_refused(self):
        self.t.sandbox_config(_cfg(password=SECRET, max_viewers=1))
        self.session(feed.feed_id_of(self.alpha))
        self.assertIn('which is the most allowed at once', self.page())

    def test_a_move_is_said_in_words_and_never_as_its_reason_code(self):
        """dev/docs/BUGS.md 2026-11-15 @ 03:51:40 PM: the tip printed the move's REASON_* code.
        The moves are the play's chain now (dev/changelog/2017), each stretch saying why it left."""
        s = self.session(feed.feed_id_of(self.alpha))
        s.failovers.append(('Alpha', 'Beta', feed.REASON_FFMPEG_EXITED))
        s.failovers.append(('Beta', 'Gamma', feed.REASON_CONNECT_TIMEOUT))
        s.stretches = [feed.PlayStretch(self.alpha.id, 'Alpha', self.account.id, left_reason=feed.REASON_FFMPEG_EXITED),
                       feed.PlayStretch(self.beta.id, 'Beta', self.account.id, left_reason=feed.REASON_CONNECT_TIMEOUT),
                       feed.PlayStretch(self.alpha.id, 'Alpha', self.account.id)]
        watching = _region(self.page(), 'of-watching-all')
        self.assertIn('>Moved to another channel 2 times</button>', watching)
        self.assertIn(feed.REASON_TEXT[feed.REASON_FFMPEG_EXITED], watching)
        self.assertIn(feed.REASON_TEXT[feed.REASON_CONNECT_TIMEOUT], watching)
        for code in (feed.REASON_FFMPEG_EXITED, feed.REASON_CONNECT_TIMEOUT):
            self.assertNotIn(code, watching)

    def test_a_play_names_the_channel_it_plays_from_with_its_account_login_and_host(self):
        """dev/changelog/2017: a group's row names the channel playing it, linked, its account,
        linked, and the provider login and host of the stretch open now, on both pages."""
        now = datetime.utcnow()
        db.session.add(EPGEntry(provider_channel_id=seed.stream_of(self.member), title='Member Show',
                                start_time=now - timedelta(minutes=5), stop_time=now + timedelta(minutes=25)))
        db.session.commit()
        s = self.session(feed.feed_id_for_group(self.group.id))
        s.channel_id, s.channel_name, s.account_id = self.member.id, 'Member', self.other.id
        s.stretches = [feed.PlayStretch(self.member.id, 'Member', self.other.id, host='cdn.example.test:8080',
                                        login_name='spare')]
        s._leg = s.stretches[0]
        html = self.page()
        home = self.client.get('/').get_data(as_text=True)
        for card in (_region(html, 'of-watching'), _region(html, 'of-watching-all'),
                     re.search(r'id="h-watching".*?</section>', home, re.S).group(0)):
            self.assertIn(f'<a class="name-link" href="/channels/{self.member.id}">Member</a>', card)
            self.assertIn(f'<a class="ch-pill acct-pill" href="/accounts/{self.other.id}">', card)
            self.assertIn('login spare on cdn.example.test:8080', card)
            self.assertIn('Member Show', card)

    def test_a_channel_row_playing_itself_is_not_named_twice(self):
        self.session(feed.feed_id_of(self.alpha))
        watching = _region(self.page(), 'of-watching')
        self.assertNotIn(f'<a class="name-link" href="/channels/{self.alpha.id}">', watching)
        self.assertIn(f'<a class="ch-pill acct-pill" href="/accounts/{self.account.id}">', watching)

    def test_a_group_play_offers_the_move_and_a_single_channel_says_why_not(self):
        """dev/changelog/1675: the move is offered where there is somewhere to go, and a single
        channel's menu says there is nowhere rather than leaving the action out."""
        group_play = self.session(feed.feed_id_for_group(self.group.id))
        group_play.fails_over = True
        watching = _region(self.page(), 'of-watching')
        self.assertRegex(watching, rf'data-act="move-play" data-id="{group_play.id}"[^>]*'
                                   r'data-channel="Alpha">Problem with this channel\?</button>')
        self.assertNotIn(feed.MOVE_NOWHERE_TEXT, watching)
        self.assertIn('js/play-move.js', self.page())
        feed._finish(group_play, feed.REASON_STOPPED)
        self.session(feed.feed_id_of(self.alpha))
        watching = _region(self.page(), 'of-watching')
        self.assertNotIn('data-act="move-play"', watching)
        self.assertIn(f'<button class="menu-item" disabled>{feed.MOVE_NOWHERE_TEXT}</button>', watching)

    def test_the_dashboard_names_a_play_as_this_page_does(self):
        """dev/docs/BUGS.md 2026-11-26 @ 12:53:09 AM: the dashboard's Watching now read the
        internal label, "group 3 (FS1)", where this page names the row and its kind."""
        live = self.session(feed.feed_id_for_group(self.group.id))
        live.label = f'group {self.group.id} (Game feeds)'
        ended = self.session(feed.feed_id_of(self.beta))
        ended.label = f'channel {self.beta.id} (Beta)'
        feed._finish(ended, feed.REASON_CLIENT_GONE)
        feed._note_refused(feed.feed_id_of(self.alpha), f'channel {self.alpha.id} (Alpha)',
                           '192.168.1.24', f'Nothing to play for channel {self.alpha.id} (Alpha): its account is off.')
        html = self.client.get('/').get_data(as_text=True)
        # Home draws this page's own row (_iptv_output_parts.html::watching_row); the ended
        # and refused plays are on Recent plays, not Home (dev/changelog/1992).
        card = re.search(r'id="h-watching".*?</section>', html, re.S).group(0)
        self.assertRegex(card, r'class="row-open" href="[^"]+">Game feeds</a>')
        self.assertNotIn('Nothing to play', card)
        for label in (f'group {self.group.id} (', f'channel {self.beta.id} (', f'channel {self.alpha.id} ('):
            self.assertNotIn(label, html)

    def test_the_dashboard_offers_the_same_move(self):
        group_play = self.session(feed.feed_id_for_group(self.group.id))
        group_play.fails_over = True
        html = self.client.get('/').get_data(as_text=True)
        self.assertRegex(html, rf'data-act="move-play" data-id="{group_play.id}"[^>]*'
                               r'>Problem with this channel\?</button>')
        self.assertIn('js/play-move.js', html)
        group_play.fails_over = False
        html = self.client.get('/').get_data(as_text=True)
        self.assertNotIn('data-act="move-play"', html)
        self.assertIn(feed.MOVE_NOWHERE_TEXT, html)

    def test_an_ended_play_keeps_why_it_moved_in_recent_plays(self):
        """A sports channel has no group timeline, so the play's own line is where a move's
        reason outlives the play (dev/changelog/1568)."""
        s = self.session(feed.feed_id_of(self.alpha))
        s.failovers.append(('Alpha', 'Beta', feed.REASON_FFMPEG_EXITED))
        with mock.patch.object(feed, '_queue_play') as queued:
            feed._finish(s, feed.REASON_CLIENT_GONE)
        line = queued.call_args[0][1]
        self.assertEqual(line['moves'], 1)
        self.assertIn('Moved from "Alpha" to "Beta": "Alpha" stopped delivering.', line['message'])

    def test_a_play_on_less_reserve_than_set_says_so_while_it_plays(self):
        s = self.session(feed.feed_id_of(self.alpha))
        self.assertNotIn('went out sooner than', _region(self.page(), 'of-watching-all'))
        s.ring.released_early = 5 * 1024 * 1024
        watching = _region(self.page(), 'of-watching-all')
        self.assertIn('5.0 MB went out sooner than', watching)
        self.assertIn('buffer was nearly full', watching)

    def test_stop_ends_the_play_as_stopped_from_the_page(self):
        s = self.session(feed.feed_id_of(self.alpha))
        resp = self.post(f'/api/iptv-output/plays/{s.id}/stop', {})
        self.assertEqual(resp.get_json(), {'success': True})
        self.assertEqual((s.live, s.reason), (False, feed.REASON_STOPPED))
        self.assertEqual(self.post(f'/api/iptv-output/plays/{s.id}/stop', {}).status_code, 404)
        self.assertEqual(self.post('/api/iptv-output/plays/nothing/stop', {}).status_code, 404)


class AccountTests(_PageCase):
    def allow(self, account, on):
        return self.post(f'/api/iptv-output/accounts/{account.id}', {'allow': on})

    def test_switching_an_account_off_stores_the_rest_and_its_channels_leave(self):
        resp = self.allow(self.account, False)
        self.assertEqual(resp.get_json(), {'success': True, 'name': 'Acct', 'allow': False, 'cut': 0})
        self.assertEqual(self.feed_cfg()['accounts'], [self.other.id])
        html = self.page()
        alpha = self.items()['Alpha']
        self.assertEqual(alpha['status'], 'unlisted')
        self.assertEqual(alpha['plays']['text'], 'Not on the output: every account that carries it is switched off under '
                                                 'Accounts it plays from, on the IPTV Output page\'s Overview.')
        self.assertIn('Channels on the output</div><div class="m-v">1</div>', html)

    def test_every_account_on_again_is_stored_as_the_empty_list(self):
        self.allow(self.account, False)
        self.allow(self.account, True)
        self.assertEqual(self.feed_cfg()['accounts'], [])

    def test_the_last_account_cannot_be_switched_off(self):
        self.allow(self.account, False)
        resp = self.allow(self.other, False)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('at least one account', resp.get_json()['error'])
        self.assertEqual(self.feed_cfg()['accounts'], [self.other.id])

    def test_switching_an_account_off_cuts_the_plays_on_it_by_name(self):
        s = self.session(feed.feed_id_of(self.alpha))
        self.assertEqual(self.allow(self.account, False).get_json()['cut'], 1)
        self.assertEqual((s.live, s.reason), (False, feed.REASON_ACCOUNT_OFF))
        self.assertIn(feed.REASON_ACCOUNT_OFF, feed.REASON_TEXT)

    def test_an_unknown_account_and_an_empty_change_are_refused(self):
        self.assertEqual(self.post('/api/iptv-output/accounts/9999', {'allow': False}).status_code, 404)
        self.assertEqual(self.post(f'/api/iptv-output/accounts/{self.account.id}', {}).status_code, 400)
        self.assertEqual(self.allow(self.account, 'off').status_code, 400)

    def test_connections_left_alone_are_stored_and_bounded_by_the_account(self):
        self.t.sandbox_config(_cfg(password=SECRET, mode='redirect'))
        url = f'/api/iptv-output/accounts/{self.account.id}'
        self.assertEqual(self.post(url, {'held': 1}).get_json()['held'], 1)
        self.assertEqual(feed.held_seats_map(self.feed_cfg()), {self.account.id: 1})
        over = self.post(url, {'held': 2})
        self.assertEqual(over.status_code, 400)
        self.assertIn('allows 1 connection', over.get_json()['error'])
        self.assertEqual(self.post(url, {'held': -1}).status_code, 400)
        self.assertEqual(self.post(url, {'held': 'two'}).status_code, 400)
        self.post(url, {'held': 0})
        self.assertEqual(feed.held_seats_map(self.feed_cfg()), {})


class SettingsRouteTests(_PageCase):
    """What the page's Settings card and any other caller get from /api/settings/field."""

    def field(self, leaf, value):
        return self.post('/api/settings/field', {'path': f'integrations.output_feed.{leaf}', 'value': value})

    def test_the_guide_length_help_names_the_guide_depth_that_is_set(self):
        """dev/docs/BUGS.md 2026-11-15 @ 03:51:40 PM: the help said the TV Guide's depth
        "is 3" whatever sync.epg_days_ahead was."""
        self.t.sandbox_config({**_cfg(password=SECRET), 'sync': {'epg_days_ahead': 7}})
        html = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('which is set to 7 days', html)
        self.assertNotIn('own depth is 3', html)

    def test_a_number_outside_its_bounds_is_moved_to_the_nearest_end(self):
        for leaf, (low, high) in feed.SETTING_BOUNDS.items():
            if leaf in ('buffer_mb', 'reserve_seconds'):
                continue    # the pair is also held to each other, which has its own test
            self.assertTrue(self.field(leaf, high + 1000).get_json()['success'], leaf)
            self.assertEqual(self.feed_cfg()[leaf], high, leaf)
            self.field(leaf, low - 5)
            self.assertEqual(self.feed_cfg()[leaf], low, leaf)

    def test_the_page_draws_each_number_with_the_bounds_the_route_holds(self):
        settings = _region(self.page(), 'of-settings')
        for leaf, (low, high) in feed.SETTING_BOUNDS.items():
            self.assertRegex(settings, rf'min="{low}" max="{high}" value="\d+" data-setting-path="integrations.output_feed.{leaf}"')

    def test_a_login_is_never_saved_through_settings(self):
        """Every login is a row on the IPTV Output page (dev/changelog/1781): a leaf written here
        would be turned into a login at the next start."""
        for leaf, value in (('username', 'den'), ('password', 'tv1'), ('password', '')):
            resp = self.field(leaf, value)
            self.assertEqual(resp.status_code, 400, leaf)
            self.assertIn('IPTV Output page', resp.get_json()['error'])
        self.assertNotIn('username', self.feed_cfg())
        self.assertNotIn('password', self.feed_cfg())

    def test_the_readiness_check_sends_the_user_to_the_page(self):
        from app import readiness
        check = next(c for c in readiness.CHECKS if c.id == 'output_feed')
        self.assertEqual(check.link.endpoint, 'iptv_output.page')
        self.assertIn('IPTV Output page', check.setup)
        self.assertNotIn('Settings >', check.setup)


class RecentPlaysTests(_PageCase):
    def seed_plays(self, ended, refused):
        now = datetime.utcnow()
        fid = feed.feed_id_of(self.alpha)
        for i in range(ended):
            db.session.add(OutputFeedPlay(
                kind=FEED_PLAY_ENDED, at=now - timedelta(minutes=i), first_at=now, feed_id=fid,
                label=f'channel {self.alpha.id} (Alpha)', client='192.168.1.23',
                channel_name='Alpha', message=f'Ended line {i:03d}.', seconds=600))
        for i in range(refused):
            db.session.add(OutputFeedPlay(
                kind=FEED_PLAY_REFUSED, at=now - timedelta(hours=2, minutes=i), first_at=now,
                feed_id=fid, label=f'channel {self.alpha.id} (Alpha)', client='192.168.1.44',
                message=f'Nothing to play for channel {self.alpha.id} (Alpha): refused {i:03d}.',
                count=3))
        db.session.add(OutputFeedPlay(
            kind=FEED_PLAY_ENDED, at=now - timedelta(days=feed.PLAY_LOG_DAYS + 1), first_at=now,
            feed_id=fid, label='old', message='Too old to show.'))
        db.session.commit()

    def test_a_line_reads_in_the_names_the_user_knows(self):
        self.seed_plays(1, 1)
        recent = _region(self.page(), 'of-recent')
        self.assertRegex(recent, r'Played <span>Alpha</span> for 10m')
        self.assertIn('Nothing to play: refused 000.', recent)
        self.assertIn('Asked 3 times, last at', recent)
        self.assertNotIn('Too old to show.', recent)

    def test_the_list_is_paged_and_filtered_by_kind(self):
        self.seed_plays(view.PLAYS_PER_PAGE + 5, 4)
        first = _region(self.page(), 'of-recent')
        self.assertIn(f'1-{view.PLAYS_PER_PAGE} of {view.PLAYS_PER_PAGE + 9}', first)
        self.assertIn('Ended line 000.', first)
        self.assertNotIn('refused 000', first)
        second = _region(self.page('?page=2'), 'of-recent')
        self.assertIn('refused 000', second)
        self.assertIn(f'{view.PLAYS_PER_PAGE + 1}-{view.PLAYS_PER_PAGE + 9} of', second)
        refused = _region(self.page('?plays=refused'), 'of-recent')
        self.assertEqual(refused.count('badge b-warn'), 4)
        self.assertNotIn('Ended line', refused)
        self.assertNotIn('of-pager', refused)
        # A page past the end, or a kind that is not one, lands on something real.
        self.assertIn('Ended line 000.', _region(self.page('?plays=nonsense&page=x'), 'of-recent'))
        self.assertIn('refused 000', _region(self.page('?page=99'), 'of-recent'))


class RecentPlaysLinkTests(_PageCase):
    """A Recent plays line links the channel it played and names its account, linked too, from
    the ids the line kept (dev/changelog/1638). What is gone since reads as text."""

    def add_play(self, kind, **fields):
        now = datetime.utcnow()
        db.session.add(OutputFeedPlay(kind=kind, at=now, first_at=now,
                                      feed_id=feed.feed_id_of(self.alpha),
                                      label=f'channel {self.alpha.id} (Alpha)', client='192.168.1.23',
                                      seconds=600, **fields))
        db.session.commit()
        return _region(self.page(), 'of-recent')

    def acct_pill(self, account):
        return f'<a class="ch-pill acct-pill" href="/accounts/{account.id}">'

    def test_an_ended_play_links_its_channel_and_its_account(self):
        recent = self.add_play(FEED_PLAY_ENDED, channel_id=self.alpha.id, channel_name='Alpha',
                               account_id=self.account.id)
        self.assertRegex(recent, r'Played <a class="name-link" href="/channels/%d">Alpha</a>'
                                 r'<a class="ch-pill acct-pill" href="/accounts/%d">.*?Acct</span></a> for 10m'
                         % (self.alpha.id, self.account.id))

    def test_a_redirect_links_its_channel_and_its_account(self):
        recent = self.add_play(FEED_PLAY_REDIRECTED, channel_id=self.beta.id, channel_name='Beta',
                               account_id=self.other.id)
        self.assertRegex(recent, r'To <a class="name-link" href="/channels/%d">Beta</a>'
                                 r'<a class="ch-pill acct-pill" href="/accounts/%d">.*?Other</span></a>\. ChannelBin'
                         % (self.beta.id, self.other.id))

    def test_a_deleted_channel_is_text_and_its_account_still_named(self):
        # A channel's delete clears the id from the lines naming it (detach_channel_references).
        recent = self.add_play(FEED_PLAY_ENDED, channel_id=None, channel_name='Gone channel',
                               account_id=self.account.id)
        self.assertIn('Played <span>Gone channel</span>', recent)
        self.assertNotIn('href="/channels/', recent)
        self.assertIn(self.acct_pill(self.account), recent)

    def test_a_small_window_on_its_card_says_so_with_what_the_engine_measured(self):
        """dev/docs/BUGS.md 2026-11-30: a picture-in-picture play whose small window sat on a
        card while its picture had a channel says so in Recent plays, in the engine's words."""
        message = ('The small picture (Flyers) was on its card for 20s of 33s ("Reconnecting" 20.0s). '
                   'Its stream: 9.1 MB arrived, at most 4.1s apart, 8 waits over 1s.')
        recent = self.add_play(FEED_PLAY_PICTURE, reason=FEED_PICTURE_CARD, message=message)
        self.assertIn('Small picture on its card', recent)
        self.assertIn('at most 4.1s apart, 8 waits over 1s', recent)

    def test_an_account_no_longer_there_draws_no_pill(self):
        recent = self.add_play(FEED_PLAY_ENDED, channel_id=self.alpha.id, channel_name='Alpha',
                               account_id=99999)
        self.assertIn(f'<a class="name-link" href="/channels/{self.alpha.id}">Alpha</a> for 10m', recent)
        self.assertNotIn('acct-pill', recent)

    def test_the_waiting_screen_is_neither_a_link_nor_an_account(self):
        recent = self.add_play(FEED_PLAY_ENDED, channel_id=None, channel_name=feed.SCREEN_NAME,
                               account_id=None)
        self.assertIn(f'Played <span>{feed.SCREEN_NAME}</span> for 10m', recent)
        self.assertNotIn('acct-pill', recent)
        self.assertNotIn('href="/channels/', recent)

    def test_a_refusal_names_no_channel(self):
        recent = self.add_play(FEED_PLAY_REFUSED, message='Nothing to play.', count=2)
        self.assertIn('Asked 2 times, last at', recent)
        self.assertNotIn('name-link', recent)


class SettingsPageTests(_PageCase):
    def test_the_login_is_no_longer_a_settings_row_and_the_page_is_named_there(self):
        html = self.client.get('/settings').get_data(as_text=True)
        self.assertNotIn('data-setting-path="integrations.output_feed.username"', html)
        self.assertNotIn('data-setting-path="integrations.output_feed.password"', html)
        self.assertNotIn('exactly the TV Guide', html)
        self.assertIn('href="/iptv-output"', html)

    def test_the_settings_card_saves_through_the_settings_route(self):
        settings = _region(self.page(), 'of-settings')
        for key in ('mode', 'xmltv_days', 'max_viewers', 'reserve_seconds', 'idle_seconds',
                    'max_session_hours', 'buffer_mb'):
            self.assertIn(f'data-setting-path="integrations.output_feed.{key}"', settings)
        resp = self.post('/api/settings/field', {'path': 'integrations.output_feed.max_viewers', 'value': 5})
        self.assertTrue(resp.get_json()['success'])
        self.assertIn('data-setting-path="integrations.output_feed.max_viewers" data-label="IPTV players at once"',
                      _region(self.page(), 'of-settings'))
        self.assertIn('value="5"', _region(self.page(), 'of-settings'))


class RecentPlaysChainTests(_PageCase):
    """A Recent plays line opens to the play's chain, read from its stored stretches
    (dev/changelog/2017): every channel it was on, with its account, login, host, how long, why it
    left, what was on and what the move into it passed over."""

    def add_play(self, stretches, moves=0):
        from app.database import OutputFeedPlayStretch
        now = datetime.utcnow()
        play = OutputFeedPlay(kind=FEED_PLAY_ENDED, at=now, first_at=now,
                              feed_id=feed.feed_id_for_group(self.group.id), label='group (Game feeds)',
                              client='192.168.1.23', seconds=600, moves=moves, channel_id=self.member.id,
                              channel_name='Member', account_id=self.other.id)
        db.session.add(play)
        db.session.flush()
        for pos, fields in enumerate(stretches):
            db.session.add(OutputFeedPlayStretch(play_id=play.id, position=pos, started_at=now, ended_at=now,
                                                 **fields))
        db.session.commit()
        return play

    def test_a_moved_play_opens_to_its_chain(self):
        play = self.add_play([
            dict(channel_id=self.alpha.id, channel_name='Alpha', account_id=self.account.id, login_name='main',
                 host='a.example.test', seconds=300, left_reason=feed.REASON_NO_DATA, program='Kickoff show'),
            dict(channel_id=self.member.id, channel_name='Member', account_id=self.other.id, login_name='spare',
                 host='b.example.test:8080', seconds=300, left_reason=feed.REASON_CLIENT_GONE,
                 skipped='[{"name": "Beta", "why": "Acct is at its connection limit."}]'),
        ], moves=1)
        html = self.page()
        for card in (_region(html, 'of-recent'), _region(html, 'of-recent-short')):
            self.assertIn('data-act="play-chain"', card)
            self.assertIn('moved to another channel once</button>', card)
            chain = re.search(r'<template data-chain-for="[ro]-%d">(.*?)</template>' % play.id, card, re.S).group(1)
            self.assertIn('login main on a.example.test', chain)
            self.assertIn('login spare on b.example.test:8080', chain)
            self.assertIn(feed.REASON_TEXT[feed.REASON_NO_DATA], chain)
            self.assertIn('Passed over "Beta" to get here: Acct is at its connection limit.', chain)
            self.assertIn('Kickoff show', card, 'what was on at the tune-in')
            self.assertNotIn(feed.REASON_NO_DATA, chain)

    def test_a_play_that_never_moved_names_its_login_and_host_on_its_line(self):
        self.add_play([dict(channel_id=self.member.id, channel_name='Member', account_id=self.other.id,
                            login_name='spare', host='b.example.test', seconds=600,
                            left_reason=feed.REASON_CLIENT_GONE)])
        recent = _region(self.page(), 'of-recent')
        self.assertIn('login spare on b.example.test', recent)
        self.assertNotIn('data-act="play-chain"', recent, 'nothing more to open')

    def test_a_play_written_before_stretches_were_kept_reads_as_before(self):
        self.add_play([], moves=2)
        recent = _region(self.page(), 'of-recent')
        self.assertIn('moved to another channel 2 times', recent)
        self.assertNotIn('data-act="play-chain"', recent)


if __name__ == '__main__':
    unittest.main()
