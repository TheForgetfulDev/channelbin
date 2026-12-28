"""Recording from a ChannelBin TV and watching recordings on one (app/player_recordings.py,
the recording routes of app/routes/player_api.py, dev/changelog/2321): the login's two
switches, Record and its prompt's facts, the list, playing, taking a recording back, and a
TV-made recording's place in its login's stream limit."""
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import app.output_feed as feed
from app import database, db, playback, player_api, player_recordings, preview
from app.database import (RECORDING_CREATED, REC_STATUS_COMPLETED, REC_STATUS_CONVERTING,
                          REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED, RECORDING_SOURCE_TV,
                          OutputFeedLogin, PlayerDevice, Recording, RecordingEvent)
from tests.support.seed import make_epg_entry, make_recording
from tests.support.player_api import PlayerCase


class _Case(PlayerCase):
    def setUp(self):
        super().setUp()
        preview.reset_for_tests()
        self.addCleanup(preview.reset_for_tests)
        self.allow(True, True)
        self.fid = feed.feed_id_of(self.alpha)
        # No scheduler runs in the suite: the create path's arming is another module's test.
        armed = mock.patch('app.record_plan.schedule_recording')
        self.armed = armed.start()
        self.addCleanup(armed.stop)

    def allow(self, record, watch, streams=None):
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.can_record, row.can_watch_recordings = record, watch
        if streams is not None:
            row.max_streams = streams
        db.session.commit()

    def listing(self, channel=None, title='Evening News', offset=-10, minutes=60):
        entry = make_epg_entry(channel or self.alpha, title=title, offset_minutes=offset,
                               duration_minutes=minutes)
        db.session.commit()
        return entry

    def own(self, status=REC_STATUS_IN_PROGRESS, **kw):
        kw.setdefault('channel_id', self.alpha.id)
        rec = make_recording(status=status, made_by_login_id=self.login.id, made_by_device='Living room',
                             **kw)
        db.session.commit()
        return rec


class SwitchTests(_Case):
    def test_both_switches_start_off_and_every_route_is_a_403_whatever_the_app_sends(self):
        self.allow(False, False)
        rec = self.own()
        self.assertEqual(self.api('/hello').get_json()['may'], {'record': False, 'recordings': False})
        for resp in (self.api(f'/record-options?feed_id={self.fid}'),
                     self.send('/record', {'id': 'p:1', 'feed_id': self.fid}),
                     self.send(f'/recordings/{rec.id}/cancel', {'keep': True})):
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json()['error'], player_recordings.NO_RECORD)
        for resp in (self.api('/recordings'), self.send(f'/recordings/{rec.id}/play'),
                     self.api(f'/recordings/{rec.id}/file')):
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json()['error'], player_recordings.NO_WATCH)
        self.assertEqual(self.api(f'/recordings/{rec.id}/hls/x/index.m3u8').status_code, 404)

    def test_each_switch_is_its_own_and_neither_is_read_from_full_refusals(self):
        self.allow(True, False)
        self.assertEqual(self.api('/recordings').status_code, 403)
        self.listing()
        self.assertEqual(self.api(f'/record-options?feed_id={self.fid}').status_code, 200)
        self.allow(False, True)
        self.assertEqual(self.api('/recordings').status_code, 200)
        self.assertEqual(self.api(f'/record-options?feed_id={self.fid}').status_code, 403)

    def test_a_new_login_has_both_off_and_the_page_route_sets_them(self):
        made = self.client.post('/api/iptv-output/logins', json={
            'name': 'Guest', 'username': 'guest', 'password': 'guestpass1'})
        self.assertEqual(made.status_code, 200, made.get_json())
        row = OutputFeedLogin.query.filter_by(username='guest').one()
        self.assertFalse(row.can_record or row.can_watch_recordings)
        saved = self.client.post(f'/api/iptv-output/logins/{row.id}',
                                 json={'can_record': True, 'can_watch_recordings': True})
        self.assertEqual(saved.status_code, 200, saved.get_json())
        db.session.refresh(row)
        self.assertTrue(row.can_record and row.can_watch_recordings)
        bad = self.client.post(f'/api/iptv-output/logins/{row.id}', json={'can_record': 'yes'})
        self.assertEqual(bad.status_code, 400)


