"""Native config migration uses disposable directories and a Docker stub only."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('persist_native_config', ROOT / 'persist-native-config.py')
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


class NativeConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'native'
        self.source.mkdir()
        (self.source / 'credential-user-scope').write_text('fixture-account-scope')
        self.destination = self.root / 'state/antigravity-config'
        self.calls = []

    def docker(self, args, **kwargs):
        self.calls.append(args)
        if args[:2] == ['docker', 'inspect']:
            return subprocess.CompletedProcess(args, 0, 'fixture-container true\n', '')
        self.assertEqual(args[:3], ['docker', 'cp', 'antigravity:/root/.config/antigravity/.'])
        shutil.copytree(self.source, args[3], dirs_exist_ok=True)
        return subprocess.CompletedProcess(args, 0, '', '')

    def preserve(self, runner=None):
        return migration.preserve(self.destination, runner=runner or self.docker)

    def test_copy_then_repeat_preserves_existing_state_without_docker_call(self):
        result = self.preserve()
        self.assertEqual(result['status'], 'copied')
        self.assertEqual((self.destination / 'credential-user-scope').read_text(), 'fixture-account-scope')
        self.assertNotIn('fixture-account-scope', str(result))
        self.calls.clear()
        (self.source / 'credential-user-scope').write_text('new-native-scope')
        self.assertEqual(self.preserve()['status'], 'existing-state-preserved')
        self.assertEqual(self.calls, [])
        self.assertEqual((self.destination / 'credential-user-scope').read_text(), 'fixture-account-scope')

    def test_empty_destination_created_by_compose_can_be_populated(self):
        self.destination.mkdir(parents=True)
        self.assertEqual(self.preserve()['status'], 'copied')

    def test_symlink_destination_is_rejected_without_touching_its_target(self):
        self.destination.parent.mkdir()
        self.destination.symlink_to(self.source, target_is_directory=True)
        with self.assertRaisesRegex(migration.MigrationError, 'real directory'):
            self.preserve()
        self.assertEqual(self.calls, [])
        self.assertEqual((self.source / 'credential-user-scope').read_text(), 'fixture-account-scope')

    def test_concurrent_destination_population_is_never_overwritten(self):
        def race(args, **kwargs):
            result = self.docker(args, **kwargs)
            if args[1] == 'cp':
                self.destination.mkdir()
                (self.destination / 'keep').write_text('existing-state')
            return result
        with self.assertRaisesRegex(migration.MigrationError, 'existing state preserved'):
            self.preserve(race)
        self.assertEqual((self.destination / 'keep').read_text(), 'existing-state')
        self.assertFalse((self.destination / 'credential-user-scope').exists())
        self.assertEqual(list(self.destination.parent.glob('.antigravity-config-*')), [])

    def test_failed_copy_removes_partial_staging_and_does_not_log_native_output(self):
        def fail(args, **kwargs):
            result = self.docker(args, **kwargs)
            if args[1] == 'cp':
                return subprocess.CompletedProcess(args, 1, 'private-native-output', '')
            return result
        with self.assertRaises(migration.MigrationError) as caught:
            self.preserve(fail)
        self.assertNotIn('private-native-output', str(caught.exception))
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_changed_or_stopped_container_does_not_publish_state(self):
        inspections = 0
        def changed(args, **kwargs):
            nonlocal inspections
            result = self.docker(args, **kwargs)
            if args[1] == 'inspect':
                inspections += 1
                if inspections > 1:
                    return subprocess.CompletedProcess(args, 0, 'replacement-container true', '')
            return result
        with self.assertRaisesRegex(migration.MigrationError, 'changed during'):
            self.preserve(changed)
        self.assertFalse(self.destination.exists())
        with self.assertRaisesRegex(migration.MigrationError, 'must be running'):
            self.preserve(lambda args, **kwargs: subprocess.CompletedProcess(args, 0, 'fixture-container false', ''))

    def test_empty_source_is_not_mistaken_for_success(self):
        (self.source / 'credential-user-scope').unlink()
        with self.assertRaisesRegex(migration.MigrationError, 'source was empty'):
            self.preserve()
        self.assertFalse(self.destination.exists())


if __name__ == '__main__':
    unittest.main()
