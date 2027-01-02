#!/usr/bin/env python3
"""Evaluate dashboard queries against synthetic counters with promtool."""

import json
import os
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DASHBOARD = ROOT / "clusters/oracle/observability/dashboards/ci-pipeline-health.json"
IMAGE = "quay.io/prometheus/prometheus:v3.15.1"


def main():
    dashboard = json.loads(DASHBOARD.read_text())
    panel = next(panel for panel in dashboard["panels"] if panel["id"] == 7)
    expr = panel["targets"][0]["expr"]
    for variable, value in (("$repo", ".*"), ("$workflow", ".*"), ("$__rate_interval", "4m")):
        expr = expr.replace(variable, value)

    common = 'repo="example",workflow_name="ci",conclusion="success"'
    tests = {
        "evaluation_interval": "1m",
        "fuzzy_compare": True,
        "tests": [{
            "interval": "1m",
            "input_series": [
                {"series": f'workflow_job_duration_seconds_total{{{common},job_name="test"}}', "values": "0+1x6"},
                {"series": f'workflow_job_status_count{{{common},job_name="test"}}', "values": "0+0.25x6"},
                {"series": f'workflow_job_duration_seconds_total{{{common},job_name="idle"}}', "values": "0+0x6"},
                {"series": f'workflow_job_status_count{{{common},job_name="idle"}}', "values": "0+0x6"},
            ],
            "promql_expr_test": [{
                "expr": expr,
                "eval_time": "4m",
                "exp_samples": [{"labels": '{workflow_name="ci",job_name="test"}', "value": 4}],
            }],
        }],
    }
    outcome_panel = next(panel for panel in dashboard["panels"] if panel["id"] == 8)
    outcome_expr = outcome_panel["targets"][0]["expr"]
    for variable, value in (("$repo", ".*"), ("$workflow", ".*"), ("$__range", "4m")):
        outcome_expr = outcome_expr.replace(variable, value)
    job_labels = 'repo="example",workflow_name="ci"'
    tests["tests"].append({
        "interval": "1m",
        "input_series": [
            {"series": f'workflow_job_status_count{{{job_labels},job_name="build",conclusion="failure"}}', "values": "0+1x6"},
            {"series": f'workflow_job_status_count{{{job_labels},job_name="build",conclusion="success"}}', "values": "0+1x6"},
            {"series": f'workflow_job_status_count{{{job_labels},job_name="test",conclusion="cancelled"}}', "values": "0+1x6"},
            {"series": f'workflow_job_status_count{{{job_labels},job_name="test",conclusion="success"}}', "values": "0+1x6"},
            {"series": f'workflow_job_status_count{{{job_labels},job_name="lint",conclusion="success"}}', "values": "0+1x6"},
            {"series": f'workflow_job_status_count{{{job_labels},job_name="idle",conclusion="failure"}}', "values": "0+0x6"},
            {"series": f'workflow_job_status_count{{{job_labels},job_name="idle",conclusion="success"}}', "values": "0+1x6"},
        ],
        "promql_expr_test": [{
            "expr": f'count by (repo, workflow_name, job_name, conclusion) ({outcome_expr})',
            "eval_time": "4m",
            "exp_samples": [
                {"labels": f'{{{job_labels},job_name="build",conclusion="failure"}}', "value": 1},
                {"labels": f'{{{job_labels},job_name="build",conclusion="success"}}', "value": 1},
                {"labels": f'{{{job_labels},job_name="test",conclusion="cancelled"}}', "value": 1},
                {"labels": f'{{{job_labels},job_name="test",conclusion="success"}}', "value": 1},
            ],
        }],
    })
    prediction = json.loads((DASHBOARD.parent / "prediction-telemetry.json").read_text())
    error_panel = next(panel for panel in prediction["panels"] if panel["id"] == 5)
    error_expr = error_panel["targets"][0]["expr"].replace("${environment:raw}", "production")
    labels = 'job="oracle-backend",namespace="production"'
    other_labels = 'job="oracle-backend",namespace="development"'
    tests["tests"].extend([
        {
            "interval": "1m",
            "input_series": [
                {"series": f'http_server_requests_seconds_count{{{labels},status="200"}}', "values": "0+1x6"},
                {"series": f'http_server_requests_seconds_count{{{other_labels},status="500"}}', "values": "0+2x6"},
            ],
            "promql_expr_test": [{
                "expr": error_expr,
                "eval_time": "4m",
                "exp_samples": [{"labels": '{namespace="production"}', "value": 0}],
            }],
        },
        {
            "interval": "1m",
            "input_series": [
                {"series": f'http_server_requests_seconds_count{{{labels},status="200"}}', "values": "0+1x6"},
                {"series": f'http_server_requests_seconds_count{{{labels},status="500"}}', "values": "0+2x6"},
            ],
            "promql_expr_test": [{
                "expr": error_expr,
                "eval_time": "4m",
                "exp_samples": [{"labels": '{namespace="production"}', "value": 8 / 300}],
            }],
        },
        {
            "interval": "1m",
            "input_series": [],
            "promql_expr_test": [{"expr": error_expr, "eval_time": "4m", "exp_samples": []}],
        },
    ])
    with tempfile.TemporaryDirectory(prefix="dashboard-promql-") as temp:
        Path(temp, "test.yaml").write_text(json.dumps(tests))
        subprocess.run([
            "docker", "run", "--rm", "--network", "none", "--memory", "128m", "--cpus", "0.5",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "-v", f"{temp}:/tests:ro", "--entrypoint", "/bin/promtool", IMAGE,
            "test", "rules", "/tests/test.yaml",
        ], check=True)


if __name__ == "__main__":
    main()
