#!/usr/bin/env python3
"""Test the rendered log pipeline with synthetic records and the pinned Alloy image.

Run from the repository root with Helm, Python 3 and Docker. No cluster or
Loki instance is used. A local echo receiver handles only synthetic data.
"""

import json
import pathlib
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
CANARIES = (
    "192.0.2.10", "2001:db8::1", "private-path-canary", "query-canary",
    "bearer-canary", "patient-canary", "fever-canary", "ache-canary", "method-canary",
    "alice-canary@example.invalid", "550e8400-e29b-41d4-a716-446655440000",
)
TRACE_ID = "0123456789abcdef0123456789abcdef"
SPAN_ID = "0123456789abcdef"
DEV_PREFIX = '192.0.2.10 - - [14/Dec/2026:12:34:56 +0000] '
PROBE = '"GET /index.html HTTP/1.1" 200 123 "kube-probe/1.33"'


def command(*args, check=True, input=None):
    return subprocess.run(args, text=True, input=input, capture_output=True, check=check)


def rendered_config(cluster):
    values_path = ROOT / f"clusters/{cluster}/observability/alloy-values.yaml"
    values = values_path.read_text()
    digest = re.search(r"^  digest: (sha256:[0-9a-f]{64})$", values, re.MULTILINE)
    if not digest:
        raise RuntimeError(f"{cluster}: pinned Alloy digest missing")
    manifest = command("helm", "template", f"{cluster}-alloy", "grafana/alloy", "--version",
                       "1.16.0", "-n", "monitoring", "-f", str(values_path), "-s",
                       "templates/configmap.yaml").stdout
    # Helm emits this ConfigMap field as a YAML literal scalar. Extract its
    # exact rendered bytes without requiring Kubernetes API discovery.
    marker = "\ndata:\n  config.alloy: |-\n"
    if manifest.count(marker) != 1:
        raise RuntimeError(f"{cluster}: rendered ConfigMap format changed; review this test")
    lines = []
    for line in manifest.split(marker, 1)[1].splitlines(keepends=True):
        if line.startswith("    "):
            lines.append(line[4:])
        elif not line.strip():
            lines.append("\n")
        else:
            break
    config = "".join(lines).rstrip("\n")  # YAML |- strips trailing line breaks.
    if not config:
        raise RuntimeError(f"{cluster}: rendered ConfigMap is empty")
    return config, "grafana/alloy@" + digest.group(1)


def test_recreate_strategy(cluster):
    values_path = ROOT / f"clusters/{cluster}/observability/alloy-values.yaml"
    manifest = command(
        "helm", "template", f"{cluster}-alloy", "grafana/alloy", "--version",
        "1.16.0", "-n", "monitoring", "-f", str(values_path), "-s",
        "templates/controllers/deployment.yaml").stdout
    strategy = re.search(r"(?ms)^  strategy:\n(?P<body>(?:    .*\n)+)", manifest)
    if not strategy:
        raise RuntimeError(f"{cluster}: rendered Deployment strategy missing")
    if not re.search(r"(?m)^    type: Recreate$", strategy.group("body")):
        raise RuntimeError(f"{cluster}: Alloy must use a Recreate Deployment")
    if re.search(r"(?m)^    rollingUpdate:", strategy.group("body")):
        raise RuntimeError(
            f"{cluster}: Recreate must not render a rollingUpdate field")
    metadata = re.search(
        r"(?ms)^  annotations:\n(?P<body>(?:    .*\n)+)", manifest
    )
    if not metadata or not re.search(
        r"(?m)^    argocd\.argoproj\.io/sync-options: Replace=true$",
        metadata.group("body"),
    ):
        raise RuntimeError(
            f"{cluster}: Alloy Deployment metadata must use Argo Replace to clear "
            "old strategy fields"
        )
    if not re.search(
        rf"(?m)^\s+claimName: {cluster}-alloy-positions$", manifest
    ):
        raise RuntimeError(f"{cluster}: Alloy Deployment must use its positions PVC")
    if not re.search(
        r"(?m)^\s+- mountPath: /tmp/alloy\n\s+name: storage$", manifest
    ):
        raise RuntimeError(
            f"{cluster}: Alloy positions PVC must mount at /tmp/alloy"
        )


