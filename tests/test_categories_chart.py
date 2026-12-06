import json
import unittest

import test_chart as original
import yaml


class CategoryChartTests(unittest.TestCase):
    render = original.ChartTests.render

    def test_category_is_catalog_metadata_and_does_not_change_sync_hash(self):
        values = yaml.safe_load(
            (original.CHART.parents[1] / "webapp/examples/values.yaml").read_text()
        )
        # The default list is populated by Helm; provide it explicitly to set a category.
        values["repositories"] = yaml.safe_load(
            (original.CHART / "values.yaml").read_text()
        )["repositories"]
        before = self.render(values)
        values["repositories"][0]["category"] = "Stable / Internal"
        after = self.render(values)

        def catalog(docs):
            cm = next(
                d
                for d in docs
                if d["kind"] == "ConfigMap" and "repositories.json" in d["data"]
            )
            return json.loads(cm["data"]["repositories.json"])["repositories"][0]

        self.assertEqual(catalog(after)["category"], "Stable / Internal")
        self.assertEqual(catalog(after)["configHash"], catalog(before)["configHash"])
        worker = next(
            d
            for d in after
            if d["kind"] == "ConfigMap" and "repository.json" in d["data"]
        )
        self.assertNotIn("category", json.loads(worker["data"]["repository.json"]))
        for category in ["x" * 81, "  ", " leading", "trailing ", "line\nbreak", True]:
            values["repositories"][0]["category"] = category
            self.render(values, success=False)
