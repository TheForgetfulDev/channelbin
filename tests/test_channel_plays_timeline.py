"""IPTV output plays on the channel and account pages (dev/changelog/2020).

  - A channel's Activity timeline lists each play it served, its own stretch only: the play's
    row, the provider login and host, how long, why it left, under an "IPTV output plays" chip.
    A play still running is there from memory, a redirect-mode tune-in is there and says
    ChannelBin cannot see its end, and an ended play kept before stretches were is there whole
    when it never moved and streamed from a provider - one that moved, or streamed nothing, is
    not, since nothing says it was this channel's.
  - The account page's Logins card names and links what holds each login's seats right now,
    and counts them from the same read: a recording, a health test, an IPTV player and the
    channel it plays, a holder that came through another account sharing the login.

  python3 -m unittest tests.test_channel_plays_timeline
"""
import os
import sys
import time
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support import seed  # noqa: E402

import app.connection_limits as connlim  # noqa: E402
import app.output_feed as feed  # noqa: E402
from app import db  # noqa: E402
from app import account_links as links  # noqa: E402
from app.database import (FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, OutputFeedPlay,  # noqa: E402
                          OutputFeedPlayStretch)

FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        add_login('tv', 'tv-secret')
        self.client = self.t.app.test_client()
        self.acct = seed.make_account('skyline-acct', max_connections=1)
        self.other = seed.make_account('harbor-acct', max_connections=1)
        self.a = seed.make_channel(self.acct, name='Channel Six')
        self.b = seed.make_channel(self.other, name='Channel Nine')
        db.session.commit()

    def play(self, kind=FEED_PLAY_ENDED, channel=None, moves=0, account_seconds=None, minutes_ago=60,
             label='channel 1 (NFL 10)', client='10.0.0.7'):
        at = datetime.utcnow() - timedelta(minutes=minutes_ago)
        row = OutputFeedPlay(kind=kind, at=at, first_at=at - timedelta(minutes=30),
                             feed_id=999999, label=label, client=client, feed_login='tv',
                             channel_id=channel.id if channel else None,
                             channel_name=channel.name if channel else None,
                             account_id=channel.account_id if channel else None,
                             reason=feed.REASON_CLIENT_GONE if kind == FEED_PLAY_ENDED else None,
                             seconds=1800, moves=moves, account_seconds=account_seconds)
        db.session.add(row)
        db.session.flush()
        return row

    def stretch(self, play, position, channel, login, host, left, program=None):
        start = play.first_at + timedelta(minutes=10 * position)
        db.session.add(OutputFeedPlayStretch(
            play_id=play.id, position=position, channel_id=channel.id, channel_name=channel.name,
            account_id=channel.account_id, login_name=login, host=host, started_at=start,
            ended_at=start + timedelta(minutes=10), seconds=600, left_reason=left, program=program))

    def page(self, channel, hist=None):
        q = f'&hist={hist}' if hist else ''
        resp = self.client.get(f'/channels/{channel.id}?timeline_per_page=all{q}')
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    @staticmethod
    def timeline(html):
        start = html.index('id="cd-timeline"')
        return html[start:html.index('data-section=', start)]


