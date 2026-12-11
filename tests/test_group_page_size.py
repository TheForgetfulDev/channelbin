"""The size a channel list is drawn at is one stored answer for every group page
(dev/changelog/1997): read where the page is built, checked against the menu, and handed to the
page's script alongside the menu itself."""
import json
import unittest

from app.channel_groups import DEFAULT_ROW_PAGE_SIZE, ROW_PAGE_SIZE_PREF, ROW_PAGE_SIZES, read_row_page_size
from app.database import UserPref, db
from tests.support.app import make_test_app
from tests.support.seed import make_account, make_channel, make_group


def _boot_fields(html):
    start = html.index('pageSize:')
    return html[start:html.index('\n', html.index('pageSizes:'))]


class RowPageSizeTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        acc = make_account()
        chs = [make_channel(acc, name=f'Ch {n}') for n in range(3)]
        db.session.flush()
        self.g1 = make_group(name='One', members=chs, in_guide=False)
        self.g2 = make_group(name='Two', members=chs[:1], in_guide=False)
        db.session.commit()
        self.group_ids = [self.g1.id, self.g2.id]
        self.addCleanup(self.t.cleanup)

    def _store(self, raw):
        db.session.add(UserPref(key=ROW_PAGE_SIZE_PREF, value=raw))
        db.session.commit()

    def test_nothing_stored_is_the_default_of_one_hundred(self):
        self.assertEqual(DEFAULT_ROW_PAGE_SIZE, 100)
        self.assertEqual(read_row_page_size(), 100)

    def test_the_menu_is_fifty_hundred_two_fifty_five_hundred_and_all(self):
        self.assertEqual(ROW_PAGE_SIZES, (50, 100, 250, 500, 'all'))

    def test_a_stored_size_on_the_menu_is_read_back(self):
        for size in ROW_PAGE_SIZES:
            with self.subTest(size=size):
                db.session.query(UserPref).filter_by(key=ROW_PAGE_SIZE_PREF).delete()
                self._store(json.dumps(size))
                self.assertEqual(read_row_page_size(), size)

    def test_a_value_off_the_menu_or_not_json_falls_back_to_the_default(self):
        for raw in ('75', '"huge"', 'null', '[50]', '{not json'):
            with self.subTest(raw=raw):
                db.session.query(UserPref).filter_by(key=ROW_PAGE_SIZE_PREF).delete()
                self._store(raw)
                self.assertEqual(read_row_page_size(), 100)

    def test_a_size_saved_through_the_prefs_route_opens_every_group_at_it(self):
        saved = self.t.client.post(f'/api/user-prefs/{ROW_PAGE_SIZE_PREF}', json={'value': 250})
        self.assertEqual(saved.status_code, 200)
        db.session.remove()
        for gid in self.group_ids:
            html = self.t.client.get(f'/channel-groups/{gid}').get_data(as_text=True)
            fields = _boot_fields(html)
            self.assertIn('pageSize: 250', fields, gid)
            self.assertIn('pageSizes: [50, 100, 250, 500, "all"]', fields, gid)

    def test_a_group_page_with_nothing_stored_opens_at_one_hundred(self):
        html = self.t.client.get(f'/channel-groups/{self.group_ids[0]}').get_data(as_text=True)
        self.assertIn('pageSize: 100', _boot_fields(html))


if __name__ == '__main__':
    unittest.main()
