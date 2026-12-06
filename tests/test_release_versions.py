import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "release_versions", ROOT / "scripts/release-versions.py"
)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class ReleaseVersionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        for name in [
            "charts/repokiln/Chart.yaml",
            "charts/repokiln/values.yaml",
            "webapp/frontend/package.json",
            "webapp/frontend/package-lock.json",
            "webapp/openapi.json",
            "webapp/repokiln_app/api.py",
        ]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / name).read_bytes())
        self.addCleanup(patch.stopall)
        patch.object(release, "ROOT", self.root).start()
        patch.dict(
            os.environ, {"GITHUB_REF_TYPE": "branch", "GITHUB_REF_NAME": "main"}
        ).start()

    def test_current_versions_and_matching_release_tag(self):
        versions = release.release_versions()
        self.assertEqual(set(versions), {"worker", "webapp", "chart"})
        with patch.dict(
            os.environ,
            {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v" + versions["chart"]},
        ):
            self.assertEqual(release.release_versions(), versions)

    def test_mismatched_release_tag_is_rejected(self):
        with (
            patch.dict(
                os.environ, {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v999.0.0"}
            ),
            self.assertRaisesRegex(ValueError, "Release tag"),
        ):
            release.release_versions()

    def test_unpublished_worker_tag_is_rejected(self):
        path = self.root / "charts/repokiln/values.yaml"
        values = yaml.safe_load(path.read_text())
        values["image"]["tag"] = "999.0.0"
        path.write_text(yaml.safe_dump(values))
        with self.assertRaisesRegex(ValueError, "Worker image defaults"):
            release.release_versions()

    def test_stale_api_contract_is_rejected(self):
        path = self.root / "webapp/openapi.json"
        data = json.loads(path.read_text())
        data["info"]["version"] = "999.0.0"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "OpenAPI"):
            release.release_versions()

    def test_mismatched_api_version_is_rejected(self):
        path = self.root / "webapp/repokiln_app/api.py"
        version = release.release_versions()["chart"]
        path.write_text(
            path.read_text().replace(f'version="{version}"', 'version="999.0.0"')
        )
        with self.assertRaisesRegex(ValueError, "FastAPI version"):
            release.release_versions()

    def test_mismatched_component_versions_are_rejected(self):
        path = self.root / "charts/repokiln/Chart.yaml"
        chart = yaml.safe_load(path.read_text())
        chart["version"] = "999.0.0"
        path.write_text(yaml.safe_dump(chart))
        with self.assertRaisesRegex(ValueError, "same release version"):
            release.release_versions()

    def test_invalid_output_version_is_rejected(self):
        path = self.root / "charts/repokiln/Chart.yaml"
        chart = yaml.safe_load(path.read_text())
        chart["version"] = "0.15.1\ninjected=value"
        path.write_text(yaml.safe_dump(chart))
        with self.assertRaisesRegex(ValueError, "Invalid chart version"):
            release.release_versions()


if __name__ == "__main__":
    unittest.main()