class ChannelTimelineTests(_Case):
    def test_each_channel_shows_only_its_own_stretch_of_a_play_that_moved(self):
        p = self.play(moves=1, account_seconds='{"1": 600, "2": 600}')
        self.stretch(p, 0, self.a, 'skyline-main', 'cdn.skyline.test:8080', feed.REASON_NO_DATA,
                     program='Chiefs at Bengals')
        self.stretch(p, 1, self.b, 'harbor-spare', 'edge.harbor.test', feed.REASON_CLIENT_GONE)
        db.session.commit()
        on_a = self.timeline(self.page(self.a))
        self.assertIn('IPTV output play', on_a)
        self.assertIn('login skyline-main on cdn.skyline.test:8080', on_a)
        self.assertIn('On: Chiefs at Bengals', on_a)
        self.assertIn('Left it: ' + feed.REASON_TEXT[feed.REASON_NO_DATA], on_a)
        self.assertIn('the play changed channel once', on_a)
        self.assertNotIn('harbor-spare', on_a, "the other channel's stretch is that channel's")
        on_b = self.timeline(self.page(self.b))
        self.assertIn('login harbor-spare on edge.harbor.test', on_b)
        self.assertNotIn('skyline-main', on_b)

    def test_the_plays_have_a_chip_of_their_own(self):
        p = self.play(account_seconds='{"1": 600}')
        self.stretch(p, 0, self.a, 'skyline-main', 'cdn.skyline.test', feed.REASON_CLIENT_GONE)
        db.session.commit()
        html = self.page(self.a)
        self.assertIn('IPTV output plays', html)
        self.assertIn('IPTV output play', self.timeline(self.page(self.a, hist='plays')))
        self.assertNotIn('skyline-main', self.timeline(self.page(self.a, hist='tests')))

    def test_a_running_play_is_on_the_timeline_from_memory(self):
        s = feed.RelaySession(
            id='live-1', feed_id=feed.feed_id_of(self.a), label=f'channel {self.a.id} (x)',
            client='10.0.0.9', group_id=None, channel_id=self.a.id, channel_name=self.a.name,
            account_id=self.acct.id, ring=feed.Ring(feed.READ_CHUNK * 2, 0),
            started_mono=time.monotonic(), app=self.t.app)
        leg = feed.PlayStretch(self.a.id, self.a.name, self.acct.id, host='cdn.live.test',
                               login_name='live-login', started_at=datetime.utcnow(),
                               started_mono=time.monotonic())
        s.stretches.append(leg)
        s._leg = leg
        s.state = feed.STATE_STREAMING
        with feed._lock:
            feed._sessions[s.id] = s
        html = self.timeline(self.page(self.a))
        self.assertRegex(html, r'b-running[^>]*>\s*Playing\s*<')
        self.assertIn('login live-login on cdn.live.test', html)
        self.assertIn('Watching now', html)
        self.assertNotIn('IPTV output play', self.timeline(self.page(self.b)))

    def test_a_running_play_that_moved_on_links_watching_now_from_the_channel_it_left(self):
        s = feed.RelaySession(
            id='live-2', feed_id=feed.feed_id_of(self.a), label='x', client='10.0.0.10',
            group_id=None, channel_id=self.b.id, channel_name=self.b.name, account_id=self.other.id,
            ring=feed.Ring(feed.READ_CHUNK * 2, 0), started_mono=time.monotonic(), app=self.t.app)
        left = feed.PlayStretch(self.a.id, self.a.name, self.acct.id, host='cdn.left.test',
                                login_name='left-login', started_at=datetime.utcnow() - timedelta(minutes=5),
                                seconds=300.0, left_reason=feed.REASON_NO_DATA)
        now = feed.PlayStretch(self.b.id, self.b.name, self.other.id, started_at=datetime.utcnow(),
                               started_mono=time.monotonic())
        s.stretches.extend([left, now])
        s._leg = now
        s.state = feed.STATE_STREAMING
        with feed._lock:
            feed._sessions[s.id] = s
        html = self.timeline(self.page(self.a))
        self.assertIn('login left-login on cdn.left.test', html)
        self.assertNotRegex(html, r'b-running[^>]*>\s*Playing\s*<', 'it left this channel')
        self.assertIn('href="/iptv-output">Watching now', html, 'the play is only in Watching now')
        self.assertIn('Left it: ' + feed.REASON_TEXT[feed.REASON_NO_DATA], html)

    def test_the_rows_renderer_draws_a_play_entry_too(self):
        """_activity_list.html, the redesigned timeline's renderer, reads the same entries."""
        from flask import render_template_string
        from app.routes.channels import _build_channel_timeline
        p = self.play(moves=1, account_seconds='{"1": 600}')
        self.stretch(p, 0, self.a, 'skyline-main', 'cdn.skyline.test', feed.REASON_CLIENT_GONE,
                     program='Chiefs at Bengals')
        db.session.commit()
        with self.t.app.test_request_context():
            entries = _build_channel_timeline(self.a.id)
            html = render_template_string("{% include 'channels/_activity_list.html' %}",
                                          entries=entries, show_source=False)
        self.assertIn('Played', html)
        self.assertIn('login skyline-main on cdn.skyline.test', html)
        self.assertIn('On: Chiefs at Bengals', html)

    def test_a_redirect_says_chanelbin_cannot_see_its_end(self):
        self.play(kind=FEED_PLAY_REDIRECTED, channel=self.a)
        db.session.commit()
        html = self.timeline(self.page(self.a))
        self.assertIn('Sent to provider', html)
        self.assertIn('ChannelBin cannot see when it stopped', html)

    def test_a_play_from_before_stretches_shows_whole_only_when_it_never_moved(self):
        self.play(channel=self.a, client='10.0.0.11')
        self.play(channel=self.a, moves=2, client='10.0.0.12')
        self.play(channel=self.a, account_seconds='{}', client='10.0.0.13')
        db.session.commit()
        html = self.timeline(self.page(self.a))
        self.assertIn('10.0.0.11', html)
        self.assertIn('for 30m', html)
        self.assertNotIn('10.0.0.12', html, 'a play that moved: nothing says how its time split')
        self.assertNotIn('10.0.0.13', html, 'a play that streamed nothing from a provider')

    def test_a_play_with_stretches_is_never_shown_whole_as_well(self):
        p = self.play(channel=self.a, account_seconds='{"1": 600}', client='10.0.0.14')
        self.stretch(p, 0, self.a, 'skyline-main', 'cdn.skyline.test', feed.REASON_CLIENT_GONE)
        db.session.commit()
        self.assertEqual(self.timeline(self.page(self.a)).count('10.0.0.14'), 1)