class DecoderTests(_Case):
    def test_hello_keeps_what_the_tv_can_decode_and_refuses_a_broken_list(self):
        said = self.send('/hello', {'decoders': {'video': ['H264', 'hevc'], 'audio': ['aac', 'ac3']}})
        self.assertEqual(said.status_code, 200)
        self.assertEqual(said.get_json()['decoders'], {'video': ['h264', 'hevc'], 'audio': ['aac', 'ac3']})
        stored = json.loads(db.session.get(PlayerDevice, self.device_id).decoders)
        self.assertEqual(stored['video'], ['h264', 'hevc'])
        found = player_recordings.decoders_of(self.device_id)
        self.assertEqual(found, playback.Decoders(frozenset({'h264', 'hevc'}), frozenset({'aac', 'ac3'})))
        for broken in ({'video': 'h264'}, {'video': ['../../etc']}, {'audio': ['x' * 80]}, 'h264',
                       {'video': ['h264'] * 400}):
            self.assertEqual(self.send('/hello', {'decoders': broken}).status_code, 400, broken)
        self.assertEqual(json.loads(db.session.get(PlayerDevice, self.device_id).decoders), stored)

    def test_an_unpaired_tv_stores_nothing_through_hello(self):
        resp = self.client.post('/api/player/v1/hello', json={'decoders': {'video': ['h264']}})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('decoders', resp.get_json())

    def test_a_tvs_list_is_a_plain_yes_where_a_browser_is_a_maybe(self):
        tv = playback.Decoders(frozenset({'h264', 'hevc'}), frozenset({'aac'}))
        hevc = SimpleNamespace(id=1, status=REC_STATUS_COMPLETED, output_path='/r/a.mp4',
                               recorded_video_codec='hevc', recorded_audio_codec='aac')
        for_browser, for_tv = playback.offer(hevc), playback.offer(hevc, decoders=tv)
        self.assertTrue(for_browser.native and for_browser.caveat)
        self.assertTrue(for_tv.native)
        self.assertIsNone(for_tv.caveat)
        mp2 = SimpleNamespace(id=2, status=REC_STATUS_COMPLETED, output_path='/r/b.mp4',
                              recorded_video_codec='h264', recorded_audio_codec='mp2')
        # A browser is handed the file with a caveat; the TV gets the pipeline, which converts.
        self.assertTrue(playback.offer(mp2).native)
        o = playback.offer(mp2, decoders=tv)
        self.assertTrue(o.pipeline and not o.native)
        mpeg2 = SimpleNamespace(id=3, status=REC_STATUS_COMPLETED, output_path='/r/c.mp4',
                                recorded_video_codec='mpeg2video', recorded_audio_codec='aac')
        o = playback.offer(mpeg2, decoders=tv)
        self.assertFalse(o.native or o.pipeline)
        self.assertIn('this TV does not play', o.reason)


