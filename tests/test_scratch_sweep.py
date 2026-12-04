"""dev/tools/scratch_sweep.py: what finished agent sessions leave in their scratch folders, and
the close-out's [DISK] line (dev/changelog/1875)."""
import importlib.util
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sweeper = _load('scratch_sweep', REPO / 'dev' / 'tools' / 'scratch_sweep.py')

NOW = time.time()
OLD = NOW - 2 * 86400
GB = 2**30


class _Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'claude-1000'
        self.proc = Path(tmp.name) / 'proc'
        self.proc.mkdir()

    def file(self, rel, data=b'x', size=None):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        if size is not None:
            os.truncate(p, size)   # sparse: a large file that takes no disk
        return p

    def age(self, folder, when=OLD):
        folder = self.root / folder
        for dirpath, dirnames, filenames in os.walk(folder):
            for name in dirnames + filenames:
                os.utime(os.path.join(dirpath, name), (when, when))
        os.utime(folder, (when, when))

    def hold(self, pid, path, kind='fd'):
        """A process in the fake /proc holding `path` open (or working in it)."""
        base = self.proc / str(pid)
        if kind == 'fd':
            (base / 'fd').mkdir(parents=True, exist_ok=True)
            os.symlink(path, base / 'fd' / '3')
        else:
            base.mkdir(parents=True, exist_ok=True)
            os.symlink(path, base / 'cwd')

    def sweep(self, **kw):
        return sweeper.sweep(self.root, str(self.proc), now=NOW, **kw)


class SweepTests(_Scratch):
    """dev/docs/BUGS.md 2026-12-04: five copies of prod's database (1.2-3.4 GB each, 1-5 days
    old) sat in the scratch folders of finished sessions until the root disk had 3.7 GB free."""

    def test_a_finished_session_loses_its_databases_and_large_files_and_keeps_the_rest(self):
        named = self.file('s/111/scratchpad/dvr.db')
        wal = self.file('s/111/scratchpad/dvr.db-wal')
        packed = self.file('s/111/scratchpad/g.db.zst')
        by_magic = self.file('s/111/scratchpad/copy.bin', sweeper.SQLITE_MAGIC + b'rest')
        large = self.file('s/111/scratchpad/out.ts', size=sweeper.LARGE_BYTES)
        note = self.file('s/111/scratchpad/notes.txt', b'keep me')
        old_layout = self.file('-home-user-project/abcd-uuid/scratchpad/prod.sqlite')
        self.age('s/111')
        self.age('-home-user-project/abcd-uuid')
        swept = self.sweep()
        for p in (named, wal, packed, by_magic, large, old_layout):
            self.assertFalse(p.exists(), p.name)
        self.assertTrue(note.exists())
        self.assertTrue((self.root / 's' / '111').is_dir(), 'the folder itself stays')
        self.assertEqual(len(swept.removed), 6)
        self.assertEqual(swept.kept, [])

    def test_a_session_holding_any_file_open_keeps_everything(self):
        db = self.file('s/111/scratchpad/dvr.db')
        task = self.file('s/111/tasks/out.log', b'log')
        self.age('s/111')
        self.hold(4242, str(task))
        swept = self.sweep()
        self.assertTrue(db.exists())
        self.assertEqual([(p.name, why) for p, _, why in swept.kept], [('dvr.db', 'open')])

    def test_a_session_working_in_its_folder_keeps_everything(self):
        db = self.file('s/111/scratchpad/dvr.db')
        self.age('s/111')
        self.hold(4242, str(self.root / 's' / '111' / 'scratchpad'), kind='cwd')
        self.sweep()
        self.assertTrue(db.exists())

    def test_a_session_that_wrote_anything_in_the_last_day_keeps_its_old_copy(self):
        db = self.file('s/111/scratchpad/dvr.db')
        self.age('s/111')
        self.file('s/111/scratchpad/notes.txt', b'still going')
        swept = self.sweep()
        self.assertTrue(db.exists())
        self.assertEqual([why for _, _, why in swept.kept], ['recent'])

    def test_a_dry_run_names_what_would_go_and_deletes_nothing(self):
        db = self.file('s/111/scratchpad/dvr.db')
        self.age('s/111')
        swept = self.sweep(dry_run=True)
        self.assertTrue(db.exists())
        self.assertEqual([p for p, _ in swept.removed], [db])
        self.assertIn('would delete 1 file(s)', sweeper.describe(swept, dry_run=True))

    def test_nothing_outside_a_session_folder_is_touched(self):
        loose = self.file('stray.db')
        skills = self.file('bundled-skills/x/skill.db')
        os.utime(loose, (OLD, OLD))
        self.age('bundled-skills')
        self.sweep()
        self.assertTrue(loose.exists())
        self.assertTrue(skills.exists())

    def test_a_missing_scratch_root_is_nothing_to_do(self):
        swept = sweeper.sweep(self.root / 'absent', str(self.proc), now=NOW)
        self.assertEqual(swept, sweeper.Swept([], []))
        self.assertIsNone(sweeper.describe(swept))


class DiskLineTests(_Scratch):
    def test_plenty_free_is_info_naming_every_holder(self):
        level, text = sweeper.status_line(sweeper.Swept([], []), 20 * GB, GB // 2,
                                          [('sports-bench', 3 * GB), ('guide-store-work', GB)],
                                          6 * GB)
        self.assertEqual(level, 'INFO')
        self.assertIn('20.0 GB free on /', text)
        self.assertIn('sports-bench 3.0 GB, guide-store-work 1.0 GB', text)
        self.assertIn('Docker could free 6.0 GB', text)

    def test_under_five_gb_free_is_a_warning(self):
        level, text = sweeper.status_line(sweeper.Swept([], []), 4 * GB, 0, [], None)
        self.assertEqual(level, 'WARNING')
        self.assertIn('docker did not answer', text)

    def test_running_sessions_holding_over_five_gb_is_a_warning_naming_them(self):
        kept = [(Path('/tmp/claude-1000/s/1/scratchpad/dvr.db'), 6 * GB, 'recent')]
        level, text = sweeper.status_line(sweeper.Swept([], kept), 20 * GB, 6 * GB, [], 0)
        self.assertEqual(level, 'WARNING')
        self.assertIn('s/1/scratchpad/dvr.db (6.0 GB, recent)', text)

    def test_status_sweeps_before_it_reports(self):
        db = self.file('s/111/scratchpad/dvr.db', size=2 * sweeper.LARGE_BYTES)
        self.age('s/111')
        swept, level, text = sweeper.status(self.root, str(self.proc), now=NOW,
                                            dev_tmp_root=self.root / 'none',
                                            run=lambda *a, **k: subprocess.CompletedProcess(a, 1))
        self.assertFalse(db.exists())
        self.assertIn('swept 20 MB from finished sessions', text)

    def test_docker_reclaimable_adds_images_and_build_cache(self):
        out = ('{"Reclaimable":"1.317GB (77%)","Type":"Images"}\n'
               '{"Reclaimable":"0B","Type":"Local Volumes"}\n'
               '{"Reclaimable":"4.461GB","Type":"Build Cache"}\n')
        done = sweeper.docker_reclaimable(lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ''))
        self.assertEqual(done, 5_778_000_000)


if __name__ == '__main__':
    unittest.main()
