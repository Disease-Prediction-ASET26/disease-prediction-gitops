#!/usr/bin/env python3
"""Test the rendered log pipeline with synthetic records and the pinned Alloy image.

Run from the repository root with Helm, Python 3 and Docker. No cluster or
Loki instance is used. A local echo receiver handles only synthetic data.
"""

import http.client
import json
import math
import pathlib
import re
import shlex
import socket
import subprocess
import threading
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[2]
FAILED_TRACE_ID = "fedcba9876543210fedcba9876543210"
ALL_ZERO_TRACE_ID = "00000000000000000000000000000000"
UPPERCASE_FAILED_TRACE_ID = "FEDCBA9876543210FEDCBA9876543210"
CANARIES = (
    "192.0.2.10", "2001:db8::1", "private-path-canary", "query-canary",
    "bearer-canary", "patient-canary", "fever-canary", "ache-canary", "method-canary",
    "alice-canary@example.invalid", "550e8400-e29b-41d4-a716-446655440000",
    "name-value-canary", "username-value-canary", "patient-name-canary",
    "first-name-canary", "last-name-canary", "full-name-canary",
    "given-name-canary", "family-name-canary", "phone-value-canary",
    "phone-number-canary", "address-value-canary", "street-address-canary",
    "dob-value-canary", "date-of-birth-canary", "birthdate-canary",
    "raw-json-subject-canary", "raw-logfmt-subject-canary",
    "invalid-trace-canary",
    "diagnosis-canary", "condition-canary", "medical-history-canary",
    "medication-canary", "allergy-canary", "clinical-note-canary",
    "raw-user-id-canary", "patient-id-canary", "enduser-id-canary",
    ALL_ZERO_TRACE_ID, UPPERCASE_FAILED_TRACE_ID,
    "private-canary-detail", "client-event-body-canary", "UnapprovedError",
    "react_uncaught_custom", "PRIVATE",
    "nested-diagnosis-canary", "nested-history-canary", "symptom-array-canary",
    "multiword-symptom-canary", "multiword-name-first-canary",
    "multiword-name-last-canary", "multiword-clinical-tail-canary",
    "Alice Example", "severe chest pain",
    "/app/private/Alice", "/home/Alice-Example",
    "bracket-symptom-canary", "comma-separated-symptom-canary",
    "structured-array-object-canary", "must-be-truncated-canary",
)
TRACE_ID = "0123456789abcdef0123456789abcdef"
SPAN_ID = "0123456789abcdef"
DEV_PREFIX = '192.0.2.10 - - [14/Dec/2026:12:34:56 +0000] '
PROBE = '"GET /index.html HTTP/1.1" 200 123 "kube-probe/1.33"'
SPRING_BOOT_PREFIX = (
    "2026-12-15T12:34:56.789+02:00 {level} 123 --- "
    "[disease-prediction-be] [http-nio-8080-exec-1] "
    f"[trace_id={TRACE_ID} span_id={SPAN_ID} "
    "actor_id=usr_0123456789abcdef0123456789abcdef] "
    "c.d.o.request_completion : "
)
SPRING_BOOT_PREFIX_NO_ACTOR = (
    "2026-12-15T12:34:56.789+02:00 {level} 123 --- "
    "[disease-prediction-be] [http-nio-8080-exec-1] "
    f"[trace_id={TRACE_ID} span_id={SPAN_ID}] "
    "c.d.o.request_completion : "
)
SPRING_BOOT_FAILURE_PREFIX = SPRING_BOOT_PREFIX.replace(
    "c.d.o.request_completion", "c.d.o.request_failure"
)
SPRING_BOOT_STARTUP_PREFIX = SPRING_BOOT_PREFIX.replace(
    "c.d.o.request_completion", "o.s.b.SpringApplication"
)
SPRING_BOOT_LOGGERS = (
    "c.d.o.request_completion",
    "c.d.o.request_failure",
    "c.d.o.client_error",
    "o.s.b.SpringApplication",
    "c.d.s.a.AccountAdminService",
    "c.d.s.i.AdminNotificationListener",
    "c.d.s.i.InvitationEmailListener",
    "c.d.s.i.InvitationService",
    "c.d.s.i.BootstrapAdminInitializer",
    "c.d.s.a.AccessAuditAspect",
)


def spring_boot_prefix(logger, level="INFO"):
    return SPRING_BOOT_PREFIX_NO_ACTOR.replace(
        "c.d.o.request_completion", logger
    ).format(level=level)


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
    # GitHub-hosted runners share Docker Hub's anonymous pull quota. Use the
    # Google-hosted Docker Hub cache for this public image while retaining the
    # exact digest configured for the cluster.
    return config, "mirror.gcr.io/grafana/alloy@" + digest.group(1)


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


def test_loki_level_discovery():
    values = ROOT / "clusters/proxmox/observability/loki-values.yaml"
    manifest = command(
        "helm", "template", "proxmox-loki", "loki", "--repo",
        "https://grafana-community.github.io/helm-charts", "--version", "21.6.6",
        "-n", "monitoring", "-f", str(values),
    ).stdout
    for setting in ("allow_structured_metadata", "discover_log_levels"):
        if not re.search(rf"(?m)^\s+{setting}: true$", manifest):
            raise RuntimeError(f"Loki rendered config must enable {setting}")
    if not re.search(r"(?m)^\s+schema: v13$", manifest) or not re.search(
        r"(?m)^\s+store: tsdb$", manifest
    ):
        raise RuntimeError("Loki level metadata requires its active TSDB v13 schema")


