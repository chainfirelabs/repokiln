import importlib.util
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'worker'))

spec = importlib.util.spec_from_file_location('worker', Path(__file__).resolve().parents[1] / 'worker' / 'sync-repository.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class WorkerTests(unittest.TestCase):
    def test_apt_retains_verification_and_requested_selection(self):
        config = {'apt': {'host': 'archive.ubuntu.com', 'root': 'ubuntu',
                         'suites': ['noble', 'noble-updates'], 'components': ['main'],
                         'architectures': ['amd64'], 'signingKeys': 'public keys'}}
        with patch.object(worker, 'run') as run:
            worker.sync_apt(config, Path('/mirror/repository'))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].kwargs['input'], b'public keys')
        args = run.call_args.args[0]
        self.assertIn('--check-gpg', args)
        self.assertIn('--dist=noble,noble-updates', args)
        self.assertIn('--keyring=/tmp/archive-keyring.gpg', args)
        self.assertIn('--nosource', args)

    def test_apt_method_defaults_to_https_and_allows_explicit_http(self):
        base = {'host': 'deb.debian.org', 'root': 'debian', 'suites': ['trixie'],
                'components': ['main'], 'architectures': ['amd64']}
        for method, expected in [(None, '--method=https'), ('https', '--method=https'),
                                 ('http', '--method=http')]:
            apt = dict(base, **({'method': method} if method else {}))
            with patch.object(worker, 'run') as run:
                worker.sync_apt({'apt': apt}, Path('/mirror/repository'))
            args = run.call_args.args[0]
            self.assertIn(expected, args)
            self.assertIn('--check-gpg', args)
        for method in ['ftp', 'rsync', 'HTTP']:
            with patch.object(worker, 'run') as run, self.assertRaises(ValueError):
                worker.sync_apt({'apt': dict(base, method=method)}, Path('/mirror/repository'))
            run.assert_not_called()

    def test_apt_diff_defaults_to_use_and_passes_explicit_mode(self):
        base = {'host': 'deb.debian.org', 'root': 'debian', 'suites': ['trixie'],
                'components': ['main'], 'architectures': ['amd64']}
        for diff, expected in [(None, '--diff=use'), ('mirror', '--diff=mirror'),
                               ('none', '--diff=none')]:
            apt = dict(base, **({'diff': diff} if diff else {}))
            with patch.object(worker, 'run') as run:
                worker.sync_apt({'apt': apt}, Path('/mirror/repository'))
            self.assertIn(expected, run.call_args.args[0])

    def test_rpm_baseurl_scheme_must_match_method(self):
        for rpm in [{'baseurl': 'http://example.com/repo/'},
                    {'baseurl': 'https://example.com/repo/', 'method': 'http'},
                    {'baseurl': 'http://example.com/repo/', 'method': 'ftp'}]:
            config = {'rpm': dict(rpm, releasever='43', signingKeys='keys')}
            with patch.object(worker, 'run') as run, self.assertRaises(ValueError):
                worker.download_rpm(config, Path('/mirror/repository'))
            run.assert_not_called()
        config = {'rpm': {'baseurl': 'http://example.com/repo/', 'method': 'http',
                          'releasever': '43', 'signingKeys': 'keys'}}
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(worker.Path, 'write_text') as write, patch.object(worker.Path, 'mkdir'), patch.object(worker.package_retention, 'current_references', return_value=set()), patch.object(worker, 'run'):
                worker.download_rpm(config, Path(directory))
            self.assertIn('baseurl=http://example.com/repo/\n', write.call_args_list[0].args[0])
        # Local file:// fixtures (used by the image smoke test) are not network methods.
        config = {'rpm': {'baseurl': 'file:///fixture/upstream', 'releasever': '43', 'signingKeys': 'keys'}}
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(worker.Path, 'write_text'), patch.object(worker.Path, 'mkdir'), patch.object(worker.package_retention, 'current_references', return_value=set()), patch.object(worker, 'run') as run:
                worker.download_rpm(config, Path(directory))
            self.assertTrue(run.called)

    def test_upstream_failure_propagates(self):
        config = {'apt': {'host': 'deb.debian.org', 'root': 'debian',
                         'suites': ['trixie'], 'components': ['main'], 'architectures': ['amd64']}}
        with patch.object(worker, 'run', side_effect=subprocess.CalledProcessError(1, 'debmirror')):
            with self.assertRaises(subprocess.CalledProcessError):
                worker.sync_apt(config, Path('/mirror/repository'))

    def test_rpm_checks_trusted_signatures_and_keeps_complete_metadata(self):
        config = {'rpm': {'baseurl': 'https://example.com/repo/', 'releasever': '43', 'signingKeys': 'keys'}}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            (target / 'package.rpm').touch()
            with patch.object(worker.Path, 'write_text'), patch.object(worker.Path, 'mkdir'), patch.object(worker.package_retention, 'current_references', return_value={'package.rpm'}), patch.object(worker, 'run') as run:
                run.return_value.stdout = 'package.rpm: digests signatures OK'
                worker.download_rpm(config, target)
                download = run.call_args_list[1].args[0]
                self.assertIn('--download-metadata', download)
                self.assertNotIn('--newest-only', download)
                self.assertEqual(run.call_count, 3)
                run.return_value.stdout = 'package.rpm: digests OK'
                with self.assertRaises(RuntimeError):
                    worker.download_rpm(config, target)