def test_cases(cluster):
    # Each file feeds one independently instantiated copy of the exact pipeline,
    # avoiding interactions with the production per-app rate limit.
    if cluster == "oracle":
        return {
            "probe_dev": ("frontend", DEV_PREFIX + PROBE, (), "frontend_successful_probe"),
            "probe_prod": ("frontend", DEV_PREFIX +
                '"GET / HTTP/1.1" 200 123 "-" "kube-probe/1.33" "-"',
                (), "frontend_successful_probe"),
            "probe_source": ("frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /index.html HTTP/1.1" 200 123 "kube-probe/1.33"',
                (), "frontend_successful_probe"),
            "probe_failure": ("frontend", DEV_PREFIX +
                '"GET /index.html HTTP/1.1" 503 123 "kube-probe/1.33"',
                ("GET", "503"), None),
            "probe_with_query": ("frontend", DEV_PREFIX +
                '"GET /index.html?query-canary HTTP/1.1" 200 123 "kube-probe/1.33"',
                ("GET", "200"), None),
            "frontend_access": ("frontend", '192.0.2.10 - patient-canary '
                '[14/Dec/2026:12:34:56 +0000] '
                '"POST /private-path-canary?query-canary HTTP/1.1" 500 123 '
                '"alice-canary@example.invalid" "bearer-canary" "fever-canary"',
                ("POST", "500"), None),
            "frontend_source_access": ("frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"OTHER /api/[redacted] HTTP/1.1" 502 0 "-" upstream_status=502',
                ("OTHER", "status=502"), None),
            "frontend_malformed": ("frontend", '192.0.2.10 - patient-canary '
                '[14/Dec/2026:12:34:56 +0000] '
                '"GET /private-path-canary?query-canary HTTP/1.1" invalid-status',
                ("[unrecognized frontend access record]",), None),
            "frontend_other": ("frontend", DEV_PREFIX +
                '"OTHER /private-path-canary?query-canary HTTP/1.1" 500 123 "browser"',
                ("OTHER", "status=500"), None),
            "frontend_lowercase": ("frontend", DEV_PREFIX +
                '"get /private-path-canary?query-canary HTTP/1.1" 200 123 "browser"',
                ("[unrecognized frontend access record]",), None),
            "frontend_custom_uppercase": ("frontend", DEV_PREFIX +
                '"PROPFIND /private-path-canary?query-canary HTTP/1.1" 200 123 "browser"',
                ("[unrecognized frontend access record]",), None),
            "frontend_custom_method": ("frontend", DEV_PREFIX +
                '"method-canary /private-path-canary?query-canary HTTP/1.1" 200 123 "browser"',
                ("[unrecognized frontend access record]",), None),
            "frontend_no_protocol": ("frontend", DEV_PREFIX +
                '"POST /private-path-canary?query-canary" 400 123 "browser"',
                ("[unrecognized frontend access record]",), None),
            "frontend_unquoted": ("frontend", DEV_PREFIX +
                'method-canary /private-path-canary?query-canary 400 123',
                ("[unrecognized frontend access record]",), None),
            "unmatched_format": ("backend", 'WARN unmatched log text="fever-canary" '
                'trace_id=' + TRACE_ID, ("WARN", TRACE_ID), None),
            "frontend_error": ("frontend", '2026/12/14 [error] open() "/private-path-canary" '
                'failed, client: 192.0.2.10, request: "GET /private-path-canary?query-canary '
                'HTTP/1.1", upstream: "http://example.invalid/private-path-canary"',
                ("nginx [error] [details redacted]",), None),
            "frontend_error_custom_method": ("frontend", '2026/12/14 [error] upstream '
                'failed, client: 192.0.2.10, server: _, request: "CUSTOM-METHOD '
                '/private-path-canary?query-canary HTTP/1.1", upstream: '
                '"http://example.invalid/private-path-canary"',
                ("nginx [error] [details redacted]",), None),
            "frontend_error_custom_underscore": ("frontend", '2026/12/14 [error] '
                'upstream failed, client: 192.0.2.10, request: "CUSTOM_METHOD '
                '/private-path-canary?query-canary HTTP/1.1", upstream: "http://example.invalid"',
                ("nginx [error] [details redacted]",), None),
            "frontend_error_malformed_request": ("frontend", '2026/12/14 [error] '
                'client: 192.0.2.10, request: "method-canary /private-path-canary?query-canary '
                'broken "quote" and fever-canary',
                ("nginx [error] [details redacted]",), None),
            "frontend_error_unquoted_request": ("frontend", '2026/12/14 [error] '
                'client: 192.0.2.10, request: method-canary /private-path-canary?query-canary',
                ("nginx [error] [details redacted]",), None),
            "frontend_error_directory": ("frontend", '2026/12/14 17:30:45 [error] '
                '8#8: *123 directory index of "/usr/share/nginx/html/private-path-canary/" '
                'is forbidden, client: 192.0.2.10, server: _, request: "GET '
                '/private-path-canary/?query-canary HTTP/1.1", host: "example.invalid"',
                ("nginx [error] [details redacted]",), None),
            "frontend_missing_prefix": ("frontend", 'get /private-path-canary?query-canary '
                'HTTP/1.1 user=patient-canary',
                ("[unrecognized frontend log record]",), None),
            "frontend_broken_timestamp": ("frontend", '192.0.2.10 - patient-canary '
                '[unclosed-date "CUSTOM-METHOD /private-path-canary?query-canary HTTP/1.1" 500',
                ("[unrecognized frontend log record]",), None),
            "frontend_body": ("frontend", 'invalid record body={"symptoms":["fever-canary"], '
                '"email":"alice-canary@example.invalid"} bearer-canary',
                ("[unrecognized frontend log record]",), None),
            "frontend_credential": ("frontend", 'malformed Authorization: Bearer bearer-canary '
                'url=/private-path-canary?query-canary',
                ("[unrecognized frontend log record]",), None),
            "probe_other_app": ("backend", DEV_PREFIX + PROBE, ("GET", "200"), None),
            "backend_audit": ("backend", 'WARN access audit failure trace_id=' + TRACE_ID +
                ' span_id=' + SPAN_ID + ' {"text":"fever-canary with spaces", '
                '"symptoms":["ache-canary","fever-canary"], '
                '"email":"alice-canary@example.invalid", '
                '"authorization":"Bearer bearer-canary", '
                '"patient_id":"550e8400-e29b-41d4-a716-446655440000"}',
                (TRACE_ID, SPAN_ID, "access audit failure"), None),
            "backend_exception": ("backend", 'ERROR prediction failed url='
                'https://example.invalid/private-path-canary?query-canary '
                'client=192.0.2.10 ipv6=2001:db8::1 Bearer bearer-canary '
                'symptoms=fever-canary email=alice-canary@example.invalid',
                ("ERROR", "prediction failed"), None),
        }
    return {
        "ai_access": ("ai", 'INFO:  192.0.2.10:12345 - "POST '
            '/private-path-canary?query-canary HTTP/1.1" 500 Internal Server Error',
            ("POST", "500"), None),
        "ai_failed_probe": ("ai", 'INFO:  192.0.2.10:12345 - "GET /health?query-canary '
            'HTTP/1.1" 503 Service Unavailable', ("GET", "503"), None),
        "ai_completion": ("ai", 'INFO request completed method=POST status=200 trace_id='
            + TRACE_ID + ' span_id=' + SPAN_ID + ' patient_id=patient-canary '
            'text="fever-canary with spaces"', ("POST", "200", TRACE_ID, SPAN_ID), None),
        "ai_completion_error": ("ai", 'INFO request completed method=POST status=500 trace_id='
            + TRACE_ID + ' span_id=' + SPAN_ID, ("POST", "500", TRACE_ID, SPAN_ID), None),
        "ai_exception": ("ai", 'ERROR failure url=https://example.invalid/'
            'private-path-canary?query-canary client=192.0.2.10 ipv6=2001:db8::1 '
            'Bearer bearer-canary email=alice-canary@example.invalid '
            '{"symptoms":["fever-canary","ache-canary"]}', ("ERROR", "failure"), None),
    }


