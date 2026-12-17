"""dev/tools/keep_main_current.sh: a dev box's main checkout only ever fast-forwards (dev/changelog/2071).

The script keeps a box that nobody lands on current, so its saved-guide timer and nightly
refresh run today's code. Every refusal is a stated reason and a non-zero exit, because a
checkout that quietly stops moving is how the guide store came to fail for a migration it
had never seen.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), 'dev', 'tools', 'keep_main_current.sh')


def git(cwd, *args):
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.test',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.test'}
    return subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class KeepMainCurrentTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.remote = os.path.join(self.root, 'remote.git')
        self.box = os.path.join(self.root, 'box')
        self.other = os.path.join(self.root, 'other')
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', self.remote], check=True)
        subprocess.run(['git', 'clone', '-q', self.remote, self.other], check=True, capture_output=True)
        self.commit(self.other, 'one')
        git(self.other, 'push', '-q', 'origin', 'main')
        subprocess.run(['git', 'clone', '-q', self.remote, self.box], check=True, capture_output=True)

    def commit(self, repo, name):
        with open(os.path.join(repo, 'a.txt'), 'a') as fh:
            fh.write(name + '\n')
        git(repo, 'add', 'a.txt')
        git(repo, 'commit', '-q', '-m', name)

    def run_script(self):
        proc = subprocess.run(['bash', SCRIPT, self.box], capture_output=True, text=True, timeout=60,
                              env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
        with open(os.path.join(self.box, 'dev', 'tmp', 'keep-current', 'state.json')) as fh:
            return proc.returncode, proc.stdout, json.load(fh)

    def push_new_commit(self):
        self.commit(self.other, 'two')
        git(self.other, 'push', '-q', 'origin', 'main')

    def test_a_box_behind_the_remote_is_brought_forward(self):
        self.push_new_commit()
        code, out, state = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertEqual(state['outcome'], 'ok')
        self.assertIn('->', state['reason'])
        self.assertEqual(git(self.box, 'rev-parse', 'HEAD'), git(self.other, 'rev-parse', 'HEAD'))

    def test_a_box_already_current_says_so_and_changes_nothing(self):
        before = git(self.box, 'rev-parse', 'HEAD')
        code, out, state = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertEqual(state['outcome'], 'ok')
        self.assertEqual(git(self.box, 'rev-parse', 'HEAD'), before)

    def test_a_checkout_off_main_is_left_alone_with_a_reason(self):
        self.push_new_commit()
        git(self.box, 'switch', '-q', '-c', 'other-branch')
        before = git(self.box, 'rev-parse', 'HEAD')
        code, out, state = self.run_script()
        self.assertEqual(code, 1, out)
        self.assertEqual(state['outcome'], 'skipped')
        self.assertIn('other-branch', state['reason'])
        self.assertEqual(git(self.box, 'rev-parse', 'HEAD'), before)

    def test_uncommitted_changes_to_a_tracked_file_stop_the_pull(self):
        self.push_new_commit()
        with open(os.path.join(self.box, 'a.txt'), 'a') as fh:
            fh.write('edited\n')
        before = git(self.box, 'rev-parse', 'HEAD')
        code, out, state = self.run_script()
        self.assertEqual(code, 1, out)
        self.assertIn('uncommitted', state['reason'])
        self.assertEqual(git(self.box, 'rev-parse', 'HEAD'), before)

    def test_commits_the_remote_lacks_are_never_overwritten(self):
        self.push_new_commit()
        self.commit(self.box, 'local only')
        before = git(self.box, 'rev-parse', 'HEAD')
        code, out, state = self.run_script()
        self.assertEqual(code, 1, out)
        self.assertIn('not a fast-forward', state['reason'])
        self.assertEqual(git(self.box, 'rev-parse', 'HEAD'), before)

    def test_a_box_ahead_of_the_remote_is_fine(self):
        """A landing fast-forwards main and then pushes; between the two it is ahead."""
        self.commit(self.box, 'landing')
        code, out, state = self.run_script()
        self.assertEqual(code, 0, out)
        self.assertIn('ahead of origin', state['reason'])

    def test_an_unreachable_remote_fails_loudly(self):
        shutil.rmtree(self.remote)
        code, out, state = self.run_script()
        self.assertEqual(code, 1, out)
        self.assertEqual(state['outcome'], 'failed')


if __name__ == '__main__':
    unittest.main()
