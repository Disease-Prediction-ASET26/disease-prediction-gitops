#!/usr/bin/env python3
"""Exercise the seed safeguards with synthetic data; do not touch a cluster."""

import contextlib
import importlib.util
import io
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
FILE = ROOT / "tests/observability/alloy-positions-seed/seed.py"
spec = importlib.util.spec_from_file_location("alloy_positions_seed", FILE)
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)
SNAPSHOT = b"positions:\n  cursor-synthetic: '123'\n"


class SeedTest(unittest.TestCase):
    def run_seed(self, *, mismatch=False, changed_source=False, allows_egress=False, stale=False):
        calls = {"source": 0, "staged": None, "activated": False}
        source = {"metadata": {"name": "alloy-pod", "uid": "first"},
                  "spec": {"nodeName": "test-node"},
                  "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        target = {"metadata": {"name": "seed-pod", "labels": {"app.kubernetes.io/name": "alloy-positions-seed"}},
                  "spec": {"nodeName": "test-node", "automountServiceAccountToken": False,
                           "volumes": [{"persistentVolumeClaim": {"claimName": "oracle-alloy-positions"}}]},
                  "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        policies = [{"metadata": {"name": "alloy-positions-seed"},
                     "spec": {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "alloy-positions-seed"}},
                              "policyTypes": ["Ingress", "Egress"]}}]
        if allows_egress:
            policies.append({"metadata": {"name": "extra"},
                             "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{}]}})

        def fake_obj(context, resource, *arguments):
            if resource == "deployment":
                return {"spec": {"template": {"spec": {"volumes": [{"name": "storage", "emptyDir": {}}]}}}}
            if resource == "pods" and "job-name" in arguments[-1]:
                return {"items": [target]}
            if resource == "pods":
                calls["source"] += 1
                if changed_source and calls["source"] == 2:
                    return {"items": [{**source, "metadata": {**source["metadata"], "uid": "replacement"}}]}
                return {"items": [source]}
            if resource == "pvc":
                return {"status": {"phase": "Bound"}}
            if resource == "networkpolicies":
                return {"items": policies}
            raise AssertionError(resource)

        def fake_kube(context, *arguments, data=None):
            if arguments[1] == "alloy-pod":
                if stale and arguments[-2] == "-c" and "stat -c %Y" in arguments[-1]:
                    raise RuntimeError("Stale positions")
                return SNAPSHOT
            if arguments[1] == "-i":
                calls["staged"] = data
                return b""
            if arguments[-2:] == ("cat", seed.DEST + ".seed"):
                return b"corrupt" if mismatch else calls["staged"]
            if arguments[-2] == "-c" and "seed-complete" in arguments[-1]:
                calls["activated"] = True
                return b""
            raise AssertionError(arguments)

        with mock.patch.object(seed, "obj", side_effect=fake_obj), \
             mock.patch.object(seed, "kube", side_effect=fake_kube), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                seed.seed("oracle")
                error = None
            except RuntimeError as exc:
                error = str(exc)
        self.assertNotIn(SNAPSHOT.decode(), output.getvalue())
        return calls, error

    def test_default_and_explicit_api_options(self):
        self.assertEqual(seed.kubectl_context("oracle"), ["--context", "oracle-k3s"])
        self.assertEqual(seed.kubectl_context("oracle", "https://example.invalid:6443", "api-name"),
                         ["--context", "oracle-k3s", "--server", "https://example.invalid:6443",
                          "--tls-server-name", "api-name"])
        with mock.patch.object(seed.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b""
            seed.kube(seed.kubectl_context("oracle", "https://example.invalid:6443", "api-name"),
                      "get", "pods")
            args = run.call_args.args[0]
            self.assertEqual(args[:7], ["kubectl", "--context", "oracle-k3s", "--server",
                                        "https://example.invalid:6443", "--tls-server-name", "api-name"])

    def test_verified_copy_can_be_activated(self):
        calls, error = self.run_seed()
        self.assertIsNone(error)
        self.assertEqual(calls["staged"], SNAPSHOT)
        self.assertTrue(calls["activated"])

    def test_mismatch_and_collector_replacement_stop_before_activation(self):
        for options in ({"mismatch": True}, {"changed_source": True}):
            with self.subTest(**options):
                calls, error = self.run_seed(**options)
                self.assertIsNotNone(error)
                self.assertFalse(calls["activated"])

    def test_stale_source_stops_before_copy(self):
        calls, error = self.run_seed(stale=True)
        self.assertIn("could not be verified as fresh", error)
        self.assertIsNone(calls["staged"])
        self.assertFalse(calls["activated"])

    def test_an_additive_allow_policy_stops_before_copy(self):
        calls, error = self.run_seed(allows_egress=True)
        self.assertIn("NetworkPolicy", error)
        self.assertIsNone(calls["staged"])
        self.assertFalse(calls["activated"])


class SeedJobTest(unittest.TestCase):
    def test_pinned_job_runs_unprivileged_without_network(self):
        manifest = (FILE.parent / "oracle-job.yaml").read_text()
        image_matches = re.findall(r"(?m)^          image: (\S+)$", manifest)
        marker = "          args:\n            - |\n"
        if len(image_matches) != 1 or manifest.count(marker) != 1:
            raise RuntimeError("Seed Job format changed; review this test")
        image = image_matches[0]
        lines = []
        for line in manifest.split(marker, 1)[1].splitlines(keepends=True):
            if line.startswith("              "):
                lines.append(line[14:])
            elif not line.strip():
                lines.append("\n")
            else:
                break
        job_script = "".join(lines)
        if not job_script:
            raise RuntimeError("Seed Job command is empty")
        name = "alloy-seed-fixture-" + uuid.uuid4().hex[:8]
        with tempfile.TemporaryDirectory(prefix="alloy-seed-fixture-") as temp:
            directory = Path(temp)
            directory.chmod(0o777)
            volume = f"{directory}:/storage"
            try:
                subprocess.run([
                    "docker", "run", "--rm", "-d", "--name", name, "--network", "none",
                    "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--user", "65534:65534", "--memory=32m", "--tmpfs",
                    "/state:rw,size=1m,uid=65534,gid=65534", "-v", volume,
                    "--entrypoint", "sh", image, "-c", job_script,
                ], check=True, stdout=subprocess.DEVNULL)
                write = ["docker", "exec", "-i", name, "sh", "-c", seed.STAGE_COMMAND]
                subprocess.run(write, input=SNAPSHOT, capture_output=True, check=True)
                # Refuse to overwrite the staged file on a repeated attempt.
                repeated = subprocess.run(write, input=SNAPSHOT, capture_output=True)
                self.assertNotEqual(repeated.returncode, 0)
                staged = subprocess.run(
                    ["docker", "exec", name, "cat", seed.DEST + ".seed"],
                    capture_output=True, check=True,
                )
                self.assertEqual(staged.stdout, SNAPSHOT)
                subprocess.run(["docker", "exec", name, "sh", "-c", seed.ACTIVATE_COMMAND],
                               capture_output=True, check=True)
                result = subprocess.run(["docker", "wait", name], capture_output=True, check=True)
                self.assertEqual(result.stdout.strip(), b"0")
                check = subprocess.run([
                    "docker", "run", "--rm", "--network", "none", "--user", "65534:65534",
                    "-v", volume, "--entrypoint", "sh", image, "-c",
                    'set -eu; test "$(stat -c %a /storage/loki.source.kubernetes.application_pods/positions.yml)" = 600; '
                    'cat /storage/loki.source.kubernetes.application_pods/positions.yml',
                ], capture_output=True, check=True)
                self.assertEqual(check.stdout, SNAPSHOT)
            finally:
                subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=False)
                subprocess.run([
                    "docker", "run", "--rm", "--network", "none", "--user", "65534:65534",
                    "-v", volume, "--entrypoint", "sh", image, "-c",
                    'rm -f /storage/loki.source.kubernetes.application_pods/positions.yml*; '
                    'rmdir /storage/loki.source.kubernetes.application_pods 2>/dev/null || true',
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


if __name__ == "__main__":
    unittest.main()