def test_failed_trace_derived_field():
    values = (ROOT / "clusters/oracle/observability/values.yaml").read_text()
    match = re.search(
        r"(?ms)^              - name: Failed request trace\n(?P<body>(?:                .*\n)+)",
        values,
    )
    if not match:
        raise RuntimeError("Grafana Loki datasource must provision a failed-trace link")
    body = match.group("body")
    required = (
        "matcherType: label",
        "matcherRegex: '^failed_trace_id$'",
        "datasourceUid: tempo",
        "url: '$${__value.raw}'",
        "urlDisplayLabel: 'View failed request trace'",
    )
    if any(value not in body for value in required):
        raise RuntimeError(
            "failed-trace link must resolve the structured metadata value to Tempo"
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
            # Match the current production Nginx access format, including its
            # optional trace fields and upstream suffix. The probe must be
            # dropped before sanitization or histogram collection.
            "probe_current_nginx_format": (
                "frontend", '- - - [16/Dec/2026:12:34:56 +0000] '
                '"GET / HTTP/1.1" 200 485 request_time_s=0.000 '
                f'trace_id={TRACE_ID} trace_sampled=true '
                '"kube-probe/1.33" upstream_status=200 '
                'upstream_time_s=0.000', (), "frontend_successful_probe"),
            "probe_nginx_unsampled_trace_format": (
                "frontend", '- - - [16/Dec/2026:12:34:56 +0000] '
                '"GET /index.html HTTP/1.1" 200 485 request_time_s=0.000 '
                'trace_id=- trace_sampled=false "kube-probe/1.33"',
                (), "frontend_successful_probe"),
            "probe_failure": ("frontend", DEV_PREFIX +
                '"GET /index.html HTTP/1.1" 503 123 "kube-probe/1.33"',
                ("GET", "503"), None),
            "probe_with_query": ("frontend", DEV_PREFIX +
                '"GET /index.html?query-canary HTTP/1.1" 200 123 "kube-probe/1.33"',
                ("GET", "route=/unmatched", "status=200"), None),
            "frontend_access": ("frontend", '192.0.2.10 - patient-canary '
                '[14/Dec/2026:12:34:56 +0000] '
                '"POST /reports/:assessmentId HTTP/1.1" 500 123 '
                '"alice-canary@example.invalid" "bearer-canary" "fever-canary"',
                ("POST", "500"), None),
            "frontend_access_success": ("frontend", DEV_PREFIX +
                '"GET /reports HTTP/1.1" 200 123 "-" "browser" "-"',
                ("GET", "200"), None),
            "frontend_source_root_success": (
                "frontend", '- - - [16/Dec/2026:12:34:56 +0000] '
                '"GET / HTTP/1.1" 200 123 "-" "browser" "-"',
                ("GET", "route=/", "status=200"), None),
            # A browser request to the same route must remain visible and
            # contribute its validated duration to the bounded histogram.
            "frontend_browser_root_with_duration": (
                "frontend", '- - - [16/Dec/2026:12:34:56 +0000] '
                f'"GET / HTTP/1.1" 200 485 request_time_s=0.012 '
                f'trace_id={TRACE_ID} trace_sampled=true "Mozilla/5.0" '
                'upstream_status=200 upstream_time_s=0.009',
                ("GET", "route=/", "status=200", "request_time_s=0.012",
                 f"trace_id={TRACE_ID}", "trace_sampled=true",
                 "upstream_status=200", "upstream_time_s=0.009"), None),
            "frontend_source_client_error": (
                "frontend", '- - - [16/Dec/2026:12:34:56 +0000] '
                '"GET / HTTP/1.1" 404 123 "-" "browser" "-"',
                ("GET", "route=/", "status=404"), None),
            "frontend_source_client_errors_endpoint": (
                "frontend", '- - - [16/Dec/2026:12:34:56 +0000] '
                f'"POST /api/telemetry/client-errors HTTP/1.1" 204 0 '
                f'request_time_s=0.006 trace_id={TRACE_ID} trace_sampled=true "-" '
                'upstream_status=204 upstream_time_s=0.005',
                ("POST", "route=/api/telemetry/client-errors", "status=204",
                 "request_time_s=0.006", f"trace_id={TRACE_ID}",
                 "trace_sampled=true", "upstream_status=204", "upstream_time_s=0.005"),
                None),
            "frontend_report_route": ("frontend", DEV_PREFIX +
                '"GET /reports/:assessmentId HTTP/1.1" 200 123 "-" "browser" "-"',
                ("GET", "200"), None),
            "frontend_unrecognized_dynamic_route": (
                "frontend", DEV_PREFIX +
                '"CUSTOM-METHOD /reports/550e8400-e29b-41d4-a716-446655440000?query-canary '
                'HTTP/1.1" 200 123 "-" "browser" "-"',
                ("[unrecognized frontend access record]",), None),
            "frontend_source_access": ("frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"OTHER /reports/:assessmentId HTTP/1.1" 502 0 '
                'request_time_s=0.0123 "-" upstream_status=502 upstream_time_s=0.0095',
                ("OTHER", "status=502", "request_time_s=0.0123",
                 "upstream_status=502", "upstream_time_s=0.0095"), None),
            "frontend_source_access_invalid_timings": (
                "frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /reports/:assessmentId HTTP/1.1" 502 0 '
                'request_time_s=0.0123oops "-" upstream_status=502 upstream_time_s=bogus',
                ("GET", "status=502"), None),
            "frontend_source_trace_access": (
                "frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /api/me HTTP/1.1" 502 0 request_time_s=0.0123 '
                f'trace_id={TRACE_ID} trace_sampled=true "-" upstream_status=502 upstream_time_s=0.0095',
                ("GET", "route=/api/me", "status=502", "request_time_s=0.0123",
                 f"trace_id={TRACE_ID}", "trace_sampled=true", "upstream_status=502",
                 "upstream_time_s=0.0095"), None),
            "frontend_source_unmatched_route": (
                "frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /private/patient-canary?query-canary HTTP/1.1" 502 0 '
                f'request_time_s=0.0123 trace_id={TRACE_ID} trace_sampled=true '
                '"-" upstream_status=502 upstream_time_s=0.0095',
                ("GET", "route=/unmatched", "status=502", "request_time_s=0.0123",
                 f"trace_id={TRACE_ID}", "trace_sampled=true", "upstream_status=502",
                 "upstream_time_s=0.0095"), None),
            "frontend_source_unsampled_trace_access": (
                "frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /api/me HTTP/1.1" 502 0 request_time_s=0.0123 '
                f'trace_id={TRACE_ID} trace_sampled=false "-" upstream_status=502 upstream_time_s=0.0095',
                ("GET", "route=/api/me", "status=502", "request_time_s=0.0123",
                 f"trace_id={TRACE_ID}", "trace_sampled=false", "upstream_status=502",
                 "upstream_time_s=0.0095"), None),
            "frontend_source_invalid_trace_sampled": (
                "frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /api/me HTTP/1.1" 502 0 request_time_s=0.0123 '
                f'trace_id={TRACE_ID} trace_sampled=maybe "-" upstream_status=502 upstream_time_s=0.0095',
                ("GET", "route=/api/me", "status=502"), None),
            "frontend_source_invalid_trace": (
                "frontend", '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /api/me HTTP/1.1" 502 0 request_time_s=0.0123 '
                'trace_id=invalid-trace-canary "-" upstream_status=502 upstream_time_s=0.0095',
                ("GET", "route=/api/me", "status=502"), None),
            "frontend_malformed": ("frontend", '192.0.2.10 - patient-canary '
                '[14/Dec/2026:12:34:56 +0000] '
                '"GET /private-path-canary?query-canary HTTP/1.1" invalid-status',
                ("[unrecognized frontend access record]",), None),
            "frontend_other": ("frontend", DEV_PREFIX +
                '"OTHER /reports/:assessmentId HTTP/1.1" 500 123 "browser"',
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
            # Spring Boot 4.1.2 writes application[thread] after the PID and
            # separator, then the configured correlation field and logger.
            "spring_boot_warn": ("backend", SPRING_BOOT_PREFIX.format(level=" WARN") +
                'assessment failed text="fever-canary" email="alice-canary@example.invalid" '
                'user_id="550e8400-e29b-41d4-a716-446655440000"',
                ("WARN", TRACE_ID, SPAN_ID, "unclassified application event",
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_completion"), None),
            "spring_boot_error": ("backend", SPRING_BOOT_PREFIX.format(level="ERROR") +
                'prediction failed text="fever-canary" patient_id=patient-canary',
                ("ERROR", TRACE_ID, SPAN_ID, "unclassified application event",
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_completion"), None),
            "backend_spring_startup": (
                "backend", SPRING_BOOT_STARTUP_PREFIX.format(level=" INFO") +
                "Started DiseasePredictionBeApplication in 1.234 seconds",
                ("INFO", TRACE_ID, SPAN_ID, "unclassified application event",
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=o.s.b.SpringApplication"), None),
            "backend_request_completion_4xx": (
                "backend", SPRING_BOOT_PREFIX.format(level=" INFO") +
                "Request completed method=GET route=/api/assessments/{assessmentId} "
                "status=404 duration_ms=17",
                ("Request completed", "method=GET", "route=/api/assessments/{assessmentId}",
                 "status=404", "duration_ms=17", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_completion"), None),
            "backend_request_completion_redacted_mdc": (
                "backend",
                SPRING_BOOT_PREFIX.replace(
                    "actor_id=usr_0123456789abcdef0123456789abcdef]",
                    "actor_id=unknown]",
                ).format(level=" INFO") +
                "Request completed method=GET route=/api/me status=401 duration_ms=8",
                ("INFO: Request completed", "method=GET", "route=/api/me",
                 "status=401", "duration_ms=8", TRACE_ID, SPAN_ID,
                 "actor_id=[redacted]", "logger=c.d.o.request_completion"), None),
            "backend_request_completion_missing_source_level": (
                "backend", SPRING_BOOT_PREFIX.replace(
                    "c.d.o.request_completion", "c.d.o.unclassified"
                ).format(level="MISSING") +
                "Request completed method=GET route=/api/me status=401 duration_ms=8",
                ("INFO: Request completed", "method=GET", "route=/api/me",
                 "status=401", "duration_ms=8", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_request_completion_missing_source_level_5xx": (
                "backend", SPRING_BOOT_PREFIX.replace(
                    "c.d.o.request_completion", "c.d.o.unclassified"
                ).format(level="MISSING") +
                "Request completed method=POST route=/api/assessments/{assessmentId} "
                "status=503 duration_ms=81",
                ("ERROR: Request completed", "method=POST",
                 "route=/api/assessments/{assessmentId}", "status=503",
                 "duration_ms=81", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_request_completion_5xx": (
                "backend", SPRING_BOOT_PREFIX.format(level="ERROR") +
                "Request completed method=POST "
                "route=/api/assessments/{assessmentId}/report/send status=503 duration_ms=91 "
                "error_category=handled_server_error",
                ("Request completed", "method=POST",
                 "route=/api/assessments/{assessmentId}/report/send", "status=503",
                 "duration_ms=91", "error_category=handled_server_error", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_completion"), None),
            "backend_request_completion_exception": (
                "backend", SPRING_BOOT_PREFIX.format(level="ERROR") +
                "Request completed method=POST route=/api/assessments/{assessmentId} "
                "status=500 duration_ms=91 error_category=request_exception "
                "error_type=IllegalStateException "
                "error_location=com.diseaseprediction.service.AssessmentService:42 "
                'exception_message="private-canary-detail" '
                'stack_trace="at com.diseaseprediction.service.AssessmentService(Alice Example:42)"',
                ("Request completed", "method=POST", "route=/api/assessments/{assessmentId}",
                 "status=500", "duration_ms=91", "error_category=request_exception",
                 "error_type=IllegalStateException",
                 "error_location=com.diseaseprediction.service.AssessmentService:42",
                 TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_completion"), None),
            "backend_request_completion_invalid_exception_details": (
                "backend", SPRING_BOOT_PREFIX.format(level="ERROR") +
                "Request completed method=POST route=/api/assessments/{assessmentId} "
                'status=500 duration_ms=92 error_category=request_exception '
                'error_type="Alice Example" '
                "error_location=/app/private/Alice/AssessmentService.java:42",
                ("Request completed", "method=POST", "route=/api/assessments/{assessmentId}",
                 "status=500", "duration_ms=92", "error_category=request_exception",
                 TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_completion"), None),
            "backend_request_completion_unstructured_name_medical": (
                "backend", SPRING_BOOT_PREFIX.format(level=" INFO") +
                "Request completed method=POST route=/api/assessments/{assessmentId} "
                "status=400 duration_ms=31 patient Alice Example reported severe chest pain",
                ("Request completed", "method=POST", "route=/api/assessments/{assessmentId}",
                 "status=400", "duration_ms=31", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_request_completion_5xx_after_sensitive_tail": (
                "backend", SPRING_BOOT_PREFIX.format(level=" INFO") +
                "patient Alice Example reported severe chest pain "
                "Request completed method=POST "
                "route=/api/assessments/{assessmentId}/report/send "
                "status=503 duration_ms=81",
                ("ERROR: Request completed", "method=POST",
                 "route=/api/assessments/{assessmentId}/report/send",
                 "status=503", "duration_ms=81", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_unclassified_safe_context": (
                "backend", SPRING_BOOT_PREFIX.format(level=" WARN") +
                "patient Alice Example reported severe chest pain method=GET "
                "route=/api/assessments/{assessmentId} status=400 duration_ms=21",
                ("unclassified application event", "method=GET",
                 "route=/api/assessments/{assessmentId}", "status=400",
                 "duration_ms=21", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_request_completion_anonymous_actor_shape": (
                "backend", spring_boot_prefix("c.d.o.request_completion") +
                "Request completed method=GET route=/api/me status=401 duration_ms=8",
                ("INFO: Request completed", "method=GET", "route=/api/me",
                 "status=401", "duration_ms=8", TRACE_ID, SPAN_ID,
                 "logger=c.d.o.request_completion"), None),
            "backend_request_completion_authenticated_actor_shape": (
                "backend", spring_boot_prefix("c.d.o.request_completion") +
                "Request completed method=GET route=/api/me status=200 duration_ms=8 "
                "actor_id=usr_0123456789abcdef0123456789abcdef",
                ("INFO: Request completed", "method=GET", "route=/api/me",
                 "status=200", "duration_ms=8", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_completion"), None),
            "backend_operational_doctor_deactivated": (
                "backend", spring_boot_prefix("c.d.s.a.AccountAdminService") +
                "Doctor deactivated: 2 report(s) handed on, 1 back to DRAFT "
                'patient_name="Alice Example" symptoms="fever-canary"',
                ("INFO: Doctor deactivated", "reports_handed_on=2",
                 "reports_back_to_draft=1", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.a.AccountAdminService"), None),
            "backend_operational_doctor_deactivated_partial_count": (
                "backend", spring_boot_prefix("c.d.s.a.AccountAdminService") +
                "Doctor deactivated: 12345678901 report(s) handed on, 2 back to DRAFT",
                ("INFO: Doctor deactivated", "reports_back_to_draft=2",
                 TRACE_ID, SPAN_ID), None),
            "backend_operational_admin_notification_counts": (
                "backend", spring_boot_prefix("c.d.s.i.AdminNotificationListener") +
                "Doctor verification pending; 2 of 3 administrator(s) emailed "
                'email="alice-canary@example.invalid"',
                ("INFO: Doctor verification notification", "admins_emailed=2",
                 "admins_total=3", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.AdminNotificationListener"), None),
            "backend_operational_admin_notification_zero_count": (
                "backend", spring_boot_prefix("c.d.s.i.AdminNotificationListener") +
                "Doctor verification pending; 0 of 1 administrator(s) emailed",
                ("INFO: Doctor verification notification", "admins_emailed=0",
                 "admins_total=1", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.AdminNotificationListener"), None),
            "backend_operational_admin_notification_invalid_total": (
                "backend", spring_boot_prefix("c.d.s.i.AdminNotificationListener") +
                "Doctor verification pending; 2 of 12345678901 administrator(s) emailed",
                ("INFO: Doctor verification notification", "admins_emailed=2",
                 TRACE_ID, SPAN_ID), None),
            "backend_operational_admin_notification_failure": (
                "backend", spring_boot_prefix("c.d.s.i.AdminNotificationListener", "WARN") +
                "Could not email administrator notification about pending doctor "
                "verification type=MailSendException patient_name=Alice Example",
                ("WARN: Doctor verification notification failed",
                 "type=MailSendException", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.AdminNotificationListener"), None),
            "backend_operational_invitation_email_sent": (
                "backend", spring_boot_prefix("c.d.s.i.InvitationEmailListener") +
                "Invitation email sent",
                ("INFO: Invitation email delivery sent", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.InvitationEmailListener"), None),
            "backend_operational_invitation_email_failure": (
                "backend", spring_boot_prefix("c.d.s.i.InvitationEmailListener", "ERROR") +
                "Invitation was saved but email delivery failed type=MessagingException; "
                "resend it email=alice-canary@example.invalid",
                ("ERROR: Invitation email delivery failed", "type=MessagingException",
                 TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.InvitationEmailListener"), None),
            "backend_operational_bootstrap_skipped": (
                "backend", spring_boot_prefix("c.d.s.i.InvitationService") +
                "No bootstrap invitation: ADMIN_BOOTSTRAP_EMAIL belongs to an existing account. "
                "Use an address without an account.",
                ("INFO: Bootstrap invitation skipped "
                 "reason=admin_email_matches_existing_account", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.InvitationService"), None),
            "backend_operational_bootstrap_issued": (
                "backend", spring_boot_prefix("c.d.s.i.InvitationService") +
                "Bootstrap invitation issued for the first administrator",
                ("INFO: Bootstrap invitation issued", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.InvitationService"), None),
            "backend_operational_bootstrap_failure": (
                "backend", spring_boot_prefix("c.d.s.i.BootstrapAdminInitializer", "ERROR") +
                "Could not issue the bootstrap administrator invitation "
                "type=java.lang.IllegalStateException "
                "location=com.diseaseprediction.service.invitation.BootstrapAdminInitializer:40 "
                'patient_name="Alice Example" symptoms="fever-canary"',
                ("ERROR: Bootstrap invitation issue failed",
                 "type=java.lang.IllegalStateException",
                 "location=com.diseaseprediction.service.invitation.BootstrapAdminInitializer:40",
                 TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.BootstrapAdminInitializer"), None),
            "backend_operational_bootstrap_invalid_exception_details": (
                "backend", spring_boot_prefix("c.d.s.i.BootstrapAdminInitializer", "ERROR") +
                "Could not issue the bootstrap administrator invitation "
                "type=UnapprovedError location=/app/private/Alice/Bootstrap.java:40",
                ("ERROR: Bootstrap invitation issue failed", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.i.BootstrapAdminInitializer"), None),
            "backend_operational_access_audit_write_failure": (
                "backend", spring_boot_prefix("c.d.s.a.AccessAuditAspect", "ERROR") +
                "Could not record access audit event READ ASSESSMENT FAILED "
                "type=java.lang.IllegalStateException "
                "location=com.diseaseprediction.security.access.AccessAuditAspect:66 "
                'patient_name="Alice Example" symptoms="fever-canary"',
                ("ERROR: Access audit write failed action=READ resource=ASSESSMENT "
                 "outcome=FAILED type=java.lang.IllegalStateException "
                 "location=com.diseaseprediction.security.access.AccessAuditAspect:66",
                 TRACE_ID, SPAN_ID, "logger=c.d.s.a.AccessAuditAspect"), None),
            "backend_operational_access_audit_invalid_enums": (
                "backend", spring_boot_prefix("c.d.s.a.AccessAuditAspect", "ERROR") +
                "Could not record access audit event Alice ASSESSMENT FAILED "
                "type=java.lang.IllegalStateException "
                "location=/app/private/Alice/AccessAuditAspect.java:66",
                ("ERROR: Access audit write failed resource=ASSESSMENT",
                 "outcome=FAILED type=java.lang.IllegalStateException", TRACE_ID, SPAN_ID,
                 "logger=c.d.s.a.AccessAuditAspect"), None),
            "backend_operational_audit_resource_id_failure": (
                "backend", spring_boot_prefix("c.d.s.a.AccessAuditAspect", "WARN") +
                "Could not read the audited resource id "
                "type=java.lang.IllegalArgumentException "
                "location=com.diseaseprediction.security.access.AccessAuditAspect:91",
                ("WARN: Access audit resource id unavailable "
                 "type=java.lang.IllegalArgumentException "
                 "location=com.diseaseprediction.security.access.AccessAuditAspect:91",
                 TRACE_ID, SPAN_ID, "logger=c.d.s.a.AccessAuditAspect"), None),
            "backend_bounded_exception": (
                "backend", SPRING_BOOT_FAILURE_PREFIX.format(level="ERROR") +
                "Request failed type=IllegalStateException "
                "location=com.diseaseprediction.AssessmentService:42",
                ("Request failed", "IllegalStateException",
                 "com.diseaseprediction.AssessmentService:42", TRACE_ID, SPAN_ID,
                 "logger=c.d.o.request_failure"), None),
            "backend_framework_request_failure_context": (
                "backend", SPRING_BOOT_FAILURE_PREFIX.format(level="WARN") +
                "Request failed family=spring-web method=POST "
                "route=/api/assessments/{assessmentId} status=503 "
                "type=java.lang.IllegalStateException "
                "location=com.diseaseprediction.AssessmentService:42 "
                "patient_name=Alice Example symptoms=fever-canary",
                ("ERROR: Request failed", "family=spring-web", "method=POST",
                 "route=/api/assessments/{assessmentId}", "status=503",
                 "type=java.lang.IllegalStateException",
                 "location=com.diseaseprediction.AssessmentService:42",
                 TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_failure"), None),
            "backend_framework_suppressed_context": (
                "backend", SPRING_BOOT_FAILURE_PREFIX.format(level="INFO") +
                "Framework event family=tomcat-catalina method=GET "
                "route=/unmatched status=404 category=message_suppressed "
                "patient_name=Alice Example symptoms=fever-canary",
                ("INFO: Framework event", "family=tomcat-catalina", "method=GET",
                 "route=/unmatched", "status=404", "category=message_suppressed",
                 TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef",
                 "logger=c.d.o.request_failure"), None),
            "backend_absolute_exception_path": (
                "backend", SPRING_BOOT_PREFIX.format(level="ERROR") +
                "Request failed type=IllegalStateException "
                "location=/app/private/Alice/AssessmentService.java:42",
                ("Request failed", "IllegalStateException", TRACE_ID, SPAN_ID), None),
            "backend_absolute_audit_path": (
                "backend", SPRING_BOOT_PREFIX.format(level=" WARN") +
                "Could not record access audit event action=READ resource=assessment "
                "outcome=ALLOW type=IllegalStateException "
                "location=/app/private/Alice/AccessAuditAspect.java:64",
                ("Access audit write failed", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_mop_followup_validated": (
                "backend", SPRING_BOOT_PREFIX.format(level=" INFO") +
                "MOP assessment.followup validated: from=IN_PROGRESS to=COMPLETED rounds=3 "
                "symptoms=fever-canary patient_name=Alice Example",
                ("MOP assessment.followup validated", "from=IN_PROGRESS", "to=COMPLETED",
                 "rounds=3", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_mop_followup_violation_before": (
                "backend", SPRING_BOOT_PREFIX.format(level=" WARN") +
                "MOP assessment.followup violation: operation=RECORD_ANSWER from=COMPLETED "
                "symptoms=fever-canary patient_name=Alice Example",
                ("MOP assessment.followup violation", "operation=RECORD_ANSWER",
                 "from=COMPLETED", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "backend_mop_followup_violation_after": (
                "backend", SPRING_BOOT_PREFIX.format(level=" WARN") +
                "MOP assessment.followup violation: expected=IN_PROGRESS actual=COMPLETED "
                "expectedRounds=2 actualRounds=1 symptoms=fever-canary",
                ("MOP assessment.followup violation", "expected=IN_PROGRESS",
                 "actual=COMPLETED", "expectedRounds=2", "actualRounds=1",
                 TRACE_ID, SPAN_ID), None),
            "backend_mop_report_validated": (
                "backend", SPRING_BOOT_PREFIX.format(level=" INFO") +
                "MOP report.lifecycle validated: operation=REVIEW from=OPENED to=REVIEWED "
                "clinical_note=private-canary-detail",
                ("MOP report.lifecycle validated", "operation=REVIEW", "from=OPENED",
                 "to=REVIEWED", TRACE_ID, SPAN_ID), None),
            "backend_mop_report_violation": (
                "backend", SPRING_BOOT_PREFIX.format(level=" WARN") +
                "MOP report.lifecycle violation: operation=SEND from=REVIEWED "
                "expected=DRAFT actual=REVIEWED patient_name=Alice Example",
                ("MOP report.lifecycle violation", "operation=SEND", "from=REVIEWED",
                 "expected=DRAFT", "actual=REVIEWED", TRACE_ID, SPAN_ID), None),
            "backend_identity_provider_refused": (
                "backend", SPRING_BOOT_PREFIX.format(level=" WARN") +
                "Request refused category=identity-unavailable "
                "exception_type=IdentityProviderUnavailableException "
                "patient_name=Alice Example symptoms=fever-canary",
                ("Request refused category=identity-unavailable",
                 "exception_type=IdentityProviderUnavailableException", TRACE_ID, SPAN_ID), None),
            "backend_access_denied": (
                "backend", SPRING_BOOT_PREFIX.format(level=" INFO") +
                "Access denied: READ ASSESSMENT (not-owner) patient_name=Alice Example",
                ("Access denied action=READ", "resource=ASSESSMENT", TRACE_ID, SPAN_ID,
                 "actor_id=usr_0123456789abcdef0123456789abcdef"), None),
            "frontend_error": ("frontend", '2026/12/14 [error] open() "/private-path-canary" '
                'failed, client: 192.0.2.10, request: "GET /private-path-canary?query-canary '
                'HTTP/1.1", upstream: "http://example.invalid/private-path-canary"',
                ("nginx [error] [details redacted]",), None),
            "frontend_emerg": ("frontend", '2026/12/14 [emerg] open() "/private-path-canary" '
                'failed, client: 192.0.2.10, request: "GET /private-path-canary?query-canary '
                'HTTP/1.1", upstream: "http://example.invalid/private-path-canary"',
                ("nginx [emerg] [details redacted]",), None),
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
            "probe_other_app": ("backend", DEV_PREFIX + PROBE,
                ("unclassified application event",), None),
            "blank_line": ("backend", "", (), "empty_line"),
            "backend_audit": ("backend", 'WARN access audit failure trace_id=' + TRACE_ID +
                ' span_id=' + SPAN_ID + ' {"text":"fever-canary with spaces", '
                '"symptoms":["ache-canary","fever-canary"], '
                '"email":"alice-canary@example.invalid", '
                '"authorization":"Bearer bearer-canary", '
                '"patient_id":"550e8400-e29b-41d4-a716-446655440000"}',
                (TRACE_ID, SPAN_ID, "WARN", "unclassified application event"), None),
            "backend_exception": ("backend", 'ERROR prediction failed url='
                'https://example.invalid/private-path-canary?query-canary '
                'client=192.0.2.10 ipv6=2001:db8::1 Bearer bearer-canary '
                'symptoms=fever-canary email=alice-canary@example.invalid',
                ("ERROR", "unclassified application event"), None),
        }
    return {
        "ai_access": ("ai", 'INFO:  192.0.2.10:12345 - "POST '
            '/private-path-canary?query-canary HTTP/1.1" 500 Internal Server Error',
            ("POST", "500"), None),
        "ai_failed_probe": ("ai", 'INFO:  192.0.2.10:12345 - "GET /health?query-canary '
            'HTTP/1.1" 503 Service Unavailable', ("GET", "503"), None),
        "ai_completion": ("ai", 'INFO: request completed method=POST route=/predict status=200 '
            'error=false trace_id='
            + TRACE_ID + ' span_id=' + SPAN_ID + ' patient_id=patient-canary '
            'text="fever-canary with spaces"', ("POST", "200", TRACE_ID, SPAN_ID), None),
        "ai_completion_error": ("ai", 'ERROR: request completed method=POST route=/predict '
            'status=500 error=true trace_id=' + TRACE_ID
            + ' error_category=handled_server_error span_id=' + SPAN_ID,
            ("POST", "500", "error=true", "error_category=handled_server_error",
             TRACE_ID, SPAN_ID), None),
        "ai_completion_error_unapproved_category": (
            "ai", 'ERROR: request completed method=POST route=/predict status=500 '
            'error=true error_category=Alice Example trace_id=' + TRACE_ID
            + ' span_id=' + SPAN_ID,
            ("POST", "500", "error=true", TRACE_ID, SPAN_ID), None),
        "ai_readiness_4xx": (
            "ai",
            'INFO: readiness check failed route=/ready status=404 '
            'error_category=client_rejected name="Alice Example" '
            'detail="private-canary-detail" query=private-canary',
            ("readiness check failed route=/ready status=404 "
             "error_category=client_rejected",),
            None,
        ),
        "ai_readiness_5xx": (
            "ai",
            'ERROR: readiness check failed route=/ready status=503 '
            'error_category=prediction_models_not_ready detail="private-canary-detail"',
            ("readiness check failed route=/ready status=503 "
             "error_category=prediction_models_not_ready",),
            None,
        ),
        "ai_readiness_exception": (
            "ai",
            'ERROR: readiness check failed route=/ready status=500 '
            'error_category=readiness_handler_failed error_type=AttributeError '
            'error_location=vocabulary.py:92 detail="private-canary-detail"',
            ("readiness check failed route=/ready status=500 "
             "error_category=readiness_handler_failed error_type=AttributeError "
             "error_location=vocabulary.py:92",),
            None,
        ),
        "ai_readiness_4xx_level": (
            "ai",
            'ERROR: readiness check failed route=/ready status=404 '
            'error_category=client_rejected',
            ("INFO: readiness check failed route=/ready status=404 "
             "error_category=client_rejected",),
            None,
        ),
        "ai_readiness_5xx_level": (
            "ai",
            'INFO: readiness check failed route=/ready status=503 '
            'error_category=prediction_models_not_ready',
            ("ERROR: readiness check failed route=/ready status=503 "
             "error_category=prediction_models_not_ready",),
            None,
        ),
        "ai_exception": ("ai", 'ERROR: ASGI operation failed type=RuntimeError location=api.py:123',
            ("ASGI operation failed", "RuntimeError", "api.py:123"), None),
        "ai_absolute_exception_path": (
            "ai", 'ERROR: ASGI operation failed type=RuntimeError '
            'location=/app/private/Alice/api.py:123',
            ("ASGI operation failed", "RuntimeError"), None),
        "ai_readiness_absolute_exception_path": (
            "ai", 'ERROR: readiness check failed route=/ready status=500 '
            'error_category=readiness_handler_failed error_type=AttributeError '
            'error_location=/app/private/Alice/vocabulary.py:92 detail="private-canary-detail"',
            ("readiness check failed route=/ready status=500 "
             "error_category=readiness_handler_failed error_type=AttributeError"), None),
        "blank_line": ("ai", "", (), "empty_line"),
        "ai_loading_weights": (
            "ai",
            "\rLoading weights:   0%|          | 0/103 [00:00<?, ?it/s]"
            "\rLoading weights: 100%|██████████| 103/103 [00:00<00:00, 5723.32it/s]",
            ("model initialization event=weights_loaded",), None),
        "ai_dependency_future_warning": (
            "ai",
            "/opt/venv/lib/python3.11/site-packages/spacy/language.py:2195: "
            "FutureWarning: Possible set union at position 6328",
            ("dependency warning source=spacy",), None,
        ),
        "ai_dependency_future_warning_prefixed": (
            "ai",
            "stderr warning: /usr/local/lib/python3.11/site-packages/spacy/language.py:2195: "
            "FutureWarning: Possible set union at position 6328",
            ("dependency warning source=spacy",), None,
        ),
        "ai_python_warning_prefix": (
            "ai",
            'WARNING: optional provider unavailable detail="private-canary-detail" '
            "patient_name=Alice Example",
            ("WARN: unclassified application event",), None,
        ),
    }


def extra_cases(cluster):
    app = "backend" if cluster == "oracle" else "ai"
    json_route = "/api/me" if cluster == "oracle" else "/predict"
    request_route = "/api/assessments/{assessmentId}" if cluster == "oracle" else "/predict"
    completion = "Request completed" if cluster == "oracle" else "INFO: request completed"
    completion_label = "Request completed" if cluster == "oracle" else "request completed"
    unknown_trace_context = (
        f" trace_id={TRACE_ID} span_id={SPAN_ID}" if cluster == "oracle" else ""
    )
    unknown_trace_expected = (TRACE_ID, SPAN_ID) if cluster == "oracle" else ()
    raw_boundary = (
        'text="patient-canary' + ("x" * (16384 - len('text="patient-canary"'))) + '"'
    )
    cases = {
        "personal_fields_json": (
            app,
            f'{{"route":"{json_route}","method":"GET","status":200,'
            '"name":"name-value-canary","userName":"username-value-canary",'
            '"patientName":"patient-name-canary","firstName":"first-name-canary",'
            '"lastName":"last-name-canary","fullName":"full-name-canary",'
            '"given_name":"given-name-canary","family_name":"family-name-canary",'
            '"user.name":"multiword-name-first-canary multiword-name-last-canary",'
            '"user.id":"raw-user-id-canary","patient.id":"patient-id-canary",'
            '"enduser.id":"enduser-id-canary",'
            '"phoneNumber":"phone-number-canary","address":"address-value-canary",'
            '"streetAddress":"street-address-canary","dob":"dob-value-canary",'
            '"dateOfBirth":"date-of-birth-canary","birthdate":"birthdate-canary",'
            '"diagnosis":"diagnosis-canary","condition":"condition-canary",'
            '"medicalHistory":"medical-history-canary",'
            '"medication":"medication-canary","allergy":"allergy-canary",'
            '"clinicalNote":"clinical-note-canary",'
            '"actor_id":"raw-json-subject-canary"}',
            (f'"route":"{json_route}"', '"method":"GET"', '"status":200',
             '"actor_id":"[redacted]"'), None,
        ),
        "sensitive_json_array": (
            app,
            '{"symptoms":["bracket-symptom-canary ] embedded"],'
            f'"route":"{json_route}","method":"POST","status":400,"duration_ms":42,'
            f'"trace_id":"{TRACE_ID}","span_id":"{SPAN_ID}",'
            '"actor_id":"usr_0123456789abcdef0123456789abcdef",'
            '"after_array":"must-be-truncated-canary"}',
            (f'"route":"{json_route}"', '"method":"POST"', '"status":400',
             '"duration_ms":42', TRACE_ID, SPAN_ID,
             '"actor_id":"usr_0123456789abcdef0123456789abcdef"'), None,
        ),
        "sensitive_clinical_object": (
            app,
            '{"clinical":{"diagnosis":"nested-diagnosis-canary",'
            '"history":["nested-history-canary"]},'
            f'"route":"{json_route}","method":"GET","status":503,"duration_ms":43,'
            '"error":true,"error_category":"handled_server_error",'
            f'"trace_id":"{TRACE_ID}","span_id":"{SPAN_ID}",'
            '"actor_id":"usr_0123456789abcdef0123456789abcdef",'
            '"after_array":"must-be-truncated-canary"}',
            (f'"route":"{json_route}"', '"method":"GET"', '"status":503',
             '"duration_ms":43', '"error":true',
             '"error_category":"handled_server_error"', TRACE_ID, SPAN_ID,
             '"actor_id":"usr_0123456789abcdef0123456789abcdef"'), None,
        ),
        "json_malformed_safe_tokens": (
            app,
            f'{{"text":"fever-canary","route":"{json_route}",'
            '"method":"POSTER","status":5039,"duration_ms":42.5,'
            f'"trace_id":"{TRACE_ID}f","span_id":"{SPAN_ID}0"}}',
            (f'route={json_route}',), None,
        ),
        "personal_fields_logfmt": (
            app,
            f'{completion} method=GET route={request_route} '
            'status=200 name="name-value-canary" username="username-value-canary" '
            'patient_name="patient-name-canary" first_name=first-name-canary '
            'last_name=last-name-canary full_name=full-name-canary '
            'given_name="given-name-canary" family_name="family-name-canary" '
            'phone=phone-value-canary phone_number=phone-number-canary '
            'address="address-value-canary" street_address="street-address-canary" '
            'address_line_1=address-value-canary dob=dob-value-canary '
            'date_of_birth=date-of-birth-canary birth_date=birthdate-canary '
            'diagnosis=diagnosis-canary medicalHistory=medical-history-canary '
            'clinicalNote=clinical-note-canary user.name=multiword-name-first-canary '
            'actor_id=raw-logfmt-subject-canary service.name=disease-prediction-ai',
            (completion_label, 'method=GET',
             f'route={request_route}', 'status=200',
             'actor_id=[redacted]'), None,
        ),
        "unquoted_multiword_sensitive": (
            app,
            f'{completion} symptoms=multiword-symptom-canary severe chest pain '
            'name=multiword-name-first-canary multiword-name-last-canary '
            'medical_history=medical-history-canary multiword-clinical-tail-canary '
            f'method=POST route={request_route if cluster == "oracle" else "/predict"} status=400 '
            'duration_ms=17 trace_id=' + TRACE_ID + ' span_id=' + SPAN_ID +
            ' actor_id=usr_0123456789abcdef0123456789abcdef',
            (completion_label, 'method=POST', f'route={request_route if cluster == "oracle" else "/predict"}',
             'status=400', 'duration_ms=17', TRACE_ID, SPAN_ID,
             'actor_id=usr_0123456789abcdef0123456789abcdef'), None,
        ),
        "unquoted_comma_multiword_sensitive": (
            app,
            f'{completion} symptoms=comma-separated-symptom-canary, severe chest pain '
            f'method=POST route={request_route if cluster == "oracle" else "/predict"} status=400 '
            'duration_ms=18 trace_id=' + TRACE_ID + ' span_id=' + SPAN_ID +
            ' actor_id=usr_0123456789abcdef0123456789abcdef',
            (completion_label, 'method=POST', f'route={request_route if cluster == "oracle" else "/predict"}',
             'status=400', 'duration_ms=18', TRACE_ID, SPAN_ID,
             'actor_id=usr_0123456789abcdef0123456789abcdef'), None,
        ),
        "complex_sensitive_array": (
            app,
            f'{completion} symptoms=[{{"term":"structured-array-object-canary ] embedded"}}] '
            f'method=POST route={request_route if cluster == "oracle" else "/predict"} status=400 '
            'duration_ms=19 trace_id=' + TRACE_ID + ' span_id=' + SPAN_ID+
            ' actor_id=usr_0123456789abcdef0123456789abcdef '
            'after_array=must-be-truncated-canary',
            (completion_label, f'route={request_route if cluster == "oracle" else "/predict"}', 'status=400',
             'duration_ms=19', TRACE_ID, SPAN_ID,
             'actor_id=usr_0123456789abcdef0123456789abcdef'), None,
        ),
        "unknown_level_fallback": (
            app,
            f'Unexpected operation method=GET route={request_route} status=500 '
            f'duration_ms=21{unknown_trace_context}',
            ("unclassified application event", "method=GET",
             f"route={request_route}", "status=500", "duration_ms=21")
            + unknown_trace_expected,
            None,
        ),
        "size_pre_redaction_boundary": (app, raw_boundary,
            ("unclassified application event",), None),
        "size_exceeded": (app, "x" * 16385, (), "line_too_large"),
        "size_post_redaction_boundary": (app, "x" * 8192,
            ("unclassified application event",), None),
        "size_post_redaction_exceeded": (app, "x" * 8193, (),
            "line_too_large_after_redaction"),
        # Redacting many short email addresses expands the line beyond 8 KiB.
        "size_expanded": (app, "a@b.co " * 1000, (), "line_too_large_after_redaction"),
    }
    if cluster == "oracle":
        cases["backend_client_errors_endpoint"] = (
            "backend",
            SPRING_BOOT_PREFIX.format(level=" INFO") +
            "Request completed method=POST route=/api/telemetry/client-errors "
            "status=204 duration_ms=8 kind=client_error error_type=TypeError "
            "route_group=assessment body=client-event-body-canary",
            ("Request completed", "method=POST", "route=/api/telemetry/client-errors",
             "status=204", "duration_ms=8", TRACE_ID, SPAN_ID,
             "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.request_completion"),
            None,
        )
        client_error_prefix = SPRING_BOOT_PREFIX.replace(
            "c.d.o.request_completion", "c.d.o.client_error"
        )
        cases["backend_client_error_api_server_error"] = (
            "backend",
            client_error_prefix.format(level=" ERROR") +
            "Client error observed kind=api_server_error error_type=UNKNOWN "
            "route_group=PATIENT actor_id=usr_0123456789abcdef0123456789abcdef "
            "body=client-event-body-canary",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=api_server_error", "error_type=UNKNOWN", "route_group=PATIENT",
             TRACE_ID, SPAN_ID,
             "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_event"] = (
            "backend",
            client_error_prefix.format(level=" ERROR") +
            "Client error observed kind=react_uncaught error_type=TypeError "
            "route_group=PATIENT actor_id=usr_0123456789abcdef0123456789abcdef "
            "body=client-event-body-canary",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_uncaught", "error_type=TypeError", "route_group=PATIENT",
             TRACE_ID, SPAN_ID, "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_failed_trace_valid"] = (
            "backend",
            client_error_prefix.format(level=" ERROR") +
            "Client error observed kind=react_uncaught error_type=TypeError "
            "route_group=PATIENT failed_trace_id=" + FAILED_TRACE_ID +
            " actor_id=usr_0123456789abcdef0123456789abcdef "
            "patient_name=Alice Example symptoms=severe-chest-pain",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_uncaught", "error_type=TypeError", "route_group=PATIENT",
             TRACE_ID, SPAN_ID, "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_failed_trace_zero"] = (
            "backend",
            client_error_prefix.format(level=" ERROR") +
            "Client error observed kind=react_uncaught error_type=TypeError "
            "route_group=PATIENT failed_trace_id=" + ALL_ZERO_TRACE_ID,
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_uncaught", "error_type=TypeError", "route_group=PATIENT",
             TRACE_ID, SPAN_ID, "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_failed_trace_uppercase"] = (
            "backend",
            client_error_prefix.format(level=" WARN") +
            "Client error observed kind=react_caught error_type=Error "
            "route_group=ACCOUNT failed_trace_id=" + UPPERCASE_FAILED_TRACE_ID,
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_caught", "error_type=Error", "route_group=ACCOUNT",
             TRACE_ID, SPAN_ID, "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_failed_trace_malformed"] = (
            "backend",
            client_error_prefix.format(level=" INFO") +
            "Client error observed kind=react_caught error_type=Error "
            "route_group=ACCOUNT failed_trace_id=0123456789abcdef0123456789abcde",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_caught", "error_type=Error", "route_group=ACCOUNT",
             TRACE_ID, SPAN_ID, "logger=c.d.o.client_error"),
            None,
        )
        unknown_actor_prefix = client_error_prefix.replace(
            "actor_id=usr_0123456789abcdef0123456789abcdef]", "actor_id=unknown]"
        )
        cases["backend_client_error_invalid_type"] = (
            "backend",
            client_error_prefix.format(level=" WARN") +
            "Client error observed kind=react_caught error_type=UnapprovedError "
            "route_group=DOCTOR actor_id=usr_0123456789abcdef0123456789abcdef",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_caught", "route_group=DOCTOR", TRACE_ID, SPAN_ID,
             "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_invalid_kind_route"] = (
            "backend",
            client_error_prefix.format(level=" INFO") +
            "Client error observed kind=react_uncaught_custom error_type=TypeError "
            "route_group=PRIVATE actor_id=usr_0123456789abcdef0123456789abcdef",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "error_type=TypeError", TRACE_ID, SPAN_ID,
             "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_unknown_actor"] = (
            "backend",
            unknown_actor_prefix.format(level=" INFO") +
            "Client error observed kind=react_recoverable error_type=UNKNOWN "
            "route_group=UNKNOWN",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_recoverable", "error_type=UNKNOWN", "route_group=UNKNOWN",
             TRACE_ID, SPAN_ID, "actor_id=unknown", "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_onboarding_route"] = (
            "backend",
            client_error_prefix.format(level=" ERROR") +
            "Client error observed kind=react_uncaught error_type=TypeError "
            "route_group=ONBOARDING actor_id=usr_0123456789abcdef0123456789abcdef",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_uncaught", "error_type=TypeError", "route_group=ONBOARDING",
             TRACE_ID, SPAN_ID, "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.client_error"),
            None,
        )
        cases["backend_client_error_account_route"] = (
            "backend",
            client_error_prefix.format(level=" WARN") +
            "Client error observed kind=react_caught error_type=Error "
            "route_group=ACCOUNT actor_id=usr_0123456789abcdef0123456789abcdef",
            ("Client error observed", "route=/api/telemetry/client-errors",
             "kind=react_caught", "error_type=Error", "route_group=ACCOUNT",
             TRACE_ID, SPAN_ID, "actor_id=usr_0123456789abcdef0123456789abcdef",
             "logger=c.d.o.client_error"),
            None,
        )
    return cases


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


def test_kubernetes_source_normalization(cluster, pipeline, image):
    if cluster == "oracle":
        access = test_cases(cluster)["frontend_source_trace_access"][1]
        records = [access, test_cases(cluster)["probe_nginx_unsampled_trace_format"][1]]
        expected_fields = (
            "route=/api/me", "request_time_s=0.0123",
            f"trace_id={TRACE_ID}", "trace_sampled=true",
        )
    else:
        records = [test_cases(cluster)["ai_exception"][1]]
        expected_fields = ("ASGI operation failed", "RuntimeError", "api.py:123")
    payload = "".join(
        f"2026-12-16T12:34:{56 + index:02d}.000000000Z {record}\n"
        for index, record in enumerate(records)
    ).encode()
    api_log_requests = []
    stream_open = threading.Event()
    marker = 'loki.process "application_logs" {'
    if pipeline.count(marker) != 1:
        raise RuntimeError(f"{cluster}: cannot locate unique rendered processing pipeline")
    process = pipeline.replace(marker, 'loki.process "kubernetes_source" {', 1)
    process = re.sub(
        r"forward_to = \[[^]]+\]",
        "forward_to = [loki.echo.kubernetes_source.receiver]",
        process,
        count=1,
    )

    class KubernetesAPIHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/version":
                response = b'{"major":"1","minor":"33","gitVersion":"v1.33.0"}'
                content_type = "application/json"
            elif path.endswith("/log"):
                api_log_requests.append(True)
                response = payload
                content_type = "text/plain"
            else:
                response = b'{"kind":"Status","apiVersion":"v1","status":"Success"}'
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)
            self.wfile.flush()
            if path.endswith("/log"):
                # Keep the watch open so the source cannot reconnect and replay
                # the same synthetic entries while the assertions run.
                stream_open.wait(20)

        def log_message(self, _format, *_args):
            pass

    api_server = ThreadingHTTPServer(("127.0.0.1", 0), KubernetesAPIHandler)
    api_thread = threading.Thread(target=api_server.serve_forever, daemon=True)
    api_thread.start()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        metrics_port = listener.getsockname()[1]

    components = [
        process,
        'loki.echo "kubernetes_source" {}',
        f'''loki.source.kubernetes "synthetic" {{
  targets = [{{
    "__meta_kubernetes_namespace" = "synthetic",
    "__meta_kubernetes_pod_name" = "synthetic-frontend",
    "__meta_kubernetes_pod_container_name" = "frontend",
    "__meta_kubernetes_pod_uid" = "0123456789abcdef0123456789abcdef",
    "namespace" = "synthetic",
    "app" = "frontend",
    "container" = "frontend",
  }}]
  client {{
    api_server = "http://127.0.0.1:{api_server.server_address[1]}"
  }}
  forward_to = [loki.process.kubernetes_source.receiver]
}}''',
    ]
    name = f"log-kubernetes-source-{cluster}-{uuid.uuid4().hex[:8]}"

    def metric_samples(metrics, name, expected_labels):
        values = []
        for sample in metrics.splitlines():
            if not sample.startswith(name + "{"):
                continue
            label_text = re.search(r"\{([^}]*)\}", sample)
            labels = dict(re.findall(
                r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"',
                label_text.group(1) if label_text else "",
            ))
            if all(labels.get(key) == value for key, value in expected_labels.items()):
                values.append(float(sample.rsplit(" ", 1)[1]))
        return values

    try:
        with tempfile.TemporaryDirectory(prefix="log-kubernetes-source-") as temp:
            directory = pathlib.Path(temp)
            directory.chmod(0o755)
            config = directory / "config.alloy"
            config.write_text("\n".join(components))
            config.chmod(0o644)
            try:
                command(
                    "docker", "run", "--rm", "-d", "--name", name,
                    "--network=host", "--memory=256m", "--cpus=1", "--read-only",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                    "-v", f"{directory}:/fixtures:ro", image,
                    "run", "/fixtures/config.alloy",
                    f"--server.http.listen-addr=127.0.0.1:{metrics_port}",
                    "--storage.path=/tmp/alloy",
                )
            except subprocess.CalledProcessError as error:
                diagnostic = (error.stderr or "").strip()[:2000]
                detail = f": {diagnostic}" if diagnostic else ": no Docker stderr was returned"
                raise RuntimeError(
                    f"{cluster}: Alloy Kubernetes-source fixture failed to start "
                    f"(docker exit {error.returncode}){detail}"
                ) from error
            entries, metrics, ready = {}, "", False
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{metrics_port}/-/ready", timeout=1
                    ) as response:
                        ready = response.status == 200
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{metrics_port}/metrics", timeout=1
                    ) as response:
                        metrics = response.read().decode()
                except (OSError, urllib.error.URLError):
                    pass
                result = command("docker", "logs", name, check=False)
                entries = echo_entries(result.stdout + result.stderr)
                replayed = bool(entries.get("kubernetes_source"))
                expected_drop_metric = (
                    cluster != "oracle" or "frontend_successful_probe" in metrics
                )
                if ready and replayed and expected_drop_metric:
                    break
                time.sleep(0.25)

            component_id = "loki.process.kubernetes_source"
            probe_drops = metric_samples(
                metrics,
                "loki_process_dropped_lines_total",
                {"component_id": component_id, "reason": "frontend_successful_probe"},
            )
            histogram_labels = {
                "component_id": component_id,
                "namespace": "synthetic",
                "app": "frontend",
                "route": "/api/me",
            }
            histogram_counts = metric_samples(
                metrics,
                "loki_process_custom_frontend_request_duration_seconds_count",
                histogram_labels,
            )
            histogram_sums = metric_samples(
                metrics,
                "loki_process_custom_frontend_request_duration_seconds_sum",
                histogram_labels,
            )
            emitted = entries.get("kubernetes_source", [])
            errors = []
            if not ready:
                errors.append("Alloy did not become ready")
            if len(api_log_requests) != 1:
                errors.append(f"mock API received {len(api_log_requests)} pod-log requests")
            if len(emitted) != 1:
                errors.append(f"expected one sanitized entry, observed {len(emitted)}")
            elif not all(value in emitted[0] for value in expected_fields):
                errors.append("Kubernetes line ending blocked safe field extraction")
            if any(canary in line for line in emitted for canary in CANARIES):
                errors.append("a synthetic sensitive canary survived Kubernetes-source processing")
            if cluster == "oracle":
                if any("route=/index.html" in line for line in emitted):
                    errors.append("successful Kubernetes probe was forwarded")
                if sum(probe_drops) != 1:
                    errors.append(f"successful probe drop count was {sum(probe_drops)}")
                if sum(histogram_counts) != 1:
                    errors.append(f"frontend histogram count was {sum(histogram_counts)}")
                if (len(histogram_sums) != 1
                        or not math.isclose(histogram_sums[0], 0.0123, rel_tol=0, abs_tol=1e-12)):
                    errors.append("frontend histogram did not record the validated request duration")
            if errors:
                raise RuntimeError(f"{cluster}: " + "; ".join(errors))
            if cluster == "oracle":
                print(
                    "oracle: Kubernetes-source newline, probe-drop, and histogram "
                    "checks passed"
                )
            else:
                print("proxmox: Kubernetes-source newline and exception-field checks passed")
    finally:
        stream_open.set()
        command("docker", "rm", "-f", name, check=False)
        api_server.shutdown()
        api_server.server_close()
        api_thread.join(timeout=1)


def echo_structured_metadata(log):
    metadata = {}
    for line in log.splitlines():
        if 'msg="received log entry"' not in line:
            continue
        parts = dict(part.split("=", 1) for part in shlex.split(line) if "=" in part)
        component = parts.get("component_id", "")
        if component.startswith("loki.echo."):
            value = json.loads(parts.get("structured_metadata", "{}"))
            metadata.setdefault(component.removeprefix("loki.echo."), []).append(value)
    return metadata


def echo_label_sets(log):
    labels = {}
    for line in log.splitlines():
        if 'msg="received log entry"' not in line:
            continue
        parts = dict(part.split("=", 1) for part in shlex.split(line) if "=" in part)
        component = parts.get("component_id", "")
        if component.startswith("loki.echo."):
            labels.setdefault(component.removeprefix("loki.echo."), []).append(parts.get("labels", ""))
    return labels


def parse_echo_labels(value):
    pairs = re.findall(
        r'"?([A-Za-z_][A-Za-z0-9_.-]*)"?\s*[:=]\s*"((?:\\.|[^"\\])*)"',
        value,
    )
    labels = dict(pairs)
    if not pairs or len(labels) != len(pairs):
        raise RuntimeError(f"cannot parse unique labels from Alloy echo output: {value!r}")
    return labels


def expected_log_levels(cluster):
    if cluster == "oracle":
        return {
            "unmatched_format": "WARN",
            "spring_boot_warn": "WARN",
            "spring_boot_error": "ERROR",
            "backend_spring_startup": "INFO",
            "backend_request_completion_4xx": "INFO",
            "backend_request_completion_redacted_mdc": "INFO",
            "backend_request_completion_missing_source_level": "INFO",
            "backend_request_completion_missing_source_level_5xx": "ERROR",
            "backend_request_completion_anonymous_actor_shape": "INFO",
            "backend_request_completion_authenticated_actor_shape": "INFO",
            "backend_client_errors_endpoint": "INFO",
            "backend_client_error_event": "ERROR",
            "backend_client_error_api_server_error": "ERROR",
            "backend_client_error_failed_trace_valid": "ERROR",
            "backend_client_error_failed_trace_zero": "ERROR",
            "backend_client_error_failed_trace_uppercase": "WARN",
            "backend_client_error_failed_trace_malformed": "INFO",
            "backend_client_error_invalid_type": "WARN",
            "backend_client_error_invalid_kind_route": "INFO",
            "backend_client_error_unknown_actor": "INFO",
            "backend_client_error_onboarding_route": "ERROR",
            "backend_client_error_account_route": "WARN",
            "backend_request_completion_5xx": "ERROR",
            "backend_request_completion_5xx_after_sensitive_tail": "ERROR",
            "backend_request_completion_exception": "ERROR",
            "backend_request_completion_invalid_exception_details": "ERROR",
            "backend_request_completion_unstructured_name_medical": "INFO",
            "personal_fields_json": "INFO",
            "sensitive_json_array": "INFO",
            "sensitive_clinical_object": "ERROR",
            "backend_unclassified_safe_context": "WARN",
            "personal_fields_logfmt": "INFO",
            "unquoted_multiword_sensitive": "INFO",
            "unquoted_comma_multiword_sensitive": "INFO",
            "complex_sensitive_array": "INFO",
            "backend_operational_doctor_deactivated": "INFO",
            "backend_operational_doctor_deactivated_partial_count": "INFO",
            "backend_operational_admin_notification_counts": "INFO",
            "backend_operational_admin_notification_zero_count": "INFO",
            "backend_operational_admin_notification_invalid_total": "INFO",
            "backend_operational_admin_notification_failure": "WARN",
            "backend_operational_invitation_email_sent": "INFO",
            "backend_operational_invitation_email_failure": "ERROR",
            "backend_operational_bootstrap_skipped": "INFO",
            "backend_operational_bootstrap_issued": "INFO",
            "backend_operational_bootstrap_failure": "ERROR",
            "backend_operational_bootstrap_invalid_exception_details": "ERROR",
            "backend_operational_access_audit_write_failure": "ERROR",
            "backend_operational_access_audit_invalid_enums": "ERROR",
            "backend_operational_audit_resource_id_failure": "WARN",
            "backend_bounded_exception": "ERROR",
            "backend_framework_request_failure_context": "ERROR",
            "backend_framework_suppressed_context": "INFO",
            "backend_absolute_exception_path": "ERROR",
            "backend_absolute_audit_path": "WARN",
            "backend_audit": "WARN",
            "backend_exception": "ERROR",
            "backend_mop_followup_validated": "INFO",
            "backend_mop_followup_violation_before": "WARN",
            "backend_mop_followup_violation_after": "WARN",
            "backend_mop_report_validated": "INFO",
            "backend_mop_report_violation": "WARN",
            "backend_identity_provider_refused": "WARN",
            "backend_access_denied": "INFO",
            "frontend_access": "error",
            "frontend_access_success": "info",
            "frontend_source_root_success": "info",
            "frontend_browser_root_with_duration": "info",
            "frontend_source_client_error": "info",
            "frontend_source_client_errors_endpoint": "info",
            "frontend_report_route": "info",
            "probe_with_query": "info",
            "probe_failure": "error",
            "frontend_source_access": "error",
            "frontend_source_access_invalid_timings": "error",
            "frontend_source_trace_access": "error",
            "frontend_source_unmatched_route": "error",
            "frontend_source_unsampled_trace_access": "error",
            "frontend_source_invalid_trace_sampled": "error",
            "frontend_source_invalid_trace": "error",
            "frontend_other": "error",
            "frontend_error": "error",
            "frontend_emerg": "critical",
            "frontend_error_custom_method": "error",
            "frontend_error_custom_underscore": "error",
            "frontend_error_malformed_request": "error",
            "frontend_error_unquoted_request": "error",
            "frontend_error_directory": "error",
        }
    return {
        "ai_access": "error",
        "ai_failed_probe": "error",
        "ai_completion": "info",
        "ai_completion_error": "error",
        "ai_completion_error_unapproved_category": "error",
        "ai_readiness_4xx": "info",
        "ai_readiness_5xx": "error",
        "ai_readiness_exception": "error",
        "ai_readiness_4xx_level": "info",
        "ai_readiness_5xx_level": "error",
        "ai_exception": "error",
        "ai_absolute_exception_path": "error",
        "ai_readiness_absolute_exception_path": "error",
        "ai_loading_weights": "info",
        "ai_dependency_future_warning": "warn",
        "ai_dependency_future_warning_prefixed": "warn",
        "ai_python_warning_prefix": "warn",
        "personal_fields_logfmt": "info",
        "unquoted_multiword_sensitive": "info",
        "unquoted_comma_multiword_sensitive": "info",
        "complex_sensitive_array": "info",
        "personal_fields_json": "info",
        "sensitive_json_array": "info",
        "sensitive_clinical_object": "error",
    }


def unclassified_log_level_cases(cluster):
    if cluster == "oracle":
        return {
            "frontend_malformed", "frontend_lowercase", "frontend_custom_uppercase",
            "frontend_custom_method", "frontend_no_protocol", "frontend_unquoted",
            "frontend_missing_prefix", "frontend_broken_timestamp", "frontend_body",
            "frontend_credential", "probe_other_app", "size_pre_redaction_boundary",
            "size_post_redaction_boundary", "frontend_unrecognized_dynamic_route",
            "json_malformed_safe_tokens",
            "unknown_level_fallback",
        }
    return {"size_pre_redaction_boundary", "size_post_redaction_boundary", "size_expanded",
            "personal_fields_logfmt", "json_malformed_safe_tokens",
            "unquoted_multiword_sensitive", "unquoted_comma_multiword_sensitive",
            "complex_sensitive_array", "unknown_level_fallback"}


def expected_frontend_routes():
    return {
        "probe_failure": "/index.html",
        "frontend_access": "/reports/:assessmentId",
        "probe_with_query": "/unmatched",
        "frontend_source_trace_access": "/api/me",
        "frontend_source_unmatched_route": "/unmatched",
        "frontend_source_unsampled_trace_access": "/api/me",
        "frontend_source_invalid_trace_sampled": "/api/me",
        "frontend_source_invalid_trace": "/api/me",
        "frontend_access_success": "/reports",
        "frontend_source_root_success": "/",
        "frontend_browser_root_with_duration": "/",
        "frontend_source_client_error": "/",
        "frontend_source_client_errors_endpoint": "/api/telemetry/client-errors",
        "frontend_report_route": "/reports/:assessmentId",
        "frontend_source_access": "/reports/:assessmentId",
        "frontend_source_access_invalid_timings": "/reports/:assessmentId",
        "frontend_other": "/reports/:assessmentId",
    }


def expected_safe_context(cluster):
    if cluster != "oracle":
        actor = "usr_0123456789abcdef0123456789abcdef"
        return {
            "personal_fields_json": {"route": "/predict"},
            "sensitive_json_array": {"route": "/predict", "trace_id": TRACE_ID,
                                     "span_id": SPAN_ID,
                                     "actor_id": actor},
            "sensitive_clinical_object": {"route": "/predict", "trace_id": TRACE_ID,
                                          "span_id": SPAN_ID,
                                          "actor_id": actor},
            "personal_fields_logfmt": {"route": "/predict"},
            "unquoted_multiword_sensitive": {"route": "/predict", "trace_id": TRACE_ID,
                                              "span_id": SPAN_ID, "actor_id": actor},
            "unquoted_comma_multiword_sensitive": {
                "route": "/predict", "trace_id": TRACE_ID,
                "span_id": SPAN_ID, "actor_id": actor,
            },
            "complex_sensitive_array": {"route": "/predict", "trace_id": TRACE_ID,
                                         "span_id": SPAN_ID, "actor_id": actor},
            "json_malformed_safe_tokens": {"route": "/predict"},
            "unknown_level_fallback": {"route": "/predict"},
            "ai_completion": {"route": "/predict", "trace_id": TRACE_ID,
                              "span_id": SPAN_ID},
            "ai_completion_error": {"route": "/predict", "trace_id": TRACE_ID,
                                    "span_id": SPAN_ID},
            "ai_completion_error_unapproved_category": {
                "route": "/predict", "trace_id": TRACE_ID, "span_id": SPAN_ID,
            },
            "ai_readiness_4xx": {"route": "/ready"},
            "ai_readiness_5xx": {"route": "/ready"},
            "ai_readiness_exception": {"route": "/ready"},
            "ai_readiness_absolute_exception_path": {"route": "/ready"},
            "ai_readiness_4xx_level": {"route": "/ready"},
            "ai_readiness_5xx_level": {"route": "/ready"},
        }
    actor = "usr_0123456789abcdef0123456789abcdef"
    return {
        "unmatched_format": {"trace_id": TRACE_ID},
        "spring_boot_warn": {"trace_id": TRACE_ID, "span_id": SPAN_ID,
                             "actor_id": actor},
        "spring_boot_error": {"trace_id": TRACE_ID, "span_id": SPAN_ID,
                              "actor_id": actor},
        "backend_spring_startup": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_4xx": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_redacted_mdc": {
            "route": "/api/me", "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_request_completion_missing_source_level": {
            "route": "/api/me", "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_request_completion_missing_source_level_5xx": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_anonymous_actor_shape": {
            "route": "/api/me", "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_request_completion_authenticated_actor_shape": {
            "route": "/api/me", "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_operational_doctor_deactivated": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_doctor_deactivated_partial_count": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_admin_notification_counts": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_admin_notification_zero_count": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_admin_notification_invalid_total": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_admin_notification_failure": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_invitation_email_sent": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_invitation_email_failure": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_bootstrap_skipped": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_bootstrap_issued": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_bootstrap_failure": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_bootstrap_invalid_exception_details": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_access_audit_write_failure": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_access_audit_invalid_enums": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_operational_audit_resource_id_failure": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_client_errors_endpoint": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_event": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_api_server_error": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_failed_trace_valid": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
            "failed_trace_id": FAILED_TRACE_ID,
        },
        "backend_client_error_failed_trace_zero": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_failed_trace_uppercase": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_failed_trace_malformed": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_invalid_type": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_invalid_kind_route": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_unknown_actor": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID,
        },
        "backend_client_error_onboarding_route": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_client_error_account_route": {
            "route": "/api/telemetry/client-errors", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_5xx": {
            "route": "/api/assessments/{assessmentId}/report/send",
            "trace_id": TRACE_ID, "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_5xx_after_sensitive_tail": {
            "route": "/api/assessments/{assessmentId}/report/send",
            "trace_id": TRACE_ID, "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_exception": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_invalid_exception_details": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_request_completion_unstructured_name_medical": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_unclassified_safe_context": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "unknown_level_fallback": {
            "route": "/api/assessments/{assessmentId}",
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
        },
        "backend_bounded_exception": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_framework_request_failure_context": {
            "route": "/api/assessments/{assessmentId}",
            "trace_id": TRACE_ID, "span_id": SPAN_ID, "actor_id": actor,
        },
        "backend_framework_suppressed_context": {
            "route": "/unmatched", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
            "backend_absolute_exception_path": {
                "trace_id": TRACE_ID, "span_id": SPAN_ID, "actor_id": actor,
            },
            "backend_absolute_audit_path": {
                "trace_id": TRACE_ID, "span_id": SPAN_ID, "actor_id": actor,
            },
        "backend_audit": {"trace_id": TRACE_ID, "span_id": SPAN_ID},
        "backend_mop_followup_validated": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_mop_followup_violation_before": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_mop_followup_violation_after": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_mop_report_validated": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_mop_report_violation": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_identity_provider_refused": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "backend_access_denied": {
            "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "personal_fields_json": {"route": "/api/me"},
        "sensitive_json_array": {
            "route": "/api/me", "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "sensitive_clinical_object": {
            "route": "/api/me", "trace_id": TRACE_ID, "span_id": SPAN_ID,
            "actor_id": actor,
        },
        "personal_fields_logfmt": {"route": "/api/assessments/{assessmentId}"},
        "unquoted_multiword_sensitive": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "unquoted_comma_multiword_sensitive": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "complex_sensitive_array": {
            "route": "/api/assessments/{assessmentId}", "trace_id": TRACE_ID,
            "span_id": SPAN_ID, "actor_id": actor,
        },
        "json_malformed_safe_tokens": {"route": "/api/me"},
    }


def expected_spring_logger(line):
    if not line.startswith("2026-12-15T12:34:56.789+02:00 "):
        return None
    return next((logger for logger in SPRING_BOOT_LOGGERS
                 if f" {logger} : " in line), None)


def dashboard_5xx_patterns():
    dashboard = json.loads((ROOT / "clusters/oracle/observability/dashboards/app-logs-triage.json").read_text())
    panels = {panel["id"]: panel for panel in dashboard["panels"]}
    patterns = []
    for panel_id in (2, 5):
        expr = panels[panel_id]["targets"][0]["expr"]
        match = re.search(r'\|~ "((?:\\.|[^"\\])*)"', expr)
        if not match:
            raise RuntimeError(f"Dashboard panel {panel_id} lost its 5xx line filter")
        patterns.append(re.compile(match.group(1)))
    return patterns


def dashboard_error_level_pattern():
    dashboard = json.loads((ROOT / "clusters/oracle/observability/dashboards/app-logs-triage.json").read_text())
    panels = {panel["id"]: panel for panel in dashboard["panels"]}
    pattern = re.compile(r"(?i)^(error|fatal|critical)$")
    expected_filter = '| level=~"(?i)^(error|fatal|critical)$"'
    for panel_id in (1, 4, 6):
        expression = panels[panel_id]["targets"][0]["expr"]
        if expected_filter not in expression:
            raise RuntimeError(f"Dashboard panel {panel_id} must filter by structured severity")
        if "(?i)(error|exception|fatal|critical|traceback|panic)" in expression:
            raise RuntimeError(f"Dashboard panel {panel_id} still counts arbitrary error words")
    return pattern


def runtime_dashboard_severity_filters():
    dashboard = json.loads((ROOT / "clusters/oracle/observability/dashboards/app-runtime.json").read_text())
    panels = {panel["id"]: panel for panel in dashboard["panels"]}
    expected = {
        108: '| level=~"(?i)^(error|fatal|critical)$"',
        109: '| level=~"(?i)^(error|fatal|critical)$"',
        124: '| level=~"(?i)^warn$"',
        125: '| level=~"(?i)^warn$"',
    }
    for panel_id, filter_text in expected.items():
        expression = panels[panel_id]["targets"][0]["expr"]
        if filter_text not in expression:
            raise RuntimeError(f"Runtime dashboard panel {panel_id} must use structured severity")
        if '|~ "(?i)' in expression:
            raise RuntimeError(f"Runtime dashboard panel {panel_id} must not infer severity from text")


def frontend_histogram_dashboard():
    dashboard = json.loads(
        (ROOT / "clusters/oracle/observability/dashboards/prediction-telemetry.json").read_text()
    )
    panel = next(panel for panel in dashboard["panels"] if panel["id"] == 6)
    request_target = panel["targets"][0]
    if request_target.get("datasource", {}).get("uid") != "prometheus":
        raise RuntimeError("Frontend request histogram must query Prometheus")
    expression = request_target["expr"]
    if "loki_process_custom_frontend_request_duration_seconds_bucket" not in expression:
        raise RuntimeError("Frontend latency panel must query the bounded Alloy histogram")
    if "sum by (le, namespace, app, route)" not in expression:
        raise RuntimeError("Frontend latency histogram must aggregate by app, route, and namespace")
    if "user_id" in expression or "trace_id" in expression or "actor_id" in expression:
        raise RuntimeError("Frontend latency histogram query must not use identifier labels")
    if panel["targets"][1].get("datasource", {}).get("uid") != "loki":
        raise RuntimeError("Frontend upstream timing must remain a Loki log sample")


def frontend_fallback_dashboard():
    dashboard = json.loads(
        (ROOT / "clusters/oracle/observability/dashboards/app-logs-triage.json").read_text()
    )
    panel = next(
        (panel for panel in dashboard["panels"] if panel["id"] == 10), None
    )
    if not panel or panel.get("title") != "Frontend parser fallbacks by type":
        raise RuntimeError(
            "Log triage dashboard must show frontend fallback counts by type"
        )
    target = panel["targets"][0]
    if target.get("datasource", {}).get("uid") != "prometheus":
        raise RuntimeError("Frontend fallback count must query Prometheus")
    expression = target.get("expr", "")
    if "loki_process_custom_frontend_unclassified_log_records_total" not in expression:
        raise RuntimeError("Frontend fallback panel must query the bounded Alloy counter")
    if "sum by (reason)" not in expression:
        raise RuntimeError(
            "Frontend fallback panel must separate access and log parser reasons"
        )
    if any(label not in expression for label in (
        'cluster=~"$cluster"', 'namespace=~"$namespace"', 'app=~"$app"',
    )):
        raise RuntimeError("Frontend fallback panel must respect the dashboard selectors")


def environment_dashboard_filters():
    expected_options = {
        "Production": "^(disease-prediction-prod|production)$",
        "Development": "^(disease-prediction|disease-prediction-dev|development)$",
        "All": (
            "^(disease-prediction|disease-prediction-dev|disease-prediction-prod|"
            "development|production)$"
        ),
    }
    environment_matcher = '$' + '{environment:raw}'
    for filename in (
        "app-logs-triage.json", "prediction-telemetry.json", "application-traces.json",
    ):
        dashboard = json.loads(
            (ROOT / "clusters/oracle/observability/dashboards" / filename).read_text()
        )
        variables = dashboard.get("templating", {}).get("list", [])
        environment = next((v for v in variables if v.get("name") == "environment"), None)
        if not environment or environment.get("type") != "custom":
            raise RuntimeError(f"{filename}: environment must be a fixed custom selector")
        options = {o.get("text"): o.get("value") for o in environment.get("options", [])}
        if options != expected_options:
            raise RuntimeError(
                f"{filename}: environment options must map to app namespaces and trace attributes"
            )
        if environment.get("current") != {
            "selected": True,
            "text": "Production",
            "value": expected_options["Production"],
        }:
            raise RuntimeError(f"{filename}: Production must be the default environment")
        if environment.get("multi") or environment.get("includeAll"):
            raise RuntimeError(f"{filename}: environment values must remain finite and single-select")

        panels = {p["id"]: p for p in dashboard.get("panels", [])}
        if filename == "app-logs-triage.json":
            for panel_id in (1, 2, 3, 4, 5, 6, 8, 10, 11):
                panel = panels.get(panel_id)
                if not panel or not panel.get("targets"):
                    raise RuntimeError(f"Log triage panel {panel_id} is missing")
                if any(environment_matcher not in t.get("expr", "")
                       for t in panel["targets"]):
                    raise RuntimeError(
                        f"Log triage panel {panel_id} must filter by environment"
                    )
            namespace = next(v for v in variables if v.get("name") == "namespace")
            if environment_matcher not in namespace.get("query", ""):
                raise RuntimeError("Log triage namespace choices must follow Environment")
            backend_unknown = panels[11]["targets"][0].get("expr", "")
            if (
                '|= "unclassified application event"' not in backend_unknown
                or "sum by (level)" not in backend_unknown
                or "?P<level>TRACE|DEBUG|INFO|WARN|ERROR|FATAL|CRITICAL|UNKNOWN"
                not in backend_unknown
            ):
                raise RuntimeError(
                    "Backend fallback panel must group the fixed marker by bounded severity"
                )
            for panel_id in (7, 9):
                description = panels[panel_id].get("description", "").lower()
                if "does not carry namespace" not in description:
                    raise RuntimeError(
                        f"Log triage panel {panel_id} must disclose its environment-wide scope"
                    )
        elif filename == "prediction-telemetry.json":
            # Application panels are environment-scoped. The shared CNPG panels
            # intentionally remain cluster-wide and are explained in the dashboard.
            for panel_id in (1, 2, 3, 4, 5, 6, 7, 12, 13, 14, 15, 16):
                panel = panels.get(panel_id)
                if not panel or not panel.get("targets"):
                    raise RuntimeError(f"Telemetry panel {panel_id} is missing")
                if any(environment_matcher not in t.get("expr", "")
                       for t in panel["targets"]):
                    raise RuntimeError(
                        f"Telemetry panel {panel_id} must filter by environment"
                    )
            for panel_id in (8, 9, 10, 11):
                for target in panels[panel_id].get("targets", []):
                    if environment_matcher in target.get("expr", ""):
                        raise RuntimeError(
                            f"Shared PostgreSQL panel {panel_id} must stay cluster-wide"
                        )
        else:
            panel = panels.get(1)
            if not panel or panel.get("type") != "table" or not panel.get("targets"):
                raise RuntimeError("Application Traces must contain a trace table")
            target = panel["targets"][0]
            query = target.get("query", "")
            if (
                target.get("queryType") != "traceqlSearch"
                or target.get("tableType") != "traces"
                or environment_matcher not in query
                or 'resource.service.name = "backend"' not in query
                or "kind = server" not in query
            ):
                raise RuntimeError(
                    "Trace table must search backend server roots by selected environment"
                )


def priority_flood_cases(cluster):
    # One independent process copy per case gives each scenario fresh token
    # buckets while all scenarios share the pinned Alloy runtime.
    spring_info = SPRING_BOOT_PREFIX.format(level=" INFO") + "background-event"
    if cluster == "oracle":
        return {
            "backend_warn_priority": (
                "backend", "disease-prediction-prod", spring_info,
                SPRING_BOOT_PREFIX.format(level=" WARN") +
                'audit failure text="fever-canary" email="alice-canary@example.invalid"',
                "WARN",
            ),
            "backend_error_priority": (
                "backend", "disease-prediction-prod", spring_info,
                SPRING_BOOT_PREFIX.format(level="ERROR") +
                'prediction failed text="fever-canary" patient_id=patient-canary',
                "ERROR",
            ),
            "backend_request_completion_5xx_priority": (
                "backend", "disease-prediction-prod", spring_info,
                SPRING_BOOT_PREFIX.format(level="ERROR") +
                "Request completed method=POST "
                "route=/api/assessments/{assessmentId}/report/send status=503 duration_ms=91",
                "status=503",
            ),
            "backend_framework_request_failure_priority": (
                "backend", "disease-prediction-prod", spring_info,
                SPRING_BOOT_FAILURE_PREFIX.format(level="ERROR") +
                "Request failed family=spring-web method=POST "
                "route=/api/assessments/{assessmentId} status=503 "
                "type=java.lang.IllegalStateException "
                "location=com.diseaseprediction.AssessmentService:42",
                "location=com.diseaseprediction.AssessmentService:42",
            ),
            "backend_json_request_5xx_priority": (
                "backend", "disease-prediction-prod", spring_info,
                '{"clinical":{"diagnosis":"fever-canary"},'
                '"route":"/api/assessments/{assessmentId}","method":"POST",'
                '"status":503,"duration_ms":91,"error_category":"request_exception",'
                f'"trace_id":"{TRACE_ID}","span_id":"{SPAN_ID}"}}',
                '"status":503',
            ),
            "frontend_5xx_priority": (
                "frontend", "disease-prediction-prod",
                DEV_PREFIX + '"GET /reports HTTP/1.1" 200 123 "browser"',
                DEV_PREFIX + '"POST /reports/:assessmentId HTTP/1.1" '
                '503 123 "alice-canary@example.invalid" "bearer-canary" "fever-canary"',
                "status=503",
            ),
            "frontend_source_5xx_priority": (
                "frontend", "disease-prediction-prod",
                '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /reports HTTP/1.1" 200 123 request_time_s=0.010 "-"',
                '- - - [14/Dec/2026:12:34:56 +0000] '
                '"POST /reports/:assessmentId HTTP/1.1" 503 123 '
                f'request_time_s=0.012 trace_id={TRACE_ID} trace_sampled=true '
                '"alice-canary@example.invalid bearer-canary fever-canary" '
                'upstream_status=503 upstream_time_s=0.011',
                "status=503",
            ),
            "frontend_sampled_trace_priority": (
                "frontend", "disease-prediction-prod",
                '- - - [14/Dec/2026:12:34:56 +0000] '
                '"GET /reports HTTP/1.1" 200 123 request_time_s=0.010 "-"',
                '- - - [14/Dec/2026:12:34:56 +0000] '
                '"POST /api/assessments HTTP/1.1" 201 123 '
                f'request_time_s=0.121 trace_id={TRACE_ID} trace_sampled=true '
                '"alice-canary@example.invalid bearer-canary fever-canary" '
                'upstream_status=201 upstream_time_s=0.120',
                "trace_sampled=true",
            ),
            "frontend_nginx_warn_priority": (
                "frontend", "disease-prediction-prod",
                DEV_PREFIX + '"GET /normal-event HTTP/1.1" 200 123 "browser"',
                '2026/12/15 12:34:56 [warn] 8#8: *123 upstream failed, '
                'client: 192.0.2.10, request: "GET /private-path-canary?query-canary '
                'HTTP/1.1", upstream: "http://example.invalid/private-path-canary"',
                "nginx [warn] [details redacted]",
            ),
        }
    normal_ai = (
        "INFO: request completed method=POST route=/predict status=200 "
        "error=false background-event"
    )
    return {
        "ai_5xx_priority": (
            "ai", "disease-prediction-prod", normal_ai,
            'ERROR: request completed method=POST route=/predict status=500 '
            'error=true patient_id=patient-canary text="fever-canary"',
            "status=500",
        ),
        "ai_disease_lookup_5xx_priority": (
            "ai", "disease-prediction-prod", normal_ai,
            'ERROR: request completed method=GET route=/diseases/{name} status=500 '
            'error=true patient_id=patient-canary text="fever-canary"',
            "status=500",
        ),
        "ai_json_request_5xx_priority": (
            "ai", "disease-prediction-prod", normal_ai,
            '{"clinical":{"diagnosis":"fever-canary"},"route":"/predict",'
            '"method":"POST","status":503,"duration_ms":91,"error":true,'
            '"error_category":"handled_server_error",'
            f'"trace_id":"{TRACE_ID}","span_id":"{SPAN_ID}"}}',
            '"status":503',
        ),
        "ai_error_priority": (
            "ai", "disease-prediction-prod", normal_ai,
            'ERROR: ASGI operation failed type=RuntimeError location=api.py:123',
            "ASGI operation failed",
        ),
        "ai_uvicorn_access_5xx_priority": (
            "ai", "disease-prediction-prod", normal_ai,
            'INFO:  192.0.2.10:12345 - "GET /private-path-canary?query-canary '
            'HTTP/1.1" 503 Service Unavailable',
            "status=503",
        ),
    }


def test_priority_survives_normal_budget(cluster, pipeline, image):
    marker = 'loki.process "application_logs" {'
    base_cases = priority_flood_cases(cluster)
    namespaces = ("disease-prediction-prod", "disease-prediction" if cluster == "oracle"
                 else "disease-prediction-dev")
    cases = {
        f"{environment}_{case}": (app, namespace, normal, priority, marker_text)
        for environment, namespace in zip(("production", "development"), namespaces)
        for case, (app, _, normal, priority, marker_text) in base_cases.items()
    }
    components = []
    with tempfile.TemporaryDirectory(prefix="log-priority-") as temp:
        directory = pathlib.Path(temp)
        directory.chmod(0o755)
        for case, (app, namespace, normal, priority, _) in cases.items():
            fixture = directory / f"{case}.log"
            # A burst of five normal lines can pass. The rest exhaust the
            # bucket before the independently reserved priority token is used.
            lines = [normal] * 12
            if case.endswith("frontend_sampled_trace_priority"):
                # An unsampled request must stay in the normal bucket and be
                # dropped after its budget is exhausted.
                lines.append(priority.replace("trace_sampled=true", "trace_sampled=false"))
            lines.append(priority)
            fixture.write_text("\n".join(lines) + "\n")
            fixture.chmod(0o644)
            process = pipeline.replace(marker, f'loki.process "{case}" {{', 1)
            process = re.sub(r"forward_to = \[[^]]+\]",
                             f"forward_to = [loki.echo.{case}.receiver]", process, count=1)
            components += [process, f'loki.echo "{case}" {{}}\n',
                f'loki.source.file "{case}" {{\n'
                f'  targets = [{{"__path__" = "/fixtures/{case}.log", '
                f'"app" = "{app}", "container" = "{app}", '
                f'"namespace" = "{namespace}"}}]\n'
                f'  forward_to = [loki.process.{case}.receiver]\n}}\n']
        test_config = directory / "config.alloy"
        test_config.write_text("\n".join(components))
        test_config.chmod(0o644)
        name = f"log-priority-{cluster}-{uuid.uuid4().hex[:8]}"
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
                if all(any(marker_text in line for line in entries.get(case, []))
                       for case, (_, _, _, _, marker_text) in cases.items()):
                    if len(re.findall(r'loki_process_dropped_lines_total\{[^}]*reason="ratelimit_drop_stage"',
                                      metrics)) >= len(cases):
                        break
            errors = []
            for case, (_, _, _, _, marker_text) in cases.items():
                lines = entries.get(case, [])
                priority_lines = [line for line in lines if marker_text in line]
                normal_lines = [line for line in lines if marker_text not in line]
                # Some tokens can refill during processing on slower runners.
                if not 5 <= len(normal_lines) < 12:
                    errors.append(f"{case}: expected a bounded normal burst, got {len(normal_lines)}")
                if len(priority_lines) != 1:
                    errors.append(f"{case}: reserved priority line did not survive the normal flood; observed={lines!r}")
                if any(canary in line for line in lines for canary in CANARIES):
                    errors.append(f"{case}: sensitive canary survived priority processing")
                dropped = re.search(
                    rf'^loki_process_dropped_lines_total\{{[^}}]*component_id="loki.process.{case}"'
                    rf'[^}}]*reason="ratelimit_drop_stage"[^}}]*\}} ([1-9][0-9]*)$',
                    metrics, re.MULTILINE)
                if not dropped:
                    observed = [line for line in metrics.splitlines()
                                if "loki_process_dropped_lines" in line]
                    errors.append(f"{case}: normal bucket drop metric missing: {observed}")
            if errors:
                raise RuntimeError(f"{cluster}: " + "; ".join(errors))
            print(f"{cluster}: {len(cases)} production/development normal-budget saturation "
                  "and priority-retention cases passed")
        finally:
            command("docker", "stop", "-t", "5", name, check=False)


def main():
    dashboard_patterns = dashboard_5xx_patterns()
    dashboard_error_pattern = dashboard_error_level_pattern()
    runtime_dashboard_severity_filters()
    frontend_histogram_dashboard()
    frontend_fallback_dashboard()
    environment_dashboard_filters()
    test_loki_level_discovery()
    test_failed_trace_derived_field()
    error_cases = {"probe_failure", "frontend_access", "frontend_source_access",
                   "frontend_source_access_invalid_timings", "frontend_source_trace_access",
                   "frontend_source_unmatched_route",
                   "frontend_source_unsampled_trace_access",
                   "frontend_source_invalid_trace_sampled",
                   "frontend_source_invalid_trace", "frontend_other",
                   "backend_request_completion_5xx", "ai_access", "ai_failed_probe",
                   "sensitive_clinical_object",
                   "backend_request_completion_exception",
                   "backend_request_completion_invalid_exception_details",
                   "ai_completion_error", "ai_completion_error_unapproved_category",
                   "ai_readiness_5xx", "ai_readiness_exception",
                   "ai_readiness_absolute_exception_path",
                   "ai_readiness_5xx_level"}
    success_cases = {"frontend_access_success", "frontend_source_root_success",
                     "frontend_browser_root_with_duration",
                     "frontend_source_client_error", "frontend_report_route",
                     "frontend_source_client_errors_endpoint",
                     "probe_with_query",
                     "backend_request_completion_4xx", "backend_client_errors_endpoint",
                     "backend_request_completion_redacted_mdc",
                     "backend_client_error_event", "backend_client_error_api_server_error",
                     "backend_client_error_invalid_type",
                     "backend_client_error_failed_trace_uppercase",
                     "backend_client_error_failed_trace_malformed",
                     "backend_client_error_failed_trace_valid",
                     "backend_client_error_failed_trace_zero",
                     "backend_client_error_invalid_kind_route",
                     "backend_client_error_unknown_actor",
                     "ai_completion",
                     "ai_readiness_4xx", "ai_readiness_4xx_level"}
    fail_closed_cases = {"frontend_malformed", "frontend_lowercase", "frontend_custom_uppercase",
                         "frontend_custom_method", "frontend_no_protocol", "frontend_unquoted",
                         "frontend_unrecognized_dynamic_route"}
    error_methods = {"frontend_error_custom_method": "CUSTOM-METHOD",
                     "frontend_error_custom_underscore": "CUSTOM_METHOD"}
    frontend_errors = {"frontend_error", "frontend_emerg", "frontend_error_custom_method",
                       "frontend_error_custom_underscore", "frontend_error_malformed_request",
                       "frontend_error_unquoted_request", "frontend_error_directory"}
    frontend_unknown = {"frontend_missing_prefix", "frontend_broken_timestamp", "frontend_body", "frontend_credential"}
    frontend_fallback_reasons = {
        **{case: "access" for case in fail_closed_cases},
        **{case: "log" for case in frontend_unknown},
    }
    for cluster in ("oracle", "proxmox"):
        test_recreate_strategy(cluster)
        config, image = rendered_config(cluster)
        marker = 'loki.process "application_logs" {'
        if config.count(marker) != 1:
            raise RuntimeError(f"{cluster}: cannot locate unique rendered processing pipeline")
        pipeline = marker + config.split(marker, 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        if pipeline.count("forward_to = ") != 1:
            raise RuntimeError(f"{cluster}: unexpected rendered processing destinations")
        test_kubernetes_source_normalization(cluster, pipeline, image)
        all_cases = test_cases(cluster) | extra_cases(cluster)
        # Keep the isolated pipeline fixtures within Alloy's deployment memory limit.
        batch_size = 8
        case_items = list(all_cases.items())
        batch_count = (len(case_items) + batch_size - 1) // batch_size
        for batch_index, offset in enumerate(range(0, len(case_items), batch_size), start=1):
            cases = dict(case_items[offset:offset + batch_size])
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
                        f'"namespace" = "synthetic", '
                        f'"pod" = "pod-private-path-canary", '
                        f'"pod_uid" = "550e8400-e29b-41d4-a716-446655440000", '
                        f'"private" = "patient-canary", '
                        f'"service_version" = "fever-canary"}}]\n'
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
                    entries, metadata, labels, metrics = {}, {}, {}, ""
                    for _ in range(40):
                        time.sleep(0.5)
                        result = command("docker", "logs", name, check=False)
                        entries = echo_entries(result.stdout + result.stderr)
                        metadata = echo_structured_metadata(result.stdout + result.stderr)
                        labels = echo_label_sets(result.stdout + result.stderr)
                        try:
                            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2) as r:
                                metrics = r.read().decode()
                        except (OSError, urllib.error.URLError, http.client.HTTPException):
                            pass
                        if all((case in entries) if reason is None else
                               bool(re.search(rf'^loki_process_dropped_lines_total\{{[^\n]*'
                                              rf'component_id="loki.process.{case}"[^\n]*'
                                              rf'reason="{reason}"[^\n]*\}} 1$', metrics, re.MULTILINE))
                               for case, (_, _, _, reason) in cases.items()):
                            break
                    errors = []
                    expected_levels = expected_log_levels(cluster)
                    safe_context = expected_safe_context(cluster)
                    for case, (_, input_line, expected, reason) in cases.items():
                        lines = entries.get(case, [])
                        metadata_entries = metadata.get(case, [])
                        label_entries = labels.get(case, [])
                        if reason is not None:
                            found = re.search(rf'^loki_process_dropped_lines_total\{{[^\n]*'
                                              rf'component_id="loki.process.{case}"[^\n]*'
                                              rf'reason="{reason}"[^\n]*\}} 1$', metrics, re.MULTILINE)
                            if lines or not found:
                                errors.append(f"{case}: expected one {reason} drop and no output")
                            continue
                        if cluster == "oracle":
                            fallback_samples = [
                                sample for sample in metrics.splitlines()
                                if sample.startswith(
                                    "loki_process_custom_frontend_unclassified_log_records_total{"
                                ) and f'component_id="loki.process.{case}"' in sample
                            ]
                            expected_fallback_reason = frontend_fallback_reasons.get(case)
                            if expected_fallback_reason is None:
                                if fallback_samples:
                                    errors.append(
                                        f"{case}: non-placeholder frontend record incremented fallback counter"
                                    )
                            elif len(fallback_samples) != 1:
                                errors.append(
                                    f"{case}: expected one frontend fallback counter sample, "
                                    f"got {fallback_samples!r}"
                                )
                            else:
                                sample = fallback_samples[0]
                                labels_text = re.search(r"\{([^}]*)\}", sample)
                                metric_labels = dict(re.findall(
                                    r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"',
                                    labels_text.group(1) if labels_text else "",
                                ))
                                if (metric_labels.get("reason") != expected_fallback_reason
                                        or metric_labels.get("app") != "frontend"
                                        or metric_labels.get("namespace") != "synthetic"
                                        or metric_labels.get("container") != "frontend"):
                                    errors.append(
                                        f"{case}: fallback metric labels were not bounded to the "
                                        f"expected values: {sample!r}"
                                    )
                                allowed_metric_labels = {
                                    "component_id", "component_path", "app", "container",
                                    "namespace", "reason",
                                }
                                if set(metric_labels) - allowed_metric_labels:
                                    errors.append(
                                        f"{case}: fallback metric has unbounded labels: {sample!r}"
                                    )
                                if any(canary in sample for canary in CANARIES):
                                    errors.append(
                                        f"{case}: fallback metric contains a private canary"
                                    )
                                if float(sample.rsplit(" ", 1)[1]) != 1:
                                    errors.append(
                                        f"{case}: fallback counter did not increment exactly once"
                                    )
                        if len(lines) != 1:
                            errors.append(f"{case}: expected one output, got {len(lines)}")
                            continue
                        line = lines[0]
                        expected_dependency_event = {
                            "ai_loading_weights": "INFO: model initialization event=weights_loaded",
                            "ai_dependency_future_warning": "WARN: dependency warning source=spacy",
                            "ai_dependency_future_warning_prefixed": "WARN: dependency warning source=spacy",
                        }.get(case)
                        if expected_dependency_event is not None and line != expected_dependency_event:
                            errors.append(
                                f"{case}: dependency output was not normalized to its fixed event"
                            )
                        if case in {"personal_fields_json", "sensitive_json_array",
                                    "sensitive_clinical_object"}:
                            if "<no value>" in line:
                                errors.append(f"{case}: formatter emitted an undefined field")
                            try:
                                json.loads(line)
                            except json.JSONDecodeError as error:
                                errors.append(f"{case}: redacted JSON record became invalid: {error}: {line!r}")
                        if any(canary in line for canary in CANARIES):
                            errors.append(f"{case}: sensitive canary survived")
                        if case.startswith("backend_client_error_failed_trace_") and (
                            "failed_trace_id" in line
                        ):
                            errors.append(
                                f"{case}: failed-trace context must stay out of the log line"
                            )
                        if case == "json_malformed_safe_tokens" and any(
                            value in line for value in (
                                "POSTER", "5039", "42.5", TRACE_ID + "f", SPAN_ID + "0",
                            )
                        ):
                            errors.append(
                                f"{case}: malformed JSON token was retained as safe context"
                            )
                        if case in fail_closed_cases and line != "[unrecognized frontend access record]":
                            errors.append(f"{case}: unrecognized access line did not fail closed")
                        if case in frontend_errors:
                            error_level = "emerg" if case == "frontend_emerg" else "error"
                            if line != f"nginx [{error_level}] [details redacted]":
                                errors.append(f"{case}: frontend error details did not fail closed")
                        if case in frontend_unknown and line != "[unrecognized frontend log record]":
                            errors.append(f"{case}: unknown frontend line did not fail closed")
                        if case in error_methods and error_methods[case] in line:
                            errors.append(f"{case}: error request method survived")
                        if any(value not in line for value in expected):
                            missing = [value for value in expected if value not in line]
                            errors.append(f"{case}: useful fields {missing!r} did not survive: {line!r}")
                        if case == "unknown_level_fallback" and not line.startswith("UNKNOWN:"):
                            errors.append(
                                f"{case}: an unparsed source level must use the UNKNOWN prefix: {line!r}"
                            )
                        if len(label_entries) != 1:
                            errors.append(
                                f"{case}: expected one Loki label set, got {len(label_entries)}"
                            )
                        else:
                            emitted_labels = parse_echo_labels(label_entries[0])
                            expected_labels = {
                                "cluster": cluster,
                                "namespace": "synthetic",
                                "app": cases[case][0],
                                "container": cases[case][0],
                            }
                            if emitted_labels != expected_labels:
                                errors.append(
                                    f"{case}: expected only bounded service labels "
                                    f"{expected_labels!r}, got {emitted_labels!r}"
                                )
                            if "pod" in emitted_labels or "pod_uid" in emitted_labels:
                                errors.append(f"{case}: pod identity must not be a Loki label")
                            if any(canary in json.dumps(emitted_labels) for canary in CANARIES):
                                errors.append(f"{case}: synthetic pod or private label survived")
                        if cluster == "oracle" and case in {
                            "frontend_source_trace_access", "frontend_source_unmatched_route",
                            "frontend_browser_root_with_duration",
                            "frontend_source_client_errors_endpoint",
                        }:
                            histogram = [
                                line for line in metrics.splitlines()
                                if line.startswith(
                                    "loki_process_custom_frontend_request_duration_seconds_"
                                )
                            ]
                            if not histogram:
                                errors.append("frontend request histogram was not exported")
                            observed_routes = set()
                            for sample in histogram:
                                label_text = re.search(r"\{([^}]*)\}", sample)
                                metric_labels = dict(re.findall(
                                    r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"',
                                    label_text.group(1) if label_text else "",
                                ))
                                expected_metric_labels = {
                                    "app": "frontend", "namespace": "synthetic"
                                }
                                if any(metric_labels.get(key) != value
                                       for key, value in expected_metric_labels.items()):
                                    errors.append(
                                        "frontend histogram must use the validated app and namespace "
                                        f"labels: {sample!r}"
                                    )
                                route = metric_labels.get("route")
                                if route not in set(expected_frontend_routes().values()):
                                    errors.append(f"frontend histogram has a noncanonical route: {sample!r}")
                                elif route:
                                    observed_routes.add(route)
                                allowed_label_keys = {
                                    "app", "namespace", "route", "le", "component_id", "component_path"
                                }
                                if set(metric_labels) - allowed_label_keys:
                                    errors.append(f"frontend histogram has extra labels: {sample!r}")
                                if any(key in metric_labels for key in (
                                    "trace_id", "span_id", "actor_id", "user_id", "container",
                                    "filename", "pod", "pod_uid", "private", "service_version"
                                )):
                                    errors.append(
                                        f"frontend histogram contains an identifier or extra dimension: {sample!r}"
                                    )
                                if any(canary in sample for canary in CANARIES):
                                    errors.append("frontend histogram contains a synthetic private canary")
                            expected_route = {
                                "frontend_source_trace_access": "/api/me",
                                "frontend_source_unmatched_route": "/unmatched",
                                "frontend_browser_root_with_duration": "/",
                                "frontend_source_client_errors_endpoint": "/api/telemetry/client-errors",
                            }[case]
                            if expected_route not in observed_routes:
                                errors.append(
                                    "frontend histogram did not preserve the expected canonical "
                                    f"{expected_route} route for {case}"
                                )
                            expected_duration = {
                                "frontend_source_trace_access": 0.0123,
                                "frontend_source_unmatched_route": 0.0123,
                                "frontend_browser_root_with_duration": 0.012,
                                "frontend_source_client_errors_endpoint": 0.006,
                            }[case]
                            count_samples = [sample for sample in histogram
                                             if sample.startswith(
                                                 "loki_process_custom_frontend_request_duration_seconds_count{")
                                             and f'component_id="loki.process.{case}"' in sample]
                            sum_samples = [sample for sample in histogram
                                           if sample.startswith(
                                               "loki_process_custom_frontend_request_duration_seconds_sum{")
                                           and f'component_id="loki.process.{case}"' in sample]
                            if len(count_samples) != 1 or float(count_samples[0].rsplit(" ", 1)[1]) != 1:
                                errors.append(
                                    f"frontend histogram did not count exactly one request for {case}"
                                )
                            if (len(sum_samples) != 1
                                    or not math.isclose(
                                        float(sum_samples[0].rsplit(" ", 1)[1]),
                                        expected_duration,
                                        rel_tol=0,
                                        abs_tol=1e-12,
                                    )):
                                errors.append(
                                    f"frontend histogram did not sum the validated duration "
                                    f"for {case}: {sum_samples!r}"
                                )
                        if cluster == "oracle" and case in {
                            "probe_current_nginx_format", "probe_nginx_unsampled_trace_format"
                        }:
                            if any(line.startswith(
                                "loki_process_custom_frontend_request_duration_seconds_"
                            ) and f'component_id="loki.process.{case}"' in line
                                   for line in metrics.splitlines()):
                                errors.append("successful current-format kube probe entered the frontend histogram")
                        if case in error_cases and not all(pattern.search(line) for pattern in dashboard_patterns):
                            errors.append(f"{case}: dashboard 5xx filters missed the sanitized record")
                        if case in success_cases and any(pattern.search(line) for pattern in dashboard_patterns):
                            errors.append(f"{case}: dashboard 5xx filters matched a success")
                        if case in expected_levels:
                            expected_metadata = {"level": expected_levels[case]}
                        elif case in unclassified_log_level_cases(cluster):
                            expected_metadata = {}
                        else:
                            errors.append(f"{case}: structured metadata expectation is missing")
                            expected_metadata = None
                        if expected_metadata is not None:
                            expected_metadata.update(safe_context.get(case, {}))
                            spring_logger = expected_spring_logger(input_line)
                            if spring_logger:
                                expected_metadata["logger"] = spring_logger
                        route = expected_frontend_routes().get(case)
                        if route is not None and expected_metadata is not None:
                            expected_metadata["route"] = route
                            if case in {
                                "frontend_source_trace_access",
                                "frontend_source_unmatched_route",
                                "frontend_source_client_errors_endpoint",
                                "frontend_source_unsampled_trace_access",
                                "frontend_browser_root_with_duration",
                            }:
                                expected_metadata["trace_id"] = TRACE_ID
                                expected_metadata["trace_sampled"] = (
                                    "true"
                                    if case in {
                                        "frontend_source_trace_access",
                                        "frontend_source_unmatched_route",
                                        "frontend_browser_root_with_duration",
                                        "frontend_source_client_errors_endpoint",
                                    }
                                    else "false"
                                )
                        if (expected_metadata is not None and
                                ((cluster == "oracle" and
                                  cases[case][0] in {"frontend", "backend"}) or
                                 (cluster == "proxmox" and cases[case][0] == "ai"))):
                            expected_metadata["pod"] = "pod-private-path-canary"
                        normalized_metadata = [
                            {key: value for key, value in item.items()
                             if not (key in {"trace_id", "trace_sampled", "failed_trace_id"}
                                     and value == "")}
                            for item in metadata_entries
                        ]
                        if case in {
                            "backend_client_error_failed_trace_zero",
                            "backend_client_error_failed_trace_uppercase",
                            "backend_client_error_failed_trace_malformed",
                        } and any("failed_trace_id" in item for item in metadata_entries):
                            errors.append(
                                f"{case}: invalid failed-trace values must not create metadata"
                            )
                        expects_pod_metadata = (
                            (cluster == "oracle" and
                             cases[case][0] in {"frontend", "backend"}) or
                            (cluster == "proxmox" and cases[case][0] == "ai")
                        )
                        if expects_pod_metadata and any(
                            item.get("pod") != "pod-private-path-canary" for item in metadata_entries
                        ):
                            errors.append(f"{case}: pod name is missing from structured metadata")
                        if any("pod_uid" in item for item in metadata_entries):
                            errors.append(f"{case}: pod UID must not be structured metadata")
                        if expected_metadata is not None and normalized_metadata != [expected_metadata]:
                            errors.append(
                                f"{case}: expected exact structured metadata "
                                f"{expected_metadata!r}, got {metadata_entries!r}"
                            )
                        if case == "backend_request_completion_redacted_mdc":
                            if (not line.startswith("INFO: Request completed")
                                    or "route=/api/me" not in line
                                    or "status=401" not in line
                                    or "logger=c.d.o.request_completion" not in line
                                    or metadata_entries != [{
                                        "level": "INFO",
                                        "logger": "c.d.o.request_completion",
                                        "route": "/api/me",
                                        "trace_id": TRACE_ID,
                                        "span_id": SPAN_ID,
                                        "pod": "pod-private-path-canary",
                                    }]):
                                errors.append(
                                    f"{case}: Spring Boot 4 completion lost safe level, route, "
                                    "logger, or correlation metadata"
                                )
                        if case == "backend_request_completion_anonymous_actor_shape":
                            if "actor_id" in line or any(
                                "actor_id" in item for item in metadata_entries
                            ):
                                errors.append(
                                    f"{case}: anonymous completion gained an actor field"
                                )
                        if case == "backend_request_completion_authenticated_actor_shape":
                            if ("actor_id=usr_0123456789abcdef0123456789abcdef" not in line
                                    or metadata_entries != [{
                                        "level": "INFO",
                                        "logger": "c.d.o.request_completion",
                                        "route": "/api/me",
                                        "trace_id": TRACE_ID,
                                        "span_id": SPAN_ID,
                                        "actor_id": "usr_0123456789abcdef0123456789abcdef",
                                        "pod": "pod-private-path-canary",
                                    }]):
                                errors.append(
                                    f"{case}: authenticated completion lost its validated actor"
                                )
                        if expected_metadata is not None and "level" in expected_metadata:
                            level = expected_metadata["level"]
                            counted_as_error = dashboard_error_pattern.fullmatch(level) is not None
                            expected_error = level.lower() in {"error", "fatal", "critical"}
                            if counted_as_error != expected_error:
                                errors.append(f"{case}: dashboard error severity filter is incorrect")
                            if "error=false" in line and counted_as_error:
                                errors.append(f"{case}: a successful request matches the error dashboard")
                        if any(value not in {"debug", "info", "warn", "error", "critical", "fatal",
                                             "TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL", "CRITICAL"}
                               for item in metadata_entries for key, value in item.items()
                               if key == "level"):
                            errors.append(f"{case}: structured metadata contains an unbounded log level")
                        safe_metadata = [
                            {key: value for key, value in item.items() if key != "pod"}
                            for item in metadata_entries
                        ]
                        if any(canary in json.dumps(item)
                               for item in safe_metadata for canary in CANARIES):
                            errors.append(f"{case}: sensitive canary survived in structured metadata")
                    if errors:
                        raise RuntimeError(f"{cluster}: " + "; ".join(errors))
                    print(
                        f"{cluster}: privacy batch {batch_index}/{batch_count} "
                        f"({len(cases)} cases) passed"
                    )
                finally:
                    command("docker", "stop", "-t", "5", name, check=False)
        print(f"{cluster}: {len(all_cases)} rendered-pipeline privacy and drop cases passed")
        test_priority_survives_normal_budget(cluster, pipeline, image)


if __name__ == "__main__":
    main()
