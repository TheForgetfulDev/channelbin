"""The Accounts list's Add account dialog, driven in a real DOM (mockup 100,
dev/changelog/2077).

Invariants:
  (a) Add account opens a dialog; /accounts/new sends to /accounts?add=1, which opens it and
      drops the flag from the address.
  (b) It is a Settings list with Basic and Advanced: Basic shows the type, the name, the
      provider and where it connects; Advanced adds how it runs.
  (c) The type shows one set of connection rows: Xtream's server, username and password, or
      M3U's playlist and its guide (Basic for M3U, which has no guide of its own).
  (d) The Provider choice offers None, each provider with its accounts, and New provider...,
      which asks for its name.
  (e) Nothing is sent while a rule fails, and the dialog says which; a good form posts once to
      /api/accounts with the Provider choice, then goes to the account's page with the words
      kept for it.

  python3 -m unittest tests.test_add_account_dialog
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.account_links import create_provider  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
HARNESS = os.path.join(REPO, 'tests', 'support', 'add_account_dialog.mjs')


@unittest.skipUnless(shutil.which('node') and os.path.isdir(JSDOM), 'needs node and jsdom')
class AddAccountDialogTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()
        acct = seed.make_account(name='Strong A')
        db.session.commit()
        create_provider('Strong', [acct.id])
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _drive(self, path):
        html = self.client.get(path).get_data(as_text=True)
        tmp = tempfile.mkdtemp(prefix='add_account_dialog_')
        try:
            page = os.path.join(tmp, 'page.html')
            with open(page, 'w') as fh:
                fh.write(html)
            out = subprocess.run(['node', HARNESS, page, REPO, path],
                                 capture_output=True, text=True, timeout=60)
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        result = json.loads(out.stdout)
        self.assertEqual(result['errors'], [])
        return result

    def test_the_dialog_end_to_end(self):
        r = self._drive('/accounts')
        self.assertFalse(r['openOnLoad'])
        self.assertEqual(r['title'], 'Add account')
        self.assertEqual(r['basic'], ['type', 'name', 'provider', 'base', 'user', 'pass'])
        self.assertIn('more are in Advanced', r['note'])
        self.assertEqual(r['advanced'], ['type', 'name', 'provider', 'base', 'user', 'pass',
                                         'epg-x', 'auto', 'hours', 'conn', 'norm', 'check', 'color'])
        self.assertEqual(r['m3u'], ['type', 'name', 'provider', 'm3u', 'epg-m'])
        self.assertEqual([v for v, _label in r['providers']][0], '')
        self.assertIn(['new', 'New provider...'], r['providers'])
        self.assertTrue(any(label == 'Strong (1 account)' for _v, label in r['providers']))
        self.assertTrue(r['newProvShown'])
        self.assertEqual(r['emptyError'], 'Name is required.')
        self.assertEqual(r['noProviderName'], 'Give the new provider a name.')
        self.assertEqual(r['postsBefore'], 0)
        self.assertEqual(len(r['posts']), 1)
        body = r['posts'][0]['body']
        self.assertEqual(r['posts'][0]['path'], '/api/accounts')
        self.assertEqual((body['account_type'], body['name'], body['m3u_url'], body['provider'],
                          body['provider_name'], body['sync_enabled']),
                         ('m3u', 'Harbor TV', 'http://harbor.test/get.php', 'new', 'Harbor', True))
        self.assertEqual(r['navigations'], 1)
        self.assertIn('Harbor TV', r['pendingToast'])

    def test_accounts_new_opens_it_and_drops_the_flag(self):
        self.assertTrue(self.client.get('/accounts/new').headers['Location'].endswith('/accounts?add=1'))
        r = self._drive('/accounts?add=1')
        self.assertTrue(r['openOnLoad'])
        self.assertEqual(r['urlAfterLoad'], '/accounts')


if __name__ == '__main__':
    unittest.main()