class GroupTimelineTests(_Case):
    """A merged channel's Activity lists the plays of its own guide row, each stretch named for
    the member it was on, and no play that reached a member some other way (dev/changelog/2363)."""

    def setUp(self):
        super().setUp()
        self.group = seed.make_group('Six and Nine', members=[self.a, self.b])
        db.session.commit()
        self.row = feed.feed_id_for_group(self.group.id)

    def group_page(self, hist=None):
        q = f'&hist={hist}' if hist else ''
        resp = self.client.get(f'/channel-groups/{self.group.id}?tab=activity&timeline_per_page=all{q}')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        if 'class="act-list' not in html:
            return ''       # nothing on the timeline for that filter
        start = html.index('class="act-list')
        return html[start:html.index('</ul>', start)]

    def own_play(self, **kw):
        p = self.play(label=f'merged channel {self.group.id} (Six and Nine)', **kw)
        p.feed_id = self.row
        return p

    def test_every_stretch_of_its_own_rows_play_is_there_named_for_its_member(self):
        p = self.own_play(moves=1, account_seconds='{"1": 600, "2": 600}')
        self.stretch(p, 0, self.a, 'skyline-main', 'cdn.skyline.test:8080', feed.REASON_NO_DATA)
        self.stretch(p, 1, self.b, 'harbor-spare', 'edge.harbor.test', feed.REASON_CLIENT_GONE)
        db.session.commit()
        html = self.group_page()
        self.assertEqual(html.count('IPTV output play'), 2, html)
        self.assertIn(f'<a href="/channels/{self.a.id}">Channel Six</a>', html)
        self.assertIn(f'<a href="/channels/{self.b.id}">Channel Nine</a>', html)
        self.assertIn('login skyline-main on cdn.skyline.test:8080', html)
        self.assertIn('Left it: ' + feed.REASON_TEXT[feed.REASON_NO_DATA], html)
        self.assertIn('IPTV output play', self.group_page(hist='plays'))
        self.assertNotIn('IPTV output play', self.group_page(hist='tests'))

    def test_a_play_that_reached_a_member_through_another_row_is_not_the_groups(self):
        p = self.play(account_seconds='{"1": 600}')          # feed id 999999: some other row
        self.stretch(p, 0, self.a, 'skyline-main', 'cdn.skyline.test', feed.REASON_CLIENT_GONE)
        db.session.commit()
        self.assertNotIn('IPTV output play', self.group_page())

    def test_a_running_play_of_the_row_is_there_from_memory(self):
        s = feed.RelaySession(
            id='live-g', feed_id=self.row, label='x', client='10.0.0.9', group_id=self.group.id,
            channel_id=self.b.id, channel_name=self.b.name, account_id=self.other.id,
            ring=feed.Ring(feed.READ_CHUNK * 2, 0), started_mono=time.monotonic(), app=self.t.app)
        leg = feed.PlayStretch(self.b.id, self.b.name, self.other.id, host='cdn.live.test',
                               login_name='live-login', started_at=datetime.utcnow(),
                               started_mono=time.monotonic())
        s.stretches.append(leg)
        s._leg = leg
        s.state = feed.STATE_STREAMING
        with feed._lock:
            feed._sessions[s.id] = s
        html = self.group_page()
        self.assertRegex(html, r'b-running[^>]*>\s*Playing\s*<')
        self.assertIn('Channel Nine', html)
        self.assertIn('Watching now', html)

    def test_a_redirect_mode_tune_in_to_the_row_is_there(self):
        p = self.own_play(kind=FEED_PLAY_REDIRECTED, channel=self.a)
        db.session.commit()
        self.assertIsNotNone(p.id)
        html = self.group_page()
        self.assertIn('sent straight to the provider', html)
        self.assertIn('Channel Six', html)


