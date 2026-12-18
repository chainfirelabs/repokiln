import gzip
import hashlib
import json
import os
import socket
import tempfile
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch
from urllib.error import HTTPError, URLError

from test_worker import worker  # noqa: F401  (puts worker/ on sys.path)

import apk_repository
import rpm_repository


def http_error(url, code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(url, code, "upstream error", headers, None)


class Upstream:
    """A file:// RPM repository whose packages and metadata tests can rewrite."""

    def __init__(self, root):
        self.root = root
        self.packages = {}
        self.base = None

    def add(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.packages[name] = content

    def remove(self, name):
        (self.root / name).unlink()
        del self.packages[name]

    def publish(self, primary_checksums=None):
        entries = []
        for name, content in sorted(self.packages.items()):
            digest = (primary_checksums or {}).get(name) or hashlib.sha256(content).hexdigest()
            base = f' xml:base="{self.base}"' if self.base else ""
            entries.append(
                f'<package type="rpm"><name>{name}</name>'
                f'<checksum type="sha256" pkgid="YES">{digest}</checksum>'
                f'<size package="{len(content)}" installed="0" archive="0"/>'
                f'<location href="{name}"{base}/></package>'
            )
        primary = gzip.compress(
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<metadata xmlns="http://linux.duke.edu/metadata/common" '
                f'packages="{len(entries)}">' + "".join(entries) + "</metadata>"
            ).encode()
        )
        other = b"<otherdata/>"
        data = []
        for kind, content, suffix in (("primary", primary, "xml.gz"), ("other", other, "xml")):
            digest = hashlib.sha256(content).hexdigest()
            name = f"repodata/{digest}-{kind}.{suffix}"
            (self.root / "repodata").mkdir(exist_ok=True)
            (self.root / name).write_bytes(content)
            data.append(
                f'<data type="{kind}"><checksum type="sha256">{digest}</checksum>'
                f'<location href="{name}"/><size>{len(content)}</size></data>'
            )
        (self.root / "repodata/repomd.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<repomd xmlns="http://linux.duke.edu/metadata/repo">' + "".join(data) + "</repomd>"
        )


class FakeRun:
    """Stand-in for rpmkeys: packages containing UNSIGNED fail the signature check."""

    def __init__(self):
        self.checked = []

    def __call__(self, args, **kwargs):
        args = [str(arg) for arg in args]
        if "--import" in args:
            return SimpleNamespace(stdout="")
        path = Path(args[-1])
        self.checked.append(path)
        ok = b"UNSIGNED" not in path.read_bytes()
        return SimpleNamespace(
            stdout=f"{path}: digests {'signatures OK' if ok else 'SIGNATURES NOT OK'}"
        )


class RPMSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.upstream = Upstream(root / "upstream")
        self.upstream.root.mkdir()
        self.mirror = root / "mirror"
        self.target = self.mirror / "repository"
        self.target.mkdir(parents=True)
        self.state = self.mirror / rpm_repository.STATE_NAME
        self.config = {
            "type": "rpm",
            "rpm": {
                "baseurl": self.upstream.root.as_uri() + "/",
                "releasever": "45",
                "signingKeys": "trusted keys",
            },
        }
        self.now = 1_000_000.0
        sleep = patch.object(rpm_repository.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        self.addCleanup(self.tmp.cleanup)

    def sync(self, config=None, now=None):
        self.run = FakeRun()
        self.downloads = []
        actual = apk_repository.download

        def download(url, destination, *args, **kwargs):
            self.downloads.append(Path(destination).relative_to(destination.parents[-1]).as_posix())
            return actual(url, destination, *args, **kwargs)

        actual_package = rpm_repository.download_package

        def download_package(url, path, size):
            self.downloads.append(Path(path).relative_to(path.parents[-1]).as_posix())
            return actual_package(url, path, size)

        with (
            patch.object(apk_repository, "download", side_effect=download),
            patch.object(rpm_repository, "download_package", side_effect=download_package),
        ):
            return rpm_repository.sync(
                config or self.config,
                self.target,
                lambda *args, **kwargs: None,
                self.run,
                now=self.now if now is None else now,
            )

    def package_downloads(self):
        return sorted(name.rsplit("/", 1)[-1] for name in self.downloads if name.endswith(".rpm"))

    def checked(self):
        return sorted(path.name for path in self.run.checked)

    def seed(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.add("Packages/b/b-1.rpm", b"package b")
        self.upstream.publish()
        return self.sync()

    def test_first_sync_downloads_verifies_publishes_and_records(self):
        references = self.seed()
        self.assertEqual(references, {"Packages/a/a-1.rpm", "Packages/b/b-1.rpm"})
        self.assertEqual(self.package_downloads(), ["a-1.rpm", "b-1.rpm"])
        self.assertEqual(self.checked(), ["a-1.rpm", "b-1.rpm"])
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), b"package a")
        self.assertEqual(
            (self.target / "repodata/repomd.xml").read_bytes(),
            (self.upstream.root / "repodata/repomd.xml").read_bytes(),
        )
        state = json.loads(self.state.read_text())
        self.assertEqual(state["verifiedAt"], self.now)
        self.assertEqual(set(state["packages"]), references)
        self.assertEqual(
            state["packages"]["Packages/a/a-1.rpm"]["checksum"],
            ["sha256", hashlib.sha256(b"package a").hexdigest()],
        )
        self.assertEqual(list(self.mirror.glob(".rpm-staging-*")), [])

    def test_unchanged_packages_are_neither_downloaded_nor_read(self):
        self.seed()
        opened = []
        actual = rpm_repository.matches

        def matches(path, expected, size):
            opened.append(Path(path).name)
            return actual(path, expected, size)

        with patch.object(rpm_repository, "matches", side_effect=matches):
            self.sync(now=self.now + 3600)
        self.assertEqual(self.package_downloads(), [])
        self.assertEqual(self.checked(), [])
        self.assertFalse([name for name in opened if name.endswith(".rpm")])
        self.assertEqual(json.loads(self.state.read_text())["verifiedAt"], self.now)

    def test_only_new_packages_are_downloaded_and_verified(self):
        self.seed()
        self.upstream.add("Packages/c/c-1.rpm", b"package c")
        self.upstream.publish()
        references = self.sync(now=self.now + 3600)
        self.assertIn("Packages/c/c-1.rpm", references)
        self.assertEqual(self.package_downloads(), ["c-1.rpm"])
        self.assertEqual(self.checked(), ["c-1.rpm"])
        self.assertEqual((self.target / "Packages/c/c-1.rpm").read_bytes(), b"package c")
        self.assertIn("Packages/c/c-1.rpm", json.loads(self.state.read_text())["packages"])

    def test_dropped_packages_are_deleted_unless_retained(self):
        self.seed()
        self.upstream.remove("Packages/b/b-1.rpm")
        self.upstream.publish()
        self.sync(now=self.now + 3600)
        self.assertFalse((self.target / "Packages/b/b-1.rpm").exists())
        self.assertNotIn("Packages/b/b-1.rpm", json.loads(self.state.read_text())["packages"])

    def test_retention_keeps_and_never_verifies_obsolete_packages(self):
        config = dict(self.config, retention={"enabled": True})
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.add("Packages/old.rpm", b"old package")
        self.upstream.publish()
        self.sync(config)
        self.upstream.remove("Packages/old.rpm")
        self.upstream.add("Packages/a/a-2.rpm", b"package a2")
        self.upstream.publish()
        self.sync(config, now=self.now + 3600)
        self.assertTrue((self.target / "Packages/old.rpm").exists())
        self.assertEqual(self.checked(), ["a-2.rpm"])

    def test_touched_published_file_is_reverified_in_place(self):
        self.seed()
        live = self.target / "Packages/a/a-1.rpm"
        os.utime(live, ns=(1, 1))
        self.sync(now=self.now + 3600)
        self.assertEqual(self.package_downloads(), [])
        self.assertEqual(self.checked(), ["a-1.rpm"])
        record = json.loads(self.state.read_text())["packages"]["Packages/a/a-1.rpm"]
        self.assertEqual(record["fingerprint"][2], 1)

    def test_modified_published_bytes_are_refused(self):
        self.seed()
        published = (self.target / "repodata/repomd.xml").read_bytes()
        state = self.state.read_bytes()
        (self.target / "Packages/a/a-1.rpm").write_bytes(b"tampered")
        self.upstream.add("Packages/c/c-1.rpm", b"package c")
        self.upstream.publish()
        with self.assertRaisesRegex(ValueError, "Published RPM differs"):
            self.sync(now=self.now + 3600)
        self.assertEqual((self.target / "repodata/repomd.xml").read_bytes(), published)
        self.assertFalse((self.target / "Packages/c/c-1.rpm").exists())
        self.assertEqual(self.state.read_bytes(), state)

    def test_upstream_changing_bytes_at_an_existing_url_is_refused(self):
        self.seed()
        published = (self.target / "repodata/repomd.xml").read_bytes()
        self.upstream.add("Packages/a/a-1.rpm", b"package A")  # same size, new bytes
        self.upstream.publish()
        with self.assertRaisesRegex(ValueError, "Upstream changed an existing RPM package URL"):
            self.sync(now=self.now + 3600)
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), b"package a")
        self.assertEqual((self.target / "repodata/repomd.xml").read_bytes(), published)

    def test_unsigned_new_package_publishes_nothing(self):
        self.seed()
        published = (self.target / "repodata/repomd.xml").read_bytes()
        state = self.state.read_bytes()
        self.upstream.add("Packages/u/u-1.rpm", b"UNSIGNED package")
        self.upstream.publish()
        with self.assertRaises(RuntimeError):
            self.sync(now=self.now + 3600)
        self.assertFalse((self.target / "Packages/u/u-1.rpm").exists())
        self.assertEqual((self.target / "repodata/repomd.xml").read_bytes(), published)
        self.assertEqual(self.state.read_bytes(), state)
        self.assertEqual(list(self.mirror.glob(".rpm-staging-*")), [])

    def test_missing_corrupt_or_foreign_record_forces_full_verification(self):
        for damage in (
            lambda: self.state.unlink(),
            lambda: self.state.write_text("{not json"),
            lambda: self.state.write_text(json.dumps({"version": 2})),
            lambda: self.state.write_text(
                json.dumps(
                    dict(
                        json.loads(self.state.read_text()),
                        packages={"../escape.rpm": {"checksum": [], "fingerprint": []}},
                    )
                )
            ),
        ):
            with self.subTest(damage=damage):
                if not self.state.exists():
                    self.seed()
                damage()
                self.sync(now=self.now + 3600)
                self.assertEqual(self.package_downloads(), [])
                self.assertEqual(self.checked(), ["a-1.rpm", "b-1.rpm"])
                self.assertEqual(json.loads(self.state.read_text())["verifiedAt"], self.now + 3600)
                self.now += 7200

    def test_changed_signing_keys_force_full_verification(self):
        self.seed()
        config = {**self.config, "rpm": {**self.config["rpm"], "signingKeys": "rotated keys"}}
        self.sync(config, now=self.now + 3600)
        self.assertEqual(self.checked(), ["a-1.rpm", "b-1.rpm"])

    def test_full_verification_interval(self):
        self.seed()
        self.sync(now=self.now + 29 * 86400)
        self.assertEqual(self.checked(), [])
        self.sync(now=self.now + 30 * 86400)
        self.assertEqual(self.checked(), ["a-1.rpm", "b-1.rpm"])
        always = {**self.config, "rpm": {**self.config["rpm"], "fullVerifyDays": 0}}
        self.sync(always, now=self.now + 30 * 86400 + 60)
        self.assertEqual(self.checked(), ["a-1.rpm", "b-1.rpm"])
        for value in (-1, True, "7", 1.5):
            bad = {**self.config, "rpm": {**self.config["rpm"], "fullVerifyDays": value}}
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.sync(bad)

    def test_metadata_checksum_mismatch_is_refused(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.publish()
        other = next(self.upstream.root.glob("repodata/*-other.xml"))
        other.write_bytes(b"<otherdata>changed</otherdata>")
        with self.assertRaisesRegex(ValueError, "Truncated|Oversized|checksum mismatch"):
            self.sync()
        self.assertFalse((self.target / "repodata/repomd.xml").exists())

    def test_package_checksum_mismatch_is_refused(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.publish({"Packages/a/a-1.rpm": hashlib.sha256(b"other").hexdigest()})
        with self.assertRaisesRegex(ValueError, "RPM package checksum mismatch"):
            self.sync()
        self.assertFalse((self.target / "Packages/a/a-1.rpm").exists())

    def test_xml_base_locations_are_refused(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.base = "https://elsewhere.example/"
        self.upstream.publish()
        with self.assertRaisesRegex(ValueError, "xml:base"):
            self.sync()

    def test_baseurl_must_match_method_and_carry_no_credentials(self):
        for rpm in (
            {"baseurl": "http://example.com/repo/"},
            {"baseurl": "https://example.com/repo/", "method": "http"},
            {"baseurl": "http://example.com/repo/", "method": "ftp"},
            {"baseurl": "ftp://example.com/repo/"},
            {"baseurl": "https://user:secret@example.com/repo/"},
            {"baseurl": "https://example.com/repo/?token=1"},
        ):
            config = {"type": "rpm", "rpm": dict(rpm, releasever="45", signingKeys="keys")}
            with (
                self.subTest(rpm=rpm),
                patch.object(apk_repository, "download") as download,
                self.assertRaises(ValueError),
            ):
                rpm_repository.sync(config, self.target, lambda *a, **k: None, FakeRun())
            download.assert_not_called()
        self.assertEqual(
            rpm_repository.settings(
                {"rpm": {"baseurl": "http://example.com/repo/", "method": "http"}}
            )["method"],
            "http",
        )

    def test_failed_downloads_are_retried(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.publish()
        actual = rpm_repository.download_package
        failures = []

        def flaky(url, path, size):
            if not failures:
                failures.append(url)
                raise OSError("connection reset")
            return actual(url, path, size)

        with patch.object(rpm_repository, "download_package", side_effect=flaky):
            rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now)
        self.assertEqual(len(failures), 1)
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), b"package a")

    def test_worker_entry_point_uses_incremental_sync(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.publish()
        run = FakeRun()
        with patch.object(worker, "run", side_effect=run):
            references = worker.sync_rpm(self.config, self.target)
        self.assertEqual(references, {"Packages/a/a-1.rpm"})
        self.assertEqual([path.name for path in run.checked], ["a-1.rpm"])

    # Interrupted syncs keep their downloads.

    def test_failed_sync_keeps_downloads_for_the_next_attempt(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.add("Packages/b/b-1.rpm", b"package b")
        self.upstream.publish()
        actual = rpm_repository.download_package

        def b_fails(url, path, size):
            if url.endswith("b-1.rpm"):
                raise OSError("connection reset")
            return actual(url, path, size)

        with (
            patch.object(rpm_repository, "download_package", side_effect=b_fails),
            self.assertRaises(OSError),
        ):
            rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now)
        cache = self.mirror / rpm_repository.CACHE_NAME
        self.assertEqual((cache / "Packages/a/a-1.rpm").read_bytes(), b"package a")
        self.assertFalse((self.target / "repodata/repomd.xml").exists())
        self.sync()
        self.assertEqual(self.package_downloads(), ["b-1.rpm"])
        self.assertEqual(self.checked(), ["a-1.rpm", "b-1.rpm"])
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), b"package a")
        self.assertFalse(cache.exists())

    def test_corrupt_cached_download_is_downloaded_again(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.publish()
        cached = self.mirror / rpm_repository.CACHE_NAME / "Packages/a/a-1.rpm"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"package X")
        self.sync()
        self.assertEqual(self.package_downloads(), ["a-1.rpm"])
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), b"package a")

    def test_unsigned_cached_download_is_still_refused(self):
        self.upstream.add("Packages/u/u-1.rpm", b"UNSIGNED package")
        self.upstream.publish()
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.sync()
        self.assertFalse((self.target / "Packages/u/u-1.rpm").exists())

    def test_killed_sync_staging_is_adopted_and_removed(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.add("Packages/b/b-1.rpm", b"package b")
        self.upstream.publish()
        stale = self.mirror / ".rpm-staging-killed" / "repository"
        (stale / "Packages/a").mkdir(parents=True)
        (stale / "Packages/a/a-1.rpm").write_bytes(b"package a")
        (stale / "Packages/b").mkdir(parents=True)
        (stale / "Packages/b/b-1.rpm").write_bytes(b"half of b")
        (stale / "repodata").mkdir()
        (stale / "repodata/repomd.xml").write_text("stale")
        self.sync()
        self.assertEqual(self.package_downloads(), ["b-1.rpm"])
        self.assertEqual((self.target / "Packages/b/b-1.rpm").read_bytes(), b"package b")
        self.assertEqual(list(self.mirror.glob(".rpm-staging-*")), [])

    def test_packages_removed_upstream_during_a_sync_rereads_metadata(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.add("Packages/b/b-1.rpm", b"package b")
        self.upstream.publish()
        actual = rpm_repository.download_package

        def superseded(url, path, size):
            if url.endswith("b-1.rpm") and "Packages/b/b-1.rpm" in self.upstream.packages:
                # Upstream replaces b with b-2 while this sync is downloading.
                self.upstream.remove("Packages/b/b-1.rpm")
                self.upstream.add("Packages/b/b-2.rpm", b"package b2")
                self.upstream.publish()
            return actual(url, path, size)

        with patch.object(rpm_repository, "download_package", side_effect=superseded):
            references = rpm_repository.sync(
                self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now
            )
        self.assertEqual(references, {"Packages/a/a-1.rpm", "Packages/b/b-2.rpm"})
        self.assertEqual((self.target / "Packages/b/b-2.rpm").read_bytes(), b"package b2")
        self.assertFalse((self.target / "Packages/b/b-1.rpm").exists())

    def test_package_that_stays_missing_upstream_fails_after_rereads(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.publish()
        (self.upstream.root / "Packages/a/a-1.rpm").unlink()
        with self.assertRaisesRegex(ValueError, "kept for the next attempt"):
            self.sync()
        self.assertFalse((self.target / "repodata/repomd.xml").exists())

    # Upstream errors that may pass set a package aside instead of failing the sync.

    def failing(self, name, errors):
        """Make download_package raise errors(url) for name, counting each try."""
        actual = rpm_repository.download_package
        tries = []

        def download(url, path, size):
            if url.endswith(name):
                tries.append(url)
                error = errors(len(tries))
                if error is not None:
                    raise error
            return actual(url, path, size)

        return tries, patch.object(rpm_repository, "download_package", side_effect=download)

    def two_packages(self):
        self.upstream.add("Packages/a/a-1.rpm", b"package a")
        self.upstream.add("Packages/b/b-1.rpm", b"package b")
        self.upstream.publish()

    def test_transient_errors_are_told_apart_from_lasting_ones(self):
        url = "https://mirror.example/b.rpm"
        for error in (
            http_error(url, 500),
            http_error(url, 503),
            http_error(url, 429),
            http_error(url, 408),
            URLError(TimeoutError("timed out")),
            URLError(ConnectionRefusedError()),
            TimeoutError(),
            ConnectionResetError(),
            rpm_repository.http.client.IncompleteRead(b""),
            rpm_repository.Incomplete("Truncated RPM download"),
        ):
            with self.subTest(error=error):
                self.assertTrue(rpm_repository.transient(error))
        for error in (
            http_error(url, 403),
            http_error(url, 404),
            URLError(FileNotFoundError()),
            URLError(rpm_repository.ssl.SSLCertVerificationError()),
            OSError(28, "No space left on device"),
            ValueError("RPM package checksum mismatch: b"),
            ValueError("Oversized RPM download"),
            ValueError("Unsafe APK upstream redirect"),
        ):
            with self.subTest(error=error):
                self.assertFalse(rpm_repository.transient(error))

    def test_package_failing_with_server_errors_is_tried_again_after_the_rest(self):
        self.two_packages()
        tries, failing = self.failing(
            "b-1.rpm", lambda n: http_error("b", 500) if n <= rpm_repository.ATTEMPTS else None
        )
        with failing:
            references = rpm_repository.sync(
                self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now
            )
        self.assertEqual(len(tries), rpm_repository.ATTEMPTS + 1)
        self.assertIn(call(rpm_repository.DEFERRED_DELAYS[0]), self.sleep.call_args_list)
        self.assertEqual(references, {"Packages/a/a-1.rpm", "Packages/b/b-1.rpm"})
        self.assertEqual((self.target / "Packages/b/b-1.rpm").read_bytes(), b"package b")

    def test_package_that_keeps_failing_fails_the_sync_and_keeps_the_others(self):
        self.two_packages()
        tries, failing = self.failing("b-1.rpm", lambda n: http_error("b", 502))
        with failing, self.assertRaisesRegex(RuntimeError, "kept failing.*b-1.rpm.*kept for the next"):
            rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now)
        self.assertEqual(len(tries), rpm_repository.ATTEMPTS * (1 + len(rpm_repository.DEFERRED_DELAYS)))
        for delay in rpm_repository.DEFERRED_DELAYS:
            self.assertIn(call(delay), self.sleep.call_args_list)
        cache = self.mirror / rpm_repository.CACHE_NAME
        self.assertEqual((cache / "Packages/a/a-1.rpm").read_bytes(), b"package a")
        self.assertFalse((self.target / "repodata/repomd.xml").exists())
        self.sync()
        self.assertEqual(self.package_downloads(), ["b-1.rpm"])

    def test_lasting_errors_fail_at_once_without_setting_packages_aside(self):
        self.two_packages()
        tries, failing = self.failing("b-1.rpm", lambda n: http_error("b", 403))
        with failing, self.assertRaises(HTTPError):
            rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now)
        self.assertEqual(len(tries), rpm_repository.ATTEMPTS)
        for delay in rpm_repository.DEFERRED_DELAYS:
            self.assertNotIn(call(delay), self.sleep.call_args_list)

    def test_retry_after_is_honoured_and_capped(self):
        self.two_packages()
        answers = {1: http_error("b", 503, "7"), 2: http_error("b", 503, "86400")}
        _tries, failing = self.failing("b-1.rpm", answers.get)
        with failing:
            rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now)
        self.assertIn(call(7), self.sleep.call_args_list)
        self.assertIn(call(rpm_repository.MAX_RETRY_AFTER), self.sleep.call_args_list)

    def test_unreadable_metadata_is_read_again_after_a_pause(self):
        self.two_packages()
        actual = apk_repository.download
        tries = []

        def download(url, destination, *args, **kwargs):
            if url.endswith("repomd.xml"):
                tries.append(url)
                if len(tries) <= rpm_repository.ATTEMPTS:
                    raise http_error(url, 500)
            return actual(url, destination, *args, **kwargs)

        with patch.object(apk_repository, "download", side_effect=download):
            references = rpm_repository.sync(
                self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now
            )
        self.assertEqual(len(tries), rpm_repository.ATTEMPTS + 1)
        self.assertIn(call(rpm_repository.ROUND_DELAY), self.sleep.call_args_list)
        self.assertEqual(references, {"Packages/a/a-1.rpm", "Packages/b/b-1.rpm"})

    def test_metadata_that_stays_unreadable_fails_after_rereads(self):
        self.two_packages()
        with (
            patch.object(apk_repository, "download", side_effect=http_error("repomd.xml", 500)),
            self.assertRaisesRegex(ValueError, "did not settle.*HTTP Error 500"),
        ):
            rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=self.now)
        self.assertFalse((self.target / "repodata/repomd.xml").exists())