def extra_cases(cluster):
    app = "backend" if cluster == "oracle" else "ai"
    return {
        "size_boundary": (app, "x" * 8192, ("x" * 32,), None),
        "size_exceeded": (app, "x" * 8193, (), "line_too_large"),
        # Redacting many short email addresses increases a line beyond 8 KiB.
        "size_expanded": (app, "a@b.co " * 1000, (), "line_too_large_after_redaction"),
    }


def echo_entries(log):
    entries = {}
    for line in log.splitlines():
        if 'msg="received log entry"' not in line:
            continue
        parts = dict(part.split("=", 1) for part in shlex.split(line) if "=" in part)
        component = parts.get("component_id", "")
        if component.startswith("loki.echo."):
            entries.setdefault(component.removeprefix("loki.echo."), []).append(parts.get("entry", ""))
    return entries


def dashboard_5xx_patterns():
    dashboard = json.loads((ROOT / "clusters/oracle/observability/dashboards/app-logs-triage.json").read_text())
    panels = {panel["id"]: panel for panel in dashboard["panels"]}
    patterns = []
    for panel_id in (2, 5):
        expr = panels[panel_id]["targets"][0]["expr"]
        match = re.search(r'\|~ "([^"\n]+)"', expr)
        if not match:
            raise RuntimeError(f"Dashboard panel {panel_id} lost its 5xx line filter")
        patterns.append(re.compile(match.group(1)))
    return patterns


