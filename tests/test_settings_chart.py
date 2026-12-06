import json
import unittest
import yaml
import test_chart as original


class SettingsChartTests(unittest.TestCase):
    render = original.ChartTests.render

    def test_settings_metadata_is_allowlisted_and_mounted_only_in_api(self):
        values = yaml.safe_load(
            (original.CHART.parents[1] / "webapp/examples/values.yaml").read_text()
        )
        values["proxy"] = {
            "httpsProxy": "http://squid.example.com:3128",
            "noProxy": "localhost,.svc",
        }
        values["webapp"]["ingress"]["annotations"]["private-annotation"] = (
            "private-annotation-marker"
        )
        docs = self.render(values)
        cm = next(
            doc
            for doc in docs
            if doc["kind"] == "ConfigMap"
            and doc["metadata"]["name"] == "test-app-settings"
        )
        metadata = json.loads(cm["data"]["deployment.json"])
        self.assertEqual(
            metadata["proxy"]["httpsProxy"], "http://squid.example.com:3128"
        )
        self.assertNotIn("private-annotation-marker", json.dumps(cm))
        self.assertNotIn("roleBindings", json.dumps(cm))
        self.assertNotIn("SESSION_SECRET", json.dumps(cm))
        for doc in docs:
            if doc["kind"] != "Deployment":
                continue
            pod = doc["spec"]["template"]["spec"]
            mounted = any(
                volume.get("configMap", {}).get("name") == "test-app-settings"
                for volume in pod.get("volumes", [])
            )
            self.assertEqual(mounted, doc["metadata"]["name"] == "test-app-api")
            if mounted:
                container = pod["containers"][0]
                self.assertTrue(
                    next(
                        m
                        for m in container["volumeMounts"]
                        if m["name"] == "deployment-settings"
                    )["readOnly"]
                )
                self.assertFalse(
                    any(e["name"].lower().endswith("_proxy") for e in container["env"])
                )
        self.assertFalse(
            any(
                "secrets" in rule.get("resources", [])
                for doc in docs
                if doc["kind"] == "Role"
                for rule in doc["rules"]
            )
        )