class RecordTests(_Case):
    def test_the_guide_and_now_and_next_carry_the_listings_id(self):
        entry = self.listing()
        on = self.api('/catalog').get_json()['on'][str(self.fid)]
        self.assertEqual(on['now']['id'], entry.id)

    def test_an_option_is_planned_and_record_makes_it_through_the_one_create_path(self):
        entry = self.listing()
        options = self.api(f'/record-options?feed_id={self.fid}').get_json()
        self.assertEqual([o['id'] for o in options['options']], [f'p:{entry.id}'])
        option = options['options'][0]
        self.assertEqual((option['what'], option['title'], option['verdict'], option['default']),
                         ('program', 'Evening News', 'ok', True))
        self.assertTrue(option['starts_now'])
        self.assertIn('on Alpha', option['line'])
        made = self.send('/record', {'id': option['id'], 'feed_id': self.fid})
        self.assertEqual(made.status_code, 200, made.get_json())
        body = made.get_json()
        rec = db.session.get(Recording, body['recording']['id'])
        self.assertEqual((rec.made_by_login_id, rec.made_by_device), (self.login.id, 'Living room'))
        self.assertEqual(rec.program_title, 'Evening News')
        self.armed.assert_called_once()
        self.assertEqual(body['recording']['cancel'], player_recordings.CANCEL_SCHEDULED)
        self.assertIn('Evening News', body['text'])
        event = RecordingEvent.query.filter_by(recording_id=rec.id, event_type=RECORDING_CREATED).one()
        self.assertTrue(event.detail.startswith('Scheduled from the TV "Living room".'))
        self.assertEqual(json.loads(event.extra_data)['source'], RECORDING_SOURCE_TV)
        # Asked again, it is held: the panel shows that in place of Record.
        again = self.api(f'/record-options?feed_id={self.fid}').get_json()
        self.assertEqual(again['options'], [])
        self.assertEqual(again['held']['recording'], rec.id)

    def test_a_program_named_from_the_guide_must_be_this_channels(self):
        mine = self.listing(offset=120)
        other = self.listing(channel=self.beta, title='Elsewhere', offset=120)
        ok = self.api(f'/record-options?feed_id={self.fid}&program={mine.id}')
        self.assertEqual(ok.get_json()['options'][0]['id'], f'p:{mine.id}')
        self.assertFalse(ok.get_json()['options'][0]['starts_now'])
        self.assertEqual(self.api(f'/record-options?feed_id={self.fid}&program={other.id}').status_code, 404)
        self.assertEqual(self.api(f'/record-options?feed_id={self.fid}&program=abc').status_code, 400)
        self.assertEqual(self.api('/record-options?feed_id=999999999').status_code, 404)

    def test_a_channel_with_nothing_to_record_says_so(self):
        resp = self.api(f'/record-options?feed_id={self.fid}')
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()['error'], player_recordings.NOTHING_TO_RECORD)

    def test_a_plan_worse_than_the_viewer_accepted_creates_nothing_and_answers_the_option(self):
        entry = self.listing()
        real = player_recordings._plan_program

        def worse(cfg, e, group_id):
            plan = real(cfg, e, group_id)
            plan['verdict'] = 'warn'
            plan['warnings'] = {'overlap_warning': {'message': 'Overlaps 1 other scheduled recording.'}}
            return plan

        with mock.patch.object(player_recordings, '_plan_program', side_effect=worse):
            refused = self.send('/record', {'id': f'p:{entry.id}', 'feed_id': self.fid})
            self.assertEqual(refused.status_code, 409)
            self.assertEqual(refused.get_json()['option']['verdict'], 'warn')
            self.assertEqual(refused.get_json()['option']['warnings'],
                             ['Overlaps 1 other scheduled recording.'])
            self.assertEqual(Recording.query.count(), 0)
            made = self.send('/record', {'id': f'p:{entry.id}', 'feed_id': self.fid, 'accept': ['warn']})
            self.assertEqual(made.status_code, 200, made.get_json())
        self.assertEqual(Recording.query.count(), 1)

    def test_a_warning_names_an_account_only_to_a_login_told_whole_reasons(self):
        plan = {'warnings': {'connection_limit_warning': {'message': 'This would exceed "Acct"\'s limit.'}}}
        self.assertEqual(player_recordings._warning_lines(plan, True), ['This would exceed "Acct"\'s limit.'])
        plain = player_recordings._warning_lines(plan, False)
        self.assertEqual(len(plain), 1)
        self.assertNotIn('Acct', plain[0])

    def test_a_bad_request_is_a_400_and_creates_nothing(self):
        for body in ({}, {'id': 'x:1', 'feed_id': self.fid}, {'id': 'p:abc', 'feed_id': self.fid},
                     {'id': 'p:1'}, {'id': 'p:1', 'feed_id': True},
                     {'id': 'p:1', 'feed_id': self.fid, 'accept': ['skip']}):
            self.assertEqual(self.send('/record', body).status_code, 400, body)
        self.assertEqual(Recording.query.count(), 0)

    def test_a_record_that_would_run_two_of_the_logins_recordings_past_its_limit_is_refused(self):
        self.allow(True, True, streams=1)
        self.own(name='The Late Game', channel_id=self.beta.id)
        entry = self.listing()
        options = self.api(f'/record-options?feed_id={self.fid}').get_json()
        self.assertIn('The Late Game', options['options'][0]['refused'])
        refused = self.send('/record', {'id': f'p:{entry.id}', 'feed_id': self.fid})
        self.assertEqual(refused.status_code, 409)
        self.assertIn('plays 1 stream at a time', refused.get_json()['error'])
        self.assertEqual(Recording.query.count(), 1)
        # A recording made on the website is no login's and counts for none.
        Recording.query.update({Recording.made_by_login_id: None})
        db.session.commit()
        self.assertEqual(self.api(f'/record-options?feed_id={self.fid}').get_json()['options'][0]['refused'], '')

    def test_recording_what_is_being_watched_says_what_happens_to_the_picture(self):
        self.allow(True, True, streams=1)
        self.listing()
        play = self.tv_play('p-1')
        options = self.api('/plays/p-1/record-options').get_json()['options']
        self.assertTrue(options[0]['takes_this_play'])
        self.assertIn('plays 1 stream at a time', options[0]['takes_text'])
        # It is the channel being watched, so the play carries on from the recording's file.
        self.assertIn('The picture carries on from the recording', options[0]['takes_text'])
        row = play.channel_id
        play.channel_id = row + 999
        other = self.api('/plays/p-1/record-options').get_json()['options'][0]['takes_text']
        self.assertIn('you can watch the recording, and no other channel', other)
        play.channel_id = row
        # With room on the login and a connection to spare, the play is not touched.
        self.allow(True, True, streams=5)
        play.carrier_account_id = self.other.id
        options = self.api('/plays/p-1/record-options').get_json()['options']
        self.assertFalse(options[0]['takes_this_play'])
        self.assertEqual(self.api('/plays/nope/record-options').status_code, 404)

    def test_the_seat_question_is_the_one_the_recordings_start_asks(self):
        self.allow(True, True, streams=5)
        self.listing()
        play = self.tv_play('p-1')
        play.carrier_account_id = self.account.id
        from app import connection_limits
        with mock.patch.object(connection_limits, 'seat_standing',
                               return_value={self.account.id: connection_limits.SEAT_BY_CUTTING_VIEWER}) as asked:
            options = self.api('/plays/p-1/record-options').get_json()['options']
        self.assertEqual(asked.call_args[0], ([self.account.id], 'recording'))
        self.assertTrue(options[0]['takes_this_play'])
        self.assertIn('uses the connection you are watching on', options[0]['takes_text'])
        self.assertIn('The picture carries on from the recording', options[0]['takes_text'])
        # Another row of the same account: its play is cut or moved, and is not told otherwise.
        play.channel_id += 999
        with mock.patch.object(connection_limits, 'seat_standing',
                               return_value={self.account.id: connection_limits.SEAT_BY_CUTTING_VIEWER}):
            options = self.api('/plays/p-1/record-options').get_json()['options']
        self.assertIn('The recording can be watched while it records', options[0]['takes_text'])