class RangeHandler(BaseHTTPRequestHandler):
    """Serves files; can cut a response short or ignore Range, as mirrors do."""

    root = None
    requests = None  # Set per test.
    cut_first = False
    ignore_range = False
    server_errors = 0  # Answer this many package requests with 500 first.

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.root / self.path.lstrip("/")
        if not path.is_file():
            self.send_error(404)
            return
        if self.path.endswith(".rpm") and type(self).server_errors:
            type(self).server_errors -= 1
            type(self).requests.append((self.path, "500"))
            self.send_error(500)
            return
        data = path.read_bytes()
        rng = self.headers.get("Range")
        type(self).requests.append((self.path, rng))
        start = 0
        if rng and not self.ignore_range:
            start = int(rng.split("=")[1].split("-")[0])
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        else:
            self.send_response(200)
        body = data[start:]
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.path.endswith(".rpm") and type(self).cut_first:
            type(self).cut_first = False
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self.wfile.write(body)


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.upstream = Upstream(root / "upstream")
        self.upstream.root.mkdir()
        self.target = root / "mirror" / "repository"
        self.target.mkdir(parents=True)
        self.content = bytes(range(256)) * 4096  # 1 MiB
        self.upstream.add("Packages/a/a-1.rpm", self.content)
        self.upstream.publish()
        RangeHandler.root = self.upstream.root
        RangeHandler.requests = []
        RangeHandler.cut_first = True
        RangeHandler.ignore_range = False
        RangeHandler.server_errors = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.config = {
            "type": "rpm",
            "rpm": {
                "method": "http",
                "baseurl": f"http://127.0.0.1:{self.server.server_port}/",
                "releasever": "45",
                "signingKeys": "trusted keys",
            },
        }
        sleep = patch.object(rpm_repository.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        environment = patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"})
        environment.start()
        self.addCleanup(environment.stop)

    def package_requests(self):
        return [r for r in RangeHandler.requests if r[0].endswith(".rpm")]

    def test_package_cut_off_halfway_resumes_from_where_it_stopped(self):
        rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=1.0)
        first, second = self.package_requests()
        self.assertIsNone(first[1])
        self.assertEqual(second[1], f"bytes={len(self.content) // 2}-")
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), self.content)

    def test_server_ignoring_range_restarts_the_file(self):
        RangeHandler.ignore_range = True
        rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=1.0)
        self.assertEqual(len(self.package_requests()), 2)
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), self.content)

    def test_partial_file_from_a_different_copy_is_discarded(self):
        RangeHandler.cut_first = False
        part = self.target.parent / rpm_repository.CACHE_NAME / "Packages/a/a-1.rpm.part"
        part.parent.mkdir(parents=True)
        part.write_bytes(b"\xff" * 1000)  # Not a prefix of upstream's file.
        rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=1.0)
        ranges = [r[1] for r in self.package_requests()]
        self.assertEqual(ranges, ["bytes=1000-", None])
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), self.content)

    def test_package_answered_with_server_errors_downloads_on_a_later_try(self):
        RangeHandler.cut_first = False
        RangeHandler.server_errors = rpm_repository.ATTEMPTS + 1
        rpm_repository.sync(self.config, self.target, lambda *a, **k: None, FakeRun(), now=1.0)
        answers = [r[1] for r in self.package_requests()]
        self.assertEqual(answers, ["500"] * (rpm_repository.ATTEMPTS + 1) + [None])
        self.assertEqual((self.target / "Packages/a/a-1.rpm").read_bytes(), self.content)


if __name__ == "__main__":
    unittest.main()
