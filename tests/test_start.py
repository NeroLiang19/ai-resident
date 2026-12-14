"""The one-command launcher: an offline demo that never touches live data."""

import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from resident.config import Paths
from resident.storage import current_release


ROOT = Path(__file__).resolve().parent.parent
START = ROOT / 'start.py'
LIVE_KEY = 'live-key-must-never-be-used'
if os.name == 'nt':
    # The in-process helpers must read the pointer format the launcher writes.
    os.environ.setdefault('RESIDENT_WINDOWS_POINTER', '1')


class StartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.demo = self.root / 'demo'
        self.live = self.root / 'live'
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('RESIDENT_')}
        self.env.update(PYTHONIOENCODING='utf-8', RESIDENT_DEMO_STATE_DIR=str(self.demo),
                        RESIDENT_HTTP_BACKOFF_SECONDS='0', RESIDENT_HTTP_TIMEOUT_SECONDS='3')
        if os.name == 'nt':
            self.env['RESIDENT_WINDOWS_POINTER'] = '1'

    def start(self, *args, code=0, **env):
        result = subprocess.run([sys.executable, str(START), *args], cwd=ROOT,
                                env={**self.env, **env}, capture_output=True, text=True,
                                encoding='utf-8', timeout=300)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def package_state(self):
        """A strict snapshot of the package state: every path, size and digest."""
        state = ROOT / '.local-state'
        if not state.is_dir():
            return []
        snapshot = []
        for path in sorted(state.rglob('*')):
            relative = path.relative_to(state).as_posix()
            if path.is_dir():
                snapshot.append((relative, 'dir', 0, ''))
            elif path.is_file():
                data = path.read_bytes()
                snapshot.append((relative, 'file', len(data), hashlib.sha256(data).hexdigest()))
        return snapshot

    def release(self, state):
        return Paths(state).releases / current_release(Paths(state))

    def state(self, state):
        return json.loads((state / 'state.json').read_text(encoding='utf-8'))

    def test_demo_first_day_runs_offline_and_ignores_live_credentials(self):
        before = self.package_state()
        output = self.start('--demo', '--no-serve',
                            RESIDENT_API_BASE='http://127.0.0.1:1/v1',
                            RESIDENT_API_KEY=LIVE_KEY, RESIDENT_MODEL='live-model')
        self.assertIn('demo', output)
        self.assertIn('published day 1', output)
        self.assertEqual(self.state(self.demo)['day'], 1)
        self.assertEqual(self.state(self.demo)['last_result'], 'success')
        self.assertFalse(self.live.exists())
        self.assertEqual(self.package_state(), before)
        self.assertNotIn(LIVE_KEY, output)
        for path in self.demo.rglob('*'):
            if path.is_file():
                self.assertNotIn(LIVE_KEY.encode('ascii'), path.read_bytes())
        published = self.release(self.demo)
        self.assertIn('会呼吸的灯', (published / 'lamp.html').read_text(encoding='utf-8'))
        self.assertIn('住户的家', (published / 'index.html').read_text(encoding='utf-8'))
        self.assertTrue((published / 'lamp.mjs').is_file())
        self.assertIn('id="day-001"', (published / '_house' / 'index.html').read_text(encoding='utf-8'))

    def test_demo_state_directory_must_stay_inside_the_demo_root(self):
        output = self.start('--demo', '--state-dir', str(self.live), '--no-serve', code=2)
        self.assertIn('refuses', output)
        self.assertFalse(self.live.exists())

    def test_demo_accepts_a_state_directory_below_the_demo_root(self):
        nested = self.demo / 'nested'
        self.start('--demo', '--state-dir', str(nested), '--no-serve')
        self.assertEqual(self.state(nested)['day'], 1)

    def test_fresh_is_limited_to_demo_and_only_wipes_demo_state(self):
        self.start('--demo', '--no-serve')
        self.assertEqual(self.state(self.demo)['day'], 1)
        keep = self.demo / 'runs' / 'personal.txt'
        keep.write_bytes(b'private')
        self.start('--demo', '--no-serve', '--fresh')
        self.assertEqual(self.state(self.demo)['day'], 1)
        backup, = self.root.glob('demo.previous-*')
        self.assertEqual((backup / 'runs' / 'personal.txt').read_bytes(), b'private')
        self.assertFalse(keep.exists())
        self.start('--fresh', '--state-dir', str(self.live), '--no-serve', code=2)
        self.assertFalse(self.live.exists())

    def test_demo_never_adopts_existing_live_home_even_with_changed_environment(self):
        self.start('init', '--state-dir', str(self.live))
        for args in [('--no-serve',), ('init',), ('wake',), ('publish',)]:
            self.start('--demo', *args, code=2, RESIDENT_DEMO_STATE_DIR=str(self.live))
            self.assertEqual(self.state(self.live)['day'], 0)
            self.assertFalse((self.live / '.ai-resident-demo').exists())
        self.start('--demo', 'init')
        self.start('--demo', 'wake')
        self.start('init', '--state-dir', str(self.demo), code=2,
                   RESIDENT_DEMO_STATE_DIR=str(self.root / 'another-demo'))
        self.assertEqual(self.state(self.demo)['day'], 1)

    def test_fresh_refuses_a_directory_this_launcher_does_not_own(self):
        stranger = self.root / 'documents'
        stranger.mkdir()
        keep = stranger / 'family-photo.txt'
        keep.write_text('irreplaceable', encoding='utf-8')
        output = self.start('--demo', '--no-serve', '--fresh', code=2,
                            RESIDENT_DEMO_STATE_DIR=str(stranger))
        self.assertIn('refuses to delete', output)
        self.assertEqual(keep.read_text(encoding='utf-8'), 'irreplaceable')

    def test_fresh_refuses_an_unmarked_directory(self):
        empty = self.root / 'empty'
        empty.mkdir()
        output = self.start('--demo', '--no-serve', '--fresh', code=2,
                            RESIDENT_DEMO_STATE_DIR=str(empty))
        self.assertIn('no demo marker', output)
        self.assertTrue(empty.is_dir())

    def test_fresh_refuses_a_marked_directory_holding_anything_else(self):
        mixed = self.root / 'mixed'
        (mixed / 'releases').mkdir(parents=True)
        (mixed / '.ai-resident-demo').write_text(
            'ai-resident demo state; safe to remove with --fresh\n', encoding='ascii')
        keep = mixed / 'unrelated.zip'
        keep.write_bytes(b'not ours')
        output = self.start('--demo', '--no-serve', '--fresh', code=2,
                            RESIDENT_DEMO_STATE_DIR=str(mixed))
        self.assertIn('did not create', output)
        self.assertTrue(keep.is_file())

    def test_demo_and_live_state_directories_may_not_contain_each_other(self):
        before = self.package_state()
        shared = self.root / 'shared'
        output = self.start('--state-dir', str(shared), '--no-serve', code=2,
                            RESIDENT_DEMO_STATE_DIR=str(shared / 'demo'))
        self.assertIn('must not contain each other', output)
        self.assertFalse(shared.exists())
        output = self.start('--demo', '--no-serve', code=2,
                            RESIDENT_DEMO_STATE_DIR=str(ROOT / '.local-state'))
        self.assertIn('must not contain each other', output)
        self.assertEqual(self.package_state(), before)

    def test_live_without_configuration_initializes_then_reports_what_is_missing(self):
        output = self.start('--state-dir', str(self.live), '--no-serve', code=4)
        self.assertIn('missing resident API configuration', output)
        self.assertIn('RESIDENT_API_BASE', output)
        self.assertTrue((self.live / 'state.json').is_file())
        self.assertEqual(self.state(self.live)['day'], 0)
        self.assertFalse(self.demo.exists())

    def test_status_command_reads_the_demo_home(self):
        self.start('--demo', '--no-serve')
        result = json.loads(self.start('--demo', 'status'))
        self.assertEqual(result['day'], 1)
        self.assertFalse(result['paused'])
        self.assertEqual(result['current_release'], self.release(self.demo).name)

    def test_launcher_rejects_misused_arguments(self):
        self.assertIn('count', self.start('status', '2', code=2))
        self.assertIn('prompt file not found', self.start('--demo', '--prompt', str(self.root / 'none.md'),
                                                          '--no-serve', code=2))
        self.assertIn('loopback', self.start('--demo', '--host', '0.0.0.0', '--no-serve', code=2))
        self.assertFalse(self.demo.exists())


if __name__ == '__main__':
    unittest.main()