class ListTests(_Case):
    def test_three_lists_from_rows_alone_and_only_its_own_can_be_taken_back(self):
        running = self.own(name='Mine now')
        scheduled = self.own(status=REC_STATUS_SCHEDULED, name='Mine later',
                             start_time=datetime.utcnow() + timedelta(hours=2),
                             stop_time=datetime.utcnow() + timedelta(hours=3))
        theirs = make_recording(status=REC_STATUS_SCHEDULED, name='From the website', channel_id=self.alpha.id,
                                start_time=datetime.utcnow() + timedelta(hours=1),
                                stop_time=datetime.utcnow() + timedelta(hours=2))
        done = make_recording(status=REC_STATUS_COMPLETED, name='Done', channel_id=self.alpha.id,
                              output_path='/recordings/done.mp4', recorded_duration_seconds=1800.4)
        making = make_recording(status=REC_STATUS_CONVERTING, name='Being made', channel_id=self.alpha.id)
        db.session.commit()
        with mock.patch('os.path.exists', side_effect=AssertionError('listing touched a file')), \
                mock.patch('os.path.getsize', side_effect=AssertionError('listing touched a file')):
            body = self.api('/recordings').get_json()
        self.assertEqual([r['id'] for r in body['recording']], [making.id, running.id]
                         if making.start_time > running.start_time else [running.id, making.id])
        self.assertEqual([r['id'] for r in body['scheduled']], [theirs.id, scheduled.id])
        self.assertEqual([r['id'] for r in body['finished']], [done.id])
        by_id = {r['id']: r for part in ('recording', 'scheduled', 'finished') for r in body[part]}
        self.assertEqual(by_id[running.id]['cancel'], player_recordings.CANCEL_RUNNING)
        self.assertEqual(by_id[scheduled.id]['cancel'], player_recordings.CANCEL_SCHEDULED)
        self.assertEqual(by_id[theirs.id]['cancel'], '')
        self.assertEqual(by_id[done.id]['cancel'], '')
        self.assertEqual(by_id[done.id]['length_seconds'], 1800.4)
        self.assertTrue(by_id[done.id]['can_play'] and by_id[running.id]['can_play'])
        self.assertFalse(by_id[making.id]['can_play'])
        self.assertIn('being made', by_id[making.id]['why_not'])
        self.assertEqual(by_id[running.id]['channel'], 'Alpha')

    def test_finished_recordings_come_a_page_at_a_time(self):
        ids = []
        for n in range(5):
            ids.append(make_recording(status=REC_STATUS_COMPLETED, name=f'Done {n}',
                                      output_path=f'/recordings/{n}.mp4').id)
        db.session.commit()
        first = self.api('/recordings?limit=2').get_json()
        self.assertEqual([r['id'] for r in first['finished']], ids[:-3:-1])
        self.assertTrue(first['more_finished'])
        rest = self.api(f'/recordings?limit=10&before={ids[-2]}').get_json()
        self.assertEqual([r['id'] for r in rest['finished']], ids[2::-1])
        self.assertFalse(rest['more_finished'])
        self.assertEqual(self.api('/recordings?limit=x').status_code, 400)

    def test_the_version_moves_when_the_list_would(self):
        before = player_recordings.version()
        self.own()
        self.assertNotEqual(player_recordings.version(), before)

    def stream(self):
        device = player_api.device_for(self._cfg(), self.token)
        gen = player_api.events(self.t.app, device, self.token, device.login.full_refusals)
        self.addCleanup(gen.close)
        self.assertIn(': connected', next(gen))
        return gen

    def test_the_event_stream_says_recordings_changed(self):
        gen = self.stream()
        self.own()
        with mock.patch.object(player_api, 'EVENT_KEEPALIVE_SECONDS', 0.0):
            said = next(gen)
        self.assertTrue(said.startswith('event: recordings-changed\n'), said)
        self.assertEqual(json.loads(said.split('data: ', 1)[1])['version'], player_recordings.version())

    def test_a_login_that_may_not_watch_is_told_nothing_of_them(self):
        self.allow(True, False)
        self.assertEqual(player_api._versions(self.t.app, self.token)[2], '')
        gen = self.stream()
        self.own()
        with mock.patch.object(player_api, 'EVENT_KEEPALIVE_SECONDS', 0.0):
            self.assertEqual(next(gen), ': keepalive\n\n')


