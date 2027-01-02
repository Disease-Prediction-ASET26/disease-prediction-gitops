"""Exercise the checked-in scrape rules and alert with isolated Prometheus."""

import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "clusters/oracle/observability/prometheus.yml"
RULE = ROOT / "clusters/proxmox/observability/prediction-alerts.yaml"
ALERT_TEST = ROOT / "tests/observability/github-exporter-alert.test.yaml"
IMAGE = "quay.io/prometheus/prometheus:v3.15.1"
ORG = "Disease-Prediction-ASET26"


def sample(name, value=1, **labels):
    fields = ",".join(f'{key}="{value}"' for key, value in labels.items())
    return f"{name}{{{fields}}} {value}\n"


def fixture():
    lines = []
    base = {"org": ORG, "repo": "example", "workflow_name": "ci"}
    for branch in ("feature-one", "feature-two"):
        lines.append(sample("workflow_status_count", branch=branch, status="completed", **base))
    lines.append(sample("workflow_status_count", branch="main", status="queued", **base))
    lines.append(sample("workflow_job_status_count", branch="main", status="in_progress", **base))
    # These would collide if either branch or runner_group were removed.
    for group in ("hosted", "self-hosted"):
        lines.append(
            sample(
                "workflow_job_status_count", branch="main", runner_group=group, status="completed", **base
            )
        )
    lines.append(
        sample("workflow_job_duration_seconds_total", branch="feature-one", **base)
    )
    lines.append(
        sample(
            "workflow_status_count",
            org="another-org",
            repo="example",
            workflow_name="ci",
            branch="feature-one",
            status="completed",
        )
    )
    for branch in ("main", "develop", "", "feature-one"):
        for upper in ("1", "+Inf"):
            lines.append(
                sample(
                    "workflow_execution_time_seconds_bucket",
                    branch=branch,
                    le=upper,
                    **base,
                )
            )
            lines.append(
                sample(
                    "workflow_job_duration_seconds_bucket",
                    branch=branch,
                    state="queued",
                    le=upper,
                    **base,
                )
            )
    lines.append(
        sample(
            "workflow_job_duration_seconds_bucket",
            branch="main",
            state="in_progress",
            le="+Inf",
            **base,
        )
    )
    lines.append(sample("workflow_execution_time_seconds_sum", branch="main", **base))
    lines.append(
        "go_goroutines 2\nprocess_cpu_seconds_total 3\npromhttp_metric_handler_requests_in_flight 0\n"
    )
    lines.append("unrelated_metric 1\n")
    return "".join(lines).encode()


