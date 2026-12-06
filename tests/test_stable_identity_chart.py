import json
import unittest

import test_bootstrap_chart as bootstrap
import test_chart as original


class StableIdentityChartTests(unittest.TestCase):
    render = original.ChartTests.render

    def test_api_controller_and_bootstrap_share_pinned_ids(self):
        values = bootstrap.BootstrapChartTests().values()
        identity = {
            "installationID": "11111111-1111-4111-8111-111111111111",
            "repositoryIDs": {"debian-13": "22222222-2222-4222-8222-222222222222"},
        }
        values["webapp"]["identity"] = identity
        documents = self.render(values)
        matched = []
        for document in documents:
            if document["kind"] not in ("Deployment", "Job"):
                continue
            name = document["metadata"]["name"]
            if name not in (
                "test-app-api",
                "test-app-controller",
                "test-app-bootstrap",
            ):
                continue
            pod = document["spec"]["template"]["spec"]
            env = {v["name"]: v.get("value") for v in pod["containers"][0]["env"]}
            self.assertEqual(env["INSTALLATION_ID"], identity["installationID"])
            self.assertEqual(
                json.loads(env["REPOSITORY_IDS"]), identity["repositoryIDs"]
            )
            matched.append(name)
        self.assertEqual(len(matched), 3)

    def test_invalid_identity_rejected_by_schema(self):
        self.render(
            {"webapp": {"identity": {"installationID": "not-a-uuid"}}}, success=False
        )
