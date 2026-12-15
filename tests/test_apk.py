import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import apk_repository as apk
import package_retention as retention
import test_chart as chart
from test_worker import worker

CONFIG = {
    "type": "apk",
    "apk": {
        "baseurl": "https://dl-cdn.alpinelinux.org/alpine",
        "branches": ["v3.23"],
        "repositories": ["main", "community"],
        "architectures": ["x86_64", "aarch64"],
    },
}


class AlpineTests(unittest.TestCase):
    def test_selection_and_unsafe_settings(self):
        self.assertEqual(len(list(apk.cells(CONFIG))), 4)
        for key, value in [
            ("branches", ["../edge"]),
            ("architectures", ["x86_64/x"]),
            ("repositories", ["main", "main"]),
            ("baseurl", "http://example.com"),
            ("baseurl", "https://user:secret@example.com"),
            ("indexFormat", "auto"),
            ("method", "ftp"),
            ("method", "http"),  # Explicit HTTP still requires an http:// URL.
        ]:
            config = copy.deepcopy(CONFIG)
            config["apk"][key] = value
            with self.assertRaises(ValueError):
                apk.settings(config)
        config = copy.deepcopy(CONFIG)
        config["apk"].update(method="http", baseurl="http://dl-cdn.alpinelinux.org/alpine")
        self.assertEqual(apk.settings(config)["method"], "http")
        config["apk"]["baseurl"] = "http://user:secret@example.com"
        with self.assertRaises(ValueError):
            apk.settings(config)
        config = copy.deepcopy(CONFIG)
        config["mode"] = "hosted"
        with self.assertRaises(ValueError):
            apk.settings(config)

    def test_redirects_never_downgrade_https(self):
        handler = apk.SecureRedirect()

        def follow(source, target):
            return handler.redirect_request(
                Request(source), None, 302, "Found", {}, target
            )

        self.assertEqual(
            follow("https://a.example/x", "https://b.example/x").full_url,
            "https://b.example/x",
        )
        self.assertEqual(
            follow("http://a.example/x", "http://b.example/x").full_url,
            "http://b.example/x",
        )
        self.assertEqual(
            follow("http://a.example/x", "https://b.example/x").full_url,
            "https://b.example/x",
        )
        for source, target in [
            ("https://a.example/x", "http://b.example/x"),
            ("http://a.example/x", "ftp://b.example/x"),
            ("http://a.example/x", "http://user:secret@b.example/x"),
        ]:
            with self.assertRaises(ValueError):
                follow(source, target)

    def test_custom_keys_preserve_filenames_and_replace_default_trust(self):
        config = copy.deepcopy(CONFIG)
        config["apk"]["signingKeys"] = {
            "alpine-devel@lists.alpinelinux.org-test.rsa.pub": "public fixture"
        }
        with apk.keys(config) as folder:
            self.assertEqual(
                [p.name for p in folder.iterdir()],
                ["alpine-devel@lists.alpinelinux.org-test.rsa.pub"],
            )
        for name, data in [("../test.pub", "key"), ("test.pub", "PRIVATE KEY")]:
            config["apk"]["signingKeys"] = {name: data}
            with self.assertRaises(ValueError), apk.keys(config):
                pass

    def test_metadata_paths_architecture_and_duplicates_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "Packages.adb"
            index.write_bytes(b"index")
            entry = {
                "name": "example",
                "version": "1-r0",
                "arch": "x86_64",
                "file-size": 10,
                "hashes": "abc",
            }

            def parse(document):
                def command(keys, args, **kw):
                    if args[0] == "adbdump":
                        kw["stdout"].write(json.dumps(document).encode())

                with patch.object(apk, "command", side_effect=command):
                    return apk.records(index, "v3", "x86_64", Path(tmp))

            self.assertEqual(list(parse({"packages": [entry]})), ["example-1-r0.apk"])
            for key, value in [
                ("name", "../../escape"),
                ("version", "1/r0"),
                ("arch", "aarch64"),
                ("file-size", True),
                ("hashes", ""),
            ]:
                with self.assertRaises(ValueError):
                    parse({"packages": [{**entry, key: value}]})
            for doc in [
                {"packages": [entry, entry]},
                {"packages": [entry], "pkgname-spec": "https://evil/${name}.apk"},
            ]:
                with self.assertRaises(ValueError):
                    parse(doc)

    def test_native_verification_is_offline_and_matches_exact_package_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "x86_64").mkdir()
            (root / "x86_64/example-1-r0.apk").write_bytes(b"fixture")
            with patch.object(apk, "command") as command:
                apk.verify_packages(
                    CONFIG,
                    root,
                    "x86_64",
                    [{"name": "example", "version": "1-r0", "size": 7}],
                    root,
                )
            args = command.call_args.args[1]
            self.assertIn("--no-network", args)
            self.assertEqual(args[-3:], ["--match", "package", "example-1-r0"])
            self.assertEqual(
                args[args.index("-X") + 1], str(root / "x86_64/APKINDEX.tar.gz")
            )
            self.assertEqual(command.call_args.kwargs["stdout"], subprocess.DEVNULL)
            (root / "x86_64/example-1-r0.apk").unlink()
            with self.assertRaises(ValueError):
                apk.verify_packages(
                    CONFIG,
                    root,
                    "x86_64",
                    [{"name": "example", "version": "1-r0", "size": 7}],
                    root,
                )

    def test_worker_dispatch_and_failed_sync_prevents_cleanup(self):
        with (
            patch.object(apk, "sync", side_effect=RuntimeError("bad signature")),
            patch.object(retention, "cleanup") as cleanup,
        ):
            with self.assertRaises(RuntimeError):
                worker.sync_repository(CONFIG, Path("/unused"))
            cleanup.assert_not_called()

    def test_apk_grace_retention_keeps_indexes_and_referenced_packages(self):
        config = {**CONFIG, "retention": {"enabled": True, "days": 1}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repository"
            root.mkdir()
            for name in ("old.apk", "current.apk", "APKINDEX.tar.gz"):
                (root / name).write_bytes(b"fixture")
            retention.cleanup(config, root, {"current.apk"}, now=1)
            retention.cleanup(config, root, {"current.apk"}, now=86401)
            self.assertFalse((root / "old.apk").exists())
            self.assertTrue((root / "current.apk").exists())
            self.assertTrue((root / "APKINDEX.tar.gz").exists())


class AlpineChartTests(unittest.TestCase):
    render = chart.ChartTests.render

    def test_example_and_replica_and_invalid_formats(self):
        values = yaml.safe_load((chart.CHART / "examples/alpine.yaml").read_text())
        docs = self.render(values)
        config = next(
            d
            for d in docs
            if d["kind"] == "ConfigMap" and "repository.json" in d["data"]
        )
        self.assertEqual(json.loads(config["data"]["repository.json"])["type"], "apk")
        for mutate in [
            lambda r: r.update(mode="hosted"),
            lambda r: r.update(apt={}),
            lambda r: r["apk"].update(branches=["../escape"]),
            lambda r: r["apk"].pop("baseurl"),
        ]:
            bad = copy.deepcopy(values)
            mutate(bad["repositories"][0])
            self.render(bad, success=False)
        # Replicas are deliberately configured without internet upstream settings.
        replica = copy.deepcopy(values)
        replica["repositories"][0].update(
            mode="replica", replication={"source": "alpine"}
        )
        replica["repositories"][0]["apk"].pop("baseurl")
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