class CancelTests(_Case):
    def test_a_scheduled_one_is_taken_off_the_schedule(self):
        rec = self.own(status=REC_STATUS_SCHEDULED, start_time=datetime.utcnow() + timedelta(hours=2),
                       stop_time=datetime.utcnow() + timedelta(hours=3))
        resp = self.send(f'/recordings/{rec.id}/cancel', {'expect': 'scheduled'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertIsNone(db.session.get(Recording, rec.id))

    def test_a_running_one_asks_keep_or_delete_and_does_the_websites_stop_or_cancel(self):
        rec = self.own()
        self.assertEqual(self.send(f'/recordings/{rec.id}/cancel').status_code, 400)
        with mock.patch('app.recorder.stop_recording') as stop, \
                mock.patch('app.routes.recordings._abort_and_delete_files') as abort:
            kept = self.send(f'/recordings/{rec.id}/cancel', {'keep': True})
            self.assertEqual(kept.status_code, 200, kept.get_json())
            self.assertEqual(stop.call_args[0][1], rec.id)
            self.assertEqual(stop.call_args[1], {'reason': 'MANUAL_STOP'})
            abort.assert_not_called()
            gone = self.send(f'/recordings/{rec.id}/cancel', {'keep': False})
            self.assertEqual(gone.status_code, 200)
            abort.assert_called_once_with(rec.id)

    def test_a_prompt_shown_for_a_scheduled_one_never_stops_one_that_has_started(self):
        rec = self.own()
        with mock.patch('app.routes.recordings._abort_and_delete_files') as abort, \
                mock.patch('app.routes.recordings._delete_if_still_scheduled') as unschedule:
            resp = self.send(f'/recordings/{rec.id}/cancel', {'expect': 'scheduled', 'keep': False})
            self.assertEqual(resp.status_code, 409)
            self.assertEqual(resp.get_json()['cancel'], 'running')
            abort.assert_not_called()
            unschedule.assert_not_called()

    def test_one_that_starts_between_the_check_and_the_delete_keeps_its_row(self):
        """dev/docs/BUGS.md 2026-12-25 (cancel against a start)."""
        rec = self.own(status=REC_STATUS_SCHEDULED, start_time=datetime.utcnow() + timedelta(hours=2),
                       stop_time=datetime.utcnow() + timedelta(hours=3))
        rid = rec.id
        real = database.delete_recording_row

        def starts_first(recording_id, **kw):
            Recording.query.filter_by(id=recording_id).update({'status': REC_STATUS_IN_PROGRESS})
            db.session.commit()
            return real(recording_id, **kw)

        with mock.patch('app.routes.recordings.delete_recording_row', starts_first):
            resp = self.send(f'/recordings/{rid}/cancel', {'expect': 'scheduled'})
        self.assertEqual(resp.status_code, 409, resp.get_json())
        self.assertEqual(resp.get_json()['cancel'], 'running')
        db.session.expire_all()
        self.assertEqual(db.session.get(Recording, rid).status, REC_STATUS_IN_PROGRESS)

    def test_a_capture_that_ended_as_delete_was_pressed_is_not_deleted(self):
        """dev/docs/BUGS.md 2026-12-28 (Abort against the join)."""
        rec = self.own(status=REC_STATUS_IN_PROGRESS)
        rid = rec.id

        def join_starts(recording_id):
            Recording.query.filter_by(id=recording_id).update({'status': database.REC_STATUS_CONCATENATING})
            db.session.commit()
            return ['/recordings/seg.ts']

        with mock.patch('app.routes.recordings.recording_disk_paths', join_starts), \
                mock.patch('app.routes.recordings.delete_files') as deleted:
            resp = self.send(f'/recordings/{rid}/cancel', {'expect': 'running', 'keep': False})
        self.assertEqual(resp.status_code, 409, resp.get_json())
        self.assertEqual(resp.get_json()['cancel'], player_recordings.CANCEL_NONE)
        self.assertFalse(deleted.called, 'the files being joined were deleted')

    def test_only_a_recording_its_own_login_made_from_a_tv(self):
        website = make_recording(status=REC_STATUS_SCHEDULED, channel_id=self.alpha.id)
        other_login = make_recording(status=REC_STATUS_SCHEDULED, channel_id=self.alpha.id,
                                     made_by_login_id=self.login.id + 50, made_by_device='Den')
        finished = self.own(status=REC_STATUS_COMPLETED)
        db.session.commit()
        with mock.patch('app.routes.recordings._delete_if_still_scheduled') as unschedule:
            for rec in (website, other_login):
                resp = self.send(f'/recordings/{rec.id}/cancel', {'keep': True})
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.get_json()['error'], player_recordings.NOT_YOURS)
            self.assertEqual(self.send(f'/recordings/{finished.id}/cancel', {'keep': True}).status_code, 409)
            unschedule.assert_not_called()
        self.assertEqual(self.send('/recordings/999999/cancel').status_code, 404)


class PlayTests(_Case):
    def finished(self, **kw):
        kw.setdefault('output_path', '/recordings/show.mp4')
        kw.setdefault('recorded_video_codec', 'hevc')
        kw.setdefault('recorded_audio_codec', 'aac')
        rec = make_recording(status=REC_STATUS_COMPLETED, name='Show', channel_id=self.alpha.id,
                             recorded_duration_seconds=3600.0, **kw)
        db.session.commit()
        return rec

    def opened(self, path='/recordings/show.mp4', seconds=7.25):
        return mock.patch('app.playback.open_for_playback',
                          return_value={'path': path, 'size': 10, 'seconds': seconds})

    def test_a_finished_mp4_the_tv_can_decode_is_the_file_itself(self):
        rec = self.finished()
        self.send('/hello', {'decoders': {'video': ['h264', 'hevc'], 'audio': ['aac']}})
        with self.opened() as woke:
            body = self.send(f'/recordings/{rec.id}/play', {'offset': 0}).get_json()
        woke.assert_called_once()
        self.assertEqual(body['kind'], 'file')
        self.assertEqual(body['url'], f'/api/player/v1/recordings/{rec.id}/file')
        self.assertEqual((body['duration'], body['opened_seconds']), (3600.0, 7.2))

    def test_a_refusal_is_playbacks_own_sentence(self):
        rec = self.finished()
        with mock.patch('app.playback.open_for_playback',
                        side_effect=playback.PlaybackRefused('The storage is not answering.', 503)):
            resp = self.send(f'/recordings/{rec.id}/play')
        self.assertEqual((resp.status_code, resp.get_json()['error']), (503, 'The storage is not answering.'))

    def test_a_file_the_tv_cannot_take_goes_through_its_own_pipeline_slot(self):
        rec = self.finished(output_path='/recordings/show.ts', recorded_video_codec='h264',
                            recorded_audio_codec='mp2')
        self.send('/hello', {'decoders': {'video': ['h264'], 'audio': ['aac']}})
        started = {}

        def fake_start(recording_id, name, path, offset, transcode_audio, **kw):
            started.update(kw, offset=offset, transcode_audio=transcode_audio)
            return SimpleNamespace(id='sess1', offset=offset, capture=None, transcode_audio=transcode_audio)

        with self.opened('/recordings/show.ts'), \
                mock.patch.object(preview, 'start_file_playback', side_effect=fake_start):
            body = self.send(f'/recordings/{rec.id}/play', {'offset': 1800}).get_json()
            self.assertEqual(self.send(f'/recordings/{rec.id}/play', {'offset': 4000}).status_code, 400)
        self.assertEqual(body['kind'], 'hls')
        self.assertEqual(body['url'], f'/api/player/v1/recordings/{rec.id}/hls/sess1/index.m3u8')
        self.assertEqual(body['landed'], 1800.0)
        self.assertEqual(started['owner'], preview.tv_owner(self.device_id))
        self.assertTrue(started['transcode_audio'])       # MP2, which this TV has no decoder for

    def test_a_file_rules_sentence_goes_only_to_a_tv_told_whole_reasons(self):
        rec = self.finished()
        refusal = playback.PlaybackRefused('The file /recordings/show.mp4 is no longer in /recordings.', 410)
        with mock.patch('app.playback.open_for_playback', side_effect=refusal):
            whole = self.send(f'/recordings/{rec.id}/play')
            row = db.session.get(OutputFeedLogin, self.login.id)
            row.full_refusals = False
            db.session.commit()
            plain = self.send(f'/recordings/{rec.id}/play')
        self.assertIn('/recordings/show.mp4', whole.get_json()['error'])
        self.assertEqual((plain.status_code, plain.get_json()['error']), (410, 'Its file is gone.'))

    def test_a_body_that_is_no_object_is_refused_and_never_a_500(self):
        rec = self.finished()
        for path in ('/record', f'/recordings/{rec.id}/play', f'/recordings/{rec.id}/cancel', '/hello'):
            resp = self.client.post('/api/player/v1' + path, json=['x'], headers=self.auth())
            self.assertLess(resp.status_code, 500, path)
        resp = self.send('/record', {'id': 'p:1', 'feed_id': self.fid, 'accept': [{'a': 1}]})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.api('/recordings?before=' + '9' * 40).status_code, 400)
        self.assertEqual(self.api('/record-options?feed_id=' + '9' * 40).status_code, 400)

    def test_turning_the_player_api_off_ends_every_tvs_recording_play(self):
        mine = preview.PreviewSession(
            id='mine3', channel_id=None, channel_name='', account_id=None, dir='', stderr_path='',
            transcode_audio=False, idle_timeout=15, max_seconds=None, connect_timeout=20,
            source=preview.SOURCE_FILE, recording_id=1, owner=preview.tv_owner(self.device_id))
        web = preview.PreviewSession(
            id='web3', channel_id=None, channel_name='', account_id=None, dir='', stderr_path='',
            transcode_audio=False, idle_timeout=15, max_seconds=None, connect_timeout=20,
            source=preview.SOURCE_FILE, recording_id=1)
        with preview._lock:
            preview._sessions.update({mine.id: mine, web.id: web})
        player_api.turned_off()
        self.assertFalse(mine.live)
        self.assertTrue(web.live)

    def test_a_bad_offset_and_states_with_nothing_to_play(self):
        rec = self.finished()
        for offset in (-1, 'soon', True, float('inf')):
            self.assertEqual(self.send(f'/recordings/{rec.id}/play', {'offset': offset}).status_code, 400)
        making = make_recording(status=REC_STATUS_CONVERTING)
        later = make_recording(status=REC_STATUS_SCHEDULED)
        db.session.commit()
        with mock.patch('app.playback.open_for_playback', side_effect=AssertionError('opened a file')):
            self.assertEqual(self.send(f'/recordings/{making.id}/play').status_code, 409)
            self.assertEqual(self.send(f'/recordings/{later.id}/play').status_code, 409)
        self.assertEqual(self.send('/recordings/999999/play').status_code, 404)

    def test_a_tv_reads_and_stops_only_its_own_pipeline_play(self):
        rec = self.finished()
        other_token, other_id = self.pair('Den')
        mine = preview.PreviewSession(
            id='mine1', channel_id=None, channel_name='', account_id=None, dir='', stderr_path='',
            transcode_audio=False, idle_timeout=15, max_seconds=None, connect_timeout=20,
            source=preview.SOURCE_FILE, recording_id=rec.id, owner=preview.tv_owner(self.device_id))
        with preview._lock:
            preview._sessions[mine.id] = mine
        base = f'/recordings/{rec.id}/hls/mine1'
        self.assertEqual(self.api(f'{base}/state').get_json()['state'], 'starting')
        for path in (f'{base}/state', f'{base}/index.m3u8', f'{base}/preview00001.ts'):
            self.assertEqual(self.api(path, token=other_token).status_code, 404, path)
        self.assertEqual(self.send(f'{base}/stop', token=other_token).status_code, 404)
        self.assertTrue(mine.live)
        # Under another recording's id it is not found either.
        self.assertEqual(self.api(f'/recordings/{rec.id + 1}/hls/mine1/state').status_code, 404)
        stopped = self.send(f'{base}/stop').get_json()
        self.assertEqual((stopped['state'], stopped['reason']), ('stopped', preview.REASON_USER))

    def test_removing_a_tv_ends_its_recording_play(self):
        mine = preview.PreviewSession(
            id='mine2', channel_id=None, channel_name='', account_id=None, dir='', stderr_path='',
            transcode_audio=False, idle_timeout=15, max_seconds=None, connect_timeout=20,
            source=preview.SOURCE_FILE, recording_id=1, recording_name='Show',
            owner=preview.tv_owner(self.device_id))
        with preview._lock:
            preview._sessions[mine.id] = mine
        self.assertEqual(player_recordings.watching()[0]['device_id'], self.device_id)
        player_api.remove(self.device_id)
        self.assertFalse(mine.live)

    def test_the_file_route_serves_the_recordings_own_file_with_ranges(self):
        import os
        import tempfile
        folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(folder, ignore_errors=True))
        path = os.path.join(folder, 'show.mp4')
        with open(path, 'wb') as fh:
            fh.write(bytes(range(256)) * 4)
        rec = self.finished(output_path=path)
        self.send('/hello', {'decoders': {'video': ['h264', 'hevc'], 'audio': ['aac']}})
        with mock.patch('app.playback.resolve_file', return_value=path) as resolved:
            # Knowing an id opens nothing: only a recording this TV was handed as a file.
            unasked = self.api(f'/recordings/{rec.id}/file')
            self.assertEqual(unasked.status_code, 409)
            resolved.assert_not_called()
            other_token, _other = self.pair('Den')
            with self.opened(path):
                self.assertEqual(self.send(f'/recordings/{rec.id}/play').get_json()['kind'], 'file')
            self.assertEqual(self.api(f'/recordings/{rec.id}/file', token=other_token).status_code, 409)
            resp = self.client.get(f'/api/player/v1/recordings/{rec.id}/file',
                                   headers={**self.auth(), 'Range': 'bytes=256-259'})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.get_data(), bytes([0, 1, 2, 3]))
        self.assertEqual(self.client.get(f'/api/player/v1/recordings/{rec.id}/file').status_code, 401)