class LoginsCardTests(_Case):
    def setUp(self):
        super().setUp()
        self.main = links.add_login(self.acct.id, 'skyline-main', 'u1', 'p1', 2).id
        db.session.expire_all()

    def card(self):
        resp = self.client.get(f'/accounts/{self.acct.id}')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        start = html.index('id="acct-logins"')
        return html[start:html.index('</section>', start)]

    def test_each_holder_is_named_and_linked_and_counted_from_the_same_read(self):
        rec = seed.make_recording(status='IN_PROGRESS', name='Chiefs at Bengals', channel_id=self.a.id)
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.acct.id, 'recording', rec.id))
        s = feed.RelaySession(
            id='seat-1', feed_id=feed.feed_id_of(self.a), label='x', client='10.0.0.5',
            group_id=None, channel_id=self.a.id, channel_name=self.a.name, account_id=self.acct.id,
            ring=feed.Ring(feed.READ_CHUNK * 2, 0), started_mono=time.monotonic(), app=self.t.app)
        with feed._lock:
            feed._sessions[s.id] = s
        self.assertTrue(connlim.try_acquire(self.acct.id, 'viewer', s.id))
        self.addCleanup(connlim.release, self.acct.id, 'recording', rec.id)
        self.addCleanup(connlim.release, self.acct.id, 'viewer', s.id)
        html = self.card()
        self.assertIn('2 of 2 in use', html)
        self.assertIn(f'href="/recordings/{rec.id}">&#34;Chiefs at Bengals&#34;</a>', html)
        self.assertIn('href="/iptv-output">IPTV player 10.0.0.5</a>', html)
        self.assertIn(f'href="/channels/{self.a.id}">&#34;Channel Six&#34;</a>', html)

    def test_a_health_test_links_its_channel_and_a_gone_holder_keeps_its_words(self):
        self.assertTrue(connlim.try_acquire(self.acct.id, 'test', self.a.id))
        self.assertTrue(connlim.try_acquire(self.acct.id, 'viewer', 'ended-play'))
        self.addCleanup(connlim.release, self.acct.id, 'test', self.a.id)
        self.addCleanup(connlim.release, self.acct.id, 'viewer', 'ended-play')
        html = self.card()
        self.assertIn('Health test of', html)
        self.assertIn(f'href="/channels/{self.a.id}"', html)
        self.assertIn('An IPTV player', html)

    def test_a_holder_through_another_account_names_that_account(self):
        from app.routes.accounts import holder_views
        rec = seed.make_recording(status='IN_PROGRESS', name='Game', channel_id=self.b.id)
        db.session.commit()
        with self.t.app.test_request_context():
            views = holder_views({self.main: [('recording', rec.id, self.other.id)]}, self.acct.id,
                                 {self.other.id: 'harbor-acct'})
            own = holder_views({self.main: [('recording', rec.id, self.acct.id)]}, self.acct.id,
                               {self.other.id: 'harbor-acct'})
        self.assertEqual(views[self.main][0][-1], ('on account harbor-acct', ''))
        self.assertEqual(len(own[self.main][0]), 2, 'its own holder names no account')

    def test_the_account_own_login_row_links_its_holders_too(self):
        bare = seed.make_account('bare-acct', max_connections=1)
        bare.username = 'bareuser'
        rec = seed.make_recording(status='IN_PROGRESS', name='Own row game', channel_id=self.a.id)
        db.session.commit()
        self.assertTrue(connlim.try_acquire(bare.id, 'recording', rec.id))
        self.addCleanup(connlim.release, bare.id, 'recording', rec.id)
        html = self.client.get(f'/accounts/{bare.id}').get_data(as_text=True)
        self.assertIn('1 of 1 in use', html)
        self.assertIn(f'href="/recordings/{rec.id}">&#34;Own row game&#34;</a>', html)


if __name__ == '__main__':
    unittest.main()
