"""Dev-only /mockups/ static-serving route (changelog 270).

Guards two things: the gate (with flask.serve_mockups off - the default - the blueprint is
not registered, so /mockups/ 404s), and that when on it lists and serves files from
dev/mockups/ while rejecting path traversal. MOCKUPS_DIR is repointed at a temp dir so the
test never depends on the gitignored dev/mockups/ contents.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
import app.routes.mockups as mockups_mod  # noqa: E402


class MockupsRouteTests(unittest.TestCase):
    def test_route_absent_when_flag_off(self):
        # Override explicitly off: relying on the ambient default would couple this test to
        # whatever the real config.yaml happens to say (serve_mockups may be enabled locally).
        t = make_test_app(extra_overrides={'flask': {'serve_mockups': False}})
        self.addCleanup(t.cleanup)
        self.assertEqual(t.app.test_client().get('/mockups/').status_code, 404)

    def test_serves_listing_and_files_when_flag_on(self):
        t = make_test_app(extra_overrides={'flask': {'serve_mockups': True}})
        self.addCleanup(t.cleanup)
        with open(os.path.join(t._tmpdir, 'x.html'), 'w') as fh:
            fh.write('<h1>hi</h1>')
        with mock.patch.object(mockups_mod, 'MOCKUPS_DIR', t._tmpdir):
            c = t.app.test_client()
            listing = c.get('/mockups/')
            self.assertEqual(listing.status_code, 200)
            self.assertIn('x.html', listing.get_data(as_text=True))
            self.assertEqual(c.get('/mockups/x.html').status_code, 200)
            # send_from_directory rejects traversal; missing file 404s.
            self.assertEqual(c.get('/mockups/nope.html').status_code, 404)
            self.assertIn(c.get('/mockups/../config.yaml').status_code, (400, 404))

    def test_primary_mockups_get_own_section_with_description_and_date(self):
        # A numbered mockup and its build support files land in the same folder - the top
        # section must show only the former, described from its own <title>, and the
        # support files must still appear in the full listing further down.
        t = make_test_app(extra_overrides={'flask': {'serve_mockups': True}})
        self.addCleanup(t.cleanup)
        with open(os.path.join(t._tmpdir, '07-widget-page.html'), 'w') as fh:
            fh.write('<html><head><title>Mockup 07 - Widget page (round 2)</title></head>'
                      '<body></body></html>')
        for support in ('07-body.part.html', '07-fields.json', '07-page.css', 'build07.py'):
            with open(os.path.join(t._tmpdir, support), 'w') as fh:
                fh.write('x')
        with mock.patch.object(mockups_mod, 'MOCKUPS_DIR', t._tmpdir):
            body = t.app.test_client().get('/mockups/').get_data(as_text=True)
        primary_section, _, rest = body.partition('<h2>All files</h2>')
        self.assertIn('07-widget-page.html', primary_section)
        self.assertIn('Widget page (round 2)', primary_section)
        self.assertRegex(primary_section, r'\d{4}-\d{2}-\d{2}')
        for support in ('07-body.part.html', '07-fields.json', '07-page.css', 'build07.py'):
            self.assertNotIn(support, primary_section)
            self.assertIn(support, rest)

    def test_newest_first_and_a_page_not_titled_a_mockup_is_a_support_file(self):
        # The mockup being worked on is the newest, so it leads; a numbered page a build reads
        # (89-shell.html, the dev instance's own rendered Home) is not one a reader opens, so it
        # is under All files only (dev/changelog/1988).
        t = make_test_app(extra_overrides={'flask': {'serve_mockups': True}})
        self.addCleanup(t.cleanup)
        pages = {'05-old.html': '<title>Mockup 05 - Old page</title>',
                 '91-home.html': '<title>Mockup 91 - Home, round 3</title>',
                 '12-middle.html': '<title>Middle page - channelbin mockup 12</title>',
                 '89-shell.html': '<title>Home - ChannelBin</title>',
                 '88-untitled.html': '<html><body>no title</body></html>'}
        for name, text in pages.items():
            with open(os.path.join(t._tmpdir, name), 'w') as fh:
                fh.write(text)
        with mock.patch.object(mockups_mod, 'MOCKUPS_DIR', t._tmpdir):
            body = t.app.test_client().get('/mockups/').get_data(as_text=True)
        top, _, rest = body.partition('<h2>All files</h2>')
        order = [top.index(f'href="{n}"') for n in ('91-home.html', '12-middle.html', '05-old.html')]
        self.assertEqual(order, sorted(order))
        for support in ('89-shell.html', '88-untitled.html'):
            self.assertNotIn(support, top)
            self.assertIn(support, rest)

    def test_a_mockup_not_committed_yet_is_listed_and_served_from_its_link(self):
        # dev/mockups/wip/<name>/ holds links into another checkout (dev/changelog/1814): the
        # listing names each linked page in its own section with the checkout's name, serves
        # it through the link, and skips a link whose target is gone and any support file.
        t = make_test_app(extra_overrides={'flask': {'serve_mockups': True}})
        self.addCleanup(t.cleanup)
        elsewhere = os.path.join(t._tmpdir, 'other-checkout')
        os.makedirs(elsewhere)
        with open(os.path.join(elsewhere, '70-new-page.html'), 'w') as fh:
            fh.write('<html><head><title>Mockup 70 - A new page (round 1)</title></head></html>')
        served = os.path.join(t._tmpdir, 'mockups')
        slot = os.path.join(served, 'wip', 'my-slot')
        os.makedirs(slot)
        with open(os.path.join(served, '05-old.html'), 'w') as fh:
            fh.write('<title>Mockup 05 - Old page</title>')
        os.symlink(os.path.join(elsewhere, '70-new-page.html'), os.path.join(slot, '70-new-page.html'))
        os.symlink(os.path.join(elsewhere, '71-gone.html'), os.path.join(slot, '71-gone.html'))
        os.symlink(os.path.join(elsewhere, '70-new-page.html'), os.path.join(slot, '70-body.part.html'))
        with mock.patch.object(mockups_mod, 'MOCKUPS_DIR', served):
            c = t.app.test_client()
            body = c.get('/mockups/').get_data(as_text=True)
            page = c.get('/mockups/wip/my-slot/70-new-page.html')
            self.assertEqual(page.status_code, 200)
            self.assertIn('A new page (round 1)', page.get_data(as_text=True))
            self.assertEqual(c.get('/mockups/wip/my-slot/71-gone.html').status_code, 404)
        wip, _, committed = body.partition('<h2>Committed</h2>')
        self.assertIn('In progress, not committed yet', wip)
        self.assertIn('href="wip/my-slot/70-new-page.html"', wip)
        self.assertIn('my-slot', wip)
        self.assertIn('A new page (round 1)', wip)
        self.assertNotIn('71-gone.html', body)
        self.assertNotIn('70-body.part.html', wip)
        self.assertIn('05-old.html', committed)
        self.assertNotIn('05-old.html', wip)

    def test_no_in_progress_section_without_any(self):
        t = make_test_app(extra_overrides={'flask': {'serve_mockups': True}})
        self.addCleanup(t.cleanup)
        with mock.patch.object(mockups_mod, 'MOCKUPS_DIR', t._tmpdir):
            body = t.app.test_client().get('/mockups/').get_data(as_text=True)
        self.assertNotIn('In progress', body)
        self.assertNotIn('<h2>Committed</h2>', body)


class DevNavHostTests(unittest.TestCase):
    """The nav strip's links to the dev tools behind the reverse proxy go to the box serving
    the page, never a fixed address: with two dev boxes the proxy points at one of them, and the
    other's address was a dead link (dev/changelog/2261)."""

    def setUp(self):
        self.t = make_test_app(extra_overrides={'flask': {'serve_mockups': True}})
        self.addCleanup(self.t.cleanup)
        with open(os.path.join(self.t._tmpdir, 'devnav.js'), 'w') as fh:
            fh.write(f"const X = 1;\n{mockups_mod._LAN_HOST_LINE}\n")

    def _get(self, address):
        with mock.patch.object(mockups_mod, 'MOCKUPS_DIR', self.t._tmpdir), \
                mock.patch.object(mockups_mod, '_own_lan_address', return_value=address):
            return self.t.app.test_client().get('/mockups/devnav.js')

    def test_the_serving_boxs_address_is_filled_in(self):
        resp = self._get('192.168.1.102')
        self.assertEqual(resp.status_code, 200)
        self.assertIn("const LAN_HOST = '192.168.1.102';", resp.get_data(as_text=True))

    def test_no_address_leaves_the_page_to_use_its_own_host(self):
        self.assertIn(mockups_mod._LAN_HOST_LINE, self._get(None).get_data(as_text=True))

    def test_a_request_from_this_box_has_no_lan_address(self):
        with self.t.app.test_request_context('/', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            self.assertIsNone(mockups_mod._own_lan_address())


if __name__ == '__main__':
    unittest.main()
