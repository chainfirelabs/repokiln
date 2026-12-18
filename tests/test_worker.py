import importlib.util
from pathlib import Path
import sys
import subprocess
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

    def test_apt_package_filter_becomes_one_debmirror_field_filter(self):
        base = {'host': 'apt.releases.hashicorp.com', 'root': '/', 'suites': ['trixie'],
                'components': ['main'], 'architectures': ['amd64']}
        cases = [
            ({}, []),
            ({'includePackages': [], 'excludePackages': []}, []),
            ({'includePackages': ['terraform', 'vault']},
             ['--include-field=Package=^(?:terraform|vault)$']),
            ({'excludePackages': ['.*-enterprise', '.*-fips1402']},
             ['--exclude-field=Package=^(?:.*-enterprise|.*-fips1402)$']),
            # debmirror ignores --exclude-field once --include-field is set.
            ({'includePackages': ['vault.*'], 'excludePackages': ['vault-enterprise']},
             ['--include-field=Package=^(?!(?:vault-enterprise)$)(?:vault.*)$']),
        ]
        for settings, expected in cases:
            with self.subTest(settings=settings), patch.object(worker, 'run') as run:
                worker.sync_apt({'apt': dict(base, **settings)}, Path('/mirror/repository'))
                args = run.call_args.args[0]
                self.assertEqual([a for a in args if a.startswith(('--include-field', '--exclude-field'))],
                                 expected)
        for bad in ('vault', [''], ['(?{ system("id") })'], ['a b'], ['x\\d'], ['('], [None]):
            with self.subTest(bad=bad), patch.object(worker, 'run') as run, \
                    self.assertRaises(worker.package_retention.RetentionError):
                worker.sync_apt({'apt': dict(base, includePackages=bad)}, Path('/mirror/repository'))
            run.assert_not_called()

    def test_upstream_failure_propagates(self):
        config = {'apt': {'host': 'deb.debian.org', 'root': 'debian',
                         'suites': ['trixie'], 'components': ['main'], 'architectures': ['amd64']}}
        with patch.object(worker, 'run', side_effect=subprocess.CalledProcessError(1, 'debmirror')):
            with self.assertRaises(subprocess.CalledProcessError):
                worker.sync_apt(config, Path('/mirror/repository'))