class StreamLimitTests(_Case):
    def test_a_recording_the_login_made_is_one_of_its_streams_while_it_captures(self):
        self.assertEqual(feed.login_recordings(self.login.id), [])
        rec = self.own(name='The Game')
        make_recording(status=REC_STATUS_IN_PROGRESS, name='From the website', channel_id=self.alpha.id)
        self.own(status=REC_STATUS_SCHEDULED, name='Later')
        self.own(status=REC_STATUS_CONVERTING, name='Being made')
        db.session.commit()
        self.assertEqual([r.id for r in feed.login_recordings(self.login.id)], [rec.id])

    def test_a_tune_in_over_the_limit_is_refused_naming_the_recording(self):
        self.allow(True, True, streams=1)
        # By its title, as the TV's list has it, not the name its file gets.
        rec = self.own(name='2026-12-25 - The Game - ALPHA', program_title='The Game')
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0):
            resp = self.api(f'/stream/{feed.feed_id_of(self.beta)}.ts?play=p-1')
            self.assertEqual(resp.status_code, 503)
            body = resp.get_json()
            self.assertIn('it is recording "The Game"', body['error'])
            self.assertEqual(body['recording'], {'id': rec.id, 'title': 'The Game', 'same_channel': False})
            same = self.api(f'/stream/{self.fid}.ts?play=p-2').get_json()
            self.assertTrue(same['recording']['same_channel'])
            # A login that may not watch recordings is not handed one to play.
            self.allow(True, False)
            self.assertNotIn('recording', self.api(f'/stream/{self.fid}.ts?play=p-3').get_json())

    def test_a_login_not_told_whole_reasons_still_learns_which_recording(self):
        self.allow(True, True, streams=1)
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.full_refusals = False
        db.session.commit()
        rec = self.own(name='The Game')
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0):
            body = self.api(f'/stream/{self.fid}.ts?play=p-1').get_json()
        self.assertEqual(body['error'], feed.SHORT_REFUSALS[503])
        self.assertEqual(body['recording']['id'], rec.id)


