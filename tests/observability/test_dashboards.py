#!/usr/bin/env python3
"""Check dashboard navigation, range semantics, and resource visualizations."""

import itertools
import json
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parents[2]
DASHBOARDS = ROOT / "clusters/oracle/observability/dashboards"


def reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def load_dashboards():
    return {
        path.name: json.loads(path.read_text(), object_pairs_hook=reject_duplicate_keys)
        for path in DASHBOARDS.glob("*.json")
    }


def get_panel(dashboard, panel_id):
    return next(panel for panel in dashboard["panels"] if panel["id"] == panel_id)


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dashboards = load_dashboards()

    def test_dashboard_layouts_and_links(self):
        by_uid = {dashboard["uid"]: dashboard for dashboard in self.dashboards.values()}
        self.assertEqual(len(by_uid), len(self.dashboards), "duplicate dashboard UID")
        for name, dashboard in self.dashboards.items():
            with self.subTest(dashboard=name):
                panels = dashboard["panels"]
                self.assertEqual(len({p["id"] for p in panels}), len(panels))
                for first, second in itertools.combinations(panels, 2):
                    a, b = first["gridPos"], second["gridPos"]
                    overlap = (
                        a["x"] < b["x"] + b["w"] and b["x"] < a["x"] + a["w"]
                        and a["y"] < b["y"] + b["h"] and b["y"] < a["y"] + a["h"]
                    )
                    self.assertFalse(overlap, f"overlapping panels {first['id']} and {second['id']}")
                source_vars = {v["name"] for v in dashboard.get("templating", {}).get("list", [])}
                for link in dashboard.get("links", []):
                    url = link.get("url", "")
                    if not url.startswith("/d/"):
                        continue
                    uid = url.split("/")[2]
                    self.assertIn(uid, by_uid, f"unknown dashboard link {url}")
                    self.assertTrue(link.get("keepTime"), f"link loses time range: {url}")
                    target_vars = {v["name"] for v in by_uid[uid].get("templating", {}).get("list", [])}
                    if "environment" in source_vars & target_vars:
                        self.assertTrue(link.get("includeVars"), f"link loses environment: {url}")

    def test_quiet_log_counts_follow_selected_range(self):
        for name, panel_ids in (
            ("app-runtime.json", (108, 124, 128, 109, 125, 129)),
            ("app-logs-triage.json", (1, 2, 8, 11)),
        ):
            dashboard = self.dashboards[name]
            for panel_id in panel_ids:
                with self.subTest(dashboard=name, panel=panel_id):
                    target = get_panel(dashboard, panel_id)["targets"][0]
                    self.assertTrue(target.get("instant"))
                    self.assertIn("[$__range]", target["expr"])
                    self.assertIn("or vector(0)", target["expr"])
                    self.assertNotIn("[1h]", target["expr"])

    def test_selected_range_for_other_totals(self):
        for name, ids in (
            ("app-runtime.json", (115, 120)),
            ("app-logs-triage.json", (7, 9, 10)),
            ("cluster-detail.json", (25,)),
        ):
            for panel_id in ids:
                with self.subTest(dashboard=name, panel=panel_id):
                    target = get_panel(self.dashboards[name], panel_id)["targets"][0]
                    self.assertTrue(target.get("instant"))
                    self.assertIn("[$__range]", target["expr"])

    def test_memory_and_cpu_have_comparable_history(self):
        dashboard = self.dashboards["app-runtime.json"]
        cpu, memory = (get_panel(dashboard, panel_id) for panel_id in (112, 113))
        for panel in (cpu, memory):
            self.assertEqual(panel["type"], "timeseries")
            self.assertTrue(panel["targets"][0].get("range"))
            self.assertFalse(panel["targets"][0].get("instant"))
            self.assertEqual(panel["fieldConfig"]["defaults"]["color"]["mode"], "palette-classic-by-name")
            self.assertEqual(panel["targets"][0]["legendFormat"], "{{cluster}} / {{namespace}} / {{container}}")
        self.assertEqual(memory["fieldConfig"]["defaults"]["unit"], "bytes")
        self.assertIn("container_memory_working_set_bytes", memory["targets"][0]["expr"])

    def test_ci_mean_does_not_replace_an_empty_denominator_with_one(self):
        target = get_panel(self.dashboards["ci-pipeline-health.json"], 7)["targets"][0]
        self.assertIn("[$__rate_interval]", target["expr"])
        self.assertIn("> 0", target["expr"])
        self.assertNotIn("clamp_min", target["expr"])

    def test_ci_scrape_failure_is_not_reported_as_healthy(self):
        health = get_panel(self.dashboards["ci-pipeline-health.json"], 10)
        self.assertIn('up{job="oracle-github-actions",cluster="oracle"}', health["targets"][0]["expr"])
        self.assertEqual(health["fieldConfig"]["defaults"]["noValue"], "Unknown")
        mapping = health["fieldConfig"]["defaults"]["mappings"][0]["options"]
        self.assertEqual(mapping["0"]["text"], "Scrape failed")
        self.assertEqual(mapping["1"]["text"], "Scrape healthy")

    def test_ci_failure_counts_use_their_threshold_colors(self):
        dashboard = self.dashboards["ci-pipeline-health.json"]
        for panel_id in (1, 2):
            defaults = get_panel(dashboard, panel_id)["fieldConfig"]["defaults"]
            self.assertEqual(defaults["color"]["mode"], "thresholds")
            self.assertEqual(defaults["thresholds"]["steps"][1]["value"], 1)

    def test_ci_repository_link_works_without_a_selected_repository(self):
        links = self.dashboards["ci-pipeline-health.json"]["links"]
        github = [link for link in links if link["url"].startswith("https://github.com/")]
        self.assertEqual(len(github), 1)
        self.assertEqual(github[0]["url"], "https://github.com/orgs/Disease-Prediction-ASET26/repositories")
        self.assertFalse(github[0]["includeVars"])

    def test_ci_attempt_tables_query_the_same_selected_run(self):
        dashboard = self.dashboards["ci-job-attempts.json"]
        latest, history = (get_panel(dashboard, panel_id) for panel_id in (1, 2))
        urls = [urlparse(panel["targets"][0]["url"]) for panel in (latest, history)]
        self.assertEqual(urls[0].scheme, "https")
        self.assertEqual(urls[0].netloc, "api.github.com")
        self.assertEqual(urls[0].path, urls[1].path)
        self.assertIn("/${repo}/actions/runs/${run_id}/jobs", urls[0].path)
        self.assertEqual([parse_qs(url.query)["filter"][0] for url in urls], ["latest", "all"])
        for panel in (latest, history):
            target = panel["targets"][0]
            self.assertIn("run_attempt", target["root_selector"])
            self.assertIn("conclusion", target["root_selector"])
            job = next(item for item in panel["fieldConfig"]["overrides"] if item["matcher"]["options"] == "Job")
            properties = {item["id"]: item["value"] for item in job["properties"]}
            self.assertTrue(properties["custom.wrapText"])

    def test_prediction_acquisition_shows_actual_maximum(self):
        panel = get_panel(self.dashboards["prediction-telemetry.json"], 13)
        self.assertIn("max", panel["title"].lower())
        self.assertIn("hikaricp_connections_acquire_seconds_max", panel["targets"][0]["expr"])
        self.assertNotIn("_sum", panel["targets"][0]["expr"])

    def test_backend_error_zero_requires_observed_request_metrics(self):
        panel = get_panel(self.dashboards["prediction-telemetry.json"], 5)
        expression = panel["targets"][0]["expr"]
        self.assertIn('status=~"5.."', expression)
        self.assertIn(" or sum by (namespace) (rate(http_server_requests_seconds_count", expression)
        self.assertTrue(expression.endswith(" * 0"))

    def test_request_chart_colors_follow_series_names(self):
        for panel in self.dashboards["prediction-telemetry.json"]["panels"]:
            if panel["type"] == "timeseries":
                self.assertEqual(
                    panel["fieldConfig"]["defaults"]["color"]["mode"],
                    "palette-classic-by-name",
                )
                self.assertEqual(panel["options"]["legend"]["calcs"], ["lastNotNull", "max"])


if __name__ == "__main__":
    unittest.main()
