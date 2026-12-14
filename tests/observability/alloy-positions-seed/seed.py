#!/usr/bin/env python3
"""Copy one live Alloy positions snapshot into the staged claim, without disk output."""

import argparse
import json
import subprocess
import sys

SOURCE = "/tmp/alloy/loki.source.kubernetes.application_pods/positions.yml"
DEST = "/storage/loki.source.kubernetes.application_pods/positions.yml"
MAX_BYTES = 1024 * 1024
STAGE_COMMAND = (
    'set -eu; umask 077; d=/storage/loki.source.kubernetes.application_pods; '
    'mkdir -p "$d"; test ! -e "$d/positions.yml"; '
    'test ! -e "$d/positions.yml.seed"; cat > "$d/positions.yml.seed"; '
    'test -s "$d/positions.yml.seed"'
)
ACTIVATE_COMMAND = (
    'set -eu; d=/storage/loki.source.kubernetes.application_pods; '
    'test ! -e "$d/positions.yml"; test -s "$d/positions.yml.seed"; '
    'mv "$d/positions.yml.seed" "$d/positions.yml"; : > /state/seed-complete'
)


def kubectl_context(cluster, server=None, tls_server_name=None):
    options = ["--context", f"{cluster}-k3s"]
    if server:
        options.extend(["--server", server])
    if tls_server_name:
        options.extend(["--tls-server-name", tls_server_name])
    return options


def kube(context, *arguments, data=None):
    result = subprocess.run(
        ["kubectl", *context, "-n", "monitoring", *arguments],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
    )
    if result.returncode:
        # Do not print command output: the snapshot contains pod metadata.
        raise RuntimeError(f"kubectl {arguments[0]} failed; stop and inspect the seed Job")
    return result.stdout


def obj(context, *arguments):
    return json.loads(kube(context, "get", *arguments, "-o", "json"))


def selected(selector, labels):
    if not all(labels.get(k) == v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for expression in selector.get("matchExpressions", []):
        key = expression["key"]
        operation = expression["operator"]
        values = expression.get("values", [])
        if operation == "In":
            matches = key in labels and labels[key] in values
        elif operation == "NotIn":
            matches = key not in labels or labels[key] not in values
        elif operation == "Exists":
            matches = key in labels
        elif operation == "DoesNotExist":
            matches = key not in labels
        else:
            raise RuntimeError("Unknown NetworkPolicy selector; stop and review it")
        if not matches:
            return False
    return True


def check_network(context, pod):
    policies = obj(context, "networkpolicies")["items"]
    labels = pod["metadata"].get("labels", {})
    deny_found = False
    for policy in policies:
        spec = policy["spec"]
        if not selected(spec.get("podSelector", {}), labels):
            continue
        types = spec.get("policyTypes", ["Ingress"])
        if (("Ingress" in types and spec.get("ingress")) or
                ("Egress" in types and spec.get("egress"))):
            raise RuntimeError("A NetworkPolicy allows traffic to or from the seed Job")
        if (policy["metadata"]["name"] == "alloy-positions-seed" and
                set(types) == {"Ingress", "Egress"}):
            deny_found = True
    if not deny_found:
        raise RuntimeError("The deny-all NetworkPolicy does not select the seed Job")


def one_ready(pods, description):
    if len(pods) != 1:
        raise RuntimeError(f"Expected exactly one {description} pod")
    pod = pods[0]
    ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                for c in pod.get("status", {}).get("conditions", []))
    if pod["metadata"].get("deletionTimestamp") or not ready:
        raise RuntimeError(f"The {description} pod is not ready")
    return pod


def source_pod(context, cluster):
    deploy = obj(context, "deployment", f"{cluster}-alloy")
    volumes = deploy["spec"]["template"]["spec"]["volumes"]
    if not any(v["name"] == "storage" and "emptyDir" in v for v in volumes):
        raise RuntimeError("The source no longer uses emptyDir; do not overwrite existing positions")
    pods = obj(context, "pods", "-l", f"app.kubernetes.io/instance={cluster}-alloy")
    return one_ready(pods["items"], "Alloy")


def seed(cluster, server=None, tls_server_name=None):
    context = kubectl_context(cluster, server, tls_server_name)
    job = f"{cluster}-alloy-positions-seed"
    source = source_pod(context, cluster)
    pods = obj(context, "pods", "-l", f"batch.kubernetes.io/job-name={job}")
    target = one_ready(pods["items"], "positions seed")
    if source["spec"].get("nodeName") != target["spec"].get("nodeName"):
        raise RuntimeError("The seed pod is not on the Alloy node")
    pod_spec = target["spec"]
    if pod_spec.get("automountServiceAccountToken") is not False:
        raise RuntimeError("The seed pod must not mount a service account token")
    volumes = pod_spec["volumes"]
    if not any(v.get("persistentVolumeClaim", {}).get("claimName") == f"{cluster}-alloy-positions"
               for v in volumes):
        raise RuntimeError("The seed pod does not mount the intended claim")
    if obj(context, "pvc", f"{cluster}-alloy-positions")["status"].get("phase") != "Bound":
        raise RuntimeError("The positions claim is not bound")
    check_network(context, target)
    source_name = source["metadata"]["name"]
    target_name = target["metadata"]["name"]
    # Alloy writes positions every 10 seconds. A stale file may replay much
    # more than the cutover window, so refuse it before the copy.
    freshness = (
        'set -eu; now=$(date +%s); '
        'saved=$(stat -c %Y /tmp/alloy/loki.source.kubernetes.application_pods/positions.yml); '
        'test "$saved" -le "$now"; test "$((now - saved))" -le 30'
    )
    try:
        kube(context, "exec", source_name, "-c", "alloy", "--", "sh", "-c", freshness)
    except RuntimeError as error:
        raise RuntimeError("The source positions file could not be verified as fresh; do not roll out") from error
    snapshot = kube(context, "exec", source_name, "-c", "alloy", "--", "cat", SOURCE)
    if not snapshot.startswith(b"positions:\n") or b"cursor-" not in snapshot or len(snapshot) > MAX_BYTES:
        raise RuntimeError("The source positions snapshot is empty or unexpected")

    # The source file is atomically updated by Alloy. Stage it without ever
    # printing or writing it to the operator's disk; refuse an existing file.
    kube(context, "exec", "-i", target_name, "-c", "seed", "--", "sh", "-c",
         STAGE_COMMAND, data=snapshot)
    copied = kube(context, "exec", target_name, "-c", "seed", "--", "cat", DEST + ".seed")
    if copied != snapshot:
        raise RuntimeError("The staged positions snapshot did not match; do not roll out")
    current = source_pod(context, cluster)
    if current["metadata"]["uid"] != source["metadata"]["uid"]:
        raise RuntimeError("The source collector changed during the copy; do not roll out")
    check_network(context, target)
    # The Job keeps running briefly after this marker, allowing exec to finish.
    kube(context, "exec", target_name, "-c", "seed", "--", "sh", "-c", ACTIVATE_COMMAND)
    print(f"{cluster}: positions snapshot copied and verified; complete the rollout promptly")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cluster", choices=("oracle", "proxmox"))
    parser.add_argument("--server", help="Override the Kubernetes API server for this invocation")
    parser.add_argument("--tls-server-name", help="Override the API server's TLS name")
    args = parser.parse_args()
    try:
        seed(args.cluster, args.server, args.tls_server_name)
    except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print(f"Seed stopped: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
