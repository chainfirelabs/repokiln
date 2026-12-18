import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rpm_repository import promote


class RPMStagingTests(unittest.TestCase):
    def test_verified_packages_precede_metadata_and_reused_urls_cannot_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "stage"
            stage.mkdir()
            target = root / "repository"
            target.mkdir()
            (stage / "repodata").mkdir()
            (stage / "repodata/repomd.xml").write_bytes(b"new metadata")
            (stage / "live.rpm").write_bytes(b"verified")
            (target / "live.rpm").write_bytes(b"old")
            with self.assertRaises(ValueError):
                promote(stage, target, {"live.rpm"}, False)
            self.assertEqual((target / "live.rpm").read_bytes(), b"old")
            self.assertFalse((target / "repodata/repomd.xml").exists())
            (target / "live.rpm").unlink()
            import os

            actual = os.replace
            order = []

            def replace(source, destination):
                order.append(Path(destination).relative_to(target).as_posix())
                actual(source, destination)

            with patch("rpm_repository.os.replace", side_effect=replace):
                promote(stage, target, {"live.rpm"}, False)
            self.assertEqual(order[-1], "repodata/repomd.xml")
            self.assertEqual((target / "live.rpm").read_bytes(), b"verified")
