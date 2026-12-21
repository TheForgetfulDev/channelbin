"""The Maintenance page against the design that produced it.

DESIGN.md 7 ruled backup/restore, service control, the search index and storage
off Settings; DESIGN.md 16 (approved 2026-08-03) settles the page they landed on.
Rollout: dev/changelog/444. Each case here is a decision from that round that a
careless edit would quietly undo:

  * The card ORDER is the design, not an accident of the file - Storage and Index
    are what you read, Backup and Service are what you act on, and round 2 settled
    that reading comes first.
  * The return to Settings is a BACK link, not a forward jump-off. Rounds 1-8 drew
    it as a header pill naming Settings, which is the wrong half of DESIGN.md 4:
    these panels came off Settings, so going there is going back.
  * The four panels exist on exactly one page. Their absence from Settings is
    asserted in tests/test_settings_page_conformance.py; their presence here is
    the other half of the same claim.
  * The disk meter is drawn from a proportion the server actually sends. It was
    added to /api/system/storage-details in this same change, so the payload
    assertion is what stops the meter from being rendered against a field that
    quietly went away.

Layout itself (the meter's painted width, the 375px stack) needs real geometry and
is Tier 4 rather than anything this file can assert.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_maintenance_page_conformance
"""
import re
import unittest

from tests.support.app import make_test_app


class MaintenancePageConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # One app and one render for the whole class: every case reads the markup and
        # none rewrites the state it was rendered from (dev/changelog/979).
        cls.t = make_test_app()
        cls.client = cls.t.app.test_client()
        cls.html = cls.client.get('/maintenance').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def test_the_page_renders(self):
        self.assertEqual(self.client.get('/maintenance').status_code, 200)

    def test_page_has_exactly_one_h1_and_the_tab_names_the_page(self):
        """DESIGN.md 3.10, and 16.1's ruling that the page is called Maintenance. It is the
        System page's Maintenance tab since dev/changelog/1965, so the heading is System and
        the chosen tab, like the nav label, says Maintenance.
        """
        h1s = re.findall(r'<h1[^>]*>(.*?)</h1>', self.html, re.S)
        self.assertEqual(h1s, ['System'])
        self.assertIn('<a class="tab active" href="/maintenance" aria-current="page">Maintenance</a>',
                      self.html)

    def test_the_cards_render_in_the_approved_order(self):
        """DESIGN.md 16.1: Storage, Index, Backup, Service, plus two later cards.

        The bundle is its own card between Backup and Service rather than a row
        inside Backup - it is neither a backup nor a restore, and inside that card
        it sat between two rows of backup prose (dev/changelog/841).

        External tools sits second, with Storage, on 16.1's own read-then-act split:
        it is a readout with no controls (dev/changelog/910).

        The Readiness check sat first until it became a page of its own: it answers "can
        this install record", which is not maintenance (dev/changelog/1366).

        The EPG similarity scan sits with the Search index, the other on-demand pass over
        the database with a readout and a Run-now (dev/changelog/1325).
        """
        self.assertEqual(re.findall(r'<section class="card[^"]*" id="(m-[a-z]+)"', self.html),
                         ['m-storage', 'm-tools', 'm-index', 'm-epg',
                          'm-backup', 'm-bundle', 'm-service'])

    def test_what_you_read_beside_what_you_do(self):
        """Mockup 106 (dev/changelog/2141): two columns, the readouts in the main one and
        the three cards that act in the side one, on the shared .lg-cols that stacks under
        1280 wide (.lg-stack) and on a phone."""
        body = re.search(r'<div class="lg-cols lg-stack" id="m-body">(.*)', self.html, re.S)
        self.assertIsNotNone(body, 'the two columns are gone')
        cols = re.split(r'<div class="lg-col">', body.group(1))[1:]
        self.assertEqual(len(cols), 2)
        ids = [re.findall(r'id="(m-[a-z]+)"', c) for c in cols]
        self.assertEqual(ids, [['m-storage', 'm-tools', 'm-index', 'm-epg'],
                               ['m-backup', 'm-bundle', 'm-service']])

    def test_an_index_row_names_its_own_phone_areas(self):
        """The phone's band row names three areas ("lead main acts"); a row that sets only
        two columns leaves its badge on the area that spans both lines, over the index's
        name. Found in review before landing (dev/changelog/2141)."""
        with open('templates/maintenance.html') as fh:
            page = fh.read()
        phone = page[page.index('@media (max-width: 960px)'):]
        self.assertRegex(phone, r'\.band-row\.mt-ix\s*\{[^}]*grid-template-areas:\s*"lead main"\s*"lead acts"')
        self.assertRegex(phone, r'\.band-row\.mt-ix\s*>\s*\.row-acts\s*\{[^}]*grid-area:\s*acts')

    def test_the_columns_share_a_row_only_side_by_side(self):
        """With no big numbers there is no first row to leave, so the columns take it, but
        only from 1280 wide: stacked, both on row 1 would be drawn over each other."""
        with open('templates/maintenance.html') as fh:
            page = fh.read()
        self.assertRegex(page, r'@media \(min-width: 1280px\)\s*\{\s*#m-body > \.lg-col\s*\{\s*grid-row:\s*1;')
        self.assertNotRegex(page.split('@media')[0], r'#m-body > \.lg-col\s*\{[^}]*grid-row')

    def test_each_cards_action_is_in_its_head(self):
        """A card's one control sits on the right of its head (design/standard.md 4.7):
        Refresh, Rebuild now, Scan now, Back up now."""
        for card, control in (('m-storage', 'id="btn-refresh-storage"'),
                              ('m-index', 'id="btn-rebuild-index"'),
                              ('m-epg', 'data-act="epg-scan"'),
                              ('m-backup', 'id="btn-backup-now"')):
            head = re.search(rf'id="{card}">\s*<div class="card-head">(.*?)<div class="card-body">|'
                             rf'id="{card}">\s*<div class="card-head">(.*?)<div id=', self.html, re.S)
            self.assertIsNotNone(head, card)
            self.assertIn(control, head.group(1) or head.group(2), card)

    def test_no_back_link_to_settings(self):
        """DESIGN.md 4/16.1 (amended in dev/changelog/1277): Maintenance is its own sidebar
        destination, so a back arrow to Settings points sideways, not back."""
        self.assertNotIn('class="back"', self.html)
        self.assertNotIn('Moved off Settings', self.html)

    def test_every_panel_the_move_brought_across_is_here(self):
        """The controls, not just the cards: a card that arrived without its own
        action is a panel that looks moved and is not."""
        for hook in ('btn-refresh-storage', 'storage-details-content',
                     'search-index-rows', 'btn-rebuild-index',
                     'backup-select', 'btn-show-diff', 'btn-apply-backup', 'btn-backup-now',
                     'btn-restart-now'):
            self.assertIn(f'id="{hook}"', self.html, f'{hook} did not make the move')

    def test_the_page_loads_its_own_script_and_not_the_settings_one(self):
        """settings.js still owns the settings search and scrollspy; none of that
        exists here, and loading it would run a module against a DOM it cannot find."""
        self.assertIn('js/maintenance.js', self.html)
        self.assertNotIn('js/settings.js', self.html)

    def test_the_disk_meter_row_stacks(self):
        """BUGS.md 2026-08-03 @ 05:26 PM ET - the meter rendered 0px wide.

        `.meter` has no intrinsic width, so as a flex ITEM beside `.disk-head` it
        is sized by its content and its percentage-width fill resolves against
        zero. The bar was simply not there, with no error anywhere, and it looked
        correct at 375px only because the media query turned its row into a block.

        The width itself needs real layout and is Tier 4. What this asserts is the
        coupling: the JS emits the class and the CSS defines it, so neither can be
        dropped alone.
        """
        with open('static/js/maintenance.js') as fh:
            js = fh.read()
        with open('templates/maintenance.html') as fh:
            page = fh.read()
        meter_row = re.search(r'return `<div class="([^"]*)">\s*<div class="disk-head"', js)
        self.assertIsNotNone(meter_row, 'the disk meter row is gone')
        self.assertIn('mt-meter', meter_row.group(1),
                      'the meter row lost the class that stops it collapsing')
        desktop = page.split('@media')[0]
        self.assertRegex(desktop, r'\.mt-meter\s*\{\s*display:\s*block')

    def test_no_confirm_or_alert_survives_the_move(self):
        """The restart flow used confirm() on Settings. Both dialogs became
        buildModal()/showToast() in the move (DESIGN.md 3.7)."""
        with open('static/js/maintenance.js') as fh:
            js = fh.read()
        self.assertNotIn('confirm(', js, 'a blocking browser dialog survived the move')
        self.assertNotIn('alert(', js, 'a blocking browser dialog survived the move')
        self.assertIn('buildModal(', js)


