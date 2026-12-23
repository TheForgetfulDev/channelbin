"""Local channel-logo caching (dev/changelog/601).

Covers app/logo_cache.py: resolve_logo_url() (pure passthrough-vs-local-route switch),
the eligibility rule (TV Guide or any group membership only - never the whole catalog),
the change-detection rule (refetch only when logo_url itself changes, never on an
unchanged URL, and never repeatedly on a URL that already failed), the serving route,
account-delete teardown of cached files, and the logos a route fetches and keeps by
address while the cache is on, a lineup's among them (KeptLogoTests, dev/changelog/2232).

Runs against a throwaway temp SQLite DB and a throwaway temp directory - never the live
dvr.db or a real network call (requests.get is always patched).
    python3 -m unittest tests.test_logo_cache
"""
import os
import time
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.fakes import fake_http_response  # noqa: E402
from app import db  # noqa: E402
from app.database import Channel, LogoFile, ProviderChannel  # noqa: E402
from app.logo_cache import (  # noqa: E402
    resolve_logo_url, run_logo_cache_batch, delete_cached_logos, get_logo_cache_dir,
)
import app.logo_cache as logo_cache_mod  # noqa: E402


class ResolveLogoUrlTests(unittest.TestCase):
    """resolve_logo_url() is a pure function of already-loaded columns - no I/O - since
    every row-builder that renders logos calls it inside a per-row loop. It never hands a page
    the provider's address: an http one is mixed content on an https page, and some logo hosts
    send headers the browser complains about (dev/docs/BUGS.md 2026-12-06 08:44)."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_uncached_channel_points_at_local_route_not_the_provider(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/logo.png')
        db.session.commit()
        got = resolve_logo_url(ch)
        self.assertTrue(got.startswith(f'/api/channels/{ch.id}/logo?v='), got)
        self.assertNotIn('provider.test', got)

    def test_no_logo_url_at_all_returns_empty_string(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct)
        db.session.commit()
        self.assertEqual(resolve_logo_url(ch), '')

    def test_cached_channel_points_at_local_route(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/logo.png')
        ch.logo_cache_path = f'{ch.id}.png'
        db.session.commit()
        self.assertTrue(resolve_logo_url(ch).startswith(f'/api/channels/{ch.id}/logo?v='))

    def test_a_changed_logo_gets_a_new_address(self):
        """The route's answer is kept by the browser for a day, so the address must change
        with the logo or a replaced logo stays stale that long."""
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/a.png')
        db.session.commit()
        first = resolve_logo_url(ch)
        ch.logo_url = 'http://provider.test/b.png'
        self.assertNotEqual(resolve_logo_url(ch), first)


class EligibilityTests(unittest.TestCase):
    """Only TV Guide channels or channels in any group (either kind) are eligible - a
    catalog can be 100k+ channels and this must never try to cache all of it."""

    def setUp(self):
        self.t = make_test_app()
        self.cache_dir = os.path.join(self.t._tmpdir, 'images', 'logos')
        self.cfg = {'recording': {'images_dir': os.path.dirname(self.cache_dir),
                                  'logo_cache': {'enabled': True}}}

    def tearDown(self):
        self.t.cleanup()

    def _run(self):
        with mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod.requests, 'get', return_value=fake_http_response()):
            return run_logo_cache_batch(limit=50)

    def test_channel_not_in_guide_or_group_is_never_fetched(self):
        acct = seed.make_account()
        seed.make_channel(acct, name='Orphan', logo_url='http://provider.test/a.png',
                          in_guide=False)
        db.session.commit()
        attempted = self._run()
        self.assertEqual(attempted, 0)

    def test_in_guide_channel_is_eligible(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, name='Guide', logo_url='http://provider.test/a.png',
                               in_guide=True)
        db.session.commit()
        attempted = self._run()
        self.assertEqual(attempted, 1)
        db.session.refresh(ch)
        self.assertIsNotNone(ch.logo_cache_path)

    def test_channel_in_a_health_check_only_group_is_eligible(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, name='HC member', logo_url='http://provider.test/a.png',
                               in_guide=False)
        db.session.commit()
        seed.make_group(name='Health Check Group', members=[ch], recording=False)
        db.session.commit()
        attempted = self._run()
        self.assertEqual(attempted, 1)


class ChangeDetectionTests(unittest.TestCase):
    """Refetch only when logo_url itself changed since the last attempt - not on an
    unchanged URL, and not repeatedly on a URL that already failed."""

    def setUp(self):
        self.t = make_test_app()
        self.cache_dir = os.path.join(self.t._tmpdir, 'images', 'logos')
        self.cfg = {'recording': {'images_dir': os.path.dirname(self.cache_dir),
                                  'logo_cache': {'enabled': True}}}

    def tearDown(self):
        self.t.cleanup()

    def _run(self, response=None):
        with mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod.requests, 'get',
                               return_value=response or fake_http_response()):
            return run_logo_cache_batch(limit=50)

    def test_already_cached_unchanged_url_is_not_refetched(self):
        acct = seed.make_account()
        seed.make_channel(acct, logo_url='http://provider.test/a.png', in_guide=True)
        db.session.commit()
        self.assertEqual(self._run(), 1)  # first run caches it
        self.assertEqual(self._run(), 0)  # second run: nothing changed, no fetch

    def test_url_change_triggers_a_refetch(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/a.png', in_guide=True)
        db.session.commit()
        self.assertEqual(self._run(), 1)
        ch = db.session.get(Channel, ch.id)
        ch.logo_url = 'http://provider.test/b.png'
        db.session.commit()
        self.assertEqual(self._run(), 1)
        db.session.refresh(ch)
        self.assertEqual(ch.logo_cache_source_url, 'http://provider.test/b.png')

    def test_failed_fetch_is_not_retried_until_the_url_changes(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/broken.png', in_guide=True)
        db.session.commit()
        broken = fake_http_response(status=500)
        self.assertEqual(self._run(response=broken), 1)  # one attempt, records the failure
        db.session.refresh(ch)
        self.assertIsNone(ch.logo_cache_path)
        self.assertEqual(ch.logo_cache_source_url, 'http://provider.test/broken.png')
        # Same broken URL again: must NOT be retried (would hammer a dead provider link
        # every 5 minutes forever).
        self.assertEqual(self._run(response=broken), 0)

    def test_non_image_content_type_is_recorded_but_not_cached(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/error.html', in_guide=True)
        db.session.commit()
        html_resp = fake_http_response(content_type='text/html')
        self.assertEqual(self._run(response=html_resp), 1)
        db.session.refresh(ch)
        self.assertIsNone(ch.logo_cache_path)
        self.assertEqual(ch.logo_cache_source_url, 'http://provider.test/error.html')
        self.assertEqual(self._run(response=html_resp), 0)

    def test_svg_content_type_is_rejected_not_cached(self):
        """A stored SVG served through channel_logo executes provider-supplied <script>
        on the app's own origin (dev/docs/BUGS.md 2026-08-14) - only a raster allowlist
        may be cached."""
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/evil.svg', in_guide=True)
        db.session.commit()
        svg_resp = fake_http_response(content_type='image/svg+xml',
                                   body=b'<svg onload="alert(1)"></svg>')
        self.assertEqual(self._run(response=svg_resp), 1)
        db.session.refresh(ch)
        self.assertIsNone(ch.logo_cache_path)
        self.assertEqual(ch.logo_cache_source_url, 'http://provider.test/evil.svg')

    def test_response_is_closed_on_every_exit_path(self):
        """A leaked streamed connection holds a pooled socket open until GC
        (dev/docs/BUGS.md 2026-08-14) - _fetch_one_logo must close the response on a
        rejected content type, an oversize body, and a successful fetch alike."""
        acct = seed.make_account()
        seed.make_channel(acct, logo_url='http://provider.test/a.html', in_guide=True)
        db.session.commit()
        rejected = fake_http_response(content_type='text/html')
        self._run(response=rejected)
        rejected.__exit__.assert_called_once()

        acct2 = seed.make_account()
        seed.make_channel(acct2, logo_url='http://provider.test/b.png', in_guide=True)
        db.session.commit()
        accepted = fake_http_response(content_type='image/png')
        self._run(response=accepted)
        accepted.__exit__.assert_called_once()


class DisabledConfigTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_disabled_by_default_does_nothing(self):
        acct = seed.make_account()
        seed.make_channel(acct, logo_url='http://provider.test/a.png', in_guide=True)
        db.session.commit()
        cfg = {'recording': {'images_dir': '/nonexistent', 'logo_cache': {'enabled': False}}}
        with mock.patch.object(logo_cache_mod, 'load_config', return_value=cfg), \
             mock.patch.object(logo_cache_mod.requests, 'get') as get_mock:
            attempted = run_logo_cache_batch(limit=50)
        self.assertEqual(attempted, 0)
        get_mock.assert_not_called()


class ServingRouteTests(unittest.TestCase):
    """/api/channels/<id>/logo answers every logo a page shows: the cached file, or the
    provider's fetched for the request (dev/docs/BUGS.md 2026-12-06 08:44)."""

    def setUp(self):
        self.t = make_test_app()
        self.cache_dir = os.path.join(self.t._tmpdir, 'images', 'logos')
        os.makedirs(self.cache_dir, exist_ok=True)
        self.cfg = {'recording': {'images_dir': os.path.dirname(self.cache_dir),
                                  'logo_cache': {'enabled': True}}}

    def tearDown(self):
        self.t.cleanup()

    def _get(self, channel_id, response=None):
        with mock.patch('app.routes.channels.load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod.requests, 'get',
                               return_value=response or fake_http_response()) as get_mock:
            resp = self.t.client.get(f'/api/channels/{channel_id}/logo')
        return resp, get_mock

    def test_cached_logo_is_served(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/a.png', in_guide=True)
        db.session.commit()
        with open(os.path.join(self.cache_dir, f'{ch.id}.png'), 'wb') as f:
            f.write(b'fake-png-bytes')
        ch.logo_cache_path = f'{ch.id}.png'
        ch.logo_cache_source_url = ch.logo_url  # as the cache job records it
        db.session.commit()
        resp, get_mock = self._get(ch.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b'fake-png-bytes')
        self.assertEqual(resp.headers.get('X-Content-Type-Options'), 'nosniff')
        get_mock.assert_not_called()

    def test_a_cached_copy_of_a_replaced_logo_is_not_served(self):
        """A sync changed logo_url and the cache job has not run since: the old file would be
        kept by the browser for a day under the new address, so the new logo is fetched."""
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/new.png', in_guide=True)
        db.session.commit()
        with open(os.path.join(self.cache_dir, f'{ch.id}.png'), 'wb') as f:
            f.write(b'old-logo-bytes')
        ch.logo_cache_path = f'{ch.id}.png'
        ch.logo_cache_source_url = 'http://provider.test/old.png'
        db.session.commit()
        resp, get_mock = self._get(ch.id, fake_http_response(body=b'new-logo-bytes'))
        self.assertEqual(resp.data, b'new-logo-bytes')
        self.assertEqual(get_mock.call_args.args[0], 'http://provider.test/new.png')

    def test_the_database_connection_is_released_before_the_fetch(self):
        """A page asks for every logo at once; a request holding its pooled connection through
        a slow logo host starves the page's own requests (dev/changelog/1901)."""
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/slow.png')
        db.session.commit()
        seen = []

        def fetch(*_a, **_kw):
            seen.append(db.session().in_transaction())
            return fake_http_response()

        with mock.patch('app.routes.channels.load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod.requests, 'get', side_effect=fetch):
            resp = self.t.client.get(f'/api/channels/{ch.id}/logo')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(seen, [False])

    def test_uncached_logo_is_fetched_for_the_request(self):
        """Any catalog channel, not only the guide and group ones the cache job keeps."""
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/a.png')
        db.session.commit()
        resp, get_mock = self._get(ch.id, fake_http_response(body=b'png-from-provider'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b'png-from-provider')
        self.assertEqual(resp.mimetype, 'image/png')
        self.assertEqual(resp.headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(resp.headers.get('Cache-Control'), 'max-age=86400')
        self.assertEqual(get_mock.call_args.args[0], 'http://provider.test/a.png')
        db.session.refresh(ch)
        self.assertIsNone(ch.logo_cache_path)  # the job's column; the route keeps by address

    def test_a_missing_cached_file_falls_back_to_a_fetch(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/a.png', in_guide=True)
        ch.logo_cache_path = 'gone.png'
        db.session.commit()
        resp, get_mock = self._get(ch.id)
        self.assertEqual(resp.status_code, 200)
        get_mock.assert_called_once()

    def test_a_failed_fetch_is_a_404_the_browser_keeps_for_an_hour(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/dead.png')
        db.session.commit()
        resp, _ = self._get(ch.id, fake_http_response(status=500))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.headers.get('Cache-Control'), 'max-age=3600')
        self.assertIn('error', resp.get_json())

    def test_an_svg_is_never_served(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/evil.svg')
        db.session.commit()
        resp, _ = self._get(ch.id, fake_http_response(content_type='image/svg+xml',
                                                      body=b'<svg onload="alert(1)"></svg>'))
        self.assertEqual(resp.status_code, 404)

    def test_channel_with_no_logo_returns_404_without_a_fetch(self):
        acct = seed.make_account()
        ch = seed.make_channel(acct)
        db.session.commit()
        resp, get_mock = self._get(ch.id)
        self.assertEqual(resp.status_code, 404)
        get_mock.assert_not_called()

    def test_unknown_channel_returns_404(self):
        resp, get_mock = self._get(999999)
        self.assertEqual(resp.status_code, 404)
        get_mock.assert_not_called()


class KeptLogoTests(unittest.TestCase):
    """While the logo cache is on, a logo a route fetches is kept, one file per address:
    a channel's own that the job does not keep, and the one a lineup gives a channel
    (dev/changelog/2232)."""

    URL = 'http://provider.test/a.png'

    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)
        self.cache_dir = os.path.join(self.t._tmpdir, 'images', 'logos')
        self.cfg = {'recording': {'images_dir': os.path.dirname(self.cache_dir),
                                  'logo_cache': {'enabled': True}}}
        self.acct = seed.make_account()

    def channel(self, **kw):
        ch = seed.make_channel(self.acct, **kw)
        db.session.commit()
        return ch

    def _get(self, path, response=None):
        with mock.patch('app.routes.channels.load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod.requests, 'get',
                               return_value=response or fake_http_response()) as get_mock:
            resp = self.t.client.get(path)
        return resp, get_mock

    def kept_files(self):
        if not os.path.isdir(self.cache_dir):
            return []
        return sorted(os.listdir(self.cache_dir))

    def test_a_fetched_logo_is_kept_and_the_next_view_fetches_nothing(self):
        ch = self.channel(logo_url=self.URL)
        first, get_mock = self._get(f'/api/channels/{ch.id}/logo',
                                    fake_http_response(body=b'png-one'))
        self.assertEqual((first.status_code, first.data), (200, b'png-one'))
        get_mock.assert_called_once()
        row = LogoFile.query.one()
        self.assertEqual(row.url, self.URL)
        self.assertRegex(row.file_name, r'^a-[0-9a-f]{20}\.png$')
        self.assertEqual(self.kept_files(), [row.file_name])
        second, get_mock = self._get(f'/api/channels/{ch.id}/logo')
        self.assertEqual((second.status_code, second.data), (200, b'png-one'))
        self.assertEqual(second.headers.get('X-Content-Type-Options'), 'nosniff')
        get_mock.assert_not_called()

    def test_two_channels_with_one_address_share_one_file(self):
        one, two = self.channel(logo_url=self.URL), self.channel(logo_url=self.URL)
        self._get(f'/api/channels/{one.id}/logo')
        resp, get_mock = self._get(f'/api/channels/{two.id}/logo')
        self.assertEqual(resp.status_code, 200)
        get_mock.assert_not_called()
        self.assertEqual(len(self.kept_files()), 1)

    def test_with_the_cache_off_nothing_is_kept(self):
        self.cfg['recording']['logo_cache']['enabled'] = False
        ch = self.channel(logo_url=self.URL)
        for _ in range(2):
            resp, get_mock = self._get(f'/api/channels/{ch.id}/logo')
            self.assertEqual(resp.status_code, 200)
            get_mock.assert_called_once()
        self.assertEqual(LogoFile.query.count(), 0)
        self.assertFalse(os.path.exists(self.cache_dir), 'no cache folder while it is off')

    def test_a_failed_fetch_is_not_asked_again_for_a_day(self):
        ch = self.channel(logo_url=self.URL)
        resp, get_mock = self._get(f'/api/channels/{ch.id}/logo', fake_http_response(status=500))
        self.assertEqual(resp.status_code, 404)
        get_mock.assert_called_once()
        self.assertIsNone(LogoFile.query.one().file_name)
        resp, get_mock = self._get(f'/api/channels/{ch.id}/logo')
        self.assertEqual(resp.status_code, 404)
        get_mock.assert_not_called()
        row = LogoFile.query.one()
        row.tried_at = datetime.utcnow() - logo_cache_mod.RETRY_FAILED_AFTER - timedelta(minutes=1)
        db.session.commit()
        resp, get_mock = self._get(f'/api/channels/{ch.id}/logo')
        self.assertEqual(resp.status_code, 200)
        get_mock.assert_called_once()
        self.assertIsNotNone(LogoFile.query.one().file_name)

    def test_a_folder_that_cannot_be_written_still_serves_and_remembers_nothing(self):
        """Not being able to keep a logo is not a failed fetch: it must not be held off for
        a day as one."""
        ch = self.channel(logo_url=self.URL)
        with mock.patch.object(logo_cache_mod, '_write_kept', return_value=None):
            resp, get_mock = self._get(f'/api/channels/{ch.id}/logo',
                                       fake_http_response(body=b'png-one'))
            self.assertEqual((resp.status_code, resp.data), (200, b'png-one'))
            self.assertEqual(LogoFile.query.count(), 0)
            resp, get_mock = self._get(f'/api/channels/{ch.id}/logo',
                                       fake_http_response(body=b'png-one'))
        self.assertEqual(resp.status_code, 200)
        get_mock.assert_called_once()

    def test_a_request_that_waited_its_turn_is_answered_from_the_file_fetched_ahead(self):
        """A page asks for every logo it shows together and many channels share an address:
        one request fetches, the ones behind it find its file and fetch nothing."""
        ch = self.channel(logo_url=self.URL)
        test = self

        class TurnTakenAhead:
            """The wait for the address's turn, during which the request ahead kept it."""

            def __init__(self, url):
                test.assertEqual(url, test.URL)

            def __enter__(self):
                name = logo_cache_mod._write_kept(test.cache_dir, test.URL, b'png-ahead',
                                                  'image/png')
                logo_cache_mod._record_kept(test.URL, name)

            def __exit__(self, *exc):
                return False

        with mock.patch.object(logo_cache_mod, '_one_fetch', TurnTakenAhead):
            resp, get_mock = self._get(f'/api/channels/{ch.id}/logo')
        self.assertEqual((resp.status_code, resp.data), (200, b'png-ahead'))
        get_mock.assert_not_called()
        self.assertEqual(LogoFile.query.count(), 1)

    def test_one_address_has_one_turn_at_a_time_and_another_address_does_not_wait(self):
        import threading
        inside = threading.Event()
        release = threading.Event()
        order = []

        def first():
            with logo_cache_mod._one_fetch(self.URL):
                inside.set()
                release.wait(timeout=5)
                order.append('first')

        def second():
            with logo_cache_mod._one_fetch(self.URL):
                order.append('second')

        a = threading.Thread(target=first)
        a.start()
        self.assertTrue(inside.wait(timeout=5))
        b = threading.Thread(target=second)
        b.start()
        with logo_cache_mod._one_fetch('http://provider.test/other.png'):
            order.append('other')
        release.set()
        a.join(timeout=5)
        b.join(timeout=5)
        self.assertEqual(order, ['other', 'first', 'second'])
        self.assertEqual(logo_cache_mod._fetching, {})

    def test_stamping_an_address_twice_keeps_one_row(self):
        logo_cache_mod._record_kept(self.URL, None)
        logo_cache_mod._record_kept(self.URL, 'a-1.png')
        self.assertEqual([(r.url, r.file_name) for r in LogoFile.query.all()],
                         [(self.URL, 'a-1.png')])

    def test_the_sweep_takes_a_half_written_file_only_once_it_is_old(self):
        os.makedirs(self.cache_dir)
        old = os.path.join(self.cache_dir, 'a-dead.png.1.2.part')
        new = os.path.join(self.cache_dir, 'a-live.png.1.3.part')
        for path in (old, new):
            with open(path, 'wb') as f:
                f.write(b'x')
        aged = time.time() - logo_cache_mod.PART_FILE_MAX_AGE_SECONDS - 60
        os.utime(old, (aged, aged))
        logo_cache_mod.forget_unused(self.cfg)
        self.assertEqual(self.kept_files(), ['a-live.png.1.3.part'])

    def test_a_sweep_that_fails_is_tried_again_within_the_hour_and_the_job_goes_on(self):
        logo_cache_mod._next_sweep_at = None
        with mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
                mock.patch.object(logo_cache_mod, 'forget_unused',
                                  side_effect=RuntimeError('boom')), \
                self.assertLogs('app.logo_cache', level='ERROR'):
            self.assertEqual(logo_cache_mod.run_logo_cache_batch(), 0)
        self.assertLess(logo_cache_mod._next_sweep_at - time.monotonic(),
                        logo_cache_mod.SWEEP_RETRY_SECONDS + 1)

    def test_a_kept_file_that_is_gone_is_fetched_again(self):
        ch = self.channel(logo_url=self.URL)
        self._get(f'/api/channels/{ch.id}/logo')
        os.remove(os.path.join(self.cache_dir, self.kept_files()[0]))
        resp, get_mock = self._get(f'/api/channels/{ch.id}/logo')
        self.assertEqual(resp.status_code, 200)
        get_mock.assert_called_once()
        self.assertEqual(len(self.kept_files()), 1)

    def test_a_lineups_logo_is_kept_and_comes_before_the_channels_own(self):
        ch = self.channel(logo_url='http://provider.test/own.png')
        ch.lineup_logo_url = 'http://curator.test/lineup.png'
        db.session.commit()
        resp, get_mock = self._get(f'/api/channels/{ch.id}/logo',
                                   fake_http_response(body=b'lineup-png'))
        self.assertEqual(resp.data, b'lineup-png')
        self.assertEqual(get_mock.call_args.args[0], 'http://curator.test/lineup.png')
        resp, get_mock = self._get(f'/api/channels/{ch.id}/logo')
        self.assertEqual(resp.data, b'lineup-png')
        get_mock.assert_not_called()

    def test_a_lineup_logo_that_cannot_be_fetched_gives_way_to_the_channels_own(self):
        ch = self.channel(logo_url='http://provider.test/own.png')
        ch.lineup_logo_url = 'http://curator.test/dead.png'
        db.session.commit()

        def fetch(url, **_kw):
            return fake_http_response(status=500) if 'dead' in url else fake_http_response(
                body=b'own-png')
        with mock.patch('app.routes.channels.load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod.requests, 'get', side_effect=fetch):
            resp = self.t.client.get(f'/api/channels/{ch.id}/logo')
        self.assertEqual((resp.status_code, resp.data), (200, b'own-png'))
        self.assertEqual({r.url: bool(r.file_name) for r in LogoFile.query},
                         {'http://curator.test/dead.png': False,
                          'http://provider.test/own.png': True})

    def test_the_logo_of_a_channel_with_no_row_is_kept(self):
        # The route reads the provider channel alone, so one that has a row stands in.
        pc = db.session.get(ProviderChannel, self.channel(logo_url=None).provider_channel_id)
        pc.logo_url = 'http://curator.test/norow.png'
        db.session.commit()
        path = f'/api/channels/provider/{pc.id}/logo'
        self.assertEqual(self._get(path)[0].status_code, 200)
        resp, get_mock = self._get(path)
        self.assertEqual(resp.status_code, 200)
        get_mock.assert_not_called()

    def test_the_sweep_takes_only_what_nothing_gives_any_more(self):
        used, dropped = self.channel(logo_url=self.URL), self.channel(
            logo_url='http://provider.test/old.png')
        lineup = self.channel(logo_url=None)
        lineup.lineup_logo_url = 'http://curator.test/lineup.png'
        db.session.get(ProviderChannel, lineup.provider_channel_id).logo_url = (
            'http://curator.test/lineup.png')
        db.session.commit()
        for ch in (used, dropped, lineup):
            self._get(f'/api/channels/{ch.id}/logo')
        dropped.logo_url = 'http://provider.test/new.png'
        db.session.commit()
        for name in ('a-0000000000000000dead.png', '123.png'):
            with open(os.path.join(self.cache_dir, name), 'wb') as f:
                f.write(b'x')
        self.assertEqual(logo_cache_mod.forget_unused(self.cfg), 1)
        self.assertEqual(sorted(r.url for r in LogoFile.query),
                         ['http://curator.test/lineup.png', self.URL])
        files = self.kept_files()
        self.assertIn('123.png', files, 'the job\'s own file is not the sweep\'s to take')
        self.assertNotIn('a-0000000000000000dead.png', files)
        self.assertEqual(len(files), 3)

    def test_the_job_sweeps_once_a_day(self):
        with mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg), \
             mock.patch.object(logo_cache_mod, 'forget_unused') as sweep:
            run_logo_cache_batch(limit=5)
            run_logo_cache_batch(limit=5)
            self.assertEqual(sweep.call_count, 1)
            logo_cache_mod._next_sweep_at -= logo_cache_mod.SWEEP_EVERY_SECONDS + 1
            run_logo_cache_batch(limit=5)
            self.assertEqual(sweep.call_count, 2)


class PagesNeverLoadAProviderLogoTests(unittest.TestCase):
    """A page puts ChannelBin's logo route in its <img src>, never the provider's address
    (dev/docs/BUGS.md 2026-12-06 08:44)."""

    def setUp(self):
        self.t = make_test_app()
        acct = seed.make_account()
        self.ch = seed.make_channel(acct, name='Logo Channel', in_guide=True,
                                    logo_url='http://provider.test/logo-abc.png')
        seed.make_group(name='Logo Group', members=[self.ch])
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _assert_route_not_provider(self, path):
        resp = self.t.client.get(path)
        self.assertEqual(resp.status_code, 200, path)
        body = resp.get_data(as_text=True)
        self.assertNotIn('provider.test/logo-abc.png', body, path)
        self.assertIn(f'/api/channels/{self.ch.id}/logo?v=', body, path)

    def test_channel_page(self):
        self._assert_route_not_provider(f'/channels/{self.ch.id}')

    def test_channel_groups_page(self):
        self._assert_route_not_provider('/channel-groups')


class TeardownTests(unittest.TestCase):
    """CLAUDE.md's teardown rule: deleting an account must clean up everything the
    create path acquired, including cached logo files on disk."""

    def setUp(self):
        self.t = make_test_app()
        self.cache_dir = os.path.join(self.t._tmpdir, 'images', 'logos')
        os.makedirs(self.cache_dir, exist_ok=True)

    def tearDown(self):
        self.t.cleanup()

    def test_deleting_an_account_removes_its_cached_logo_files(self):
        from app.routes.accounts import _delete_account_and_jobs

        acct = seed.make_account()
        ch = seed.make_channel(acct, logo_url='http://provider.test/a.png', in_guide=True)
        cache_path = f'{ch.id}.png'
        full_path = os.path.join(self.cache_dir, cache_path)
        with open(full_path, 'wb') as f:
            f.write(b'fake-png-bytes')
        ch.logo_cache_path = cache_path
        db.session.commit()

        cfg = {'recording': {'images_dir': os.path.dirname(self.cache_dir),
                             'logo_cache': {'enabled': True}}}
        with mock.patch.object(logo_cache_mod, 'load_config', return_value=cfg):
            _delete_account_and_jobs(acct.id)

        self.assertFalse(os.path.exists(full_path))

    def test_deleting_an_account_with_no_cached_logos_does_not_error(self):
        from app.routes.accounts import _delete_account_and_jobs

        acct = seed.make_account()
        seed.make_channel(acct, logo_url='http://provider.test/a.png', in_guide=True)
        db.session.commit()
        _delete_account_and_jobs(acct.id)  # must not raise


class DeleteCachedLogosTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.cache_dir = os.path.join(self.t._tmpdir, 'images', 'logos')
        os.makedirs(self.cache_dir, exist_ok=True)
        self.cfg = {'recording': {'images_dir': os.path.dirname(self.cache_dir),
                                  'logo_cache': {'enabled': True}}}

    def tearDown(self):
        self.t.cleanup()

    def test_missing_file_is_ignored(self):
        with mock.patch.object(logo_cache_mod, 'load_config', return_value=self.cfg):
            delete_cached_logos(['does-not-exist.png'])  # must not raise

    def test_get_logo_cache_dir_resolves_from_cfg(self):
        self.assertEqual(get_logo_cache_dir(self.cfg), self.cache_dir)


if __name__ == '__main__':
    unittest.main()
