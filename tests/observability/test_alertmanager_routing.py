"""Validate the Alertmanager routing template without credentials or email."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "clusters/proxmox/external-secrets/monitoring/alertmanager-email.yaml"
EMAIL_TEMPLATE = ROOT / "clusters/proxmox/observability/alertmanager-email.tmpl"
EMAIL_TEMPLATE_MOUNT = "/etc/alertmanager/configmaps/alertmanager-email-template"
IMAGE = "quay.io/prometheus/alertmanager:v0.34.2"

CASES = [
    ("discard", "alertname=CPUThrottlingHigh", "severity=info"),
    ("discard", "alertname=CPUThrottlingHigh", "severity=warning"),
    ("email", "alertname=CPUThrottlingHigh", "severity=critical"),
    (
        "discard",
        "alertname=TargetDown",
        "severity=warning",
        "job=oracle-github-actions",
    ),
    (
        "discard",
        "alertname=GitHubActionsExporterScrapeFailed",
        "severity=warning",
        "cluster=oracle",
    ),
    (
        "email",
        "alertname=GitHubActionsExporterSamplesHigh",
        "severity=warning",
        "cluster=oracle",
    ),
    ("discard", "alertname=Watchdog", "severity=critical"),
    ("email", "alertname=PrometheusRuleFailures", "severity=critical"),
    (
        "email",
        "alertname=AlloyMetricsUnavailable",
        "severity=warning",
        "cluster=oracle",
    ),
    (
        "email",
        "alertname=TempoMetricsUnavailable",
        "severity=warning",
        "cluster=proxmox",
    ),
    (
        "email",
        "alertname=BackendServerErrors",
        "severity=warning",
        "namespace=disease-prediction-prod",
    ),
    (
        "email",
        "alertname=ProductionAiNotReady",
        "severity=warning",
        "cluster=proxmox",
    ),
    (
        "email",
        "alertname=HankoBackupStale",
        "severity=warning",
        "namespace=auth-system",
    ),
    ("email", "alertname=KubeNodeNotReady", "severity=warning", "cluster=oracle"),
]


def render_test_config():
    source = SOURCE.read_text()
    if "to: {{ .recipients | quote }}" not in source:
        raise ValueError("Alert recipients must come from the Vault-managed list")
    if not re.search(
        r"- receiver: email\n\s+matchers: \['severity=\"critical\"'\]\n\s+group_interval: 2h",
        source,
    ):
        raise ValueError("Critical email group updates must be at least two hours apart")
    lines = source.splitlines()
    start = next(
        index
        for index, line in enumerate(lines)
        if line.strip() == "alertmanager.yaml: |"
    ) + 1
    block = []
    for line in lines[start:]:
        if line.strip() and len(line) - len(line.lstrip()) < 10:
            break
        block.append(line)
    config = textwrap.dedent("\n".join(block))
    config = config.replace('{{ "{{" }}', "{{").replace('{{ "}}" }}', "}}")
    values = {
        "{{ .smtp_smarthost | quote }}": '"smtp.example.invalid:587"',
        "{{ .sender | quote }}": '"alerts@example.invalid"',
        "{{ .username | quote }}": '"alerts"',
        "{{ .recipients | quote }}": '"one@example.invalid, two@example.invalid"',
    }
    for template, value in values.items():
        config = config.replace(template, value)
    if '{{ template "email.myorg.html" . }}' not in config:
        raise ValueError("Alertmanager must use the custom HTML email template")
    if '{{ template "email.myorg.text" . }}' not in config:
        raise ValueError("Alertmanager must use the custom plain-text email template")
    if '{{ template "email.myorg.subject" . }}' not in config:
        raise ValueError("Alertmanager must use the custom email subject template")
    if "{{ .smtp_" in config or "{{ .recipients" in config:
        raise ValueError("Vault values must be rendered by External Secrets Operator")
    return config


def main():
    with tempfile.TemporaryDirectory(prefix="alertmanager-routes-") as name:
        directory = Path(name)
        (directory / "alertmanager.yaml").write_text(render_test_config())
        template_directory = directory / "email-template"
        template_directory.mkdir()
        (template_directory / EMAIL_TEMPLATE.name).write_text(
            EMAIL_TEMPLATE.read_text()
        )
        commands = ["set -eu", "amtool check-config /checks/alertmanager.yaml >/dev/null"]
        for template_name, template_type in (
            ("email.myorg.subject", "text"),
            ("email.myorg.html", "html"),
            ("email.myorg.text", "text"),
        ):
            commands.append(
                "amtool template render "
                f"--template.glob={EMAIL_TEMPLATE_MOUNT}/{EMAIL_TEMPLATE.name} "
                f"--template.type={template_type} "
                f"--template.text='{{{{ template \"{template_name}\" . }}}}' "
                ">/dev/null"
            )
        for expected, *labels in CASES:
            label_args = " ".join(labels)
            commands.append(
                "amtool config routes test "
                "--config.file=/checks/alertmanager.yaml "
                f"--verify.receivers={expected} {label_args}"
            )
        (directory / "routes.sh").write_text("\n".join(commands) + "\n")
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{directory}:/checks:ro",
                "-v",
                f"{template_directory}:{EMAIL_TEMPLATE_MOUNT}:ro",
                "--entrypoint",
                "/bin/sh",
                IMAGE,
                "/checks/routes.sh",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        actual = result.stdout.splitlines()
        expected = [receiver for receiver, *_ in CASES]
        if actual != expected:
            raise AssertionError(f"Expected route receivers {expected}, got {actual}")
    print(f"Alertmanager config and {len(CASES)} routes passed; no email was sent.")


if __name__ == "__main__":
    main()
