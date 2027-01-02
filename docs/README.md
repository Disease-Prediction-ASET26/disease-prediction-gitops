# GitOps guides

Choose a task below. Commands run from the GitOps repository root unless a guide gives another
location. Check the Kubernetes context before each change.

Guides are grouped by responsibility because access, deployment, and telemetry often cross both
clusters. Each procedure names its Oracle or Proxmox scope.

| Area             | Start here                                 | Covers                                                                                            |
| ---------------- | ------------------------------------------ | ------------------------------------------------------------------------------------------------- |
| Cluster platform | [Platform guides](platform/)               | Bootstrap, workstation tools, private access, Kubernetes, Argo CD, routes, secrets, and recovery. |
| Services         | [Service operations](services/)            | Application stacks, Hanko, PostgreSQL, Vault, and database backups.                               |
| Observability    | [Dashboards and telemetry](observability/) | Metrics, logs, traces, alerts, retention, and collector maintenance.                              |

For a new Oracle cluster, start with [bootstrap](platform/bootstrap.md). For Proxmox, start with
[Proxmox K3s](platform/proxmox-k3s.md).

The [cluster sources](../clusters/) define managed resources. Bootstrap files, host manifests, and
Ansible playbooks have separate application steps. Use the owning guide for preview, apply,
modification, rollback, and removal.

Read the
[project architecture](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/blob/main/project/architecture.md)
for the system overview and
[delivery](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/blob/main/project/delivery.md)
for the release path. Oracle resource provisioning belongs in the
[infrastructure guides](https://github.com/Disease-Prediction-ASET26/disease-prediction-infra/tree/main/docs).
