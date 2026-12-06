import json
import unittest
import yaml
import test_chart as original


class BootstrapChartTests(unittest.TestCase):
    render = original.ChartTests.render

    def values(self):
        values = yaml.safe_load((original.CHART / "values.yaml").read_text())
        values["webapp"].update(
            enabled=True,
            publicURL="https://repokiln.example.com",
            database={"existingSecret": "database"},
        )
        repo = values["repositories"][0]
        repo.update(
            mode="hosted",
            publishing={
                "enabled": True,
                "signingSecret": "signing",
                "intakeSecret": "intake",
            },
            access={
                "enabled": True,
                "mode": "managedTokens",
                "authorizationSecret": "authorizer",
            },
        )
        repo["ingress"]["annotations"] = {
            "traefik.ingress.kubernetes.io/router.tls": "true"
        }
        repo.pop("schedule")
        repo["bootstrap"] = {
            "enabled": True,
            "revision": "1",
            "credentials": [
                {
                    "id": "12345678-1234-4123-8123-123456789abc",
                    "name": "publisher",
                    "purpose": "publish",
                    "existingSecret": "bootstrap-token",
                    "expiresAt": "2027-12-01T00:00:00Z",
                }
            ],
        }
        return values

    def test_bootstrap_secret_only_reaches_hook_and_metadata_is_safe(self):
        docs = self.render(self.values())
        hook = next(
            d
            for d in docs
            if d["kind"] == "Job" and d["metadata"]["name"] == "test-app-bootstrap"
        )
        self.assertEqual(
            hook["metadata"]["annotations"]["helm.sh/hook"], "post-install,post-upgrade"
        )
        pod = hook["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertTrue(pod["containers"][0]["volumeMounts"][0]["readOnly"])
        self.assertEqual(
            pod["volumes"][0]["projected"]["sources"][0]["secret"]["name"],
            "bootstrap-token",
        )
        for doc in docs:
            if doc is not hook:
                self.assertNotIn("bootstrap-token", json.dumps(doc))
        config = next(
            d
            for d in docs
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "test-debian-13"
        )
        self.assertNotIn("bootstrap", json.loads(config["data"]["repository.json"]))
        catalog = next(
            d
            for d in docs
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "test-app-catalog"
        )
        repo = json.loads(catalog["data"]["repositories.json"])["repositories"][0]
        self.assertEqual(repo["schedule"], "")
        self.assertTrue(repo["suspend"])
        self.assertEqual(repo["bootstrap"], {"enabled": True, "revision": "1"})
        cron = next(
            d
            for d in docs
            if d["kind"] == "CronJob" and d["metadata"]["name"] == "test-debian-13"
        )
        self.assertTrue(cron["spec"]["suspend"])
        self.assertTrue(cron["spec"]["schedule"])

    def test_disabled_bootstrap_needs_no_secret_and_preserves_content_hash(self):
        values = self.values()
        docs = self.render(values)
        cron = next(
            d
            for d in docs
            if d["kind"] == "CronJob" and d["metadata"]["name"] == "test-debian-13"
        )
        original_hash = cron["metadata"]["annotations"]["repokiln-config-hash"]
        values["repositories"][0]["bootstrap"]["enabled"] = False
        docs = self.render(values)
        hook = next(
            d
            for d in docs
            if d["kind"] == "Job" and d["metadata"]["name"] == "test-app-bootstrap"
        )
        self.assertNotIn("volumes", hook["spec"]["template"]["spec"])
        cron = next(
            d
            for d in docs
            if d["kind"] == "CronJob" and d["metadata"]["name"] == "test-debian-13"
        )
        self.assertEqual(
            original_hash, cron["metadata"]["annotations"]["repokiln-config-hash"]
        )
        values["webapp"]["enabled"] = False
        values["repositories"][0]["bootstrap"]["enabled"] = True
        self.render(values, success=False)

    def test_bootstrap_invalid_purpose_and_missing_metadata_are_rejected(self):
        values = self.values()
        values["repositories"][0]["publishing"]["enabled"] = False
        self.render(values, success=False)
        values = self.values()
        values["repositories"][0]["bootstrap"]["credentials"][0].pop("expiresAt")
        self.render(values, success=False)
