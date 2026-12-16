#!/usr/bin/env python3
"""Exercise both checked-in Alloy metric relabel rules with Prometheus."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import textwrap
import threading
import time
import urllib.parse
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "quay.io/prometheus/prometheus:v3.15.1"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        samples = [
            'loki_process_dropped_lines_total{component_id="loki.process.application_logs",reason="rate_limited"} 3',
            'otelcol_exporter_send_failed_spans_total{component_id="otelcol.exporter.otlphttp.tempo"} 4',
            'otelcol_exporter_enqueue_failed_spans_total{component_id="otelcol.exporter.otlphttp.tempo"} 5',
            'otelcol_exporter_sent_spans_total{component_id="otelcol.exporter.otlphttp.tempo"} 6',
            'otelcol_exporter_queue_size{component_id="otelcol.exporter.otlphttp.tempo"} 7',
            'otelcol_exporter_queue_capacity{component_id="otelcol.exporter.otlphttp.tempo"} 32',
            'otelcol_receiver_failed_spans_total{component_id="otelcol.receiver.otlp.traces"} 6',
            'otelcol_receiver_refused_spans_total{component_id="otelcol.receiver.otlp.traces"} 7',
            'otelcol_receiver_failed_spans_total{component_id="another.receiver"} 8',
            'otelcol_receiver_refused_spans_total{component_id="another.receiver"} 9',
            'otelcol_receiver_accepted_spans_total{component_id="otelcol.receiver.otlp.traces"} 10',
            'otelcol_processor_memory_limiter_accepted_spans_total{component_id="otelcol.processor.memory_limiter.traces"} 11',
            'otelcol_processor_memory_limiter_refused_spans_total{component_id="otelcol.processor.memory_limiter.traces"} 12',
            'unrelated_metric{component_id="otelcol.receiver.otlp.traces"} 13',
            'loki_process_custom_frontend_request_duration_seconds_bucket{component_id="loki.process.application_logs",app="frontend",namespace="disease-prediction",route="/api/me",le="0.1"} 2',
            'loki_process_custom_frontend_request_duration_seconds_sum{component_id="loki.process.application_logs",app="frontend",namespace="disease-prediction",route="/api/me"} 0.12',
            'loki_process_custom_frontend_request_duration_seconds_count{component_id="loki.process.application_logs",app="frontend",namespace="disease-prediction",route="/api/me"} 2',
            'loki_process_custom_frontend_unclassified_log_records_total{component_id="loki.process.application_logs",app="frontend",container="frontend",namespace="disease-prediction",reason="log"} 3',
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.end_headers()
        self.wfile.write(("\n".join(samples) + "\n").encode())

    def log_message(self, *_):
        pass


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def relabel_config(cluster):
    name = "prometheus.yml" if cluster == "oracle" else "values.yaml"
    source = (ROOT / f"clusters/{cluster}/observability/{name}").read_text()
    marker = f"- job_name: {cluster}-alloy\n"
    if source.count(marker) != 1:
        raise RuntimeError(f"{cluster}: Alloy scrape job is not unique")
    after = source.split(marker, 1)[1]
    match = re.search(
        r"(?m)^([ ]*)metric_relabel_configs:\n"
        r"\s*- action: keep\n\s*source_labels:\n"
        r"\s*- __name__\n\s*- component_id\n\s*regex: '[^']+'", after
    )
    if not match:
        raise RuntimeError(f"{cluster}: Alloy metric relabel rules changed; review this test")
    return textwrap.indent(textwrap.dedent(match.group()), "    ")


def query(port, expression):
    params = urllib.parse.urlencode({"query": expression})
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/query?{params}", timeout=2) as r:
        result = json.load(r)
    if result["status"] != "success":
        raise RuntimeError("Prometheus query failed")
    return result["data"]["result"]


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    prom_port = unused_port()
    name = f"alloy-scrape-test-{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory(prefix="alloy-scrape-") as temp:
        path = Path(temp)
        jobs = []
        for cluster in ("oracle", "proxmox"):
            jobs.append(
                f'  - job_name: {cluster}-alloy\n'
                f'    scrape_interval: 1s\n'
                f'    static_configs:\n'
                f'      - targets: ["127.0.0.1:{server.server_port}"]\n'
                f'        labels:\n'
                f'          cluster: {cluster}\n' + relabel_config(cluster) + "\n"
            )
        (path / "prometheus.yml").write_text(
            "global:\n  scrape_interval: 1s\n  scrape_timeout: 1s\nscrape_configs:\n" + "".join(jobs)
        )
        path.chmod(0o755)
        try:
            subprocess.run([
                "docker", "run", "--rm", "-d", "--name", name, "--network", "host",
                "--memory=256m", "--cpus=0.5", "--entrypoint", "/bin/prometheus",
                "-v", f"{path}:/checks:ro", IMAGE,
                "--config.file=/checks/prometheus.yml", "--storage.tsdb.path=/tmp/prometheus",
                f"--web.listen-address=127.0.0.1:{prom_port}",
            ], check=True, stdout=subprocess.DEVNULL)
            for _ in range(40):
                try:
                    if len(query(prom_port, 'up{job=~"oracle-alloy|proxmox-alloy"} == 1')) == 2:
                        break
                except OSError:
                    pass
                time.sleep(0.5)
            else:
                raise RuntimeError("Prometheus did not scrape both fixture jobs")
            expected = {
                "loki_process_dropped_lines_total": 3,
                "otelcol_exporter_send_failed_spans_total": 4,
                "otelcol_exporter_enqueue_failed_spans_total": 5,
                "otelcol_exporter_sent_spans_total": 6,
                "otelcol_exporter_queue_size": 7,
                "otelcol_exporter_queue_capacity": 32,
                "otelcol_receiver_failed_spans_total": 6,
                "otelcol_receiver_refused_spans_total": 7,
                "otelcol_receiver_accepted_spans_total": 10,
                "otelcol_processor_memory_limiter_accepted_spans_total": 11,
                "otelcol_processor_memory_limiter_refused_spans_total": 12,
            }
            for metric, value in expected.items():
                result = query(prom_port, metric)
                if len(result) != 2 or {int(float(r["value"][1])) for r in result} != {value}:
                    raise RuntimeError(f"Unexpected retained series for {metric}")
                if {r["metric"]["cluster"] for r in result} != {"oracle", "proxmox"}:
                    raise RuntimeError(f"Missing cluster label for {metric}")
            frontend_buckets = query(
                prom_port, "loki_process_custom_frontend_request_duration_seconds_bucket"
            )
            if len(frontend_buckets) != 1:
                raise RuntimeError("Frontend histogram was not kept only by the Oracle allowlist")
            frontend_labels = frontend_buckets[0]["metric"]
            if frontend_labels.get("cluster") != "oracle":
                raise RuntimeError("Frontend histogram lost its Oracle scrape identity")
            if {key: frontend_labels[key] for key in ("app", "namespace", "route", "le")} != {
                "app": "frontend", "namespace": "disease-prediction",
                "route": "/api/me", "le": "0.1",
            }:
                raise RuntimeError("Frontend histogram lost a bounded app/route dimension")
            if any(key in frontend_labels for key in ("trace_id", "span_id", "user_id", "actor_id")):
                raise RuntimeError("Frontend histogram unexpectedly contains an identifier label")
            fallback = query(
                prom_port,
                "loki_process_custom_frontend_unclassified_log_records_total",
            )
            if len(fallback) != 1:
                raise RuntimeError("Frontend fallback counter was not kept only by Oracle")
            fallback_labels = fallback[0]["metric"]
            if fallback_labels.get("cluster") != "oracle":
                raise RuntimeError("Frontend fallback counter lost its Oracle scrape identity")
            if {key: fallback_labels[key] for key in (
                "app", "container", "namespace", "reason"
            )} != {
                "app": "frontend", "container": "frontend",
                "namespace": "disease-prediction", "reason": "log",
            }:
                raise RuntimeError("Frontend fallback counter lost its bounded source labels")
            if set(fallback_labels) - {
                "__name__", "cluster", "job", "instance", "component_id", "component_path",
                "app", "container", "namespace", "reason",
            }:
                raise RuntimeError("Frontend fallback counter has an unexpected label")
            for metric in ("unrelated_metric",):
                if query(prom_port, metric):
                    raise RuntimeError(f"Unexpected metric retained: {metric}")
            print("Both Alloy scrape rules retain only the expected synthetic series")
        finally:
            subprocess.run(["docker", "rm", "-f", name], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            server.shutdown()


if __name__ == "__main__":
    main()
