"""The ChannelBin TV app held for TVs to update from (app/player_app.py, dev/changelog/2304):
what an upload has to be, the page's upload and remove, and what a paired TV is handed."""
import hashlib
import io
import json
import os
import zipfile

from app import player_app
from app.storage_dirs import configured_write_dirs
from tests.support.csrf import csrf_token
from tests.support.player_api import V1, PlayerCase


def apk(version='0.4.0', code=7, package=player_app.PACKAGE, entry=player_app.VERSION_ENTRY,
        said=None, padding=0) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as z:
        z.writestr('AndroidManifest.xml', b'\x03\x00' + os.urandom(padding))
        z.writestr(entry, said if said is not None else
                   json.dumps({'package': package, 'version': version, 'version_code': code}))
    return out.getvalue()


class _AppCase(PlayerCase):
    PAGE = '/api/iptv-output/tv-app'

    def upload(self, data, name='app-release.apk'):
        return self.client.post(self.PAGE, data={'app': (io.BytesIO(data), name)},
                                content_type='multipart/form-data')

    def folder(self):
        return player_app.app_dir()


class UploadTests(_AppCase):
    def test_an_uploaded_build_is_what_a_tv_is_told_and_handed(self):
        data = apk()
        self.assertEqual(self.upload(data).get_json()['version'], '0.4.0')
        self.assertEqual(self.api('/app').get_json(), {
            'version': '0.4.0', 'version_code': 7, 'size': len(data),
            'sha256': hashlib.sha256(data).hexdigest()})
        got = self.api('/app/download')
        self.addCleanup(got.close)
        self.assertEqual((got.status_code, got.data), (200, data))
        self.assertEqual(got.mimetype, player_app.MIMETYPE)

    def test_a_new_build_takes_the_place_of_the_old_one(self):
        self.upload(apk())
        self.upload(apk('0.5.0', 8))
        self.assertEqual(self.api('/app').get_json()['version_code'], 8)
        self.assertEqual(os.listdir(self.folder()), [player_app.FILENAME])

    def test_what_is_not_the_app_is_refused_and_the_held_build_stays(self):
        self.upload(apk())
        good = apk()
        for name, data in {
                'not a zip': b'hello', 'empty': b'', 'cut short': good[:len(good) // 2],
                'no version entry': apk(entry='assets/other.json'),
                'another app': apk(package='com.example.other'),
                'not json': apk(said='{'), 'not an object': apk(said='[1]'),
                'nested too deep': apk(said='[' * 4000),
                'code is a word': apk(code='7'), 'code is true': apk(code=True), 'code is zero': apk(code=0),
                'no version': apk(version=''), 'a huge entry': apk(said=' ' * 5000 + '{}')}.items():
            with self.subTest(name):
                answer = self.upload(data)
                self.assertEqual(answer.status_code, 400)
                self.assertTrue(answer.get_json()['error'])
                self.assertEqual(self.api('/app').get_json()['version_code'], 7)

    def test_an_upload_larger_than_the_rest_of_the_site_takes_is_accepted_here_only(self):
        big = apk(padding=self.t.app.config['MAX_CONTENT_LENGTH'] + 1)
        self.assertEqual(self.upload(big).status_code, 200)
        self.t.app.config['WTF_CSRF_ENABLED'] = True     # what reads the body first in a real one
        self.addCleanup(self.t.app.config.__setitem__, 'WTF_CSRF_ENABLED', False)
        elsewhere = self.client.post('/api/profiles/1/poster', data={'poster': (io.BytesIO(big), 'a.png')},
                                     content_type='multipart/form-data')
        self.assertEqual(elsewhere.status_code, 413)

    def test_the_upload_has_a_cap_of_its_own_and_the_refusal_names_it(self):
        too_big = b'x' * (player_app.MAX_REQUEST_BYTES + 1)
        answer = self.upload(too_big)
        self.assertEqual(answer.status_code, 413)
        self.assertIn('64 MB', answer.get_json()['error'])

    def test_the_upload_and_the_removal_need_the_csrf_token(self):
        self.t.app.config['WTF_CSRF_ENABLED'] = True
        self.addCleanup(self.t.app.config.__setitem__, 'WTF_CSRF_ENABLED', False)
        self.assertEqual(self.upload(apk()).status_code, 400)
        self.assertEqual(self.client.delete(self.PAGE).status_code, 400)
        token = csrf_token(self.client)
        big = apk(padding=self.t.app.config['MAX_CONTENT_LENGTH'] + 1)
        sent = self.client.post(self.PAGE, data={'app': (io.BytesIO(big), 'a.apk')},
                                content_type='multipart/form-data', headers={'X-CSRFToken': token})
        self.assertEqual(sent.status_code, 200)

    def test_a_folder_that_cannot_be_written_is_said(self):
        os.makedirs(os.path.dirname(self.folder()), exist_ok=True)
        with open(self.folder(), 'w'):
            pass
        self.addCleanup(os.remove, self.folder())
        answer = self.upload(apk())
        self.assertEqual(answer.status_code, 500)
        self.assertIn(self.folder(), answer.get_json()['error'])

    def test_removing_it_leaves_nothing(self):
        self.upload(apk())
        self.assertEqual(self.client.delete(self.PAGE).status_code, 200)
        self.assertEqual(os.listdir(self.folder()), [])
        self.assertEqual(self.api('/app').status_code, 404)
        self.assertEqual(self.api('/app/download').status_code, 404)
        self.assertEqual(self.client.delete(self.PAGE).status_code, 404)


class TvTests(_AppCase):
    def test_only_a_paired_tv_is_told_or_handed_it(self):
        self.upload(apk())
        for path in ('/app', '/app/download'):
            self.assertEqual(self.client.get(V1 + path).status_code, 401, path)

    def test_a_file_damaged_on_disk_is_not_offered(self):
        self.upload(apk())
        with open(player_app.app_path(), 'wb') as fh:
            fh.write(b'damaged')
        self.assertEqual(self.api('/app').status_code, 404)

    def test_the_file_is_read_once_until_it_changes(self):
        self.upload(apk())
        first = player_app.current()
        self.assertIs(player_app.current(), first)
        self.upload(apk('0.5.0', 8))
        self.assertEqual(player_app.current().version, '0.5.0')


class PageTests(_AppCase):
    def page(self):
        return self.client.get('/iptv-output').get_data(as_text=True)

    def test_the_card_names_the_build_and_the_tvs_behind_it(self):
        self.assertIn('App updates</div>', self.page())
        self.assertNotIn('data-act="tv-app-remove"', self.page())
        self.upload(apk())
        page = self.page()
        self.assertIn('App update: 0.4.0</div>', page)
        self.assertIn('data-act="tv-app-remove"', page)
        self.assertIn('app 0.1.0 (too old to update itself: install 0.4.0 on it by hand once)', page)

    def test_the_row_is_gone_while_the_player_api_is_off(self):
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        self.assertNotIn('of-tv-app', self.page())

    def test_a_tv_that_can_update_itself_is_only_called_older(self):
        build = player_app.AppBuild('0.5.0', 12, '', 0, None)
        self.assertEqual(player_app.behind_words('0.4.0', build), 'older')
        self.assertEqual(player_app.behind_words('0.5.0', build), '')

    def test_the_folder_is_the_sandboxs(self):
        self.assertTrue(self.folder().startswith(self.t._tmpdir))

    def test_older_compares_numbers_and_says_nothing_about_a_version_it_cannot_read(self):
        build = player_app.AppBuild('0.10.0', 9, '', 0, None)
        for version, older in {'0.9.0': True, '0.10.0': False, '0.11.0': False, '': False,
                               'stand-in-1': False}.items():
            self.assertEqual(player_app.is_older(version, build), older, version)
        self.assertFalse(player_app.is_older('0.1.0', None))


class FolderTests(_AppCase):
    def test_the_folder_is_beside_the_database_and_checked_only_while_the_api_is_on(self):
        cfg = {'database': {'path': '/config/dvr.db'},
               'integrations': {'output_feed': {'enabled': True}, 'player_api': {'enabled': True}}}
        folder = '/config/instance/player-app'
        self.assertEqual(player_app.dir_for(cfg), folder)
        self.assertIn(folder, [p for p, _r in configured_write_dirs(cfg)])
        cfg['integrations']['player_api']['enabled'] = False
        self.assertNotIn(folder, [p for p, _r in configured_write_dirs(cfg)])