def main():
    dashboard_patterns = dashboard_5xx_patterns()
    error_cases = {"probe_failure", "frontend_access", "frontend_source_access", "frontend_other", "ai_access", "ai_failed_probe", "ai_completion_error"}
    success_cases = {"probe_with_query", "ai_completion"}
    fail_closed_cases = {"frontend_malformed", "frontend_lowercase", "frontend_custom_uppercase",
                         "frontend_custom_method", "frontend_no_protocol", "frontend_unquoted"}
    error_methods = {"frontend_error_custom_method": "CUSTOM-METHOD",
                     "frontend_error_custom_underscore": "CUSTOM_METHOD"}
    frontend_errors = {"frontend_error", "frontend_error_custom_method", "frontend_error_custom_underscore",
                       "frontend_error_malformed_request", "frontend_error_unquoted_request", "frontend_error_directory"}
    frontend_unknown = {"frontend_missing_prefix", "frontend_broken_timestamp", "frontend_body", "frontend_credential"}
    for cluster in ("oracle", "proxmox"):
        test_recreate_strategy(cluster)
        config, image = rendered_config(cluster)
        marker = 'loki.process "application_logs" {'
        if config.count(marker) != 1:
            raise RuntimeError(f"{cluster}: cannot locate unique rendered processing pipeline")
        pipeline = marker + config.split(marker, 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        if pipeline.count("forward_to = ") != 1:
            raise RuntimeError(f"{cluster}: unexpected rendered processing destinations")
        cases = test_cases(cluster) | extra_cases(cluster)
        name = f"log-privacy-{cluster}-{uuid.uuid4().hex[:8]}"
        with tempfile.TemporaryDirectory(prefix="log-privacy-") as temp:
            directory = pathlib.Path(temp)
            directory.chmod(0o755)
            components = []
            for case, (app, line, _, _) in cases.items():
                fixture = directory / f"{case}.log"
                fixture.write_text(line + "\n")
                fixture.chmod(0o644)
                process = pipeline.replace(marker, f'loki.process "{case}" {{', 1)
                process = re.sub(r"forward_to = \[[^]]+\]",
                                 f"forward_to = [loki.echo.{case}.receiver]", process, count=1)
                components += [process, f'loki.echo "{case}" {{}}\n',
                    f'loki.source.file "{case}" {{\n'
                    f'  targets = [{{"__path__" = "/fixtures/{case}.log", '
                    f'"app" = "{app}", "container" = "{app}", '
                    f'"namespace" = "synthetic"}}]\n'
                    f'  forward_to = [loki.process.{case}.receiver]\n}}\n']
            test_config = directory / "config.alloy"
            test_config.write_text("\n".join(components))
            test_config.chmod(0o644)
            try:
                command("docker", "run", "--rm", "-d", "--name", name, "--memory=256m",
                        "--cpus=1", "--read-only", "--tmpfs", "/tmp", "-p",
                        "127.0.0.1::12345", "-v", f"{directory}:/fixtures:ro", image,
                        "run", "/fixtures/config.alloy", "--server.http.listen-addr=0.0.0.0:12345",
                        "--storage.path=/tmp/alloy")
                port = command("docker", "port", name, "12345").stdout.strip().rsplit(":", 1)[1]
                entries, metrics = {}, ""
                for _ in range(40):
                    time.sleep(0.5)
                    result = command("docker", "logs", name, check=False)
                    entries = echo_entries(result.stdout + result.stderr)
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2) as r:
                            metrics = r.read().decode()
                    except (OSError, urllib.error.URLError):
                        pass
                    if all((case in entries) if reason is None else
                           bool(re.search(rf'^loki_process_dropped_lines_total\{{[^\n]*'
                                          rf'component_id="loki.process.{case}"[^\n]*'
                                          rf'reason="{reason}"[^\n]*\}} 1$', metrics, re.MULTILINE))
                           for case, (_, _, _, reason) in cases.items()):
                        break
                errors = []
                for case, (_, _, expected, reason) in cases.items():
                    lines = entries.get(case, [])
                    if reason is not None:
                        found = re.search(rf'^loki_process_dropped_lines_total\{{[^\n]*'
                                          rf'component_id="loki.process.{case}"[^\n]*'
                                          rf'reason="{reason}"[^\n]*\}} 1$', metrics, re.MULTILINE)
                        if lines or not found:
                            errors.append(f"{case}: expected one {reason} drop and no output")
                        continue
                    if len(lines) != 1:
                        errors.append(f"{case}: expected one output, got {len(lines)}")
                        continue
                    line = lines[0]
                    if any(canary in line for canary in CANARIES):
                        errors.append(f"{case}: sensitive canary survived")
                    if case in fail_closed_cases and line != "[unrecognized frontend access record]":
                        errors.append(f"{case}: unrecognized access line did not fail closed")
                    if case in frontend_errors and line != "nginx [error] [details redacted]":
                        errors.append(f"{case}: frontend error details did not fail closed")
                    if case in frontend_unknown and line != "[unrecognized frontend log record]":
                        errors.append(f"{case}: unknown frontend line did not fail closed")
                    if case in error_methods and error_methods[case] in line:
                        errors.append(f"{case}: error request method survived")
                    if any(value not in line for value in expected):
                        errors.append(f"{case}: useful fields did not survive")
                    if case in error_cases and not all(pattern.search(line) for pattern in dashboard_patterns):
                        errors.append(f"{case}: dashboard 5xx filters missed the sanitized record")
                    if case in success_cases and any(pattern.search(line) for pattern in dashboard_patterns):
                        errors.append(f"{case}: dashboard 5xx filters matched a success")
                if errors:
                    raise RuntimeError(f"{cluster}: " + "; ".join(errors))
                print(f"{cluster}: {len(cases)} rendered-pipeline privacy and drop cases passed")
            finally:
                command("docker", "stop", "-t", "5", name, check=False)


if __name__ == "__main__":
    main()
