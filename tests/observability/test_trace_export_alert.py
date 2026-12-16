#!/usr/bin/env python3
"""Run promtool against the checked-in PrometheusRule without a cluster."""

import os
from pathlib import Path
import subprocess
import tempfile
import textwrap

ROOT = Path(__file__).resolve().parents[2]
RULE = ROOT / "clusters/proxmox/observability/prediction-alerts.yaml"
TEST = ROOT / "tests/observability/trace-export-alert.test.yaml"
TARGET_TEST = ROOT / "tests/observability/production-metrics-target.test.yaml"
APP_ERROR_TEST = ROOT / "tests/observability/application-server-errors.test.yaml"
PIPELINE_TEST = ROOT / "tests/observability/pipeline-availability-alert.test.yaml"
PROMETHEUS_MEMORY_TEST = ROOT / "tests/observability/prometheus-memory-alert.test.yaml"
IMAGE = "quay.io/prometheus/prometheus:v3.15.1"


def main():
    marker = "\nspec:\n"
    _, found, spec = RULE.read_text().partition(marker)
    if not found or not spec.lstrip().startswith("groups:"):
        raise ValueError("Cannot find the PrometheusRule groups")

    with tempfile.TemporaryDirectory(prefix="trace-alert-test-") as name:
        directory = Path(name)
        (directory / "prediction-alerts.rules.yaml").write_text(textwrap.dedent(spec))
        (directory / "trace-export-alert.test.yaml").write_text(TEST.read_text())
        (directory / "production-metrics-target.test.yaml").write_text(TARGET_TEST.read_text())
        (directory / "application-server-errors.test.yaml").write_text(APP_ERROR_TEST.read_text())
        (directory / "pipeline-availability-alert.test.yaml").write_text(PIPELINE_TEST.read_text())
        (directory / "prometheus-memory-alert.test.yaml").write_text(PROMETHEUS_MEMORY_TEST.read_text())
        promtool = [
            "docker",
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--entrypoint",
            "/bin/promtool",
            "-v",
            f"{directory}:/checks:ro",
            IMAGE,
        ]
        subprocess.run(
            [*promtool, "check", "rules", "/checks/prediction-alerts.rules.yaml"],
            check=True,
        )
        subprocess.run(
            [*promtool, "test", "rules", "/checks/trace-export-alert.test.yaml"],
            check=True,
        )
        subprocess.run(
            [*promtool, "test", "rules", "/checks/production-metrics-target.test.yaml"],
            check=True,
        )
        subprocess.run(
            [*promtool, "test", "rules", "/checks/application-server-errors.test.yaml"],
            check=True,
        )
        subprocess.run(
            [*promtool, "test", "rules", "/checks/pipeline-availability-alert.test.yaml"],
            check=True,
        )
        subprocess.run(
            [*promtool, "test", "rules", "/checks/prometheus-memory-alert.test.yaml"],
            check=True,
        )


if __name__ == "__main__":
    main()
