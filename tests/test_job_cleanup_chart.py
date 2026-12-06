import copy
import unittest
import yaml
import test_chart as original


class CleanupChartTests(unittest.TestCase):
    render = original.ChartTests.render

    def test_defaults_apply_to_scheduled_syncs(self):
        cron = next(d for d in self.render() if d["kind"] == "CronJob")
        self.assertEqual(
            cron["spec"]["jobTemplate"]["spec"]["ttlSecondsAfterFinished"], 3600
        )

    def test_custom_measurement_and_sync_cleanup(self):
        values = yaml.safe_load(
            (original.CHART.parents[1] / "webapp/examples/values.yaml").read_text()
        )
        values["jobs"] = {
            "measurementTTLSeconds": 300,
            "syncTTLSeconds": 1800,
            "maintenanceTTLSeconds": 600,
        }
        docs = self.render(values)
        for cron in (d for d in docs if d["kind"] == "CronJob"):
            template = cron["spec"]["jobTemplate"]
            kind = template.get("metadata", {}).get("labels", {}).get("repokiln-kind")
            self.assertEqual(
                template["spec"]["ttlSecondsAfterFinished"],
                300 if kind == "measurement" else 1800,
            )
        for invalid in (0, -1, True, "600"):
            bad = copy.deepcopy(values)
            bad["jobs"]["measurementTTLSeconds"] = invalid
            self.render(bad, success=False)
