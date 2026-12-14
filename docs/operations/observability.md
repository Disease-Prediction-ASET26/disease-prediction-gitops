# Prometheus and Grafana

Both clusters use a `monitoring` Argo CD Application with kube-prometheus-stack
92.17.0. Oracle runs Grafana, the Alloy chart 1.16.0 (image v1.22.0), the
GitHub Actions exporter, and a small Prometheus Agent. It has no Prometheus
server or Prometheus Operator. Proxmox runs Prometheus, Alertmanager, the
operator, the Loki chart 21.6.6 (image 3.7.11), the Tempo chart 3.2.2 (image
3.1.2), and the Alloy chart 1.16.0 (image v1.22.0), with Grafana disabled.
Proxmox Prometheus scrapes Oracle's
exporters and Loki over Tailscale. The Oracle Agent sends selected kubelet
cAdvisor metrics and GitHub Actions exporter metrics to Proxmox Prometheus.
Oracle Grafana queries Prometheus, Loki, and Tempo through Tailscale egress Services.
Oracle Alloy sends frontend and backend logs to Proxmox Loki; Proxmox Alloy
sends AI logs to the local Loki Service. See the
[Tailscale guide](tailscale.md#connect-selected-kubernetes-services) for the
required TCP/9090, TCP/8080, TCP/9100, TCP/3100, TCP/3200, and TCP/4318 access. The Proxmox values are in
[Proxmox values](../../clusters/proxmox/observability/values.yaml) and its
[Application](../../clusters/proxmox/applications/observability.yaml) are
checked in. Oracle's chart values are in
[Oracle values](../../clusters/oracle/observability/values.yaml).

Oracle's Agent has no local query database or persistent volume. It keeps its
write-ahead log in a 128 MiB temporary volume and retains unsent samples for at
most two hours, subject to that volume limit. A longer outage can lose unsent
samples. The exporters report Kubernetes object state and host CPU, memory,
disk, and network usage. GitHub Actions duration and outcome metrics come from
signed webhook events. The Tailscale access policy is managed outside this
repository.

## Contents

- [Dashboards](#dashboards)
- [Log and pipeline data](#log-and-pipeline-data)
- [Traces and alerts](#traces-and-alerts)
- [Resource sizing](#resource-sizing)
- [Prepare and sync](#prepare-and-sync)
- [Verify Oracle monitoring](#verify-oracle-monitoring)
- [Open Grafana and Prometheus](#open-grafana-and-prometheus)
- [Update or remove](#update-or-remove)
- [Remove the stack](#remove-the-stack)
- [References](#references)

```mermaid
flowchart LR
  subgraph Oracle[Oracle K3s]
    FE[Frontend]
    BE[Backend]
    AlloyO[Alloy]
    Grafana[Grafana]
    Agent[Prometheus Agent]
    ActionsExporter[GitHub Actions exporter]
    TailOut[Tailscale egress ProxyGroup]
    FE --> AlloyO
    BE -->|logs and traces| AlloyO
    BE -->|private metrics| Agent
    AlloyO -->|logs TCP/3100, traces TCP/4318| TailOut
    Grafana -->|queries TCP/9090, 3100, 3200| TailOut
    Agent -->|cAdvisor and exporter metrics| TailOut
    ActionsExporter -->|metrics TCP/9101| Agent
  end
  subgraph Proxmox[Proxmox K3s]
    Prometheus[Prometheus]
    Loki[Loki, 24-hour retention]
    Tempo[Tempo pilot, 24-hour retention]
    AlloyP[Alloy]
    AI[AI service]
    TailIn[Tailscale ingress ProxyGroup]
    AI -->|logs and traces| AlloyP
    AlloyP -->|logs TCP/3100| Loki
    AlloyP -->|traces TCP/4318| Tempo
    Prometheus -->|private metrics| AI
    TailIn -->|TCP/9090| Prometheus
    TailIn -->|TCP/3100| Loki
    TailIn -->|queries TCP/3200| Tempo
    TailIn -->|traces TCP/4318| AlloyP
  end
  TailOut -->|private Tailscale services| TailIn
  GitHub[GitHub Actions] -->|signed workflow webhooks| ExportRoute[Public HTTPRoute]
  ExportRoute --> ActionsExporter
```

## Dashboards

Grafana loads only dashboards with the Git-managed
`grafana_dashboard_managed: "1"` label. The kube-prometheus-stack default
dashboard set is disabled. This selector also ignores older chart dashboard
ConfigMaps until Oracle monitoring completes a healthy sync. That Application
prunes obsolete chart resources after managed resources are healthy; its
`allowEmpty: false` guard prevents an empty render from deleting everything.
The Grafana PVC has `Prune=false`, so dashboard and monitoring configuration
cleanup does not remove Grafana state. The sidecar places dashboards into
one **Operations** folder using each ConfigMap's `grafana_folder` annotation.
**Application Overview** and **Prediction requests and stages** default to six
hours. **Application Logs and Errors** defaults to one hour. The other
dashboards default to three days.
Prometheus retains metrics for up to seven days, subject to its size limit.
Loki retains logs for 24 hours.

Start with **Application Overview** to compare development and production.
Each side shows deployment capacity, observed error-like and warning-like log
lines, available and desired replicas, and running image tags. Development
combines the Oracle frontend and backend with the Proxmox AI service; production does the same
using the production namespaces. The status is **Unknown** if the expected
deployment metrics or either kube-state-metrics scrape is missing. **Available**
means the three deployments meet their nonzero desired replica counts; it does
not prove that users can complete a request. Running image tags and image digest
prefixes come from running containers. During a rollout, multiple images can
appear for one service. An image tag is not an AI model version.

View development and production application logs in the overview. Use the
**Log service** and **Log text** filters to narrow both streams; the one-hour
counts above always include all services. Warning-like and error-like counts
match text in collected lines, not structured severity or a request rate.
Use the dashboard links for cluster, scrape, and continuous integration (CI)
details. The workload section shows CPU, memory, waiting containers, pending
pods, one-hour restarts,
and the last out-of-memory termination reason. A last termination reason may
remain after recovery. The DevOps section summarizes node resources. A missing
series or table row can mean missing data; check **Monitoring Scrape Health**
before treating it as healthy.

The two Kubernetes dashboards have separate jobs. **Kubernetes Fleet Overview**
owns cross-cluster health counts, aggregate CPU/memory/storage, and the first
failure tables. **Kubernetes Cluster Drill-down** filters by
cluster, namespace, and node for readiness history, per-node resources, pod
usage, network, PVC, and workload details. Duplicate readiness and scrape
summary panels were removed from the drill-down dashboard. It links back to
the fleet summary.

The **Prediction requests and stages** dashboard shows request rates, HTTP 5xx
errors, request latency, and model-stage durations where instrumented images are
deployed. **Application Logs and Errors** filters
logs by cluster, namespace, and app and shows error-like lines and sanitized
HTTP 5xx access records. A zero in its one-hour counts means no matches among
collected lines, not necessarily zero errors. Missing streams or unavailable
data do not produce a zero. Log rate limits and delivery failures can also
remove lines. The dropped-line panel reports Alloy processing-stage drops per
cluster, not per environment or application.

The **CI Pipeline Health** dashboard shows workflow duration percentiles,
job queue wait, average successful job duration, workflow and job failures,
and cancellations. These metrics are workflow and job level; GitHub's webhook
events and this exporter do not provide individual step durations or failure
messages. The failure table shows nonzero counts by repository, workflow, job,
and outcome for the selected time range. Open a repository in the table to
find its GitHub Actions run log and failure reason. Counts are estimates from
Prometheus counter increases. The duration and outcome graphs that previously
used a 24-hour window now use a rolling window equal to the selected time range;
the p95 history graphs retain their one-hour window. All charts honor the
repository and workflow selectors. A missing failure series can mean no matching
failures or unavailable exporter data.

Grafana keeps folders in its persistent database after dashboards move. The
dashboard sidecar can also retain empty directories from the previous layout.
To remove obsolete folders:

1. Select the Oracle Kubernetes context. From the repository root, remove
   only empty directories for the old folders. `rmdir` leaves nonempty
   directories in place.

   ```bash
   kubectl -n monitoring exec deploy/monitoring-grafana -c grafana-sc-dashboard -- \
     rmdir '/tmp/dashboards/CI and delivery' '/tmp/dashboards/Disease Prediction' \
       /tmp/dashboards/Kubernetes /tmp/dashboards/Monitoring
   ```

2. Sign in to Grafana as an admin. Check each obsolete folder for dashboards,
   subfolders, and alert rules, then delete the empty folder. Keep the
   **Operations** folder.

**Monitoring Scrape Health** shows unavailable Prometheus targets, target
status, and scrape duration, including a Loki target health check. Use it first
when a dashboard has missing data. The monitored targets determine which jobs
appear.

Add an application service-level objective (SLO) view after traffic and
targets support meaningful objectives. Individual GitHub step timings require
step instrumentation or a separate read-only GitHub API
collector; the current signed webhook exporter only provides workflow and job
timings.

Node-exporter provides host CPU, memory, filesystem, and network metrics for
both clusters. The Oracle Agent sends per-pod CPU, memory, and network counters
from cAdvisor to shared Prometheus; Proxmox scrapes the same cAdvisor metrics
locally. Scrapes run every 60 seconds. Network panels show throughput, errors,
drops, and TCP retransmissions. Cross-cluster scrape duration measures Oracle
metrics endpoint response time; it is not network round-trip time or
application request latency. PVC panels show claim phase and requested
capacity; per-PVC used/free space is not available consistently for both
clusters.

The Proxmox kubelet ServiceMonitor assigns `job=k3s-server` and a
`metrics_path` label so the `KubeletDown` alert evaluates the K3s kubelet
target. Check both labels if that alert fires while the target appears healthy.

## Log and pipeline data

Alloy reads container logs only from the app namespaces. Oracle Alloy reads
`disease-prediction` and `disease-prediction-prod` and keeps only frontend and
backend pods. Proxmox Alloy reads `disease-prediction-dev` and
`disease-prediction-prod` and keeps only AI pods. The Kubernetes API source
avoids privileged host log mounts. Alloy uses the `cluster`, `namespace`,
`app`, and `container` labels; it drops pod names and UIDs to keep Loki label
cardinality bounded.

Before writing logs, Alloy removes client IPs, access-log request paths,
upstream URLs, common UUIDs, email addresses, and common JSON fields used for
free text, credentials, and identifiers. The frontend also redacts invitation
paths in Nginx before Alloy receives its logs. Do not add request or response
bodies to application logs. These filters cover known formats and common
fields; review any new application log format before sending it to Loki.
Grafana currently gives every signed-in Authelia user the Viewer role, so
everyone with Grafana access can read these logs. Keep clinical and account
data out of logs.

Alloy drops individual lines over 8 KB and rate-limits each app to 0.5 lines
per second with a burst of two. Oracle collects two app labels, so its raw log
stream is capped at 8 KB/s with a 32 KB burst. Proxmox AI adds at most 4 KB/s
and a 16 KB burst. Together, the source limits cap ingestion at 12 KB/s with
a 48 KB burst. Loki also limits ingestion to 20 KB/s with a 60 KB burst, and
rejects lines over 8 KiB. Alloy does not retry Loki HTTP 429 responses and
tries other failed writes at most once. This can drop logs during a spike or
Loki outage. The `Alloy dropped lines (1h)` panel in the app log dashboard
shows this count; Alloy's internal metrics are scraped once per minute.

At its maximum sustained rate, Oracle's raw application logs would use about
21 GB over a 30-day month, before compression. If every failed write needed
its one retry, the ceiling would be about 42 GB. Oracle's Always Free outbound
data allowance is 10 TB/month. The whole source pipeline is capped at about
1 GB of raw logs per day, before compression, which fits the 5 GiB Loki volume
with room for indexes and metadata. The current pod log sample was about 4 KiB
over one hour, which projects to about 3 MB/month at the same rate. This short
sample is not a peak measurement, and tenancy-wide data-transfer use must
still be checked in the OCI Console.

Loki runs as one monolithic Proxmox pod with a 5 GiB local-path volume and
24-hour retention. Metric queries return at most 500 series, log queries at
most 5,000 entries, and a query times out after 30 seconds. Its unauthenticated
API is reachable only from selected
monitoring pods and the Proxmox Tailscale ingress proxies; the cross-cluster
service is reachable only over Tailscale TCP/3100. There is no public Loki
route. The one-replica filesystem store is suitable for this small, short-lived
triage setup, not high availability or durable audit retention. A disk loss or
full volume can interrupt ingestion and lose logs. Increase retention or use
object storage only after sizing and access requirements are reviewed.

GitHub Actions sends Workflow jobs and Workflow runs events to the signed
webhook endpoint. The webhook secret is synced from OCI Vault by External
Secrets Operator (ESO); it is not stored in Git. The exporter exposes metrics
only inside the cluster, where the Prometheus Agent scrapes them and remote
writes them to Proxmox. The public route accepts only `POST /gh_event`; do not
expose the metrics port. The exporter does not need a GitHub API token for
workflow/job metrics. The Agent keeps workflow and job status and duration
counters for all branches. To control cost, it keeps workflow-duration and
queued-job histogram buckets only for `main`, `develop`, and runs without a
branch. The four p95 panels in **CI and delivery** use this smaller set;
failure counts and average job duration include all branches. The Agent keeps
branch and runner-group labels so distinct samples cannot collapse into one
series. It accepts workflow metrics only from the configured organization and
removes the organization label.

The exporter scrape accepts at most 5,000 samples after filtering. If the
limit is exceeded, Prometheus rejects the entire scrape, not just the excess;
the `GitHubActionsExporterScrapeFailed` alert also covers a missing target.
Check exporter and Agent health, the Agent's remote write, and the sample
count before adjusting the limit. In Prometheus, query
`scrape_samples_post_metric_relabeling{job="oracle-github-actions"}` and
`up{job="oracle-github-actions"}`. The limit does not cap total series over
time, because branch and job names can change. The exporter NetworkPolicy
denies all outbound traffic. Select both `Workflow jobs` and `Workflow runs`
in the organization webhook. A successful `ping` confirms the endpoint and
secret, but does not create workflow metrics; new series appear after the next
job or run event is delivered.

Both `monitoring` namespaces enforce the Baseline Pod Security Standard.
Grafana's Oracle data-volume init container changes file ownership.
Node-exporter runs in a separate `node-exporter` namespace with Privileged
enforcement for its host filesystem access. It uses host networking and does
not use the host PID namespace.

Grafana uses native Authelia OIDC at `grafana.pocket-doc.app`. The `admins`
group gets the Grafana admin role; other signed-in users are Viewers. Authelia
includes group claims in Grafana's ID token so Grafana can map these roles.
After changing group membership, sync the user secret, restart Authelia, and
sign out and back in to Grafana to refresh the role. Local password login is
disabled. Its public route is managed by a separate
Application. Argo CD automatically syncs and self-heals both the monitoring
stack and its public route. The root Application's sync waves order child
Application creation but do not wait for child health, so during a fresh
bootstrap the route can be created before Grafana and OIDC are ready. The
route Application keeps pruning disabled; Oracle monitoring prunes obsolete
resources only after a healthy sync. Do not rely on the wave as a readiness
or authentication gate.
See the [public route guide](domain-ingress.md) for route requirements.

Proxmox Prometheus keeps seven days of metrics, up to 8 GiB, on a 10 GiB local
volume. Oracle Grafana uses a 1 GiB local volume. The Oracle exporters add no
storage; their samples use Proxmox's existing retention limit. These data are
stored on their cluster nodes and are lost if the disk is lost. Traefik can
read Secrets in Oracle's `monitoring` namespace, including Grafana's OIDC
Secret. Grafana uses Traefik NativeLB because direct Pod IP connections failed
in this cluster.

Proxmox Prometheus scrapes the CloudNativePG exporter through the
cluster-local Service at `postgres-metrics.postgres.svc.cluster.local:9187`
every 60 seconds with the `proxmox-cnpg` job name. Check the target with
`up{job="proxmox-cnpg"}`. This collects database metrics, not logs; logs
remain on their cluster nodes until a separate log collector is configured.

Logs from Prometheus, Alertmanager, Grafana, and other monitoring pods use
Kubernetes pod logs on the node. Kubelet rotates them at 10 MiB and keeps up to
five files. A daily host timer deletes rotated pod logs older than seven days
across all namespaces, including `monitoring`. Active logs remain, and size
rotation can remove older entries sooner. Application logs are also sent to
Loki with 24-hour retention. This does not change local kubelet rotation or
Prometheus metric retention. See the [log retention guide](log-retention.md).

The local Grafana admin Secret is for recovery only. Do not commit it or use
it as the public login.

## Traces and alerts

Tempo is a single Proxmox pod for a development pilot. It requests 100m CPU
and 512 MiB RAM, has a 500m CPU and 1 GiB limit, and stores traces in a local
5 GiB claim with 24-hour retention. Ingestion is limited to 5,000 bytes per
second with a 128 KiB burst. Local-path claims do not enforce a hard disk
quota, and storage overhead and delayed deletion can exceed this estimate.
Monitor node disk space and Tempo memory. The single local disk is not a
durable or highly available production trace store.

Proxmox Prometheus scrapes a small set of Tempo readiness, ingestion, block,
compaction, retention, and error metrics. In Prometheus, check
`up{job="tempo",cluster="proxmox"}` and `tempo_live_store_ready` before
reviewing the pilot. `sum(tempodb_backend_bytes_total{job="tempo"})` counts
backend blocks, including blocks marked as compacted. It excludes some
write-ahead log (WAL), cache, and filesystem overhead, so it is not total claim
usage or a hard limit. Check node filesystem space separately.

To measure the allocated space in the Tempo volume, run the read-only Job from
the GitOps repository root. It runs on Tempo's node as the same non-root user.
It prints one number: bytes allocated to files in the volume, rounded to KiB.
The scan is not an atomic snapshot and does not include deleted files that are
still open. A permission or scan error fails the Job instead of reporting a
partial size.

```bash
kubectl --context proxmox-k3s apply -f tests/observability/tempo-storage-check/networkpolicy.yaml
kubectl --context proxmox-k3s create -f tests/observability/tempo-storage-check/job.yaml
kubectl --context proxmox-k3s -n monitoring wait --for=condition=complete job/tempo-storage-check --timeout=150s
kubectl --context proxmox-k3s -n monitoring logs job/tempo-storage-check
kubectl --context proxmox-k3s delete -k tests/observability/tempo-storage-check --ignore-not-found
```

If the Job fails or the wait times out, inspect its status and logs. Delete the
Job and NetworkPolicy with the last command before trying again. The Job also
expires 10 minutes after it finishes; the NetworkPolicy requires cleanup.

After traces have been stored for more than 24 hours, compare
`increase(tempodb_retention_marked_for_deletion_total[24h])` and
`increase(tempodb_retention_deleted_total[24h])` with retention and compaction
errors. Retention and deletion run asynchronously; a short pilot or a period
without trace blocks can show zero deletions. The metrics do not prove that
every trace is removed exactly at 24 hours.

The application exporters and Alloy use bounded queues. Cross-cluster trace
writes enter the Proxmox Alloy receiver before reaching Tempo, so they pass
through its privacy filter. Instrumented applications omit request bodies,
query values, clinical data, and exception messages from spans. Alloy applies a
second allowlist before forwarding traces. Before enabling application tracing,
update the public routes to remove incoming trace context and baggage. Enable
tracing first in development; production stays disabled until privacy, storage,
and load tests pass. Metrics remain independent of trace sampling. Loki has a
low log rate limit, so a trace can exist without a matching log line.

Grafana links Prometheus exemplars to Tempo and links trace IDs in logs to
Tempo. Tempo's trace-to-logs link searches backend and AI logs by trace ID.
Run a synthetic prediction after deployment to check these links; a Helm
render does not prove that the private network path or data links work.

Both Alloy scrape jobs retain the trace export send-failure and queue-rejection
counters for their Tempo exporter. The `AlloyTraceExportFailing` warning fires
per cluster when failures continue for at least 10 minutes. Failed sends can be
retried; queue rejections mean spans were not queued. The alert needs sampled
trace traffic and available metrics. It cannot detect an Oracle export failure
if Oracle's metrics remote-write path also fails. It does not check Grafana's
Tempo query path, so verify that path with a synthetic trace as well. See the
[OpenTelemetry collector telemetry guide](https://opentelemetry.io/docs/collector/internal-telemetry/)
for the counter meanings.

Run the alert rule checks from the GitOps repository root. They require Python 3
and Docker and do not touch the clusters:

```bash
python3 tests/observability/test_trace_export_alert.py
python3 tests/observability/test_github_exporter.py
```

From the GitOps repository root, run the isolated collector privacy regression
test after changing Alloy or its configuration. It requires Python 3 and Docker
and does not touch the clusters:

```bash
python3 tests/observability/trace_privacy.py
```

### Configure email alerts

Alertmanager uses the existing OCI operations sender. A separate local Vault
entry contains `smtp_smarthost` as `host:port`, `sender`, `username`,
`password`, and `recipients`. Set `recipients` to a comma-separated list of
mailboxes. Do not put recipient addresses or credentials in Git, command
output, or logs. External Secrets Operator (ESO) renders the Alertmanager
configuration and mounts the password separately. It checks for changes every
hour. The operations sender values are a copy, so rotate them here as well
when they change in OCI Vault.

For a new cluster, configure the local Vault Kubernetes authentication first as
described in the [Vault guide](proxmox-data-services.md#initialize-vault-and-configure-access).
Then, from the GitOps repository root on the workstation, use the guide's
`vault_in_pod` helper and Proxmox context:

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

Use the private Vault UI described in the Vault guide to create or edit the
fields at `secret/proxmox/monitoring/alertmanager`. Copy the SMTP fields from
the existing operations sender securely. After the `local-vault-stores`
Application syncs, wait for the monitoring `SecretStore` and
`ExternalSecret` to become Ready without printing Secret values. Only then
sync the monitoring Application that references the generated Secret.

When replacing the chart's generated Alertmanager configuration, Proxmox's
monitoring Application does not prune its old Secret. Confirm the Alertmanager
custom resource uses `alertmanager-email` and no pod mounts the old
`alertmanager-monitoring-kube-prometheus-alertmanager` Secret. Then delete the
old Secret if it is still reported as out of sync. Do not remove the
Vault-managed Secret or Alertmanager's operator-generated Secret.

Watchdog and both development-namespace alerts are discarded. Other alerts are
grouped by cluster and severity, wait two minutes, and repeat no sooner than
24 hours; changed groups can send sooner. Each recipient consumes an email
delivery quota unit. Grouping reduces mail but does not
enforce an OCI sending quota. The sender is shared with Authelia, so confirm
the live quota and preserve authentication mail headroom. The checked-in
Alertmanager egress policy permits the current OCI SMTP IP on TCP/587. Resolve
the hostname and update that `/32` if the provider changes it. Verify a
controlled email and authentication mail after setup or rotation. The
Alertmanager ingress policy permits Prometheus to scrape both Alertmanager on
TCP/9093 and its configuration reloader on TCP/8080.

The current production images do not expose the new application metrics.
Promote instrumented images only after the development pilot passes, then add
the production scrape ports and missing-target alerts. Error-rate alerts have
no samples until those metrics are available.

## Resource sizing

Before the move, Oracle Grafana used up to 434 MiB and Prometheus used up to
505 MiB.
Grafana's request is 384 MiB, close to its earlier 364 MiB p95; its 512 MiB
limit stays above the measured peak. Proxmox Prometheus uses a 512 MiB request
and a 1.5 GiB limit while data builds up to its full seven-day retention.

Before the move, peaks were 18 MiB for Alertmanager, 35 MiB for the operator,
36 MiB for kube-state-metrics, and 9 MiB for node-exporter. Proxmox uses
request/limit pairs of 32/64, 64/128, 48/96, and 16/32 MiB for those
components. Oracle uses the same 48/96 MiB kube-state-metrics and 16/32 MiB
node-exporter settings. The Oracle metrics ingress and Proxmox metrics egress
proxy each request 64 MiB. The Oracle Prometheus Agent requests 64 MiB and has
a 128 MiB limit. The Grafana dashboard sidecar peaked at 79 MiB, so
its 64/128 MiB settings stay. Requests reserve scheduler capacity; limits cap
use. Neither setting lowers a running process's current memory.

The Proxmox Loki pod requests 100m CPU and 384 MiB memory, with limits of
500m CPU and 768 MiB. Each Alloy deployment requests 25m CPU and 96 MiB memory,
with limits of 150m CPU and 256 MiB and a 256 MiB temporary scratch volume.
The Tempo pilot adds a 100m CPU and 512 MiB request on Proxmox. These are
trial values; measure the pilot before assuming they are sufficient.
The GitHub Actions exporter requests 10m CPU and 32 MiB memory, with limits of
100m CPU and 128 MiB. These additions use one replica each and no host log
mounts.

```bash
kubectl top pods -n monitoring --containers
kubectl top node
```

Use at least a seven-day sample before lowering the Prometheus or Grafana
limits. The node journal and rotated logs also have local retention rules; see
the [log retention guide](log-retention.md).

## Prepare and sync

Proxmox Alertmanager needs its Vault-managed email Secret. Oracle Grafana also
needs its local admin Secret and OIDC client Secret. If those are not already present, create
the local admin Secret with a unique password at the prompt:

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

The `monitoring` Application needs this Secret before Grafana can start. Create
the OIDC client secret pair in OCI Vault by following the
[Authelia guide](authelia.md#prepare-the-oci-vault-secrets). ESO syncs the
plaintext secret to `monitoring/grafana-oidc-client`. Never put it in Git. The
Grafana chart also uses the checked-in Origin CA bundle for its private OIDC
connection to Authelia.

Before syncing the monitoring Applications:

1. Add the `github-actions-webhook-token` secret to the OCI Vault used by the
   `oci-vault-observability` SecretStore. Keep the value out of Git and command
   output.
2. Add the Tailscale tag owners, service auto-approvers, and grants for
   TCP/8080, TCP/9100, TCP/9090, TCP/3100, TCP/3200, and TCP/4318 from the
   [Tailscale guide](tailscale.md#connect-selected-kubernetes-services).
   TCP/9090 carries Prometheus queries and remote writes; TCP/3100 carries
   Loki writes and queries; TCP/3200 and TCP/4318 carry Tempo queries and
   trace writes.
3. Render the manifests and pinned charts, then review the diff:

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

After ESO syncs the new Grafana OIDC secret, restart Authelia so it loads the
client configuration:

```bash
kubectl -n auth-system rollout restart deployment/authelia
kubectl -n auth-system rollout status deployment/authelia --timeout=180s
```

After reviewing and merging the Git change, check the child `monitoring`
Application in both clusters. Both use automated sync. Oracle monitoring
prunes obsolete resources only after a healthy sync and protects the Grafana
PVC; Proxmox monitoring keeps pruning disabled. Both root Applications create
a `node-exporter` namespace. Check the Oracle cluster first:

```bash
kubectl --context oracle-k3s get namespace node-exporter
argocd app wait monitoring --sync --health --timeout 300
kubectl --context oracle-k3s -n monitoring get pods,pvc,services
kubectl --context oracle-k3s -n monitoring get externalsecret github-actions-webhook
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

Run the Argo and Kubernetes checks with the matching cluster context. Confirm
`prometheus-tailnet` is configured by the Tailscale operator and Oracle Grafana
uses the Proxmox Prometheus endpoint. Oracle Agent scrape settings live in
`clusters/oracle/observability/prometheus.yml`. Kustomize generates a
content-hashed ConfigMap for this file and updates the Deployment reference, so
an Argo CD sync rolls the Agent when the config changes. In Proxmox Prometheus,
verify
`up{job="oracle-kubelet",cluster="oracle"}` is `1` and check Oracle pod data
with `container_memory_working_set_bytes{cluster="oracle"}`.
Confirm `up{job="oracle-github-actions",cluster="oracle"}` is `1`, Loki is
ready on Proxmox, and `proxmox-loki-tailnet` is approved by Tailscale. Check
that the HTTPRoute is accepted and the webhook URL resolves before configuring
the [GitHub organization webhook](domain-ingress.md#accept-the-github-actions-webhook).
After setup, confirm a successful recent delivery. Open Grafana and confirm
the **Operations** folder contains all seven Git-managed dashboards. Chart
default dashboards are disabled; the Oracle monitoring Application removes
old chart dashboard ConfigMaps after a healthy sync.

To retire the Oracle Agent, remove `prometheus-agent.yaml` from the Oracle
observability Kustomization and set `enableRemoteWriteReceiver: false` in the
Proxmox values. After both Applications sync, verify that Oracle's Agent
Deployment, ConfigMap, ServiceAccount, ClusterRole, and ClusterRoleBinding
have been pruned. Deleting the Agent also removes its temporary WAL and any
unsent samples.

## Verify Oracle monitoring

Oracle's `monitoring` Application has `crds.enabled: false`, and no
`monitoring.coreos.com` CRDs are installed there. All ten unused CRDs were
removed after confirming no Prometheus custom resources remained. The Oracle
AppProject allows the `ClusterRole` and `ClusterRoleBinding` objects used by
kube-state-metrics and the Agent.

Use the Oracle context to check the Application, workloads, and CRDs:

```bash
kubectl --context oracle-k3s -n argocd get application monitoring
kubectl --context oracle-k3s -n monitoring get pods,pvc,services
kubectl --context oracle-k3s get crd -o name | grep 'monitoring.coreos.com' || true
```

The Grafana PVC is the only monitoring PVC in Oracle. Deleting the old
Prometheus PVC permanently removed its metrics history. The volume requested
10 GiB, but its physical usage before deletion was not recorded. See the
[retirement changes](https://github.com/Disease-Prediction-ASET26/disease-prediction-gitops/pull/97)
and the earlier [PostgreSQL exporter cleanup](https://github.com/Disease-Prediction-ASET26/disease-prediction-gitops/pull/93).

Check that the OIDC `ExternalSecret` is Ready and the route Application is
healthy. Do not print the Secret value:

```bash
kubectl -n monitoring wait --for=condition=Ready externalsecret/grafana-oidc-client --timeout=5m
argocd app wait grafana-route --sync --health --timeout 120
```

Check that the HTTPRoute is accepted, then open
[`grafana.pocket-doc.app`](https://grafana.pocket-doc.app) and sign in with
Authelia. ExternalDNS creates the DNS record. It does not delete old records;
remove them in Cloudflare after deleting the route.

## Open Grafana and Prometheus

Use the private cluster context. Forward Oracle Grafana to localhost for
recovery:

```bash
kubectl -n monitoring port-forward service/monitoring-grafana 3000:80
```

Open `http://127.0.0.1:3000`. For recovery, temporarily enable Grafana's local
login form in the values and sync the change. Revert it after access is restored.
To inspect Proxmox Prometheus, select the Proxmox context and forward its
service:

```bash
kubectl -n monitoring port-forward service/monitoring-kube-prometheus-prometheus 9090:9090
```

Grafana loads the version-controlled dashboards from ConfigMaps in Oracle's
`monitoring` namespace. Chart default dashboards are disabled. The dashboards
use Prometheus and Loki data sources. Scrapes for unavailable K3s
control-plane services and CoreDNS are disabled. Proxmox Prometheus also
scrapes Oracle kube-state-metrics, node-exporter, and the GitHub Actions
exporter, plus Proxmox Loki through its ServiceMonitor. Oracle's chart Services
stay cluster-local; dedicated `LoadBalancer`
Services with `loadBalancerClass: tailscale` expose the Kubernetes exporters
through Oracle's ingress ProxyGroup. Check their status with
`up{job=~"oracle-kube-state-metrics|oracle-node-exporter"}`; both should be
`1`. Check `up{job="loki",cluster="proxmox"}` for Loki's scrape target.
Proxmox Alertmanager sends grouped email using the Vault-managed receiver
described above. Verify delivery before relying on alerts for incidents. CI
dashboards show workflow and job outcomes; use the
repository's GitHub Actions page for the individual run log and failure reason.

## Update or remove

For changes, edit the values or pinned chart version and use the render, diff,
and sync steps above. Keep the chart version pinned. Check upgrade notes before
changing chart versions or Prometheus Operator CRDs.

To roll back the trace pilot, first disable tracing in each application and
wait for the deployments to finish. Revert the trace configuration and review
the Argo CD diff. Proxmox monitoring does not prune, so explicitly remove any
retired Tempo and trace-only resources after the rollback is healthy. Preserve
the Tempo persistent volume claim until its data can be deliberately removed.
Do not stop the shared Alloy collectors for a failure test.

Keep the Authelia client secret and Grafana's synchronized Secret in place
while the client is configured. To remove the Actions webhook, first remove
the organization webhook in GitHub, then remove its HTTPRoute, exporter,
ExternalSecret, and Tailscale service through reviewed Git changes. Delete the
OCI Vault webhook secret only after ESO no longer consumes it. To remove public
Grafana access, delete the `grafana-route` Application and remove the Grafana
client from Authelia after the route is gone. Remove the OIDC Vault secret only
after Grafana and ESO no longer consume it.

## Remove the stack

Back up any Grafana dashboards or Prometheus data you need. Remove the child
Application manifest, project, and namespace from the root Kustomization in a
reviewed Git change. The root Application has pruning disabled, so these live
resources remain until they are explicitly removed. Then delete the child app
with cascading enabled and delete the leftover project and namespace:

```bash
argocd app delete monitoring --cascade
kubectl -n argocd delete appproject oracle-observability
kubectl delete namespace monitoring
```

Deleting the namespace removes its PVCs and monitoring data. Before removing
the Oracle stack, confirm no other application uses the Prometheus Operator
CRDs, then delete any remaining CRDs explicitly; deleting the namespace does
not remove cluster-scoped CRDs.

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
- [Grafana Alloy Kubernetes log collection](https://grafana.com/docs/alloy/latest/collect/logs-in-kubernetes/)
- [Grafana Loki monolithic Helm installation](https://grafana.com/docs/loki/latest/setup/install/helm/install-monolithic/)
- [GitHub Actions exporter metrics and webhook setup](https://github.com/cpanato/github_actions_exporter)
- [Grafana Generic OAuth](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/generic-oauth/)
- [Authelia Grafana OIDC integration](https://www.authelia.com/integration/openid-connect/clients/grafana/)
