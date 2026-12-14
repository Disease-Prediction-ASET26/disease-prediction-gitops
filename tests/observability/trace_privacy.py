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
                    "--memory=256m", "-p", "127.0.0.1::4318", "-v",
                    f"{config_path}:/etc/config.alloy:ro", "grafana/alloy:v1.22.0",
                    "run", "/etc/config.alloy")
                trace_id = f"{index:02x}" * 16
                now = time.time_ns()
                payload = {"resourceSpans": [{
                    "resource": {"attributes": [attribute("service.name", "disease-prediction-ai"),
                                                attribute("patient", CANARY)]},
                    "schemaUrl": f"https://{CANARY}.invalid/resource",
                    "scopeSpans": [{
                        "scope": {"name": CANARY, "version": CANARY,
                                  "attributes": [attribute("private", CANARY)]},
                        "schemaUrl": f"https://{CANARY}.invalid/scope",
                        "spans": [{
                            "traceId": trace_id, "spanId": "22" * 8, "name": "POST /predict",
                            "kind": 2, "startTimeUnixNano": str(now - 100000000),
                            "endTimeUnixNano": str(now), "traceState": f"vendor={CANARY}",
                            "links": [{"traceId": "44" * 16, "spanId": "55" * 8,
                                       "traceState": f"vendor={CANARY}",
                                       "attributes": [attribute("private", CANARY)]}],
                            "attributes": [attribute("http.route", "/predict"),
                                           attribute("http.request.method", "POST"),
                                           attribute("http.response.status_code", 204),
                                           attribute("url.full", CANARY)],
                            "status": {"code": 2, "message": CANARY},
                            "events": [{"timeUnixNano": str(now), "name": CANARY,
                                        "attributes": [attribute("private", CANARY)]}],
                        }, {
                            "traceId": trace_id, "spanId": "33" * 8, "name": CANARY,
                            "kind": 1, "startTimeUnixNano": str(now - 50000000),
                            "endTimeUnixNano": str(now),
                            "attributes": [attribute("http.route", CANARY),
                                           attribute("http.method", CANARY),
                                           attribute("http.response.status_code", CANARY)],
                        }],
                    }],
                }]}
                receiver = f"http://127.0.0.1:{port(alloy, 4318)}/v1/traces"
                query = f"http://127.0.0.1:{port(tempo, 3200)}/api/traces/{trace_id}"
                request = urllib.request.Request(receiver, json.dumps(payload).encode(),
                                                 {"Content-Type": "application/json"})
                for attempt in range(30):
                    try:
                        with urllib.request.urlopen(request, timeout=3) as response:
                            if response.status == 200:
                                break
                    except Exception:
                        time.sleep(1)
                else:
                    raise RuntimeError(f"{cluster} collector did not accept the test trace")
                for attempt in range(30):
                    try:
                        with urllib.request.urlopen(query, timeout=3) as response:
                            result = response.read().decode()
                        if "POST /predict" in result:
                            break
                    except Exception:
                        pass
                    time.sleep(1)
                else:
                    raise RuntimeError(f"Tempo did not return the {cluster} test trace")
                if CANARY in result:
                    raise RuntimeError(f"{cluster} trace contains a sensitive canary")
                if "disease-prediction-ai" not in result:
                    raise RuntimeError(f"{cluster} trace lost its service name")
                statuses = list(find_attributes(json.loads(result), "http.response.status_code"))
                if statuses != [{"intValue": "204"}]:
                    raise RuntimeError(f"{cluster} trace did not keep only the safe HTTP status")
                log = run("docker", "logs", alloy)
                if CANARY in log.stdout + log.stderr:
                    raise RuntimeError(f"{cluster} collector logged the canary")
                print(f"{cluster}: trace metadata and attributes filtered; safe HTTP status kept")
        finally:
            run("docker", "stop", "-t", "5", *collectors, tempo, check=False)
            run("docker", "network", "rm", network, check=False)


if __name__ == "__main__":
    main()
