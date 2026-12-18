import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'worker'))
import package_retention as retention
from test_worker import worker


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'repository'
        self.root.mkdir()
        self.config = {'type': 'apt', 'retention': {'enabled': True, 'days': 2},
                       'apt': {'host': 'deb.debian.org', 'root': 'debian',
                               'suites': ['trixie'], 'components': ['main'],
                               'architectures': ['amd64']}}
        self.old = self.package('pool/main/o/old.deb')
        self.live = self.package('pool/main/l/live.deb')

    def package(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'package')
        return path

    def apt_indexes(self, suite='trixie', source=False, package='pool/main/l/live.deb'):
        base = self.root / 'dists' / suite
        indexes = {'main/binary-amd64/Packages.gz': f'Package: live\nFilename: {package}\n\n'}
        if source:
            indexes['main/source/Sources.gz'] = ('Package: source\nDirectory: pool/main/s/source\n'
                                                'Checksums-Sha256:\n abc 7 source.tar.xz\n\n')
        release = 'Suite: ' + suite + '\nSHA256:\n'
        for name, contents in indexes.items():
            path = base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = gzip.compress(contents.encode())
            path.write_bytes(data)
            release += f' {hashlib.sha256(data).hexdigest()} {len(data)} {name}\n'
        (base / 'Release').write_text(release)

    def test_expires_after_full_grace_period_and_never_deletes_referenced_files(self):
        self.apt_indexes()
        retention.cleanup(self.config, self.root, now=100)
        retention.cleanup(self.config, self.root, now=100 + 172799)
        self.assertTrue(self.old.exists())
        retention.cleanup(self.config, self.root, now=100 + 172800)
        self.assertFalse(self.old.exists())
        self.assertTrue(self.live.exists())
        self.assertTrue((self.root / 'dists/trixie/Release').exists())
        self.assertEqual(json.loads((self.root.parent / '.repo-retention.json').read_text())['pending'], {})

    def test_reference_return_and_replaced_file_reset_timer(self):
        refs = {self.live.relative_to(self.root).as_posix()}
        old_name = self.old.relative_to(self.root).as_posix()
        retention.cleanup(self.config, self.root, refs, now=100)
        retention.cleanup(self.config, self.root, refs | {old_name}, now=200)
        retention.cleanup(self.config, self.root, refs, now=300000)
        self.assertTrue(self.old.exists())
        self.old.write_bytes(b'replacement')
        retention.cleanup(self.config, self.root, refs, now=600000)
        self.assertTrue(self.old.exists())
        state = json.loads((self.root.parent / '.repo-retention.json').read_text())
        self.assertEqual(state['pending'][old_name]['since'], 600000)

    def test_corrupt_metadata_and_state_prevent_cleanup(self):
        self.apt_indexes()
        retention.cleanup(self.config, self.root, now=100)
        state = self.root.parent / '.repo-retention.json'
        original = state.read_bytes()
        index = self.root / 'dists/trixie/main/binary-amd64/Packages.gz'
        index.write_bytes(b'corrupt')
        with self.assertRaises(retention.RetentionError):
            retention.cleanup(self.config, self.root, now=300000)
        self.assertTrue(self.old.exists())
        self.assertEqual(state.read_bytes(), original)
        state.write_text('{')
        with self.assertRaises(ValueError):
            retention.cleanup(self.config, self.root, now=300000)
        self.assertTrue(self.old.exists())

    def test_missing_state_starts_new_grace_and_write_failure_prevents_deletion(self):
        refs = {self.live.relative_to(self.root).as_posix()}
        retention.cleanup(self.config, self.root, refs, now=100)
        (self.root.parent / '.repo-retention.json').unlink()
        retention.cleanup(self.config, self.root, refs, now=300000)
        self.assertTrue(self.old.exists())
        with patch.object(retention, 'write_state', side_effect=OSError('read only')):
            with self.assertRaises(OSError):
                retention.cleanup(self.config, self.root, refs, now=600000)
        self.assertTrue(self.old.exists())

    def test_all_suites_and_sources_are_referenced(self):
        self.apt_indexes()
        self.apt_indexes('bookworm', source=True, package='pool/main/o/old.deb')
        self.config['apt'].update(suites=['trixie', 'bookworm'], source=True)
        self.apt_indexes(source=True)
        source = self.package('pool/main/s/source/source.tar.xz')
        references = retention.current_references(self.config, self.root)
        self.assertEqual(references, {'pool/main/l/live.deb', 'pool/main/o/old.deb',
                                      source.relative_to(self.root).as_posix()})
        source.unlink()
        with self.assertRaises(retention.RetentionError):
            retention.current_references(self.config, self.root)

    def filtered_repository(self):
        """Index lists vault, vault-enterprise and terraform; only some are on disk."""
        base = self.root / 'dists' / 'trixie'
        packages = ''.join(f'Package: {name}\nFilename: pool/{name}.deb\n\n'
                           for name in ('vault', 'vault-enterprise', 'terraform'))
        sources = ''.join(f'Package: {name}-src\nBinary: {name}\nDirectory: pool/src\n'
                          f'Checksums-Sha256:\n abc 7 {name}.tar.xz\n\n'
                          for name in ('vault', 'vault-enterprise', 'terraform'))
        release = 'Suite: trixie\nSHA256:\n'
        for name, contents in (('main/binary-amd64/Packages', packages),
                               ('main/source/Sources', sources)):
            path = base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
            data = path.read_bytes()
            release += f' {hashlib.sha256(data).hexdigest()} {len(data)} {name}\n'
        (base / 'Release').write_text(release)
        self.config['apt']['source'] = True

    def test_package_filter_limits_references_and_sources_follow_binaries(self):
        self.filtered_repository()
        for settings, kept in (
            ({'includePackages': ['vault']}, ['vault']),
            ({'includePackages': ['vault.*'], 'excludePackages': ['.*-enterprise']}, ['vault']),
            ({'excludePackages': ['.*-enterprise']}, ['vault', 'terraform']),
            ({'includePackages': ['vault.*']}, ['vault', 'vault-enterprise']),
        ):
            with self.subTest(settings=settings):
                self.config['apt'] = {**self.config['apt'], 'includePackages': [],
                                      'excludePackages': [], **settings}
                for name in kept:
                    self.package(f'pool/{name}.deb')
                    self.package(f'pool/src/{name}.tar.xz')
                expected = {f'pool/{n}.deb' for n in kept} | {f'pool/src/{n}.tar.xz' for n in kept}
                self.assertEqual(retention.current_references(self.config, self.root), expected)
                # A selected package that is missing is still damage.
                (self.root / f'pool/{kept[0]}.deb').unlink()
                with self.assertRaises(retention.RetentionError):
                    retention.current_references(self.config, self.root)
                self.package(f'pool/{kept[0]}.deb')

    def test_filtered_out_packages_age_out_through_retention(self):
        self.filtered_repository()
        self.config['apt'].update(source=False, includePackages=['vault'])
        vault = self.package('pool/vault.deb')
        dropped = self.package('pool/terraform.deb')
        retention.cleanup(self.config, self.root, now=1000)
        self.assertTrue(dropped.exists())
        retention.cleanup(self.config, self.root, now=1000 + 2 * 86400)
        self.assertFalse(dropped.exists())
        self.assertTrue(vault.exists())

    def test_rpm_primary_checksum_and_complete_package_count(self):
        package = self.package('Packages/live.rpm')
        primary = gzip.compress(b'<metadata xmlns="http://linux.duke.edu/metadata/common" packages="1">'
                                b'<package><location href="Packages/live.rpm"/></package></metadata>')
        metadata = self.root / 'repodata'
        metadata.mkdir()
        (metadata / 'primary.xml.gz').write_bytes(primary)
        (metadata / 'repomd.xml').write_text(
            '<repomd xmlns="http://linux.duke.edu/metadata/repo"><data type="primary">'
            '<checksum type="sha256">' + hashlib.sha256(primary).hexdigest() + '</checksum>'
            '<location href="repodata/primary.xml.gz"/></data></repomd>')
        config = {'type': 'rpm', 'retention': {'enabled': True, 'days': 1}}
        self.assertEqual(retention.current_references(config, self.root), {'Packages/live.rpm'})
        old = self.package('Packages/old.rpm')
        retention.cleanup(config, self.root, now=100)
        retention.cleanup(config, self.root, now=86500)
        self.assertFalse(old.exists())
        self.assertTrue(package.exists())
        (metadata / 'primary.xml.gz').write_bytes(b'bad')
        with self.assertRaises(retention.RetentionError):
            retention.current_references(config, self.root)

    def test_symlinks_and_traversal_cannot_escape_mirror(self):
        outside = self.root.parent / 'outside.deb'
        outside.write_bytes(b'outside')
        (self.root / 'pool/link.deb').symlink_to(outside)
        retention.cleanup(self.config, self.root, set(), now=100)
        retention.cleanup(self.config, self.root, set(), now=300000)
        self.assertTrue(outside.exists())
        for path in ('../outside.deb', '/outside.deb', '%2e%2e/outside.deb', 'https://example.com/a'):
            with self.assertRaises(retention.RetentionError):
                retention.relative_path(path, encoded=True)

    def test_failure_does_not_run_retention_and_enabled_apt_disables_native_cleanup(self):
        with patch.object(worker, 'sync_apt', side_effect=subprocess.CalledProcessError(1, 'debmirror')), \
             patch.object(retention, 'cleanup') as cleanup:
            with self.assertRaises(subprocess.CalledProcessError):
                worker.sync_repository(self.config, self.root)
            cleanup.assert_not_called()
        with patch.object(worker, 'run') as run:
            worker.sync_apt(self.config, self.root)
        self.assertIn('--nocleanup', run.call_args.args[0])
        self.assertNotIn('--postcleanup', run.call_args.args[0])

    def test_tampered_state_and_missing_metadata_do_not_delete(self):
        state = self.root.parent / '.repo-retention.json'
        state.write_text(json.dumps({'version': 1, 'kind': 'apt', 'pending': {
            '../outside.deb': {'since': 1, 'fingerprint': [1, 1, 1]}}}))
        with self.assertRaises(retention.RetentionError):
            retention.cleanup(self.config, self.root, set(), now=300000)
        self.assertTrue(self.old.exists())
        state.unlink()
        with self.assertRaises(OSError):
            retention.cleanup(self.config, self.root, now=300000)
        self.assertFalse(state.exists())
        self.assertTrue(self.old.exists())

    def test_disabled_and_invalid_policy(self):
        retention.cleanup({'type': 'apt'}, self.root, set(), now=300000)
        self.assertTrue(self.old.exists())
        self.assertFalse((self.root.parent / '.repo-retention.json').exists())
        for value in (0, -1, True, '7'):
            with self.assertRaises(retention.RetentionError):
                retention.policy({'retention': {'enabled': True, 'days': value}})
