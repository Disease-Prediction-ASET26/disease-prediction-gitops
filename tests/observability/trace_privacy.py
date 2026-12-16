#!/usr/bin/env python3
"""Exercise each checked-in Alloy privacy filter against an isolated Tempo.

Run from the repository root with Python 3 and Docker. No cluster is touched.
"""

import json
import pathlib
import subprocess
import tempfile
import textwrap
import time
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
CANARY = "private-canary"
RAW_USER_ID = "550e8400-e29b-41d4-a716-446655440000"
ACTOR_PSEUDONYM = "usr_0123456789abcdef0123456789abcdef"


def run(*command, check=True):
    return subprocess.run(command, check=check, capture_output=True, text=True)


def port(container, number):
    return int(run("docker", "port", container, str(number)).stdout.strip().rsplit(":", 1)[1])


def attribute(key, value):
    value_type = "intValue" if isinstance(value, int) else "stringValue"
    return {"key": key, "value": {value_type: str(value)}}


def find_attributes(value, key):
    if isinstance(value, dict):
        if value.get("key") == key:
            yield value.get("value")
        for item in value.values():
            yield from find_attributes(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from find_attributes(item, key)


def objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def attribute_keys(attributes):
    return {item["key"] for item in attributes if isinstance(item, dict) and "key" in item}


def span_attributes(span):
    return {
        item["key"]: item["value"]
        for item in span.get("attributes", [])
        if isinstance(item, dict) and "key" in item and "value" in item
    }


def resource_attribute_sets(value):
    for item in objects(value):
        resource = item.get("resource")
        if isinstance(resource, dict) and isinstance(resource.get("attributes"), list):
            yield attribute_keys(resource["attributes"])


def span_records(value):
    for item in objects(value):
        trace_id = item.get("traceId", item.get("traceID"))
        span_id = item.get("spanId", item.get("spanID"))
        if trace_id and span_id and isinstance(item.get("name"), str):
            yield item


def named_values(value, key):
    for item in objects(value):
        result = item.get(key)
        if isinstance(result, str):
            yield result


def main():
    suffix = uuid.uuid4().hex[:8]
    network = "trace-privacy-" + suffix
    tempo = "trace-privacy-tempo-" + suffix
    collectors = []
    with tempfile.TemporaryDirectory(prefix="trace-privacy-") as temp:
        directory = pathlib.Path(temp)
        tempo_config = directory / "tempo.yaml"
        tempo_config.write_text(textwrap.dedent("""\
            usage_report:
              reporting_enabled: false
            server:
              http_listen_port: 3200
            distributor:
              receivers:
                otlp:
                  protocols:
                    http:
                      endpoint: 0.0.0.0:4318
            storage:
              trace:
                backend: local
                local:
                  path: /var/tempo/traces
                wal:
                  path: /var/tempo/wal
        """))
        # Docker runs Alloy and Tempo as unprivileged users.
        directory.chmod(0o755)
        tempo_config.chmod(0o644)
        try:
            run("docker", "network", "create", network)
            run("docker", "run", "--rm", "-d", "--name", tempo, "--network", network,
                "--memory=1g", "--cpus=0.5", "--read-only", "--tmpfs", "/tmp",
                "--tmpfs", "/var/tempo:rw,uid=10001,gid=10001", "-p", "127.0.0.1::3200",
                "-v", f"{tempo_config}:/etc/tempo.yaml:ro", "grafana/tempo:3.1.2",
                "-config.file=/etc/tempo.yaml")

            for index, cluster in enumerate(("oracle", "proxmox"), start=1):
                values = (ROOT / f"clusters/{cluster}/observability/alloy-values.yaml").read_text()
                block = values.split("    content: |\n", 1)[1].split("\nconfigReloader:", 1)[0]
                config = textwrap.dedent(block).split('discovery.kubernetes "application_pods"', 1)[0]
                destination = ("proxmox-trace-ingest" if cluster == "oracle" else "proxmox-tempo")
                expected = f"http://{destination}.monitoring.svc.cluster.local:4318"
                if expected not in config:
                    raise RuntimeError(f"{cluster} collector endpoint changed; review this test")
                config = config.replace(expected, f"http://{tempo}:4318")
                config_path = directory / f"{cluster}.alloy"
                config_path.write_text(config)
                config_path.chmod(0o644)
                alloy = f"trace-privacy-{cluster}-{suffix}"
                collectors.append(alloy)
                run("docker", "run", "--rm", "-d", "--name", alloy, "--network", network,
                    "--memory=256m", "-p", "127.0.0.1::4318", "-p",
                    "127.0.0.1::12345", "-v", f"{config_path}:/etc/config.alloy:ro",
                    "grafana/alloy:v1.22.0", "run", "/etc/config.alloy",
                    "--server.http.listen-addr=0.0.0.0:12345", "--storage.path=/tmp/alloy")
                receiver = f"http://127.0.0.1:{port(alloy, 4318)}/v1/traces"
                trace_cases = (
                    ("ai_development", "ai", "development", "/predict"),
                    ("ai_handled_5xx", "ai", "development", "/predict"),
                    ("ai_legacy", "disease-prediction-ai", "development", "/predict"),
                    ("be_production", "backend", "production",
                     "/api/assessments/{assessmentId}"),
                    ("be_client_errors", "backend", "production",
                     "/api/telemetry/client-errors"),
                    ("be_legacy", "disease-prediction-be", "production",
                     "/api/assessments/{assessmentId}"),
                    ("unknown_values", CANARY + "-service", CANARY + "-environment",
                     "/predict"),
                    ("missing_resource", None, None, "/predict"),
                )
                for case_index, (case, service_name, environment, route) in enumerate(
                    trace_cases, start=1
                ):
                    trace_id = f"{index * 10 + case_index:02x}" * 16
                    now = time.time_ns()
                    resource_attributes = [
                        attribute("service.version", CANARY),
                        attribute("host.name", CANARY),
                        attribute("k8s.pod.uid", CANARY),
                        attribute("patient", CANARY),
                        attribute("user.id", RAW_USER_ID),
                    ]
                    if service_name is not None:
                        resource_attributes.append(attribute("service.name", service_name))
                    if environment is not None:
                        resource_attributes.append(
                            attribute("deployment.environment.name", environment)
                        )
                    request_span = {
                        "traceId": trace_id,
                        "spanId": "22" * 8,
                        "name": f"POST {route}",
                        "kind": 2,
                        "startTimeUnixNano": str(now - 100000000),
                        "endTimeUnixNano": str(now),
                        "traceState": f"vendor={CANARY}",
                        "links": [{
                            "traceId": "44" * 16,
                            "spanId": "55" * 8,
                            "traceState": f"vendor={CANARY}",
                            "attributes": [attribute("private", CANARY)],
                        }],
                        "attributes": [
                            attribute("http.method", "POST"),
                            attribute("http.request.method", "POST"),
                            attribute(
                                "http.status_code",
                                "500" if case in {"be_production", "ai_handled_5xx"}
                                else "204" if case == "be_client_errors" else "200",
                            ),
                            attribute(
                                "http.response.status_code",
                                500 if case in {"be_production", "ai_handled_5xx"} else 204,
                            ),
                            attribute("http.route", route),
                            attribute("exception.type", "IllegalStateException" if case == "be_production" else CANARY),
                            attribute(
                                "exception.location",
                                "api/services/assessment.py:87"
                                if case == "be_production"
                                else "external"
                                if case == "ai_development"
                                else (
                                    "/home/Alice-Example/assessment.py:87"
                                    if case == "unknown_values"
                                    else CANARY
                                ),
                            ),
                            attribute("url.full", CANARY),
                            attribute("user.id", RAW_USER_ID),
                            attribute(
                                "error.type",
                                "500" if case in {"be_production", "ai_handled_5xx"} else CANARY,
                            ),
                            attribute(
                                "error.category",
                                "handled_server_error" if case == "ai_handled_5xx" else CANARY,
                            ),
                        ]
                        + (
                            [attribute("enduser.pseudo.id", ACTOR_PSEUDONYM)]
                            if case == "be_production"
                            else []
                        ),
                        "status": {"code": 2, "message": CANARY},
                        "events": [{
                            "timeUnixNano": str(now),
                            "name": CANARY,
                            "attributes": [attribute("private", CANARY)],
                        }],
                    }
                    spans = [
                        request_span,
                        {
                            "traceId": trace_id,
                            "spanId": "33" * 8,
                            "name": "parsing",
                            "kind": 1,
                            "startTimeUnixNano": str(now - 50000000),
                            "endTimeUnixNano": str(now),
                        },
                    ]
                    if case == "be_production":
                        spans.append({
                            "traceId": trace_id,
                            "spanId": "77" * 8,
                            "name": "assessment.persistence.create",
                            "kind": 1,
                            "startTimeUnixNano": str(now - 25000000),
                            "endTimeUnixNano": str(now),
                        })
                    spans.append({
                        "traceId": trace_id,
                        "spanId": "66" * 8,
                        "name": CANARY,
                        "kind": 1,
                        "startTimeUnixNano": str(now - 25000000),
                        "endTimeUnixNano": str(now),
                        "attributes": [
                            attribute("http.route", CANARY),
                            attribute("http.method", CANARY),
                            attribute("http.request.method", CANARY),
                            attribute("http.status_code", CANARY),
                            attribute("http.response.status_code", CANARY),
                            attribute("enduser.pseudo.id", CANARY),
                            attribute("user.id", RAW_USER_ID),
                        ],
                    })
                    payload = {"resourceSpans": [{
                        "resource": {"attributes": resource_attributes},
                        "schemaUrl": f"https://{CANARY}.invalid/resource",
                        "scopeSpans": [{
                            "scope": {"name": CANARY, "version": CANARY,
                                      "attributes": [attribute("private", CANARY)]},
                            "schemaUrl": f"https://{CANARY}.invalid/scope",
                            "spans": spans,
                        }],
                    }]}
                    request = urllib.request.Request(
                        receiver, json.dumps(payload).encode(),
                        {"Content-Type": "application/json"}
                    )
                    for attempt in range(30):
                        try:
                            with urllib.request.urlopen(request, timeout=3) as response:
                                if response.status == 200:
                                    break
                        except Exception:
                            time.sleep(1)
                    else:
                        raise RuntimeError(f"{cluster} collector did not accept {case} trace")
                    query = f"http://127.0.0.1:{port(tempo, 3200)}/api/traces/{trace_id}"
                    for attempt in range(30):
                        try:
                            with urllib.request.urlopen(query, timeout=3) as response:
                                result = response.read().decode()
                            if f"POST {route}" in result:
                                break
                        except Exception:
                            pass
                        time.sleep(1)
                    else:
                        raise RuntimeError(f"Tempo did not return the {cluster} {case} trace")

                    trace_data = json.loads(result)
                    resources = list(resource_attribute_sets(trace_data))
                    expected_service = {
                        "ai": "ai",
                        "backend": "backend",
                        "disease-prediction-ai": "ai",
                        "disease-prediction-be": "backend",
                    }.get(service_name, "unknown")
                    expected_environment = (
                        environment
                        if environment in {"development", "production", "local"}
                        else "unknown"
                    )
                    if resources != [{"service.name", "deployment.environment.name"}]:
                        raise RuntimeError(
                            f"{cluster} {case}: unexpected resource attribute keys {resources!r}"
                        )
                    if list(find_attributes(trace_data, "service.name")) != [
                        {"stringValue": expected_service}
                    ]:
                        raise RuntimeError(f"{cluster} {case}: service.name was not preserved safely")
                    if list(find_attributes(trace_data, "deployment.environment.name")) != [
                        {"stringValue": expected_environment}
                    ]:
                        raise RuntimeError(
                            f"{cluster} {case}: deployment environment was not preserved safely"
                        )

                    spans = list(span_records(trace_data))
                    span_names = sorted(span.get("name") for span in spans)
                    expected_names = [f"POST {route}", "parsing", "operation"]
                    if case == "be_production":
                        expected_names.append("assessment.persistence.create")
                    if span_names != sorted(expected_names):
                        raise RuntimeError(
                            f"{cluster} {case}: expected safe span names, got {span_names!r}"
                        )
                    expected_span_keys = {
                        "http.method", "http.request.method", "http.status_code",
                        "http.response.status_code", "http.route",
                    }
                    if case == "be_production":
                        expected_span_keys.update({
                            "enduser.pseudo.id", "exception.type", "exception.location",
                            "error.type",
                        })
                    elif case == "ai_development":
                        expected_span_keys.add("exception.location")
                    elif case == "ai_handled_5xx":
                        expected_span_keys.update({"error.type", "error.category"})
                    span_key_sets = sorted(
                        sorted(attribute_keys(span.get("attributes", []))) for span in spans
                    )
                    empty_span_count = 3 if case == "be_production" else 2
                    if span_key_sets != sorted(
                        [sorted(expected_span_keys), *([[]] * empty_span_count)]
                    ):
                        raise RuntimeError(
                            f"{cluster} {case}: unexpected span attribute keys {span_key_sets!r}"
                        )
                    expected_attributes = {
                        "http.method": {"stringValue": "POST"},
                        "http.request.method": {"stringValue": "POST"},
                        "http.status_code": {
                            "stringValue": "500"
                            if case in {"be_production", "ai_handled_5xx"}
                            else "204"
                            if case == "be_client_errors"
                            else "200"
                        },
                        "http.response.status_code": {
                            "intValue": "500"
                            if case in {"be_production", "ai_handled_5xx"}
                            else "204"
                        },
                        "http.route": {"stringValue": route},
                    }
                    if case == "be_production":
                        expected_attributes["error.type"] = {"stringValue": "500"}
                        expected_attributes["exception.type"] = {"stringValue": "IllegalStateException"}
                        expected_attributes["exception.location"] = {
                            "stringValue": "api/services/assessment.py:87"
                        }
                    elif case == "ai_development":
                        expected_attributes["exception.location"] = {"stringValue": "external"}
                    elif case == "ai_handled_5xx":
                        expected_attributes["error.type"] = {"stringValue": "500"}
                        expected_attributes["error.category"] = {
                            "stringValue": "handled_server_error"
                        }
                    for key, expected_value in expected_attributes.items():
                        if list(find_attributes(trace_data, key)) != [expected_value]:
                            raise RuntimeError(
                                f"{cluster} {case}: safe span field {key} was not preserved"
                            )
                    expected_actor_values = (
                        [{"stringValue": ACTOR_PSEUDONYM}]
                        if case == "be_production" else []
                    )
                    if list(find_attributes(trace_data, "enduser.pseudo.id")) != expected_actor_values:
                        raise RuntimeError(
                            f"{cluster} {case}: actor pseudonym was not restricted to the valid backend span"
                        )
                    actor_span_attributes = {
                        span["name"]: span_attributes(span)["enduser.pseudo.id"]
                        for span in spans
                        if "enduser.pseudo.id" in span_attributes(span)
                    }
                    expected_actor_span_attributes = (
                        {f"POST {route}": {"stringValue": ACTOR_PSEUDONYM}}
                        if case == "be_production" else {}
                    )
                    if actor_span_attributes != expected_actor_span_attributes:
                        raise RuntimeError(
                            f"{cluster} {case}: actor pseudonym was retained on the wrong span"
                        )
                    if list(find_attributes(trace_data, "user.id")):
                        raise RuntimeError(f"{cluster} {case}: raw user ID was retained in the trace")
                    if case not in {"be_production", "ai_development"} and list(
                        find_attributes(trace_data, "exception.location")
                    ):
                        raise RuntimeError(
                            f"{cluster} {case}: invalid exception location was retained"
                        )
                    if "/home/Alice-Example/assessment.py:87" in result:
                        raise RuntimeError(
                            f"{cluster} {case}: absolute personal exception path was retained"
                        )
                    if RAW_USER_ID in result:
                        raise RuntimeError(f"{cluster} {case}: raw user ID was retained in Tempo output")
                    if any(span.get("status", {}).get("message") for span in spans):
                        raise RuntimeError(f"{cluster} {case}: span status message was retained")
                    if any(span.get("links") for span in spans):
                        raise RuntimeError(f"{cluster} {case}: span links were retained")
                    if any(
                        span.get("traceState", span.get("trace_state")) for span in spans
                    ):
                        raise RuntimeError(f"{cluster} {case}: trace state was retained")
                    if any(value for value in named_values(trace_data, "version")):
                        raise RuntimeError(f"{cluster} {case}: scope version was retained")
                    if CANARY in result:
                        raise RuntimeError(f"{cluster} {case}: trace contains a sensitive canary")
                log = run("docker", "logs", alloy)
                if CANARY in log.stdout + log.stderr or RAW_USER_ID in log.stdout + log.stderr:
                    raise RuntimeError(f"{cluster} collector logged a canary or raw user ID")
                metrics_url = f"http://127.0.0.1:{port(alloy, 12345)}/metrics"
                for attempt in range(30):
                    try:
                        with urllib.request.urlopen(metrics_url, timeout=3) as response:
                            metrics = response.read().decode()
                        break
                    except Exception:
                        time.sleep(1)
                else:
                    raise RuntimeError(f"{cluster} collector metrics endpoint did not become ready")
                if ACTOR_PSEUDONYM in metrics or RAW_USER_ID in metrics:
                    raise RuntimeError(f"{cluster} collector exposed actor or raw user ID in metrics")
                print(
                    f"{cluster}: {len(trace_cases)} service/environment cases retained only "
                    "approved trace fields; backend actor pseudonym stayed span-only"
                )
        finally:
            run("docker", "stop", "-t", "5", *collectors, tempo, check=False)
            run("docker", "network", "rm", network, check=False)


if __name__ == "__main__":
    main()
