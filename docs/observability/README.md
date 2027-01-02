# Observability

Use Grafana to inspect the two clusters and application environments. Oracle hosts the Grafana
interface and collection for frontend and backend workloads. Proxmox hosts the shared metric, log,
and trace stores, plus collection for prediction workloads.

- This page explains the data paths and dashboards.
- [Logs and traces](logs-and-traces.md) explains safe fields, collection limits, and collector
  recovery.
- [Operations](operations.md) covers setup, alerts, resource checks, rollout, and removal.

For application instrumentation, use each service's guides:
[frontend](https://github.com/Disease-Prediction-ASET26/disease-prediction-fe/tree/develop/docs),
[backend](https://github.com/Disease-Prediction-ASET26/disease-prediction-be/tree/develop/docs), and
[prediction service](https://github.com/Disease-Prediction-ASET26/disease-prediction-ai/tree/develop/docs).
The
[project architecture](https://github.com/Disease-Prediction-ASET26/disease-prediction-docs/blob/main/project/architecture.md)
explains the wider system.

## Collection paths

Both clusters use a `monitoring` Argo CD Application with kube-prometheus-stack 92.17.0. Oracle runs
Grafana, the Alloy chart 1.16.0 (image v1.22.0), the GitHub Actions exporter, and a small Prometheus
Agent. It has no Prometheus server or Prometheus Operator. Proxmox runs Prometheus, Alertmanager,
the operator, the Loki chart 21.6.6 (image 3.7.11), the Tempo chart 3.2.2 (image 3.1.2), and the
Alloy chart 1.16.0 (image v1.22.0), with Grafana disabled. Proxmox Prometheus scrapes Oracle
exporters and Loki over Tailscale. It also scrapes AI metrics in development and production. The
Oracle Agent scrapes backend metrics and selected kubelet cAdvisor and GitHub Actions exporter
metrics, then remote-writes them to Proxmox Prometheus. Oracle Grafana queries Prometheus, Loki, and
Tempo through Tailscale egress Services. Oracle Alloy sends frontend and backend logs to Proxmox
Loki; Proxmox Alloy sends AI logs to the local Loki Service. See the
[Tailscale guide](../platform/tailscale.md#connect-selected-kubernetes-services) for the required
TCP/9090, TCP/8080, TCP/9100, TCP/3100, TCP/3200, and TCP/4318 access. The Proxmox values are in
[Proxmox values](../../clusters/proxmox/observability/values.yaml) and its
[Application](../../clusters/proxmox/applications/observability.yaml) are checked in. Oracle's chart
values are in [Oracle values](../../clusters/oracle/observability/values.yaml).

Oracle's Agent has no local query database or persistent volume. It keeps its write-ahead log in a
128 MiB temporary volume and retains unsent samples for at most two hours, subject to that volume
limit. A longer outage can lose unsent samples. The exporters report Kubernetes object state and
host CPU, memory, disk, and network usage. GitHub Actions duration and outcome metrics come from
signed webhook events. The Tailscale access policy is managed outside this repository.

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
    Loki[Loki, seven-day retention]
    Tempo[Tempo, seven-day retention]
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

## Choose a dashboard

Open [Grafana](https://grafana.pocket-doc.app) with Authelia. Start with **Application Overview**
and choose the environment before following links to a detailed view.

| Question                                   | Dashboard                                                             |
| ------------------------------------------ | --------------------------------------------------------------------- |
| Are development and production available?  | **Application Overview**                                              |
| Which requests or stages are slow?         | **Prediction requests and stages**                                    |
| What operational errors were recorded?     | **Application Logs and Errors**                                       |
| What happened inside one sampled request?  | **Application Traces**                                                |
| Which cluster or workload needs attention? | **Kubernetes Fleet Overview**, then **Kubernetes Cluster Drill-down** |
| Are metrics being collected?               | **Monitoring Scrape Health**                                          |
| Are workflow or job failures increasing?   | **CI Pipeline Health**                                                |
| Which attempt failed in one workflow run?  | **CI job attempts**, linked from **CI Pipeline Health**.              |

A zero error count is useful only when collection is healthy. Missing rows can mean missing data.
Logs and traces are diagnostic samples; use request metrics for failure rates.

## Dashboards

Grafana loads only dashboards with the Git-managed `grafana_dashboard_managed: "1"` label. The
kube-prometheus-stack default dashboard set is disabled. This selector also ignores older chart
dashboard ConfigMaps until Oracle monitoring completes a healthy sync. That Application prunes
obsolete chart resources after managed resources are healthy; its `allowEmpty: false` guard prevents
an empty render from deleting everything. The Grafana PVC has `Prune=false`, so dashboard and
monitoring configuration cleanup does not remove Grafana state. The sidecar places dashboards into
one **Operations** folder using each ConfigMap's `grafana_folder` annotation. **Application
Overview**, **Application Logs and Errors**, **Prediction requests and stages**, and **Application
Traces** default to six hours. The other dashboards default to three days. Grafana displays times in
the browser's time zone. Dashboard links preserve the selected time range. Prometheus retains
metrics for up to seven days, subject to its size limit. Loki and Tempo retain data for up to seven
days, subject to their local volume capacity and asynchronous compaction.

Use the **Environment** selector on **Application Logs and Errors**, **Prediction requests and
stages**, and **Application Traces** to switch between **Production**, **Development**, and **All**.
Each dashboard defaults to Production. Development combines the Oracle frontend/backend namespace
`disease-prediction` with the Proxmox AI namespace `disease-prediction-dev`. Production uses
`disease-prediction-prod` in both clusters. The PostgreSQL panels remain shared cluster views. Log
drop and rate-limit counters also remain cluster-wide because their metric series do not include a
namespace. Unclassified-line panels count only fixed sanitized fallback markers. Frontend counts
split access versus log parser fallbacks; backend counts split the bounded source severity. Neither
exposes the source message. The trace dashboard filters the equivalent `development` and
`production` resource attributes and lists named backend HTTP server roots. Open a row to inspect
its backend operations and linked AI spans. Partial traces without a backend request root stay in
Tempo until retention expires but do not appear in the main trace table. Dashboard links carry the
selected environment between logs, request metrics, and traces.

Start with **Application Overview** to compare development and production. Each side shows
deployment capacity, observed error-like and warning-like log lines, available and desired replicas,
and running image tags. Development combines the Oracle frontend and backend with the Proxmox AI
service; production does the same using the production namespaces. The status is **Unknown** if the
expected deployment metrics or either kube-state-metrics scrape is missing. **Available** means the
three deployments meet their nonzero desired replica counts; it does not prove that users can
complete a request. Running image tags and image digest prefixes come from running containers.
During a rollout, multiple images can appear for one service. An image tag is not an AI model
version.

View development and production application logs in the overview. Use the **Log service** and **Log
text** filters to narrow both streams; the counts above always include all services and use the
selected time range. Error and warning counts use structured severity, not the log text filter or a
request error rate. The adjacent received-line counts help show when the services are quiet or
collection may be missing. Use the dashboard links for cluster, scrape, and continuous integration
(CI) details. The workload section graphs CPU and memory over time and shows waiting containers,
pending pods, restarts in the selected time range, and the last out-of-memory termination reason. A
last termination reason may remain after recovery. The DevOps section summarizes node resources. A
missing series or table row can mean missing data; check **Monitoring Scrape Health** before
treating it as healthy.

The two Kubernetes dashboards have separate jobs. **Kubernetes Fleet Overview** owns cross-cluster
health counts, aggregate CPU/memory/storage, and the first failure tables. **Kubernetes Cluster
Drill-down** filters by cluster, namespace, and node for readiness history, per-node resources, pod
usage, network, PVC, and workload details. Duplicate readiness and scrape summary panels were
removed from the drill-down dashboard. It links back to the fleet summary.

The **Prediction requests and stages** dashboard shows request rates, HTTP 5xx errors, request
latency, backend profile/persistence/report timings, and AI parsing and prediction-stage timings
where instrumented images are deployed. Chart legends show the last value and the maximum plotted
value over the chosen range. For a p95 chart, that maximum is the highest plotted p95, not the
longest individual request. The frontend latency panel uses a bounded Nginx request-duration
histogram by namespace and fixed route template, alongside rate-limited log samples of upstream
duration. The Nginx duration includes sending the response to the client; use it to find slow
routes, not as an upstream-only measurement or SLO. It also shows existing CloudNativePG and Hikari
connection, wait, acquisition, replication, and deadlock metrics without collecting SQL text. Hikari
acquisition latency shows the highest value reported by any backend instance in its rolling
observation window. That maximum resets to zero when the window expires without acquisitions. The
backend error rate shows zero when request metrics are present but no 5xx responses have been
observed. Panels can be empty before a service image is updated or receives traffic. The browser
client error panel counts accepted reports over five minutes by environment namespace, fixed error
kind, and route group; missing series can mean no reports or unavailable metrics. **Application Logs
and Errors** filters logs by cluster, namespace, and app and shows records with error, fatal, or
critical severity plus sanitized HTTP 5xx access records. Successful `error=false` records and
unknown log levels do not count as errors. Its log counts use the selected time range and show zero
when no lines match. Zero can also mean no lines were collected; it does not prove that collection
is healthy or that no errors occurred. Check the received-line count, dropped-line panels, and
**Monitoring Scrape Health**. Grafana still shows a query error if the data source returns an error.
Log rate limits and delivery failures can also remove lines. The dropped-line panels report
processing drops by cluster and reason, and rate-limit drops by cluster and app. The app counter
combines production and development when both use the same app name. They exclude deliberately
discarded successful frontend probes.

The **CI Pipeline Health** dashboard shows workflow duration percentiles, job queue wait, average
successful job duration, workflow and job failures, and cancellations. Its scrape status shows
whether Prometheus received data from the exporter at the end of the selected time range. A failed
or unknown scrape means the CI panels can be incomplete. These metrics are workflow and job level;
GitHub's webhook events and this exporter do not provide individual step durations or failure
messages. The job outcome table shows failed, cancelled, and successful attempts for jobs with a
failure or cancellation in the selected range. A success can come from another run or occur before
the failure. The exporter does not retain run or attempt IDs, so the table cannot identify a
successful rerun. A successful rerun does not erase the earlier failure count. Open **Inspect job
attempts**, select a repository and workflow run, and compare the latest attempt with its history.
These tables read the individual run from GitHub and link each job to its logs. The run selector
lists the 100 most recently created runs; each table returns at most 100 jobs or attempts. The
tables cover the selected run even when its attempts fall outside the dashboard time range. Counts
in the overview are estimates from Prometheus counter increases. The average job duration and
workflow outcome history use rolling windows that adapt to the graph and scrape intervals. The p95
history graphs use a rolling one-hour window; the graph time axis follows the selected time range.
All charts honor the repository and workflow selectors. Use the GitHub repositories link to choose a
repository, or open Actions for a repository in the failure table. A missing failure series can mean
no matching failures or unavailable exporter data.

**Monitoring Scrape Health** shows unavailable Prometheus targets, target status, and scrape
duration, including a Loki target health check. Use it first when a dashboard has missing data. The
monitored targets determine which jobs appear.

Add an application service-level objective (SLO) view after traffic and targets support meaningful
objectives. Individual GitHub step timings require step instrumentation or a separate read-only
GitHub API collector; the current signed webhook exporter only provides workflow and job timings.

Node-exporter provides host CPU, memory, filesystem, and network metrics for both clusters. The
Oracle Agent sends per-pod CPU, memory, and network counters from cAdvisor to shared Prometheus;
Proxmox scrapes the same cAdvisor metrics locally. Scrapes run every 60 seconds. Network panels show
throughput, errors, drops, and TCP retransmissions. Cross-cluster scrape duration measures Oracle
metrics endpoint response time; it is not network round-trip time or application request latency.
PVC panels show claim phase and requested capacity; per-PVC used/free space is not available
consistently for both clusters.

The Proxmox kubelet ServiceMonitor assigns `job=k3s-server` and a `metrics_path` label so the
`KubeletDown` alert evaluates the K3s kubelet target. Check both labels if that alert fires while
the target appears healthy.