class Handler(BaseHTTPRequestHandler):
    payload = fixture()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *_):
        pass


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class GithubExporterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="github-exporter-test-")
        cls.directory = Path(cls.temp.name)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = unused_port()
        cls.container = f"github-exporter-test-{uuid.uuid4().hex[:12]}"

        config = CONFIG.read_text()
        match = re.search(
            r"(?ms)^  - job_name: oracle-github-actions\n.*?(?=^  - job_name:|\Z)",
            config,
        )
        if not match:
            raise RuntimeError("Cannot find GitHub Actions scrape job")
        job = match.group().replace("scrape_interval: 60s", "scrape_interval: 2s")
        job = job.replace("scrape_timeout: 30s", "scrape_timeout: 1800ms")
        job = job.replace(
            "github-actions-exporter.monitoring.svc.cluster.local:9101",
            f"127.0.0.1:{cls.server.server_port}",
        )
        limit = re.search(r"sample_limit:\s*(\d+)", job)
        if not limit or int(limit.group(1)) > 15000:
            raise RuntimeError("Missing or unexpectedly large scrape limit")
        cls.limit = int(limit.group(1))
        (cls.directory / "prometheus.yml").write_text(
            "global:\n  scrape_interval: 1s\n  scrape_timeout: 1s\nscrape_configs:\n"
            + job
        )
        cls.process = subprocess.Popen(
            [
                "docker",
                "run",
                "--rm",
                "--name",
                cls.container,
                "--network",
                "host",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--memory",
                "256m",
                "--cpus",
                "0.5",
                "-v",
                f"{cls.directory}:/checks:ro",
                "--entrypoint",
                "/bin/prometheus",
                IMAGE,
                "--config.file=/checks/prometheus.yml",
                "--storage.tsdb.path=/tmp/prometheus",
                f"--web.listen-address=127.0.0.1:{cls.port}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            cls.wait_for(lambda: cls.query('up{job="oracle-github-actions"}') == ["1"])
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        subprocess.run(
            ["docker", "rm", "-f", cls.container],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        cls.process.wait(timeout=10)
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.temp.cleanup()

    @classmethod
    def query(cls, expr):
        url = f"http://127.0.0.1:{cls.port}/api/v1/query?" + urllib.parse.urlencode(
            {"query": expr}
        )
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                result = json.load(response)
            return [item["value"][1] for item in result["data"]["result"]]
        except (OSError, KeyError, ValueError):
            return []

    @classmethod
    def wait_for(cls, condition):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.2)
        raise AssertionError("Prometheus did not reach the expected scrape state")

    def test_selected_series_and_unique_branches_and_runner_groups(self):
        Handler.payload = fixture()
        self.wait_for(
            lambda: (
                len(self.query('workflow_status_count{job="oracle-github-actions"}'))
                == 2
            )
        )
        for metric, expected in {
            "workflow_status_count": 2,
            "workflow_job_status_count": 2,
            "workflow_job_duration_seconds_total": 1,
            "workflow_execution_time_seconds_bucket": 6,
            "workflow_job_duration_seconds_bucket": 6,
            "go_goroutines": 0,
            "process_cpu_seconds_total": 0,
            "promhttp_metric_handler_requests_in_flight": 0,
            "workflow_execution_time_seconds_sum": 0,
            "unrelated_metric": 0,
        }.items():
            with self.subTest(metric=metric):
                self.assertEqual(
                    expected,
                    len(self.query(f'{metric}{{job="oracle-github-actions"}}')),
                )
        self.assertEqual(
            [], self.query('workflow_status_count{job="oracle-github-actions",org!=""}')
        )
        self.assertEqual(
            [], self.query('workflow_status_count{job="oracle-github-actions",status="queued"}')
        )
        self.assertEqual(
            [], self.query('workflow_job_status_count{job="oracle-github-actions",status="in_progress"}')
        )
        self.assertEqual(
            [],
            self.query(
                'workflow_execution_time_seconds_bucket{job="oracle-github-actions",branch="feature-one"}'
            ),
        )
        self.assertEqual(
            [],
            self.query(
                'workflow_job_duration_seconds_bucket{job="oracle-github-actions",state="in_progress"}'
            ),
        )

    def test_sample_limit_rejects_the_scrape(self):
        Handler.payload = "".join(
            sample(
                "workflow_status_count", org=ORG, repo="example", status="completed", branch=f"feature-{i}"
            )
            for i in range(self.limit + 1)
        ).encode()
        self.wait_for(lambda: self.query('up{job="oracle-github-actions"}') == ["0"])
        self.assertEqual(
            [], self.query('workflow_status_count{job="oracle-github-actions"}')
        )
        Handler.payload = fixture()
        self.wait_for(lambda: self.query('up{job="oracle-github-actions"}') == ["1"])

    def test_observed_incident_peak_fits_the_new_sample_limit(self):
        series_count = 9242
        completed = (
            sample(
                "workflow_status_count", org=ORG, repo="example", status="completed", branch=f"incident-{i}"
            )
            for i in range(series_count)
        )
        intermediate = (
            sample(
                "workflow_status_count", org=ORG, repo="example", status="queued", branch=f"incident-{i}"
            )
            for i in range(3320)
        )
        Handler.payload = ("".join(completed) + "".join(intermediate)).encode()
        self.wait_for(
            lambda: self.query(
                'workflow_status_count{job="oracle-github-actions",branch="incident-9241"}'
            ) == ["1"]
        )
        self.assertEqual(
            ["1"], self.query('up{job="oracle-github-actions"}')
        )
        self.assertEqual(
            [str(series_count)],
            self.query('count(workflow_status_count{job="oracle-github-actions"})'),
        )

    def test_alert_rule(self):
        marker = "\nspec:\n"
        _, found, spec = RULE.read_text().partition(marker)
        if not found or not spec.lstrip().startswith("groups:"):
            raise ValueError("Cannot find PrometheusRule groups")
        import textwrap

        (self.directory / "prediction-alerts.rules.yaml").write_text(
            textwrap.dedent(spec)
        )
        (self.directory / ALERT_TEST.name).write_text(ALERT_TEST.read_text())
        command = [
            "docker",
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--entrypoint",
            "/bin/promtool",
            "-v",
            f"{self.directory}:/checks:ro",
            IMAGE,
        ]
        subprocess.run(
            [*command, "check", "rules", "/checks/prediction-alerts.rules.yaml"],
            check=True,
        )
        subprocess.run(
            [*command, "test", "rules", f"/checks/{ALERT_TEST.name}"], check=True
        )


if __name__ == "__main__":
    unittest.main()
