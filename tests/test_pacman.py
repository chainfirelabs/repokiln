import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import uuid
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import package_retention as retention
import pacman_repository as pacman
import replication_transfer as transfer
import test_chart as chart
from pacman_fixture import keypair, repository, tar
from test_worker import worker


@unittest.skipUnless(shutil.which("gpg"), "GnuPG required")
class PacmanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home, public, self.fingerprint = keypair(self.root)
        self.config = {
            "type": "pacman",
            "pacman": {
                "baseurl": "https://example.com/arch",
                "repositories": ["core"],
                "architectures": ["x86_64"],
                "includeFiles": True,
                "signingKeys": public,
            },
        }
        self.upstream = self.root / "upstream"
        self.target = self.root / "mirror"
        self.target.mkdir()
        self.package = repository(self.upstream, self.home)

    def download(self, url, path, limit, expected=None):
        source = self.upstream / url.removeprefix("https://example.com/arch/")
        if not source.is_file():
            raise HTTPError(url, 404, "Not found", {}, None)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)
        if source.stat().st_size > limit or (
            expected is not None and source.stat().st_size != expected
        ):
            raise ValueError("size mismatch")

    def sync(self):
        with patch.object(pacman.apk_repository, "download", side_effect=self.download):
            pacman.sync(self.config, self.target, lambda *a, **kw: None)

    def test_signed_sync_signature_and_payload_tampering_preserve_previous_index(self):
        self.sync()
        self.assertEqual(pacman.validate(self.config, self.target), 1)
        index = self.target / "core/os/x86_64/core.db"
        original = index.read_bytes()
        package = repository(self.upstream, self.home, "2-1")
        package.write_bytes(package.read_bytes()[:-1] + b"X")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(index.read_bytes(), original)
        self.assertFalse((index.parent / package.name).exists())
        self.assertEqual(pacman.validate(self.config, self.target), 1)
        self.package = repository(self.upstream, self.home, "2-1")
        self.package.with_name(self.package.name + ".sig").write_bytes(b"bad signature")
        # Test the detached-only path rather than the embedded signature.
        repository(self.upstream, self.home, "2-1", embedded=False)
        self.package.with_name(self.package.name + ".sig").write_bytes(b"bad signature")
        with self.assertRaises(subprocess.CalledProcessError):
            self.sync()
        self.assertEqual(index.read_bytes(), original)

    def test_optional_database_signatures_embedded_packages_and_strict_mode(self):
        self.sync()
        repository(self.upstream, self.home, signed=False)
        self.sync()
        self.assertFalse((self.target / "core/os/x86_64/core.db.sig").exists())
        self.assertEqual(pacman.validate(self.config, self.target), 1)
        self.config["pacman"]["requireDatabaseSignature"] = True
        with self.assertRaises(HTTPError):
            self.sync()
        with self.assertRaises(ValueError):
            pacman.validate(self.config, self.target)

    def test_invalid_present_database_signature_fails_even_when_optional(self):
        self.package.parent.joinpath("core.db.sig").write_bytes(b"invalid")
        with self.assertRaises(subprocess.CalledProcessError):
            self.sync()
        self.assertFalse((self.target / "core/os/x86_64/core.db").exists())

    def test_valid_signed_package_cannot_impersonate_another_identity(self):
        repository(self.upstream, self.home, identity="different-name")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertFalse((self.target / "core/os/x86_64/core.db").exists())

    def test_repair_cache_and_retain_old_package_with_its_signature(self):
        self.sync()
        old = self.target / "core/os/x86_64" / self.package.name
        old.write_bytes(b"corrupt")
        self.sync()
        self.assertEqual(old.read_bytes(), self.package.read_bytes())
        repository(self.upstream, self.home, "2-1")
        self.sync()
        config = {**self.config, "retention": {"enabled": True, "days": 1}}
        retention.cleanup(config, self.target, now=100)
        self.assertTrue(old.exists())
        self.assertTrue(old.with_name(old.name + ".sig").exists())
        retention.cleanup(config, self.target, now=86500)
        self.assertFalse(old.exists())
        self.assertFalse(old.with_name(old.name + ".sig").exists())
        self.assertEqual(pacman.validate(config, self.target), 1)

    def test_revoked_fingerprint_is_rejected_and_unknown_key_fails(self):
        with pacman.keys(self.config) as trust, self.assertRaises(ValueError):
            pacman.signature(
                (trust[0], {self.fingerprint}),
                self.package.with_name(self.package.name + ".sig"),
                self.package,
            )
        other = self.root / "other"
        other.mkdir()
        _, public, _ = keypair(other)
        config = deepcopy(self.config)
        config["pacman"]["signingKeys"] = public
        with (
            pacman.keys(config) as trust,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            pacman.signature(
                trust, self.package.with_name(self.package.name + ".sig"), self.package
            )

    def test_database_file_list_mismatch_traversal_and_links_are_rejected(self):
        self.package.parent.joinpath("core.files").write_bytes(b"bad archive")
        self.package.parent.joinpath("core.files.sig").unlink()
        with self.assertRaises(ValueError):
            self.sync()
        for filename in ("../escape/desc", "/escape/desc"):
            db = self.root / "bad.db"
            tar(db, {filename: "bad"})
            with self.assertRaises(ValueError):
                pacman.records(db, "x86_64")
        db = self.root / "linked.db"
        with tarfile.open(db, "w:gz") as archive:
            entry = tarfile.TarInfo("fixture/desc")
            entry.type = tarfile.SYMTYPE
            entry.linkname = "/etc/passwd"
            archive.addfile(entry)
        with self.assertRaises(ValueError):
            pacman.records(db, "x86_64")

    def test_disabling_file_database_removes_old_published_file_index(self):
        self.sync()
        files = self.target / "core/os/x86_64/core.files"
        self.assertTrue(files.exists())
        self.config["pacman"]["includeFiles"] = False
        self.sync()
        self.assertFalse(files.exists())
        self.assertFalse(files.with_name("core.files.sig").exists())
        self.assertEqual(pacman.validate(self.config, self.target), 1)

    def test_missing_signature_and_expired_status_fail_closed(self):
        repository(self.upstream, self.home, embedded=False)
        self.package.with_name(self.package.name + ".sig").unlink()
        with self.assertRaises(HTTPError):
            self.sync()
        signature = self.root / "signature"
        signature.write_bytes(b"fixture")
        result = subprocess.CompletedProcess(
            [],
            0,
            stdout=(
                "[GNUPG:] VALIDSIG "
                + self.fingerprint
                + " 0 0 0 0 0 0 0 0 "
                + self.fingerprint
                + "\n[GNUPG:] EXPKEYSIG expired\n"
            ).encode(),
        )
        with (
            patch.object(pacman, "command", return_value=result),
            self.assertRaises(ValueError),
        ):
            pacman.signature((self.root, set()), signature, self.package)

    def test_oversized_extension_header_is_rejected_before_allocation(self):
        database = self.root / "pax.db"
        info = tarfile.TarInfo("extended")
        info.type = tarfile.XHDTYPE
        info.size = 2 * 1024**2
        with self.assertRaises(ValueError):
            pacman.LimitedInfo.frombuf(info.tobuf()[:512], "utf-8", "surrogateescape")
        database.write_bytes(info.tobuf())
        with self.assertRaises(ValueError):
            pacman.records(database, "x86_64")

    def test_settings_and_failed_worker_never_run_cleanup(self):
        for key, value in [
            ("repositories", ["../core"]),
            ("architectures", []),
            ("baseurl", "http://example.com"),
            ("baseurl", "https://user:secret@example.com"),
            ("includeFiles", "true"),
            ("method", "ftp"),
            ("method", "http"),  # Explicit HTTP still requires an http:// URL.
        ]:
            config = deepcopy(self.config)
            config["pacman"][key] = value
            with self.assertRaises(ValueError):
                pacman.settings(config)
        config = deepcopy(self.config)
        config["pacman"].update(method="http", baseurl="http://example.com/arch")
        self.assertEqual(pacman.settings(config)["method"], "http")
        with (
            patch.object(pacman, "sync", side_effect=ValueError("bad signature")),
            patch.object(retention, "cleanup") as cleanup,
        ):
            with self.assertRaises(ValueError):
                worker.sync_repository(self.config, self.target)
            cleanup.assert_not_called()

    def test_snapshot_and_replica_activation_verify_packages(self):
        self.sync()
        primary = self.root / "primary"
        primary.mkdir()
        shutil.copytree(self.target, primary / "repository")
        generation = str(uuid.uuid4())
        identifier = str(uuid.uuid4())
        transfer.snapshot(primary, generation, self.config)
        snapshot = primary / ".replication" / generation

        class Client:
            def authorized(self, *args):
                return True

            def get(self, url):
                return io.BytesIO(
                    (snapshot / url.split(generation + "/", 1)[1]).read_bytes()
                )

        replica = self.root / "replica"
        replica.mkdir()
        config = {**self.config, "mode": "replica"}
        transfer.receive(replica, generation, identifier, config, Client())
        self.assertEqual(pacman.validate(config, replica / "repository"), 1)
        self.assertTrue((replica / "repository").is_symlink())


class PacmanChartTests(unittest.TestCase):
    render = chart.ChartTests.render

    def test_selection_mirror_replica_and_invalid_modes(self):
        values = yaml.safe_load((chart.CHART / "examples/archlinux.yaml").read_text())
        docs = self.render(values)
        cm = next(
            d
            for d in docs
            if d["kind"] == "ConfigMap" and "repository.json" in d["data"]
        )
        self.assertEqual(json.loads(cm["data"]["repository.json"])["type"], "pacman")
        for mutate in [
            lambda r: r.update(mode="hosted"),
            lambda r: r.update(apk={}),
            lambda r: r["pacman"].update(repositories=["../core"]),
            lambda r: r["pacman"].pop("baseurl"),
        ]:
            bad = deepcopy(values)
            mutate(bad["repositories"][0])
            self.render(bad, success=False)
        replica = deepcopy(values)
        replica["repositories"][0].update(
            mode="replica", replication={"source": "archlinux"}
        )
        replica["repositories"][0]["pacman"].pop("baseurl")
        replica["replication"] = {
            "role": "replica",
            "primaryURL": "https://primary.example.com",
            "peerID": "peer",
            "existingSecret": "peer-secret",
        }
        replica["webapp"] = {
            "enabled": True,
            "publicURL": "https://replica.example.com",
            "database": {"existingSecret": "db"},
        }
        self.render(replica)