class GiveWayTests(_Case):
    def test_a_starting_recording_ends_the_logins_newest_play_once_it_is_capturing(self):
        self.allow(True, True, streams=1)
        play = self.tv_play('p-1')
        rec = self.own(status=REC_STATUS_SCHEDULED, name='The Game')
        feed.recording_starting(self.login.id, rec.id, rec.name)
        feed._give_way_to_recordings()
        self.assertTrue(play.live, 'a recording that has not taken its seat ended a play')
        rec.status = REC_STATUS_IN_PROGRESS
        db.session.commit()
        feed._give_way_to_recordings()
        self.assertFalse(play.live)
        self.assertEqual(play.reason, feed.REASON_OWN_RECORDING)
        view = player_api.play_view(play, whole=False, recordings=True)
        self.assertNotIn('recording', player_api.play_view(play, whole=True, recordings=False))
        self.assertEqual(view['recording'], {'id': rec.id, 'title': 'The Game'})
        self.assertIn('The Game', play.detail)

    def test_with_room_on_the_login_nothing_gives_way_and_the_oldest_plays_stay(self):
        self.allow(True, True, streams=3)
        old, new = self.tv_play('p-1'), self.tv_play('p-2')
        new.started_mono = old.started_mono + 30
        rec = self.own(name='The Game')
        feed.recording_starting(self.login.id, rec.id, rec.name)
        feed._give_way_to_recordings()
        self.assertTrue(old.live and new.live)
        self.allow(True, True, streams=2)
        feed.recording_starting(self.login.id, rec.id, rec.name)
        feed._give_way_to_recordings()
        self.assertTrue(old.live)
        self.assertFalse(new.live)

    def test_a_recording_that_never_started_ends_nothing(self):
        self.allow(True, True, streams=1)
        play = self.tv_play('p-1')
        rec = self.own(status='FAILED')
        feed.recording_starting(self.login.id, rec.id, rec.name)
        feed._give_way_to_recordings()
        self.assertTrue(play.live)
        feed.recording_starting(None, rec.id, rec.name)     # a website's or a rule's: no note at all
        with feed._own_lock:
            self.assertEqual(list(feed._own_starting), [rec.id])

    def test_two_of_a_logins_recordings_starting_together_are_both_counted(self):
        self.allow(True, True, streams=2)
        one, two = self.tv_play('p-1'), self.tv_play('p-2')
        first = self.own(name='First', channel_id=self.alpha.id)
        second = self.own(status=REC_STATUS_SCHEDULED, name='Second', channel_id=self.beta.id)
        feed.recording_starting(self.login.id, first.id, first.name)
        feed.recording_starting(self.login.id, second.id, second.name)
        feed._give_way_to_recordings()
        # One recording is capturing: one play gives way. The other is still waited for.
        self.assertEqual(sorted([one.live, two.live]), [False, True])
        second.status = REC_STATUS_IN_PROGRESS
        db.session.commit()
        feed._give_way_to_recordings()
        self.assertFalse(one.live or two.live)

    def test_a_play_that_was_already_ending_is_not_said_to_have_given_way(self):
        self.allow(True, True, streams=1)
        play = self.tv_play('p-1')
        rec = self.own(name='The Game')
        feed._finish(play, feed.REASON_CLIENT_GONE)
        self.assertFalse(feed._finish(play, feed.REASON_OWN_RECORDING, own_recording=(rec.id, rec.name)))
        self.assertIsNone(play.own_recording)

    def test_the_recorder_notes_the_start_and_the_reaper_takes_its_turn(self):
        """The two call sites the tests above stand in for: without either line a starting
        recording would end no play."""
        import inspect
        from app import recorder
        start = inspect.getsource(recorder.start_recording)
        self.assertIn('output_feed.recording_starting(rec.made_by_login_id, rec.id, rec.program_title or rec.name)', start)
        self.assertLess(start.index('output_feed.recording_starting('),
                        start.index('_try_acquire_slot_with_preemption('))
        self.assertIn('_give_way_to_recordings()', inspect.getsource(feed._reap_turn))
        self.assertIn(feed.REASON_OWN_RECORDING, feed.CREDITED_ENDS)

    def test_a_play_its_own_recording_took_the_seat_of_names_the_recording(self):
        play = self.tv_play('p-1')
        feed.recording_starting(self.login.id, 41, 'The Game')
        feed._finish(play, feed.REASON_PREEMPTED)
        self.assertEqual(player_api.play_view(play, whole=False, recordings=True)['recording'], {'id': 41, 'title': 'The Game'})
        other = self.tv_play('p-2')
        feed._finish(other, feed.REASON_CLIENT_GONE)
        self.assertNotIn('recording', player_api.play_view(other, whole=False, recordings=True))

    def test_the_recorders_note_takes_no_lock_the_relay_holds(self):
        import threading
        done = threading.Event()
        login_id = self.login.id

        def note():
            feed.recording_starting(login_id, 1, 'x')
            done.set()

        with feed._lock:
            t = threading.Thread(target=note, daemon=True)
            t.start()
            self.assertTrue(done.wait(2.0), 'recording_starting() waited on the relay\'s lock')
        t.join(2.0)


if __name__ == '__main__':
    unittest.main()
