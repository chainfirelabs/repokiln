import base64
import json
import unittest
import yaml
import test_chart as original


class LocalAuthChartTests(unittest.TestCase):
    render = original.ChartTests.render

    def values(self):
        values = yaml.safe_load((original.CHART / "values.yaml").read_text())
        values["webapp"].update(
            enabled=True,
            publicURL="https://repokiln.example.com",
            database={"existingSecret": "database"},
        )
        return values

    def test_local_default_needs_no_oidc_and_secrets_only_reach_api(self):
        docs = self.render(self.values())
        secret = next(doc for doc in docs if doc["kind"] == "Secret")
        self.assertEqual(secret["metadata"]["name"], "test-app-auth")
        self.assertEqual(
            secret["metadata"]["annotations"]["helm.sh/resource-policy"], "keep"
        )
        self.assertGreaterEqual(
            len(base64.b64decode(secret["data"]["LOCAL_ADMIN_PASSWORD"])), 16
        )
        self.assertGreaterEqual(
            len(base64.b64decode(secret["data"]["SESSION_SECRET"])), 32
        )
        api = next(
            doc
            for doc in docs
            if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "test-app-api"
        )
        env = {
            item["name"]: item
            for item in api["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertEqual(env["LOCAL_ADMIN_ENABLED"]["value"], "true")
        self.assertEqual(env["OIDC_ENABLED"]["value"], "false")
        self.assertNotIn("OIDC_CLIENT_SECRET", env)
        self.assertEqual(
            env["LOCAL_ADMIN_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"],
            "test-app-auth",
        )
        for doc in docs:
            if doc["kind"] in ("Deployment", "CronJob", "Job") and doc is not api:
                self.assertNotIn("LOCAL_ADMIN_PASSWORD", json.dumps(doc))
                self.assertNotIn("SESSION_SECRET", json.dumps(doc))

    def test_existing_auth_secret_and_oidc_only(self):
        values = self.values()
        values["webapp"]["auth"]["existingSecret"] = "custom-auth"
        values["webapp"]["localAdmin"]["enabled"] = False
        values["webapp"]["oidc"].update(
            enabled=True,
            issuer="https://idp.example.com/",
            clientID="client",
            existingSecret="oidc-client",
        )
        values["webapp"]["roleBindings"] = {
            "admins": {"role": "administrator", "repositories": ["*"]}
        }
        docs = self.render(values)
        self.assertFalse(any(doc["kind"] == "Secret" for doc in docs))
        api = next(
            doc
            for doc in docs
            if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "test-app-api"
        )
        env = {
            item["name"]: item
            for item in api["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertNotIn("LOCAL_ADMIN_PASSWORD", env)
        self.assertEqual(
            env["SESSION_SECRET"]["valueFrom"]["secretKeyRef"]["name"], "custom-auth"
        )
        self.assertEqual(
            env["OIDC_CLIENT_SECRET"]["valueFrom"]["secretKeyRef"]["name"],
            "oidc-client",
        )

    def test_rejects_disabling_all_authentication_and_incomplete_oidc(self):
        values = self.values()
        values["webapp"]["localAdmin"]["enabled"] = False
        self.render(values, success=False)
        values["webapp"]["oidc"]["enabled"] = True
        self.render(values, success=False)
