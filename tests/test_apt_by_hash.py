import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import apt_by_hash
import package_retention


class ByHashTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "repository"
        self.staged = self.root / ".temp"
        self.base = Path("dists/trixie/main/binary-amd64")

    def metadata(self, root, content=b"first"):
        index = root / self.base / "Packages.xz"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_bytes(content)
        release = root / "dists/trixie/Release"
        release.write_text(
            "Acquire-By-Hash: yes\n"
            + "".join(
                f"{algorithm.upper()}:\n {hashlib.new(algorithm, content).hexdigest()} {len(content)} main/binary-amd64/Packages.xz\n"
                for algorithm in ("sha256", "sha512")
            )
        )
        return self.base / "by-hash/SHA256" / hashlib.sha256(content).hexdigest()

    def test_publish_before_release_and_preserve_bytes_when_canonical_changes(self):
        alias = self.metadata(self.staged)
        apt_by_hash.aliases(self.staged, self.root)
        self.assertFalse((self.root / "dists/trixie/Release").exists())
        self.assertEqual((self.root / alias).read_bytes(), b"first")
        self.metadata(self.staged, b"changed")
        self.assertEqual((self.root / alias).read_bytes(), b"first")
        self.assertEqual(len(apt_by_hash.aliases(self.staged, self.root)), 2)

    def test_corrupt_index_fails_before_publication(self):
        self.metadata(self.staged)
        (self.staged / self.base / "Packages.xz").write_bytes(b"tampered")
        with self.assertRaises(package_retention.RetentionError):
            apt_by_hash.aliases(self.staged, self.root)

    def test_release_can_list_unselected_missing_channels(self):
        self.metadata(self.staged)
        release = self.staged / "dists/trixie/Release"
        release.write_text(
            release.read_text()
            + " "
            + "0" * 128
            + " 10 nightly/binary-arm64/Packages.xz\n"
        )
        self.assertEqual(len(apt_by_hash.aliases(self.staged, self.root)), 2)

    def test_unchanged_index_can_be_reused_from_published_mirror(self):
        self.metadata(self.root)
        self.metadata(self.staged)
        (self.staged / self.base / "Packages.xz").unlink()
        self.assertEqual(len(apt_by_hash.aliases(self.staged, self.root)), 2)

    def test_retention_starts_when_superseded_and_preserves_current(self):
        old = self.metadata(self.root)
        apt_by_hash.cleanup({}, self.root, now=0)
        current = self.metadata(self.root, b"new")
        apt_by_hash.cleanup({}, self.root, now=100)
        apt_by_hash.cleanup({}, self.root, now=86499)
        self.assertTrue((self.root / old).exists())
        for offset in (1, 2):
            self.metadata(self.root, str(offset).encode())
            apt_by_hash.cleanup({}, self.root, now=86499)
        apt_by_hash.cleanup({}, self.root, now=86500)
        self.assertFalse((self.root / old).exists())
        self.assertTrue((self.root / current).exists())

    def test_configured_grace_and_reintroduced_index(self):
        config = {"retention": {"enabled": True, "days": 7}}
        old = self.metadata(self.root)
        apt_by_hash.cleanup(config, self.root, now=0)
        self.metadata(self.root, b"new")
        apt_by_hash.cleanup(config, self.root, now=1)
        apt_by_hash.cleanup(config, self.root, now=86401)
        self.assertTrue((self.root / old).exists())
        self.metadata(self.root)
        apt_by_hash.cleanup(config, self.root, now=700000)
        self.assertTrue((self.root / old).exists())

    def test_existing_corrupt_alias_is_rejected(self):
        alias = self.metadata(self.root)
        apt_by_hash.aliases(self.root, self.root)
        (self.root / alias).write_bytes(b"wrong")
        with self.assertRaises(package_retention.RetentionError):
            apt_by_hash.aliases(self.root, self.root)

    def test_configured_grace_expires_after_seven_days(self):
        config = {"retention": {"enabled": True, "days": 7}}
        old = self.metadata(self.root)
        apt_by_hash.cleanup(config, self.root, now=0)
        self.metadata(self.root, b"new")
        apt_by_hash.cleanup(config, self.root, now=10)
        apt_by_hash.cleanup(config, self.root, now=604809)
        self.assertTrue((self.root / old).exists())
        for offset in (1, 2):
            self.metadata(self.root, str(offset).encode())
            apt_by_hash.cleanup(config, self.root, now=604809)
        apt_by_hash.cleanup(config, self.root, now=604810)
        self.assertFalse((self.root / old).exists())

    def test_alias_directory_symlink_cannot_escape_mirror(self):
        self.metadata(self.staged)
        folder = self.root / self.base
        folder.mkdir(parents=True)
        outside = Path(self.directory.name) / "outside"
        outside.mkdir()
        (folder / "by-hash").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(package_retention.RetentionError):
            apt_by_hash.aliases(self.staged, self.root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_hook_guards_upstream_boundary(self):
        script = Path(self.directory.name) / "debmirror"
        script.write_text("changed upstream code")
        with self.assertRaises(RuntimeError):
            apt_by_hash.install_hook(script)
        script.write_text('say("Everything OK. Moving meta files ...");')
        with self.assertRaises(RuntimeError):
            apt_by_hash.install_hook(script)
        script.write_text(
            apt_by_hash.URL_LINE + '\nsay("Everything OK. Moving meta files ...");'
        )
        apt_by_hash.install_hook(script)
        self.assertLess(
            script.read_text().index("system("), script.read_text().index("say(")
        )
        self.assertIn(apt_by_hash.ROOTLESS_URL_LINE, script.read_text())
        self.assertNotIn(apt_by_hash.URL_LINE, script.read_text())

    @unittest.skipUnless(shutil.which("perl"), "Perl required")
    def test_rootless_url_has_single_slash(self):
        program = (
            'my ($download_method, $host, $file) = ("https", "example.org", "dists/x/Release");'
            'for my $remoteroot ("", "debian") {'
            + apt_by_hash.ROOTLESS_URL_LINE
            + ' print "$url\\n"; }'
        )
        output = subprocess.run(
            ["perl", "-e", program], check=True, capture_output=True, text=True
        ).stdout.split()
        self.assertEqual(
            output,
            [
                "https://example.org/dists/x/Release",
                "https://example.org/debian/dists/x/Release",
            ],
        )


if __name__ == "__main__":
    unittest.main()