class StorageDetailsPayloadTests(unittest.TestCase):
    """The disk meter's two ends come from the endpoint, not from the sidebar's
    rounded-GB stats block.

    /api/system/stats has reported disk usage in GB for the sidebar since long
    before this page existed, but it rounds and it answers a different question.
    The meter needs the same units the rest of the storage payload is measured in,
    so storage-details grew disk_total/disk_free in bytes (changelog 444).
    """

    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def test_storage_details_carries_both_ends_of_the_proportion(self):
        payload = self.client.get('/api/system/storage-details').get_json()
        self.assertIn('disk_total', payload)
        self.assertIn('disk_free', payload)
        for key in ('disk_total', 'disk_free'):
            value = payload[key]
            # None is a real answer (an unmounted path); the page draws no meter
            # rather than a meter reading zero.
            self.assertTrue(value is None or isinstance(value, int),
                            f'{key} is {value!r}, which is neither bytes nor null')

    def test_the_two_disk_readouts_agree_with_each_other(self):
        """One statvfs, two consumers. The sidebar's rounded GB and the meter's raw
        bytes describe the same filesystem, so a mount that reports oddly must
        report the same way on both surfaces rather than in two spellings.
        """
        storage = self.client.get('/api/system/storage-details').get_json()
        stats = self.client.get('/api/system/stats').get_json()
        if storage['disk_total'] is None or not stats.get('disk_dvr'):
            self.skipTest('no measurable filesystem for the configured dvr dir')
        self.assertAlmostEqual(storage['disk_total'] / 1073741824,
                               stats['disk_dvr']['total_gb'], delta=0.1)


class ReadinessMovedOffTests(unittest.TestCase):
    """The Readiness check left this page for its own (dev/changelog/1366). Its markup,
    script and menu counts went with it, so nothing here may still draw half of it."""

    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        cls.html = cls.t.app.test_client().get('/maintenance').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def test_no_readiness_card_or_script(self):
        self.assertNotIn('rd-content', self.html)
        self.assertNotIn('js/readiness.js', self.html)

    def test_the_maintenance_nav_link_carries_no_readiness_count(self):
        link = re.search(r'<a class="nav-link[^"]*" href="/maintenance">.*?</a>',
                         self.html, re.S)
        self.assertIsNotNone(link, 'the Maintenance nav link is gone')
        self.assertNotIn('nav-count-ready', link.group(0))
        self.assertNotIn('pip-ready', link.group(0))


if __name__ == '__main__':
    unittest.main()
