"""What a live IPTV output play is receiving, and a sample of what it sends its player
(app/output_feed.py play_readings() / start_sample(), /api/iptv-output/plays, the MCP server's
iptv_output_plays; dev/changelog/2094).

Built to catch a play that runs at twice real time and looks choppy while it is happening: the
live checks judge only after a whole window and the play's ffmpeg words go with its spool, so
these readings and the sample are the evidence. Held here: the arithmetic that tells video sent
too fast from video stamped at the wrong speed, that the reaper's looks are kept with every
check off, that a stream address never leaves in ffmpeg's lines, and that a sample takes what
the reader takes, stops on its own limits and on the play's end, and is deleted when asked or
when it has been kept long enough.
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

import app.connection_limits as connlim  # noqa: E402
import app.output_feed as feed  # noqa: E402
from app import db  # noqa: E402
from app.proc_utils import read_capture_messages, read_capture_stream_lines  # noqa: E402

FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}
SECRET_URL = 'http://cdn.example.test/live/someuser/s3cretpass/123.ts'
SPOOL_HEAD = (
    'ffmpeg version 7.1 Copyright (c) 2000-2024 the FFmpeg developers\n'
    '  built with gcc 13\n'
    f"Input #0, mpegts, from '{SECRET_URL}':\n"
    '  Duration: N/A, start: 1.400000, bitrate: N/A\n'
    '  Program 1\n'
    '  Stream #0:0[0x100]: Video: h264 (High), yuv420p(progressive), 1280x720, 59.94 fps, '
    '59.94 tbr, 90k tbn\n'
    '  Stream #0:1[0x101](eng): Audio: aac (LC), 48000 Hz, stereo, fltp, 127 kb/s\n'
    "Output #0, mpegts, to 'pipe:1':\n")


def progress(frames, seconds):
    hh, rest = divmod(seconds, 3600)
    mm, ss = divmod(rest, 60)
    return (f'frame={frames:5d} fps= 60 q=-1.0 size=    1024kB '
            f'time={int(hh):02d}:{int(mm):02d}:{ss:05.2f} bitrate=4000.0kbits/s speed=2.0x\r')


class ArrivalTests(unittest.TestCase):
    """_arrival(): the four rates over the looks a play kept."""

    def test_old_video_sent_too_fast(self):
        # 10 s of clock, 20 s of program, 1,200 frames: 120 a second of clock, 60 per program second.
        looks = [(100.0, 5.0, 40.0, 2400, 1_000_000), (110.0, 5.0, 60.0, 3600, 11_000_000)]
        out = feed._arrival(looks, None)
        self.assertEqual(out['program_seconds_per_second'], 2.0)
        self.assertEqual(out['video_frames_per_second'], 120.0)
        self.assertEqual(out['video_frames_per_program_second'], 60.0)
        self.assertEqual(out['megabits_per_second'], 8.0)
        self.assertEqual(out['seconds'], 10.0)

    def test_video_stamped_at_the_wrong_speed(self):
        # Frames arrive at the live 60 a second, but the timestamps run 2x: 30 per program second.
        looks = [(0.0, 1.0, 0.0, 0, 0), (10.0, 1.0, 20.0, 600, 0)]
        out = feed._arrival(looks, None)
        self.assertEqual(out['program_seconds_per_second'], 2.0)
        self.assertEqual(out['video_frames_per_second'], 60.0)
        self.assertEqual(out['video_frames_per_program_second'], 30.0)

    def test_the_window_anchors_on_the_last_look_before_it(self):
        looks = [(0.0, 1, 0.0, 0, 0), (50.0, 1, 50.0, 3000, 0), (70.0, 1, 90.0, 5400, 0),
                 (80.0, 1, 110.0, 6600, 0)]
        out = feed._arrival(looks, 60.0)
        # From the look at 50 to the one at 80: 60 s of program in 30 s.
        self.assertEqual(out['seconds'], 30.0)
        self.assertEqual(out['program_seconds_per_second'], 2.0)

    def test_frames_are_read_from_the_looks_that_have_them(self):
        # The first look came before ffmpeg printed a frame count.
        looks = [(0.0, 1, 0.0, None, 0), (10.0, 1, 20.0, 600, 0), (20.0, 1, 40.0, 1800, 0)]
        out = feed._arrival(looks, None)
        self.assertEqual(out['video_frames_per_second'], 120.0)
        self.assertEqual(out['video_frames_per_program_second'], 60.0)

    def test_too_few_looks_or_no_frames_say_nothing_wrong(self):
        self.assertIsNone(feed._arrival([], None))
        self.assertIsNone(feed._arrival([(0.0, 1, None, None, 0), (5.0, 1, 5.0, None, 0)], None))
        out = feed._arrival([(0.0, 1, 0.0, None, 0), (5.0, 1, 5.0, None, 0)], None)
        self.assertEqual(out['program_seconds_per_second'], 1.0)
        self.assertIsNone(out['video_frames_per_second'])
        # A frame count that went back is another ffmpeg's.
        out = feed._arrival([(0.0, 1, 0.0, 900, 0), (5.0, 1, 5.0, 10, 0)], None)
        self.assertIsNone(out['video_frames_per_second'])


class StreamLinesTests(unittest.TestCase):
    def test_the_stream_description_without_the_address(self):
        fd, path = tempfile.mkstemp()
        self.addCleanup(os.remove, path)
        with os.fdopen(fd, 'w') as fh:
            fh.write(SPOOL_HEAD + progress(120, 2.0))
        lines = read_capture_stream_lines(path)
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].startswith('Input #0, mpegts'))
        self.assertIn('59.94 fps', lines[2])
        joined = '\n'.join(lines)
        for secret in ('s3cretpass', 'someuser', 'cdn.example.test'):
            self.assertNotIn(secret, joined)
        self.assertNotIn('ffmpeg version', joined)
        # A head read that ends inside the address still cuts it.
        with open(path, 'w') as fh:
            fh.write(f"Input #0, mpegts, from '{SECRET_URL}")
        self.assertNotIn('s3cretpass', ''.join(read_capture_stream_lines(path, max_bytes=60)))
        self.assertEqual(read_capture_stream_lines(path + '.missing'), [])
        self.assertEqual(read_capture_stream_lines(''), [])

    def test_what_ffmpeg_said_while_it_ran_counts_reconnects_without_the_address(self):
        fd, path = tempfile.mkstemp()
        self.addCleanup(os.remove, path)
        with os.fdopen(fd, 'w') as fh:
            fh.write(SPOOL_HEAD + progress(120, 2.0)
                     + '[http @ 0x55aa] Will reconnect at 1234 in 0 second(s), error=End of file.\n'
                     + f"[http @ 0x55ab] Opening '{SECRET_URL}' for reading\n"
                     + progress(240, 4.0)
                     + '[mpegts @ 0x55ac] [warning] Packet corrupt (stream = 0, dts = 1)\n'
                     + '[http @ 0x55aa] Will reconnect at 5678 in 1 second(s), error=timed out.\n')
        out = read_capture_messages(path)
        self.assertEqual((out['count'], out['reconnects'], out['complete']), (4, 2, True))
        self.assertEqual(out['lines'][2], '[mpegts @ 0x55ac] Packet corrupt (stream = 0, dts = 1)')
        joined = '\n'.join(out['lines'])
        for secret in ('s3cretpass', 'someuser', 'cdn.example.test'):
            self.assertNotIn(secret, joined)
        self.assertEqual(len(read_capture_messages(path, keep=1)['lines']), 1)
        # A spool longer than the read is a floor, not a fact.
        short = read_capture_messages(path, max_bytes=200)
        self.assertFalse(short['complete'])
        self.assertEqual(short['reconnects'], 1)
        self.assertEqual(read_capture_messages(path + '.missing')['count'], 0)


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        self.login = add_login('tv', 'tv-secret')
        self.account = make_account('Acct', max_connections=1)
        self.other = make_account('Other', max_connections=1)
        self.channel = make_channel(self.account, name='Game feed')
        db.session.commit()
        fd, self.spool = tempfile.mkstemp(prefix='channelbin-relay-', suffix='.stderr')
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.spool) and os.remove(self.spool))

    def session(self, sid='s1'):
        session = feed.RelaySession(
            id=sid, feed_id=feed.feed_id_of(self.channel), label='channel 1 (Game feed)',
            client='10.0.0.2', group_id=None, channel_id=self.channel.id,
            channel_name=self.channel.name, account_id=self.account.id,
            ring=feed.Ring(feed.READ_CHUNK * 4, 0), started_mono=time.monotonic(), app=self.t.app,
            feed_login='tv', state=feed.STATE_STREAMING)
        session.stderr_path = self.spool
        session.launched_mono = time.monotonic()
        with feed._lock:
            feed._sessions[session.id] = session
        return session

    def write_spool(self, *progress_lines):
        with open(self.spool, 'w') as fh:
            fh.write(SPOOL_HEAD + ''.join(progress_lines))


class ReadingsTests(_Case):
    def test_the_reaper_keeps_its_looks_with_every_check_off(self):
        s = self.session()
        s.slow_delivery = s.fast_delivery = s.video = None
        start = time.monotonic()
        self.write_spool(progress(0, 0.0))
        self.assertIsNone(feed._live_verdict(s, start))
        self.write_spool(progress(0, 0.0), progress(1200, 20.0))
        s.bytes_in = 10_000_000
        self.assertIsNone(feed._live_verdict(s, start + 10))
        self.assertEqual(len(s.readings), 2)
        out = feed.play_readings(s, start + 10)
        for key in ('recent', 'last_10_minutes'):
            self.assertEqual(out[key]['program_seconds_per_second'], 2.0, key)
            self.assertEqual(out[key]['video_frames_per_program_second'], 60.0, key)
        self.assertEqual(len(out['ffmpeg_streams']), 5)
        self.assertIn('speed=2.0x', out['ffmpeg_progress'])
        self.assertEqual(out['ffmpeg_messages']['reconnects'], 0)
        with open(self.spool, 'a') as fh:
            fh.write(f"[http @ 0x1] Will reconnect at 9 in 0 second(s) {SECRET_URL}\n")
        out = feed.play_readings(s, start + 10)
        self.assertEqual(out['ffmpeg_messages']['reconnects'], 1)
        self.assertNotIn('s3cretpass', str(out))

    def test_a_new_ffmpeg_starts_its_readings_over(self):
        s = self.session()
        s.readings.extend([(1.0, s.launched_mono, 0.0, 0, 0), (11.0, s.launched_mono, 20.0, 1200, 0)])
        s.launched_mono += 100
        self.assertIsNone(feed.play_readings(s, 12.0)['last_10_minutes'])

    def test_the_plays_route_names_the_login_and_the_accounts(self):
        s = self.session()
        self.assertTrue(connlim.try_acquire(self.account.id, 'viewer', s.id))
        self.addCleanup(connlim.release, self.account.id, 'viewer', s.id)
        r = self.t.client.get('/api/iptv-output/plays')
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body['success'])
        [play] = body['plays']
        self.assertEqual(play['session_id'], 's1')
        self.assertEqual(play['login'], 'tv')
        self.assertEqual(play['account_name'], 'Acct')
        self.assertIsNone(play['sample'])
        accounts = {a['name']: a for a in body['accounts']}
        self.assertEqual(accounts['Acct']['held_by'], ['viewer'])
        self.assertEqual(accounts['Other']['held_by'], [])
        self.assertFalse(accounts['Other']['blocked'])
        self.assertEqual(accounts['Other']['limit'], 1)

    def test_the_mcp_tool_answers_the_same_plays_without_byte_offsets(self):
        from app import mcp_tools
        s = self.session()
        feed.start_sample(s.id, 30)
        feed._sample_take(s, s.sample, b'x' * 100, s.sample.started_mono + 1)
        with self.t.app.test_request_context():
            out = mcp_tools.TOOLS['iptv_output_plays'].run({})
        [play] = out['plays']
        self.assertEqual(play['login'], 'tv')
        self.assertNotIn('arrivals', play['sample'])
        self.assertEqual(play['sample']['bytes'], 100)
        self.assertTrue(mcp_tools.TOOLS['iptv_output_plays'].read_only)


class SampleTests(_Case):
    def setUp(self):
        super().setUp()
        self.s = self.session()

    def test_a_sample_keeps_what_the_reader_takes_and_when(self):
        sample = feed.start_sample(self.s.id, 30)
        self.addCleanup(feed.drop_sample, self.s.id)
        self.assertIs(self.s.sample, sample)
        t0 = sample.started_mono
        feed._sample_take(self.s, sample, b'a' * 188, t0 + 0.5)
        feed._sample_take(self.s, sample, b'b' * 376, t0 + 1.5)
        self.assertEqual(sample.arrivals, [(0, 0.5), (188, 1.5)])
        self.assertEqual(sample.channels, [(0.5, 'Game feed', self.account.id)])
        # Past its seconds the next chunk stops it, and is not kept.
        feed._sample_take(self.s, sample, b'c' * 188, t0 + 31)
        self.assertEqual(sample.state, feed.SAMPLE_FULL_TIME)
        self.assertIsNone(self.s.sample)
        with open(sample.path, 'rb') as fh:
            self.assertEqual(fh.read(), b'a' * 188 + b'b' * 376)

    def test_the_read_loop_feeds_the_sample(self):
        sample = feed.start_sample(self.s.id, 30)
        self.addCleanup(feed.drop_sample, self.s.id)
        proc = mock.Mock()
        proc.stdout.read1.side_effect = [b'z' * 188, b'']
        self.s.proc = proc
        feed._read_loop(self.s, proc)
        self.assertEqual(sample.size, 188)

    def test_a_sample_stops_at_its_size_limit(self):
        sample = feed.start_sample(self.s.id, 30)
        self.addCleanup(feed.drop_sample, self.s.id)
        with mock.patch.object(feed, 'SAMPLE_MAX_BYTES', 300):
            feed._sample_take(self.s, sample, b'a' * 188, sample.started_mono)
            feed._sample_take(self.s, sample, b'a' * 188, sample.started_mono)
        self.assertEqual(sample.state, feed.SAMPLE_FULL_BYTES)
        self.assertEqual(sample.size, 188)

    def test_a_sample_that_cannot_be_written_stops_and_the_play_goes_on(self):
        sample = feed.start_sample(self.s.id, 30)
        self.addCleanup(feed.drop_sample, self.s.id)
        with mock.patch.object(feed.os, 'write', side_effect=OSError('disk full')):
            feed._sample_take(self.s, sample, b'a' * 188, sample.started_mono)
        self.assertEqual(sample.state, feed.SAMPLE_WRITE_FAILED)
        self.assertTrue(self.s.live)

    def test_the_play_ending_stops_the_sample_and_keeps_it(self):
        sample = feed.start_sample(self.s.id, 30)
        feed._sample_take(self.s, sample, b'a' * 188, sample.started_mono)
        self.assertTrue(feed._finish(self.s, feed.REASON_STOPPED))
        self.assertEqual(sample.state, feed.SAMPLE_PLAY_ENDED)
        self.assertIs(feed.sample_of(self.s.id), sample)
        self.assertTrue(os.path.exists(sample.path))
        self.assertTrue(feed.drop_sample(self.s.id))
        self.assertFalse(os.path.exists(sample.path))
        self.assertFalse(feed.drop_sample(self.s.id))

    def test_a_new_sample_replaces_the_old_one_and_deletes_it(self):
        first = feed.start_sample(self.s.id, 30)
        second = feed.start_sample(self.s.id, 30)
        self.addCleanup(feed.drop_sample, self.s.id)
        self.assertEqual(first.state, feed.SAMPLE_REPLACED)
        self.assertFalse(os.path.exists(first.path))
        self.assertIs(feed.sample_of(self.s.id), second)

    def test_a_kept_sample_goes_after_its_keep_time_and_at_shutdown(self):
        sample = feed.start_sample(self.s.id, 30)
        feed._stop_sample(self.s, sample, feed.SAMPLE_FULL_TIME)
        feed._tend_samples(sample.ended_mono + feed.SAMPLE_KEEP_SECONDS + 1)
        self.assertIsNone(feed.sample_of(self.s.id))
        self.assertFalse(os.path.exists(sample.path))
        other = feed.start_sample(self.s.id, 30)
        feed.stop_all()
        self.assertFalse(os.path.exists(other.path))

    def test_a_stalled_play_s_sample_stops_when_its_seconds_are_up(self):
        sample = feed.start_sample(self.s.id, 10)
        self.addCleanup(feed.drop_sample, self.s.id)
        feed._tend_samples(sample.started_mono + 5)
        self.assertEqual(sample.state, feed.SAMPLE_RUNNING)
        feed._tend_samples(sample.started_mono + 11)
        self.assertEqual(sample.state, feed.SAMPLE_FULL_TIME)
        self.assertIsNone(self.s.sample)

    def test_a_closer_waits_for_a_write_in_progress(self):
        import threading
        sample = feed.start_sample(self.s.id, 30)
        with sample.lock:
            closer = threading.Thread(target=feed.drop_sample, args=(self.s.id,))
            closer.start()
            time.sleep(0.1)
            self.assertIsNotNone(sample.fd, 'closed while the reader held the sample')
        closer.join(5)
        self.assertIsNone(sample.fd)
        self.assertEqual(sample.state, feed.SAMPLE_DELETED)

    def test_samples_held_at_once_are_bounded(self):
        others = []
        for n in range(feed.SAMPLES_AT_ONCE):
            other = self.session(f'o{n}')
            others.append(other)
            feed.start_sample(other.id, 30)
            self.addCleanup(feed.drop_sample, other.id)
        with self.assertRaises(feed.SampleRefused):
            feed.start_sample(self.s.id, 30)
        r = self.t.client.post(f'/api/iptv-output/plays/{self.s.id}/sample', json={'seconds': 30})
        self.assertEqual(r.status_code, 409)
        self.assertIn('already kept', r.get_json()['error'])
        # Replacing a play's own sample is not one more.
        self.assertIsNotNone(feed.start_sample(others[0].id, 30))

    def test_a_short_temp_folder_refuses_a_sample(self):
        with mock.patch.object(feed.shutil, 'disk_usage',
                               return_value=mock.Mock(free=feed.SAMPLE_FREE_BYTES - 1)):
            with self.assertRaises(feed.SampleRefused):
                feed.start_sample(self.s.id, 30)
        self.assertIsNone(feed.sample_of(self.s.id))

    def test_no_sample_for_a_play_that_is_not_live(self):
        self.assertIsNone(feed.start_sample('nope', 30))
        feed._finish(self.s, feed.REASON_STOPPED)
        self.assertIsNone(feed.start_sample(self.s.id, 30))

    def test_the_sample_routes(self):
        c = self.t.client
        self.assertEqual(c.post('/api/iptv-output/plays/s1/sample', json={'seconds': 2}).status_code, 400)
        self.assertEqual(c.post('/api/iptv-output/plays/s1/sample', json={'seconds': 'x'}).status_code, 400)
        self.assertEqual(c.post('/api/iptv-output/plays/gone/sample', json={}).status_code, 404)
        r = c.post('/api/iptv-output/plays/s1/sample', json={'seconds': 20})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()['sample']['running'])
        self.assertEqual(c.get('/api/iptv-output/plays/s1/sample.ts').status_code, 409)
        sample = feed.sample_of('s1')
        feed._sample_take(self.s, sample, b'q' * 188, sample.started_mono + 1)
        feed._stop_sample(self.s, sample, feed.SAMPLE_FULL_TIME)
        view = c.get('/api/iptv-output/plays/s1/sample').get_json()['sample']
        self.assertEqual(view['arrivals'], [[0, 1.0]])
        r = c.get('/api/iptv-output/plays/s1/sample.ts')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, b'q' * 188)
        r.close()
        self.assertEqual(c.delete('/api/iptv-output/plays/s1/sample').status_code, 200)
        self.assertEqual(c.get('/api/iptv-output/plays/s1/sample').status_code, 404)


if __name__ == '__main__':
    unittest.main()
