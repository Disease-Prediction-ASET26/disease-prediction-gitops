# Observability operations

Use this guide to set up or change the monitoring stack. For routine investigation, start with the
[dashboards](../README.md) or [logs and traces](logs-and-traces.md). Run commands from the GitOps
repository root. Select the intended Kubernetes context before each change.

## Contents

- [GitHub Actions metrics](#github-actions-metrics)
- [Access and retention](#access-and-retention)
- [Configure email alerts](#configure-email-alerts)
- [Resource sizing](#resource-sizing)
- [Prepare and sync](#prepare-and-sync)
- [Verify Oracle monitoring](#verify-oracle-monitoring)
- [Open Grafana and Prometheus](#open-grafana-and-prometheus)
- [Update or remove](#update-or-remove)
- [Remove the stack](#remove-the-stack)

## GitHub Actions metrics

GitHub Actions sends Workflow jobs and Workflow runs events to the signed webhook endpoint. The
webhook secret is synced from OCI Vault by External Secrets Operator (ESO); it is not stored in Git.
The exporter exposes metrics only inside the cluster, where the Prometheus Agent scrapes them and
remote writes them to Proxmox. The public route accepts only `POST /gh_event`; do not expose the
metrics port. The exporter does not need a GitHub API token for workflow/job metrics. The Agent
keeps completed workflow and job status and duration counters for all branches. It drops queued and
in-progress event counters, which do not measure the number of jobs currently waiting or running. To
control cost, it keeps workflow-duration and queued-job histogram buckets only for `main`,
`develop`, and runs without a branch. The four p95 panels in **CI Pipeline Health** use this smaller
set; failure counts and average job duration include all branches. The Agent keeps branch and
runner-group labels so distinct samples cannot collapse into one series. It accepts workflow metrics
only from the configured organization and removes the organization label.

Grafana uses the pinned Infinity data source and a separate read-only GitHub token to query run
attempts. It sends requests only to `api.github.com`, and the token is provisioned from OCI Vault.
Requests occur when a user opens or refreshes the job-attempt dashboard; the dashboard refreshes
every five minutes. An expired token, denied access, or an API error leaves these tables
unavailable; it does not change the webhook metrics.

The exporter scrape accepts at most 15,000 samples after filtering. It drops generic Go, process,
and HTTP-handler metrics; Prometheus scrape health still checks exporter availability. The failed
scrape had about 12,560 samples before the new status filter; roughly 3,320 of those were
intermediate events. The agent requests the more compact Prometheus protobuf response and allows 30
seconds for this scrape. If the limit is exceeded, Prometheus rejects the entire scrape, not just
the excess. The `GitHubActionsExporterScrapeFailed` alert also covers a missing target but does not
send email. `GitHubActionsExporterSamplesHigh` sends a warning after the filtered count stays above
12,000 for 10 minutes. The general `PrometheusScrapeSampleLimitHit` warning remains email-enabled.
Check exporter and Agent health, the Agent's remote write, and the sample count before changing the
limit. In Prometheus, query `scrape_samples_post_metric_relabeling{job="oracle-github-actions"}` and
`up{job="oracle-github-actions"}`. The limit does not cap total series over time, because branch and
job names can change. The exporter NetworkPolicy denies all outbound traffic. Select both
`Workflow jobs` and `Workflow runs` in the organization webhook. A successful `ping` confirms the
endpoint and secret, but does not create workflow metrics; new series appear after the next job or
run event is delivered.

## Access and retention

Both `monitoring` namespaces enforce the Baseline Pod Security Standard. Grafana's Oracle
data-volume init container changes file ownership. Node-exporter runs in a separate `node-exporter`
namespace with Privileged enforcement for its host filesystem access. It uses host networking and
does not use the host PID namespace.

Grafana uses native Authelia OIDC at `grafana.pocket-doc.app`. The `admins` group gets the Grafana
admin role; other signed-in users are Viewers. Authelia includes group claims in Grafana's ID token
so Grafana can map these roles. After changing group membership, sync the user secret, restart
Authelia, and sign out and back in to Grafana to refresh the role. Local password login is disabled.
Its public route is managed by a separate Application. Argo CD automatically syncs and self-heals
both the monitoring stack and its public route. The root Application's sync waves order child
Application creation but do not wait for child health, so during a fresh bootstrap the route can be
created before Grafana and OIDC are ready. The route Application keeps pruning disabled; Oracle
monitoring prunes obsolete resources only after a healthy sync. Do not rely on the wave as a
readiness or authentication gate. See the [public route guide](../platform/domain-ingress.md) for
route requirements.

Proxmox Prometheus keeps seven days of metrics, up to 8 GiB, on a 10 GiB local volume. Oracle
Grafana uses a 1 GiB local volume. The Oracle exporters add no storage; their samples use Proxmox's
existing retention limit. These data are stored on their cluster nodes and are lost if the disk is
lost. Traefik can read Secrets in Oracle's `monitoring` namespace, including Grafana's OIDC Secret.
Grafana uses Traefik NativeLB because direct Pod IP connections failed in this cluster.

Proxmox Prometheus scrapes the CloudNativePG exporter through the cluster-local Service at
`postgres-metrics.postgres.svc.cluster.local:9187` every 60 seconds with the `proxmox-cnpg` job
name. Check the target with `up{job="proxmox-cnpg"}`. This collects database metrics, not logs; logs
remain on their cluster nodes until a separate log collector is configured.

Logs from Prometheus, Alertmanager, Grafana, and other monitoring pods use Kubernetes pod logs on
the node. Kubelet rotates them at 10 MiB and keeps up to five files. A daily host timer deletes
rotated pod logs older than seven days across all namespaces, including `monitoring`. Active logs
remain, and size rotation can remove older entries sooner. Application logs are also sent to Loki
with seven-day retention. This does not change local kubelet rotation or Prometheus metric
retention. See the [log retention guide](logs-and-traces.md#host-log-retention).

The local Grafana admin Secret is for recovery only. Do not commit it or use it as the public login.

## Remove obsolete dashboard folders

Grafana keeps folders in its persistent database after dashboards move. The dashboard sidecar can
also retain empty directories from the previous layout. To remove obsolete folders:

1. Select the Oracle Kubernetes context. From the repository root, remove only empty directories for
   the old folders. `rmdir` leaves nonempty directories in place.

   ```bash
   kubectl -n monitoring exec deploy/monitoring-grafana -c grafana-sc-dashboard -- \
     rmdir '/tmp/dashboards/CI and delivery' '/tmp/dashboards/Disease Prediction' \
       /tmp/dashboards/Kubernetes /tmp/dashboards/Monitoring
   ```

2. Sign in to Grafana as an admin. Check each obsolete folder for dashboards, subfolders, and alert
   rules, then delete the empty folder. Keep the **Operations** folder.

## Configure email alerts

Alertmanager uses the existing OCI operations sender. A separate local Vault entry contains
`smtp_smarthost` as `host:port`, `sender`, `username`, `password`, and `recipients`. Set
`recipients` to a comma-separated list of mailboxes. Do not put recipient addresses or credentials
in Git, command output, or logs. External Secrets Operator (ESO) renders the Alertmanager
configuration and mounts the password separately. It checks for changes every hour. The operations
sender values are a copy, so rotate them here as well when they change in OCI Vault.

For a new cluster, configure the local Vault Kubernetes authentication first as described in the
[Vault guide](../services/proxmox-data-services.md#initialize-vault-and-configure-access). Then,
from the GitOps repository root on the workstation, use the guide's `vault_in_pod` helper and
Proxmox context:

```bash
kubectl --context proxmox-k3s cp clusters/proxmox/vault/policies/proxmox-monitoring-read.hcl \
  vault-system/vault-0:/tmp/proxmox-monitoring-read.hcl
vault_in_pod policy write proxmox-monitoring-read /tmp/proxmox-monitoring-read.hcl
vault_in_pod write auth/kubernetes/role/proxmox-monitoring \
  bound_service_account_names=vault-secret-reader \
  bound_service_account_namespaces=monitoring \
  audience=vault policies=proxmox-monitoring-read ttl=1h
kubectl --context proxmox-k3s -n vault-system exec vault-0 -- \
  rm /tmp/proxmox-monitoring-read.hcl
```

Use the private Vault UI described in the Vault guide to create or edit the fields at
`secret/proxmox/monitoring/alertmanager`. Copy the SMTP fields from the existing operations sender
securely. After the `local-vault-stores` Application syncs, wait for the monitoring `SecretStore`
and `ExternalSecret` to become Ready without printing Secret values. Only then sync the monitoring
Application that references the generated Secret.

When replacing the chart's generated Alertmanager configuration, Proxmox's monitoring Application
does not prune its old Secret. Confirm the Alertmanager custom resource uses `alertmanager-email`
and no pod mounts the old `alertmanager-monitoring-kube-prometheus-alertmanager` Secret. Then delete
the old Secret if it is still reported as out of sync. Do not remove the Vault-managed Secret or
Alertmanager's operator-generated Secret.

Email includes critical alerts and a fixed allowlist of production and infrastructure warnings.
Watchdog, informational alerts (including the informational `CPUThrottlingHigh` quota-ratio alert),
InfoInhibitor, non-critical development alerts, generic `TargetDown` warnings, and unmatched
warnings are discarded. CPU throttling remains visible in Grafana; the informational rule can fire
on short scrape bursts without host CPU pressure. A critical alert with the same name still reaches
email. Critical alerts are grouped by cluster and severity, wait two minutes, and send changed group
updates no more often than every two hours. Email warnings cover application failures and missing
production metrics, Alloy, Tempo, and Alertmanager failures, stale Hanko backups, production rollout
failures, node and storage risks, and monitoring configuration risks. Warning groups send
changed-group updates no more often than every six hours; unchanged groups repeat no sooner than 24
hours. Set the `recipients` value in the Vault-managed Alertmanager secret to a comma-separated
list; Alertmanager supports multiple RFC 5322 addresses in one `to` field
([configuration](https://prometheus.io/docs/alerting/latest/configuration/#email_config)). No
recipient address is stored in Git. Each recipient consumes an email delivery quota unit. Grouping
reduces mail, but it does not enforce OCI quota limits. The sender is shared with Authelia; confirm
the live quota and preserve authentication mail headroom. The checked-in Alertmanager egress policy
permits the current OCI SMTP IP on TCP/587. Resolve the hostname and update that `/32` if the
provider changes it. Verify a controlled email and authentication mail after setup or rotation. The
Alertmanager ingress policy permits Prometheus to scrape both Alertmanager on TCP/9093 and its
configuration reloader on TCP/8080.

Alert email uses a shared HTML and plain-text template. The subject shows the state, alert count,
severity, and cluster. Each alert shows its summary, description, start time, and selected
operational labels instead of the full label set. The message links to Grafana's alert list, the
Prometheus source alert when available, and a dashboard. Add a `dashboard_url` annotation to a
Prometheus rule when a specific dashboard is available; otherwise the email links to the Kubernetes
cluster dashboard or the monitoring scrape dashboard. Add `runbook_url` when a checked-in or
maintained runbook exists. For example, the production AI alerts link to the prediction telemetry
dashboard.

Grafana's alerting guidance recommends a short summary, actionable description, and dashboard or
runbook links for first responders. See
[Grafana alerting best practices](https://grafana.com/docs/grafana/latest/alerting/guides/best-practices/)
and the
[Prometheus notification template reference](https://prometheus.io/docs/alerting/latest/notifications/).

The production AI metrics listener uses the private Service port 9464. Its ServiceMonitor target is
`up{job="ai",namespace="disease-prediction-prod",cluster="proxmox"}`.
`ProductionAiMetricsUnavailable` alerts if Prometheus has no successful scrape of the production
target for 10 minutes. Production AI exports 100% of traces to the local Proxmox Alloy receiver on
port 4318; its NetworkPolicy permits only cluster DNS and that receiver for egress.

The production backend exposes its private management metrics listener on port 9091. The Oracle
Prometheus Agent discovers backend pods in both application namespaces and remote-writes the
selected metrics to Proxmox. Network policy permits only that agent to scrape the production
listener. `ProductionBackendMetricsUnavailable` alerts if fewer than two backend targets scrape
successfully for 10 minutes. Production backend exports 100% of traces to the local Oracle Alloy
receiver on port 4318. Its egress policy grants only that backend access to the receiver.

The Oracle Agent scrapes once per minute. Tracing adds no Prometheus time series; check the Alloy
send/queue/receiver counters, Tempo ingestion, the seven-day Tempo retention, and Prometheus memory
after rollout. Prometheus peaked at 1,485 MiB against its former 1,536 MiB limit, so its request and
limit were raised. Do not enable the Tempo metrics generator without a separate capacity test.

Backend image `0.1.0` has applied Flyway migrations V6–V9 in production, and the application and
schema are healthy. That rollout occurred before a verified production backup was available. On
2026-12-15, an encrypted post-migration V1–V9 baseline was created and restored into an isolated
temporary database. This baseline cannot undo the migration and is not a full recovery test. The
database has one instance on local-path storage and no recurring off-node PostgreSQL backup target.
See the [production database backup procedure](../services/database-backup.md#production-backup).
Require a verified fresh backup before future production releases that change the schema.

## Resource sizing

Memory requests reserve scheduler capacity. Limits cap use; they do not reduce a running process's
memory. Review the declared settings with actual use before increasing traffic, retention, or
collection. Current application and chart settings include:

| Component                       | Cluster | Memory request / limit |
| ------------------------------- | ------- | ---------------------- |
| Grafana                         | Oracle  | 512 / 768 MiB          |
| Grafana dashboard sidecar       | Oracle  | 64 / 128 MiB           |
| Prometheus Agent                | Oracle  | 192 / 384 MiB          |
| GitHub Actions exporter         | Oracle  | 32 / 128 MiB           |
| Prometheus server               | Proxmox | 1,536 MiB / 2 GiB      |
| Alertmanager                    | Proxmox | 32 / 64 MiB            |
| Prometheus Operator             | Proxmox | 64 / 128 MiB           |
| Loki                            | Proxmox | 384 / 768 MiB          |
| Tempo                           | Proxmox | 512 MiB / 1 GiB        |
| Alloy, per cluster              | Both    | 96 / 256 MiB           |
| kube-state-metrics, per cluster | Both    | 48 / 96 MiB            |
| node-exporter, per cluster      | Both    | 16 / 32 MiB            |

The Infinity plugin runs inside Grafana's existing memory limit and uses the Grafana data volume. A
local test used about 37 MiB of process memory and 50 MiB of plugin files; cluster usage can differ.
Check Grafana memory and volume space after installing or upgrading the plugin.

Use the monitoring [values and manifests](../../clusters/) for the complete CPU, memory, and storage
settings. The Agent's limits are in its Deployment, separate from the chart values.

From the operator machine, select each cluster context and check its live use:

```bash
kubectl top pods -n monitoring --containers
kubectl top node
```

In Prometheus, compare
`container_memory_working_set_bytes{namespace="monitoring",container="alloy"}` with the collector
limit. Check `increase(otelcol_receiver_refused_spans_total[15m])` and
`otelcol_receiver_failed_spans_total` after a rollout. Missing series do not prove zero failures.
The `PrometheusMemoryNearLimit` critical alert fires above 90% of the limit for 10 minutes.

Check node filesystem space, Prometheus head-series and WAL growth, and Loki and Tempo storage.
Local-path claim sizes do not enforce a disk quota. Node memory can be overcommitted even when
individual pod requests fit. Use at least seven days of measurements before lowering Prometheus or
Grafana limits. Keep the Tempo metrics generator disabled until a separate capacity test supports
it. The [host retention policy](logs-and-traces.md#host-log-retention) controls local journal and
rotated pod logs separately from metric, Loki, and Tempo retention.

## Prepare and sync

Proxmox Alertmanager needs its Vault-managed email Secret. Oracle Grafana also needs its local admin
Secret and OIDC client Secret. If those are not already present, create the local admin Secret with
a unique password at the prompt:

```bash
set +x
password_file=$(mktemp)
chmod 600 "$password_file"
trap 'rm -f "$password_file"' EXIT
printf 'Grafana admin password: '
IFS= read -r -s grafana_admin_password
printf '\n'
printf '%s' "$grafana_admin_password" > "$password_file"
unset grafana_admin_password
kubectl -n monitoring create secret generic monitoring-grafana-admin \
  --from-literal=admin-user=admin \
  --from-file=admin-password="$password_file" \
  --dry-run=client -o yaml | kubectl apply -f -
```

The `monitoring` Application needs this Secret before Grafana can start. Create the OIDC client
secret pair in OCI Vault by following the
[Authelia guide](../platform/authelia.md#prepare-the-oci-vault-secrets). ESO syncs the plaintext
secret to `monitoring/grafana-oidc-client`. Never put it in Git. The Grafana chart also uses the
checked-in Origin CA bundle for its private OIDC connection to Authelia.

Before syncing the monitoring Applications:

1. Add the `github-actions-webhook-token` secret to the OCI Vault used by the
   `oci-vault-observability` SecretStore. Keep the value out of Git and command output.
2. Create a fine-grained GitHub token owned by `Disease-Prediction-ASET26`. Limit it to the
   repositories to monitor and grant repository permission **Actions: Read-only**. Store its
   plain-text value in the same OCI Vault as `github_actions_read_metadata`. Never put it in Git or
   command output. Grafana needs this Secret before its pod starts.
3. Add the Tailscale tag owners, service auto-approvers, and grants for TCP/8080, TCP/9100,
   TCP/9090, TCP/3100, TCP/3200, and TCP/4318 from the
   [Tailscale guide](../platform/tailscale.md#connect-selected-kubernetes-services). TCP/9090
   carries Prometheus queries and remote writes; TCP/3100 carries Loki writes and queries; TCP/3200
   and TCP/4318 carry Tempo queries and trace writes.
4. Render the manifests and pinned charts, then review the diff:

```bash
kubectl kustomize clusters/oracle > /dev/null
kubectl kustomize clusters/proxmox > /dev/null
kubectl kustomize clusters/oracle/observability > /dev/null
kubectl kustomize clusters/oracle/observability/route > /dev/null
kubectl kustomize clusters/proxmox/observability > /dev/null
helm template monitoring kube-prometheus-stack \
  --repo https://prometheus-community.github.io/helm-charts \
  --version 92.17.0 \
  --namespace monitoring \
  --values clusters/oracle/observability/values.yaml > /dev/null
helm template monitoring kube-prometheus-stack \
  --repo https://prometheus-community.github.io/helm-charts \
  --version 92.17.0 \
  --namespace monitoring \
  --values clusters/proxmox/observability/values.yaml > /dev/null
helm template proxmox-loki loki \
  --repo https://grafana-community.github.io/helm-charts \
  --version 21.6.6 \
  --namespace monitoring \
  --values clusters/proxmox/observability/loki-values.yaml > /dev/null
helm template proxmox-tempo tempo \
  --repo https://grafana-community.github.io/helm-charts \
  --version 3.2.2 \
  --namespace monitoring \
  --values clusters/proxmox/observability/tempo-values.yaml > /dev/null
helm template oracle-alloy alloy \
  --repo https://grafana.github.io/helm-charts \
  --version 1.16.0 \
  --namespace monitoring \
  --values clusters/oracle/observability/alloy-values.yaml > /dev/null
helm template proxmox-alloy alloy \
  --repo https://grafana.github.io/helm-charts \
  --version 1.16.0 \
  --namespace monitoring \
  --values clusters/proxmox/observability/alloy-values.yaml > /dev/null
argocd app diff monitoring
```

After ESO syncs the new Grafana OIDC secret, restart Authelia so it loads the client configuration:

```bash
kubectl -n auth-system rollout restart deployment/authelia
kubectl -n auth-system rollout status deployment/authelia --timeout=180s
```

After reviewing and merging the Git change, check the child `monitoring` Application in both
clusters. Both use automated sync. Oracle monitoring prunes obsolete resources only after a healthy
sync and protects the Grafana PVC; Proxmox monitoring keeps pruning disabled. Both root Applications
create a `node-exporter` namespace. Check the Oracle cluster first:

```bash
kubectl --context oracle-k3s get namespace node-exporter
argocd app wait monitoring --sync --health --timeout 300
kubectl --context oracle-k3s -n monitoring get pods,pvc,services
kubectl --context oracle-k3s -n monitoring get externalsecret github-actions-webhook
kubectl --context oracle-k3s -n monitoring wait --for=condition=Ready externalsecret/github-actions-api --timeout=5m
kubectl --context oracle-k3s -n monitoring rollout status deployment/oracle-prometheus-agent --timeout=180s
kubectl --context oracle-k3s -n monitoring get daemonset,service,servicemonitor
kubectl --context oracle-k3s -n node-exporter rollout status daemonset/monitoring-prometheus-node-exporter --timeout=180s
kubectl --context oracle-k3s -n node-exporter get daemonset,service,servicemonitor
```

Then check Proxmox and its cross-cluster egress Services:

```bash
kubectl --context proxmox-k3s get namespace node-exporter
argocd app wait monitoring --sync --health --timeout 300
kubectl --context proxmox-k3s -n monitoring get pods,pvc,services
kubectl --context proxmox-k3s -n node-exporter rollout status daemonset/monitoring-prometheus-node-exporter --timeout=180s
kubectl --context proxmox-k3s -n node-exporter get daemonset,service,servicemonitor
kubectl --context proxmox-k3s -n monitoring get daemonset,service,servicemonitor
kubectl --context proxmox-k3s -n monitoring get service prometheus-tailnet proxmox-loki-tailnet proxmox-tempo-tailnet proxmox-trace-ingest-tailnet oracle-kube-state-metrics oracle-node-exporter
```

Run the Argo and Kubernetes checks with the matching cluster context. Confirm `prometheus-tailnet`
is configured by the Tailscale operator and Oracle Grafana uses the Proxmox Prometheus endpoint.
Oracle Agent scrape settings live in `clusters/oracle/observability/prometheus.yml`. Kustomize
generates a content-hashed ConfigMap for this file and updates the Deployment reference, so an Argo
CD sync rolls the Agent when the config changes. In Proxmox Prometheus, verify
`up{job="oracle-kubelet",cluster="oracle"}` is `1` and check Oracle pod data with
`container_memory_working_set_bytes{cluster="oracle"}`. Confirm
`up{job="oracle-github-actions",cluster="oracle"}` is `1`, Loki is ready on Proxmox, and
`proxmox-loki-tailnet` is approved by Tailscale. Check that the HTTPRoute is accepted and the
webhook URL resolves before configuring the
[GitHub organization webhook](../platform/domain-ingress.md#accept-the-github-actions-webhook).
After setup, confirm a successful recent delivery. Open Grafana and confirm the **Operations**
folder contains the Git-managed dashboards. Chart default dashboards are disabled; the Oracle
monitoring Application removes old chart dashboard ConfigMaps after a healthy sync.

When rotating the GitHub token, create a new version of the OCI Vault secret, wait for
`externalsecret/github-actions-api` to sync, then restart Grafana so it reads the new environment
value. Confirm the job-attempt dashboard can query a run without displaying the token:

```bash
kubectl --context oracle-k3s -n monitoring rollout restart deployment/monitoring-grafana
kubectl --context oracle-k3s -n monitoring rollout status deployment/monitoring-grafana --timeout=180s
```

To retire the Oracle Agent, remove `prometheus-agent.yaml` from the Oracle observability
Kustomization and set `enableRemoteWriteReceiver: false` in the Proxmox values. After both
Applications sync, verify that Oracle's Agent Deployment, ConfigMap, ServiceAccount, ClusterRole,
and ClusterRoleBinding have been pruned. Deleting the Agent also removes its temporary WAL and any
unsent samples.

## Verify Oracle monitoring

Oracle's `monitoring` Application has `crds.enabled: false`, and no `monitoring.coreos.com` CRDs are
installed there. All ten unused CRDs were removed after confirming no Prometheus custom resources
remained. The Oracle AppProject allows the `ClusterRole` and `ClusterRoleBinding` objects used by
kube-state-metrics and the Agent.

Use the Oracle context to check the Application, workloads, and CRDs:

```bash
kubectl --context oracle-k3s -n argocd get application monitoring
kubectl --context oracle-k3s -n monitoring get pods,pvc,services
kubectl --context oracle-k3s get crd -o name | grep 'monitoring.coreos.com' || true
```

Oracle retains the Grafana PVC and the Alloy positions PVC. The Agent WAL is temporary. Deleting the
old Prometheus PVC permanently removed its metrics history. The volume requested 10 GiB, but its
physical usage before deletion was not recorded. See the
[retirement changes](https://github.com/Disease-Prediction-ASET26/disease-prediction-gitops/pull/97)
and the earlier
[PostgreSQL exporter cleanup](https://github.com/Disease-Prediction-ASET26/disease-prediction-gitops/pull/93).

Check that the OIDC `ExternalSecret` is Ready and the route Application is healthy. Do not print the
Secret value:

```bash
kubectl -n monitoring wait --for=condition=Ready externalsecret/grafana-oidc-client --timeout=5m
argocd app wait grafana-route --sync --health --timeout 120
```

Check that the HTTPRoute is accepted, then open
[`grafana.pocket-doc.app`](https://grafana.pocket-doc.app) and sign in with Authelia. ExternalDNS
creates the DNS record. It does not delete old records; remove them in Cloudflare after deleting the
route.

## Open Grafana and Prometheus

Use the private cluster context. Forward Oracle Grafana to localhost for recovery:

```bash
kubectl -n monitoring port-forward service/monitoring-grafana 3000:80
```

Open `http://127.0.0.1:3000`. For recovery, temporarily enable Grafana's local login form in the
values and sync the change. Revert it after access is restored. To inspect Proxmox Prometheus,
select the Proxmox context and forward its service:

```bash
kubectl -n monitoring port-forward service/monitoring-kube-prometheus-prometheus 9090:9090
```

Grafana loads the version-controlled dashboards from ConfigMaps in Oracle's `monitoring` namespace.
Chart default dashboards are disabled. The dashboards use Prometheus, Loki, and Tempo data sources.
Scrapes for unavailable K3s control-plane services and CoreDNS are disabled. Proxmox Prometheus also
scrapes Oracle kube-state-metrics, node-exporter, and the GitHub Actions exporter, plus Proxmox Loki
through its ServiceMonitor. Oracle's chart Services stay cluster-local; dedicated `LoadBalancer`
Services with `loadBalancerClass: tailscale` expose the Kubernetes exporters through Oracle's
ingress ProxyGroup. Check their status with
`up{job=~"oracle-kube-state-metrics|oracle-node-exporter"}`; both should be `1`. Check
`up{job="loki",cluster="proxmox"}` for Loki's scrape target. Proxmox Alertmanager sends grouped
email using the Vault-managed receiver described in
[Configure email alerts](#configure-email-alerts). Verify delivery before relying on alerts for
incidents. CI dashboards show workflow and job outcomes; use the repository's GitHub Actions page
for the individual run log and failure reason.

## Update or remove

For changes, edit the values or pinned chart version and use the render, diff, and sync steps above.
Keep the chart version pinned. Check upgrade notes before changing chart versions or Prometheus
Operator CRDs.

To roll back tracing, disable it in each application through GitOps and wait for the deployments to
finish. Review the Argo CD diff and confirm new spans stop arriving. Proxmox monitoring does not
prune, so explicitly remove any retired Tempo and trace-only resources after the rollback is
healthy. Preserve the Tempo persistent volume claim until its data can be deliberately removed. Do
not stop the shared Alloy collectors for a failure test.

Keep the Authelia client secret and Grafana's synchronized Secret in place while the client is
configured. To remove the Actions webhook, first remove the organization webhook in GitHub, then
remove its HTTPRoute, exporter, ExternalSecret, and Tailscale service through reviewed Git changes.
Delete the OCI Vault webhook secret only after ESO no longer consumes it. To remove public Grafana
access, delete the `grafana-route` Application and remove the Grafana client from Authelia after the
route is gone. Remove the OIDC Vault secret only after Grafana and ESO no longer consume it.

## Remove the stack

Back up any Grafana dashboards or Prometheus data you need. Remove the child Application manifest,
project, and namespace from the root Kustomization in a reviewed Git change. The root Application
has pruning disabled, so these live resources remain until they are explicitly removed. Then delete
the child app with cascading enabled and delete the leftover project and namespace:

```bash
argocd app delete monitoring --cascade
kubectl -n argocd delete appproject oracle-observability
kubectl delete namespace monitoring
```

Deleting the namespace removes its PVCs and monitoring data. Before removing the Oracle stack,
confirm no other application uses the Prometheus Operator CRDs, then delete any remaining CRDs
explicitly; deleting the namespace does not remove cluster-scoped CRDs.

## References

- [kube-prometheus-stack chart](https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack)
- [Prometheus storage and retention](https://prometheus.io/docs/prometheus/latest/storage/)
- [K3s metrics](https://docs.k3s.io/reference/metrics)
- [Prometheus Agent mode](https://prometheus.io/docs/prometheus/latest/prometheus_agent/)
- [Prometheus remote-write receiver](https://prometheus.io/docs/prometheus/latest/querying/api/#remote-write-receiver)
- [Kubernetes system metrics and kubelet endpoints](https://kubernetes.io/docs/concepts/cluster-administration/system-metrics/)
- [Argo CD Helm charts and values](https://argo-cd.readthedocs.io/en/stable/user-guide/helm/)
- [Argo CD multiple sources](https://argo-cd.readthedocs.io/en/stable/user-guide/multiple_sources/)
- [K3s local-path storage](https://docs.k3s.io/add-ons/storage)
- [Grafana dashboard best practices](https://grafana.com/docs/grafana/latest/visualizations/dashboards/build-dashboards/best-practices/)
- [Grafana alerting best practices](https://grafana.com/docs/grafana/latest/alerting/guides/best-practices/)
- [Prometheus notification template reference](https://prometheus.io/docs/alerting/latest/notifications/)
- [Grafana Alloy Kubernetes log collection](https://grafana.com/docs/alloy/latest/collect/logs-in-kubernetes/)
- [Grafana Loki monolithic Helm installation](https://grafana.com/docs/loki/latest/setup/install/helm/install-monolithic/)
- [GitHub Actions exporter metrics and webhook setup](https://github.com/cpanato/github_actions_exporter)
- [Grafana Generic OAuth](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/generic-oauth/)
- [Authelia Grafana OIDC integration](https://www.authelia.com/integration/openid-connect/clients/grafana/)
