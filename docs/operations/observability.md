# Prometheus and Grafana

Both clusters use a `monitoring` Argo CD Application with kube-prometheus-stack
92.17.0. Oracle runs Grafana, the Alloy chart 1.16.0 (image v1.22.0), the
GitHub Actions exporter, and a small Prometheus Agent. It has no Prometheus
server or Prometheus Operator. Proxmox runs Prometheus, Alertmanager, the
operator, the Loki chart 21.6.6 (image 3.7.11), the Tempo chart 3.2.2 (image
3.1.2), and the Alloy chart 1.16.0 (image v1.22.0), with Grafana disabled.
Proxmox Prometheus scrapes Oracle exporters and Loki over Tailscale. It also
scrapes AI metrics in development and production. The Oracle Agent scrapes
backend metrics and selected kubelet cAdvisor and GitHub Actions exporter
metrics, then remote-writes them to Proxmox Prometheus.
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
**Application Overview**, **Application Logs and Errors**,
**Prediction requests and stages**, and **Application Traces** default to six
hours. The other dashboards default to three days. Grafana displays times in
the browser's time zone. Dashboard links preserve the selected time range.
Prometheus retains metrics for up to seven days, subject to its size limit.
Loki and Tempo retain data for up to seven days, subject to their local volume
capacity and asynchronous compaction.

Use the **Environment** selector on **Application Logs and Errors**,
**Prediction requests and stages**, and **Application Traces** to switch
between **Production**, **Development**, and **All**. Each dashboard defaults
to Production. Development combines the Oracle frontend/backend namespace
`disease-prediction` with the Proxmox AI namespace
`disease-prediction-dev`. Production uses `disease-prediction-prod` in both
clusters. The PostgreSQL panels remain shared
cluster views. Log drop and rate-limit counters also remain cluster-wide because
their metric series do not include a namespace. Unclassified-line panels count
only fixed sanitized fallback markers. Frontend counts split access versus log
parser fallbacks; backend counts split the bounded source severity. Neither
exposes the source message. The trace dashboard filters the equivalent
`development` and `production` resource attributes and lists named backend HTTP
server roots. Open a row to inspect its backend operations and linked AI spans.
Partial traces without a backend request root stay in Tempo until retention
expires but do not appear in the main trace table. Dashboard links carry the
selected environment between logs, request metrics, and traces.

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
**Log service** and **Log text** filters to narrow both streams; the counts
above always include all services and use the selected time range. Error and
warning counts use structured severity, not the log text filter or a request
error rate. The adjacent received-line counts help show when the services are
quiet or collection may be missing.
Use the dashboard links for cluster, scrape, and continuous integration (CI)
details. The workload section graphs CPU and memory over time and shows waiting
containers, pending pods, restarts in the selected time range, and the last
out-of-memory termination reason. A last termination reason may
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
errors, request latency, backend profile/persistence/report timings, and AI
parsing and prediction-stage timings where instrumented images are deployed.
Chart legends show the last value and the maximum plotted value over the chosen
range. For a p95 chart, that maximum is the highest plotted p95, not the longest
individual request. The frontend latency panel uses a bounded Nginx
request-duration histogram by
namespace and fixed route template, alongside rate-limited log samples of
upstream duration. The Nginx duration includes sending the response to the
client; use it to find slow routes, not as an upstream-only measurement or SLO.
It also shows existing CloudNativePG and Hikari connection, wait, acquisition,
replication, and deadlock metrics without collecting SQL text. Hikari
acquisition latency shows the highest value reported by any backend instance
in its rolling observation window. That maximum resets to zero when the window
expires without acquisitions. The backend error rate shows zero when request
metrics are present but no 5xx responses have been observed. Panels can be empty
before a service image is updated or receives traffic. The browser client
error panel counts accepted reports over five minutes by environment namespace,
fixed error kind, and route group; missing series can mean no reports or
unavailable metrics.
**Application Logs and Errors** filters
logs by cluster, namespace, and app and shows records with error, fatal, or
critical severity plus sanitized HTTP 5xx access records. Successful
`error=false` records and unknown log levels do not count as errors. Its log
counts use the selected time range and show zero when no lines match. Zero can
also mean no lines were collected; it does not prove that collection is healthy
or that no errors occurred. Check the received-line count, dropped-line panels,
and **Monitoring Scrape Health**. Grafana still shows a query error if the
data source returns an error. Log rate limits and delivery failures can also
remove lines. The dropped-line panels report processing drops by cluster and
reason, and rate-limit drops by cluster and app. The app counter combines
production and development when both use the same app name. They exclude
deliberately discarded successful frontend probes.

The **CI Pipeline Health** dashboard shows workflow duration percentiles,
job queue wait, average successful job duration, workflow and job failures,
and cancellations. Its scrape status shows whether Prometheus received data
from the exporter at the end of the selected time range. A failed or unknown
scrape means the CI panels can be incomplete. These metrics are workflow and
job level; GitHub's webhook events and this exporter do not provide individual
step durations or failure messages. The job outcome table shows failed,
cancelled, and successful attempts for jobs with a failure or cancellation in
the selected range. A success can come from another run or occur before the
failure. The exporter does not retain run or attempt IDs, so the table cannot
identify a successful rerun. A successful rerun does not erase the earlier
failure count. Open **Inspect job attempts**, select a repository and workflow
run, and compare the latest attempt with its history. These tables read the
individual run from GitHub and link each job to its logs. The run selector
lists the 100 most recently created runs; each table returns at most 100 jobs or
attempts. The tables cover the selected run even when its attempts fall outside
the dashboard time range. Counts in the overview are estimates from Prometheus counter
increases. The average job
duration and workflow outcome history use rolling windows that adapt to the
graph and scrape intervals. The p95 history graphs use a rolling one-hour
window; the graph time axis follows the selected time range. All charts honor
the repository and workflow selectors. Use the GitHub repositories link to
choose a repository, or open Actions for a repository in the failure table. A
missing failure series can mean no matching failures or unavailable exporter
data.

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
`app`, and `container` labels; it keeps Loki label cardinality bounded. The pod
name is retained as structured metadata for frontend, backend, and AI log
investigation, never as an indexed label. Pod UIDs remain dropped.

Before writing logs, frontend Nginx maps request URIs to reviewed route
templates, such as `/reports/:assessmentId`; it replaces unknown paths with
`/unmatched`. Dynamic IDs, invitation tokens, query values, request bodies,
headers, and client addresses are not written. Alloy accepts only the same
finite route list and stores `route` as structured metadata, never as a Loki
label. Alloy trims the record-ending line break returned by the Kubernetes log
source before strict parsing. A malformed or unrecognized access record becomes
a fixed placeholder.
Oracle Alloy counts these fixed frontend placeholders in
`frontend_unclassified_log_records_total`, with the bounded reason `access` or
`log`. Its application dimensions are app, container, namespace, and reason;
standard Alloy and Prometheus scrape labels identify the collector. The Oracle
scrape allowlist retains it. The Application Logs and Errors dashboard shows
the one-hour count. A nonzero value signals format drift; review and test the
parser before accepting a new input format.
Nginx writes only emergency-level internal errors to container logs because
its normal error format can contain raw request paths. HTTP failures remain
visible in sanitized access records with route, status, and request/upstream
durations. Imported Nginx error lines retain only their recognized severity;
other frontend lines also become fixed placeholders. Alloy filters
common URLs, query strings, UUIDs, email addresses, bearer tokens, and named
fields used for symptoms, diagnoses, conditions, history, clinical notes,
medications, allergies, prediction text, names, contact details, birth dates,
credentials, and raw identifiers. Quoted scalar values are redacted in place.
Before scrubbing backend and AI application logs, Alloy captures only validated
operational fields: canonical routes, methods, status codes, durations, trace
and span IDs, the backend's keyed actor pseudonym, and bounded error fields.
The event formatter rebuilds the safe request summary from those fields, so
their position after a sensitive value does not erase them. Unknown fields and
free-form message text are still excluded.
Tomcat and Spring MVC failure records also retain their fixed source family,
canonical route, method, status, exception class, and application-relative
source location. A 5xx failure is classified as `ERROR`; other records keep
their validated source severity. Suppressed framework messages retain the
family, route, method, and status without the original message.
If an unquoted sensitive value contains more than one word, Alloy keeps the
safe prefix and replaces the rest of that line so later words cannot leak.
Alloy does not try to parse sensitive arrays or objects with regular
expressions. It keeps fields before the sensitive key and replaces the rest of
the line, including nested values and any fields after it. Recognized request
fields are rebuilt from the earlier validated captures. Canaries cover nested,
dotted, multiword, comma-separated, and bracket-containing values, including
safe context placed after the sensitive value.
A request log may retain `actor_id` only in the backend's `usr_` plus 32
lowercase hexadecimal keyed pseudonym form. This pseudonym is linkable personal
data; raw account IDs and email addresses are never used for correlation. The
backend adds it only to authenticated request-completion events; anonymous
completion records have no actor field.
Oracle Alloy also keeps fixed-format assessment/report lifecycle checks,
access-denial action/resource types, and identity-provider refusal category and
exception type. These records retain their source severity, trace context, and
keyed actor pseudonym when present; free-form tails and exception messages are
discarded.
It also keeps selected backend operational events: report handoff and email
notification counts, fixed invitation/bootstrap outcomes, and access-audit
action/resource/outcome values. Failure records may include a validated
exception class and an application-relative source class and line. Other message
text, exception messages, stacks, names, email addresses, record IDs, and
request content are discarded. The bounded Spring logger name is structured
metadata, not a Loki label.
Recognized access records retain supported methods, status codes, and numeric
Nginx request and upstream durations. Route templates remain line fields or
structured metadata in Loki, never Loki labels. The successful-probe filter
accepts the same optional trace and upstream timing fields as the access
parser. It drops successful kubelet probes before Loki and histogram
processing; browser requests to `/` remain visible with their validated
duration. Oracle Alloy exposes the
validated Nginx `request_time_s` as the
`loki_process_custom_frontend_request_duration_seconds` histogram before Loki
rate limiting; its only application dimensions are namespace, app, and the
fixed route template. There are 44 route templates, two namespaces, and 11
histogram series per observed route/namespace pair (eight finite buckets, the
infinite bucket, sum, and count), for at most about 968 such series. Idle
histograms expire from Alloy after 10 minutes. Backend request metrics remain
the API latency source; the frontend histogram helps find slow routes but is
not an SLO measurement. Frontend API records retain `trace_sampled=true` as
structured metadata. Nginx carries the parent context but does not export a
Tempo span. Backend and AI records can retain trace IDs for linking.

For recognized formats, Alloy adds a finite `level` value as Loki structured
metadata, not an indexed label. It preserves backend levels and Nginx severity;
sanitized access records map 5xx to `error` and other valid statuses to `info`.
Spring Boot 4 backend records are parsed from the fixed
`timestamp LEVEL PID --- [application] [thread] [correlation] logger :`
prefix. Alloy keeps the validated level and bounded logger token as structured
metadata, not labels, while rebuilding the message from allowlisted fields.
If the source level is missing on a validated `Request completed` event, its
numeric HTTP status supplies a bounded severity: 1xx–4xx is INFO and 5xx is ERROR.
Other unrecognized events keep no guessed level.
The AI pipeline preserves its fixed `INFO` and `ERROR` prefixes and marks 5xx
records as `error`. Unrecognized formats get no guessed level. Loki explicitly
allows structured metadata and level discovery.
Sanitized backend and AI fallback records use a display-only `UNKNOWN` prefix
when Alloy cannot parse the source level; they do not get a `level` metadata
value.
The app-log error panels filter `level` metadata for error, fatal, and critical
records; they do not count a successful `error=false` field as an error. HTTP
5xx panels remain separate so unclassified records can still be found by
status.
The production AI metrics alert also checks a label-free telemetry readiness
gauge, so one observed request series cannot hide missing instrumentation.
Repeated failed model readiness checks have a separate warning alert; successful
health and readiness probes stay quiet.

Trace spans may retain a bounded exception type and a validated app-relative
`exception.location` value (or `external`), but never exception messages.
Pattern filters cannot guarantee removal of names or clinical data written as
unstructured prose, including text in backend audit failures and exception
messages. Do not log request or response bodies or clinical data. Review new
log formats before sending them to Loki. Emit endpoint, status, duration, trace
context, bounded error type/category, and approved stage fields at the source;
never depend on collector regexes as the primary privacy boundary. Fixing
filters does not clean records
already in Loki; they remain until retention removes them. Grafana currently gives every
signed-in Authelia user the Viewer role, so anyone with Grafana access can read
these logs.

Oracle Alloy discards the known successful frontend kubelet probe records before
redaction and rate limiting. Failed probes and other requests remain. Probe
matching uses the request path, status, and user agent in the existing
development and production formats and the normalized source format. A client
can imitate that user agent on a successful request to the same path.

Alloy drops raw lines over 8 KiB, sanitizes known fields, then drops emitted
lines over 3 KiB. After sanitization, it matches known severe formats: the
timestamped Spring Boot `WARN`/`ERROR` prefix, normalized Nginx warning/error
and 5xx access lines, the AI app's fixed-format sanitized Uvicorn exception
line, sanitized Uvicorn 5xx access lines, and fixed-route request-completion
5xx lines. Unknown formats stay in the normal-log bucket; an `ERROR` or `WARN`
word alone does not promote a line.

The Proxmox AI pipeline maps both `WARN:` and Python's `WARNING:` prefix to
the bounded warning level. Oracle client-error events preserve only approved
event kinds, including `api_server_error`, and the bounded error type and
route-group fields.

Each app and environment has a bounded log-rate budget. In production, the
priority reserve is 0.4 lines/s and normal logs get 0.2 lines/s. In
development, the rates are 0.07 and 0.03 lines/s. Oracle frontend uses its
normal allocation for two buckets: access records with a validated trace ID
and `trace_sampled=true` get 0.1 lines/s in production and 0.02 in development;
other frontend normal records get 0.1 and 0.01 lines/s. This keeps the
frontend totals at 0.6 and 0.1 lines/s. Other normal records and unknown
formats stay in the normal bucket; recognized 5xx records stay in the critical
reserve.

Each bucket has one burst token. With three apps across both environments,
the 3 KiB line ceiling bounds the theoretical app payload to 6.3 KiB/s and
the combined burst to 42 KiB, including the two Oracle sampled-frontend
buckets. Loki allows about 20 KiB/s and a 62,914-byte burst. The remaining
room is for push encoding and labels; observed traffic can also include
protocol overhead.

This is a bounded reserve, not a guarantee to retain every error during an
error storm. High-priority records above their per-app rate or one-line burst
are still dropped. Unrecognized or changed log formats use the normal bucket
and can also be dropped. Use application error metrics as the failure count;
logs provide supporting detail. Loki itself rejects lines over 8 KiB. Alloy
does not retry Loki HTTP 429 responses and tries other failed writes at most
once. The `Alloy dropped lines (1h)` panel excludes intentional successful-
probe drops. Its rate-limit counters aggregate environment/class details;
Loki delivery failures remain separate. Alloy's internal metrics are scraped
once per minute.

Each Alloy stores source positions on its own 128 MiB local-path claim. This
helps it resume after pod replacement without rereading all available pod logs;
the upstream Kubernetes source has also [reported replay despite saved
positions](https://github.com/grafana/alloy/issues/876).
The first rollout from `emptyDir` needs a positions snapshot. Without one it can
replay old logs; the rate limit may discard some during that replay, and
unknown-format old logs can still contain private text. Each collector uses
`Recreate`, so its restart briefly interrupts log collection and trace intake.
Check collector readiness and drop counters after rollout.
Kubernetes log rotation can remove lines while a collector is down, and saved
positions do not confirm Loki received a line. Node or claim loss also loses
the positions. Local-path claim sizes do not enforce a hard disk quota; monitor
node disk space. Keep the claim when moving or rolling back a collector if its
positions are still needed.

### Seed positions before the first rollout

Do this only for the first move from `emptyDir` to new claims. The snapshot
reduces replay but cannot eliminate it. Alloy saves positions every 10 seconds;
the snapshot is older than the cutover and cannot include pods discovered after
it. Unknown-format old log lines may still expose private text. Keep the
source collectors running until both snapshots are copied. Delete both seed
Jobs and deny policies, then merge promptly and expect the automated Argo CD
sync to begin the collector rollout. Do not copy into an existing positions
file or wait for a separate manual sync after merging.

From the GitOps repository root, stage the versioned claims, deny-all network
policies, and temporary Jobs in both clusters before merging the change. The
claims use `WaitForFirstConsumer`, so the Jobs bind them on the collector nodes.
Each Job uses the already pinned Alloy image, requests 5m CPU and 16 MiB memory,
has no service account token, and mounts only its positions claim and a small
memory volume. The NetworkPolicy denies Job ingress and egress.

If the Oracle kubeconfig context needs an API endpoint override, export
`ORACLE_API_SERVER` and `ORACLE_API_TLS_NAME` with the reachable HTTPS endpoint
and its certificate name before running the following Bash commands. They pass
both options to every Oracle Kubernetes command and the seed helper. Omit both
variables when the context works without overrides. Do not disable TLS checks.

Run the following on the operator machine only when the merge can proceed
immediately after the script completes. It stops if either claim or
NetworkPolicy already exists or any command fails. The script copies each
snapshot through the Kubernetes API without printing it or saving it locally.
It checks the source collector, claim, node, Job policies, and copy. It rejects
a positions file older than 30 seconds. A second matching NetworkPolicy that
allows traffic blocks the copy.

```bash
bash <<'BASH'
set -eu
cluster_args() {
  kube_args=(--context "$1-k3s")
  seed_args=()
  if [ "$1" = oracle ] && [ -n "${ORACLE_API_SERVER:-}" ]; then
    : "${ORACLE_API_TLS_NAME:?Set the Oracle API certificate name}"
    kube_args+=(--server "$ORACLE_API_SERVER" --tls-server-name "$ORACLE_API_TLS_NAME")
    seed_args+=(--server "$ORACLE_API_SERVER" --tls-server-name "$ORACLE_API_TLS_NAME")
  fi
}
for cluster in oracle proxmox; do
  cluster_args "$cluster"
  existing_claim=$(kubectl "${kube_args[@]}" -n monitoring get pvc "$cluster-alloy-positions" --ignore-not-found -o name)
  existing_policy=$(kubectl "${kube_args[@]}" -n monitoring get networkpolicy alloy-positions-seed --ignore-not-found -o name)
  if [ -n "$existing_claim" ] || [ -n "$existing_policy" ]; then
    printf '%s\n' "Existing claim or seed policy in $cluster; stop and review." >&2
    exit 1
  fi
done
for cluster in oracle proxmox; do
  cluster_args "$cluster"
  kubectl "${kube_args[@]}" apply -f tests/observability/alloy-positions-seed/networkpolicy.yaml
  kubectl "${kube_args[@]}" apply -f "clusters/$cluster/observability/alloy-positions-pvc.yaml"
  kubectl "${kube_args[@]}" create -f "tests/observability/alloy-positions-seed/$cluster-job.yaml"
  kubectl "${kube_args[@]}" -n monitoring wait --for=condition=Ready \
    pod -l "batch.kubernetes.io/job-name=$cluster-alloy-positions-seed" --timeout=120s
done
for cluster in oracle proxmox; do
  cluster_args "$cluster"
  python3 tests/observability/alloy-positions-seed/seed.py "$cluster" "${seed_args[@]}"
done
for cluster in oracle proxmox; do
  cluster_args "$cluster"
  kubectl "${kube_args[@]}" -n monitoring wait --for=condition=complete \
    "job/$cluster-alloy-positions-seed" --timeout=60s
  kubectl "${kube_args[@]}" -n monitoring delete job "$cluster-alloy-positions-seed"
  kubectl "${kube_args[@]}" delete -f tests/observability/alloy-positions-seed/networkpolicy.yaml
done
BASH
```

Do not merge if either copy or Job fails. Complete the merge within two minutes
of the first copy; if that is not possible, stop and plan a fresh snapshot
instead. This time limit bounds only the cutover delay; it does not bound old
log age for an absent cursor or guarantee zero replay.

After the merge, wait for both Alloy deployments and check log drops, memory,
and trace receiver and exporter failures before assessing the pilot. If a copy
fails, do not roll out. Delete the temporary Job and policy, preserve the claim,
and inspect the failure without printing the positions file. A partial seed
file or an existing positions file blocks another copy and requires review. Jobs
expire 10 minutes after completion; the NetworkPolicy requires explicit cleanup.

### Reconcile Alloy's Recreate strategy

Argo CD uses server-side apply for monitoring resources. When an Alloy Deployment
changes from Kubernetes' default `RollingUpdate` strategy to `Recreate`, server-
side apply can retain defaulted `rollingUpdate` fields. Kubernetes rejects that
combination. The Alloy chart sets `argocd.argoproj.io/sync-options: Replace=true`
on each collector Deployment so Argo CD replaces that resource with the complete
valid manifest. Argo CD documents that the resource-level option takes precedence
over server-side apply. See its
[Replace sync option](https://argo-cd.readthedocs.io/en/release-3.5/user-guide/sync-options/#replace-resource-instead-of-applying-changes).
This override applies only to the Alloy Deployments.

After the sync, check both deployments and confirm each uses its existing
positions claim. `Recreate` stops the old collector before starting its
replacement, so log and trace collection pauses briefly. Run these commands
from an operator shell with access to both cluster contexts:

```bash
kubectl --context oracle-k3s -n monitoring rollout status deployment/oracle-alloy
kubectl --context proxmox-k3s -n monitoring rollout status deployment/proxmox-alloy
kubectl --context oracle-k3s -n monitoring get deployment oracle-alloy \
  -o jsonpath='{.spec.strategy.type}{" "}{.spec.template.spec.volumes[?(@.name=="storage")].persistentVolumeClaim.claimName}{"\n"}'
kubectl --context proxmox-k3s -n monitoring get deployment proxmox-alloy \
  -o jsonpath='{.spec.strategy.type}{" "}{.spec.template.spec.volumes[?(@.name=="storage")].persistentVolumeClaim.claimName}{"\n"}'
```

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
seven-day retention. Metric queries return at most 500 series, log queries at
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
workflow/job metrics. The Agent keeps completed workflow and job status and
duration counters for all branches. It drops queued and in-progress event
counters, which do not measure the number of jobs currently waiting or running.
To control cost, it keeps workflow-duration and
queued-job histogram buckets only for `main`, `develop`, and runs without a
branch. The four p95 panels in **CI Pipeline Health** use this smaller set;
failure counts and average job duration include all branches. The Agent keeps
branch and runner-group labels so distinct samples cannot collapse into one
series. It accepts workflow metrics only from the configured organization and
removes the organization label.

Grafana uses the pinned Infinity data source and a separate read-only GitHub
token to query run attempts. It sends requests only to `api.github.com`, and
the token is provisioned from OCI Vault. Requests occur when a user opens or
refreshes the job-attempt dashboard; the dashboard refreshes every five
minutes. An expired token, denied access, or an API error leaves these tables
unavailable; it does not change the webhook metrics.

The exporter scrape accepts at most 15,000 samples after filtering. It drops
generic Go, process, and HTTP-handler metrics; Prometheus scrape health still
checks exporter availability. The failed scrape had about 12,560 samples before
the new status filter; roughly 3,320 of those were intermediate events. The
agent requests the more compact Prometheus protobuf response and allows 30
seconds for this scrape.
If the limit is exceeded, Prometheus rejects the entire scrape, not just the
excess. The `GitHubActionsExporterScrapeFailed` alert also covers a missing
target but does not send email. `GitHubActionsExporterSamplesHigh` sends a
warning after the filtered count stays above 12,000 for 10 minutes. The general
`PrometheusScrapeSampleLimitHit` warning remains email-enabled. Check exporter
and Agent health, the Agent's remote write, and the sample count before
changing the limit. In Prometheus, query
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
Loki with seven-day retention. This does not change local kubelet rotation or
Prometheus metric retention. See the [log retention guide](log-retention.md).

The local Grafana admin Secret is for recovery only. Do not commit it or use
it as the public login.

## Traces and alerts

Tempo is a single Proxmox pod for development and production traces. It
requests 100m CPU and 512 MiB RAM, has a 500m CPU and 1 GiB limit, and stores
traces in a local 5 GiB claim with seven-day retention. Ingestion is limited to
5,000 bytes per second with a 128 KiB burst. Local-path claims do not enforce
a hard disk quota, and storage overhead and delayed deletion can exceed this
estimate. Monitor node disk space and Tempo memory. This single local disk is
not a durable or highly available trace store; treat trace history as
short-lived diagnostic data.

Proxmox Prometheus scrapes a small set of Tempo readiness, ingestion, block,
compaction, retention, and error metrics. In Prometheus, check
`up{job="tempo",cluster="proxmox"}` and `tempo_live_store_ready` before
reviewing traces. `sum(tempodb_backend_bytes_total{job="tempo"})` counts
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

After traces have been stored for more than seven days, compare
`increase(tempodb_retention_marked_for_deletion_total[24h])` and
`increase(tempodb_retention_deleted_total[24h])` with retention and compaction
errors. Retention and deletion run asynchronously; a short pilot or a period
without trace blocks can show zero deletions. The metrics do not prove that
every trace is removed exactly at seven days.

The application exporters and Alloy use bounded queues. Cross-cluster trace
writes enter the Proxmox Alloy receiver before reaching Tempo, so they pass
through its privacy filter. Instrumented applications omit request bodies,
query values, clinical data, and exception messages from spans. Alloy applies a
second allowlist before forwarding traces; it keeps only valid exception types
and bounded `error.type` values, fixed `handled_server_error` categories, and
relative exception locations. Absolute filesystem paths are dropped. The
public development and production
routes remove incoming trace context and baggage. Development and production
tracing are enabled at 100% sampling; the AI service follows the sampled
parent trace. Nginx carries the trace ID and route timing in its sanitized
access record but does not export a span. Privacy allowlists, resource limits,
bounded queues, and seven-day retention remain in force. Metrics remain
independent of trace sampling. Loki has a low log rate
limit, so a trace can exist without a matching log line.

Alloy preserves only the approved application service names and environments.
Missing or invalid resource values become `unknown`; app exporters should set
`service.name` and `deployment.environment.name` explicitly so spans remain
grouped by service.

Grafana links Prometheus exemplars to Tempo and links trace IDs in logs to
Tempo. Tempo's trace-to-logs link searches backend and AI logs by trace ID.
Browser client-error events keep a validated, non-zero `failed_trace_id` only
as Loki structured metadata. In Explore, open the event details and select
**View failed request trace** to inspect the sampled trace for the original
failed request. This ID is not a Loki label or part of the displayed log line.
Authenticated backend requests add a keyed pseudonymous actor value to server
spans and request-scoped log correlation. It is derived from the Hanko subject
with `DATA_ENCRYPTION_KEY`; raw subjects, names, email, and tokens are not
exported. The pseudonym is not added to metric labels or resource attributes.
It lets operators link sampled logs and traces for the same account while the
key remains unchanged. Treat it as linkable personal data; traces are retained
for up to seven days and Grafana access remains restricted.
Use the development environment for synthetic end-to-end checks; do not create
test assessments in production. Submit an invented-symptom assessment through
an existing verified development account, then confirm the trace has backend
and AI spans, the trace ID appears in sanitized app logs, and Tempo links from
logs and exemplars work. Nginx provides route timing and trace-ID correlation
in its sanitized access log, not a Tempo span. A Helm render does not prove
that the private network path or data links work. Production uses normal
traffic and the same 100% sampling policy.

Both Alloy scrape jobs retain trace receiver accepted, failed, and refused
counters; memory-limiter accepted and refused counters; and Tempo exporter
sent spans, queue size/capacity, send failures, and queue rejections. The
`AlloyTraceReceiverFailing` warning fires per cluster when receipt failures or
refusals, or memory-limiter refusals, continue for at least 10 minutes. Inspect
the counters and Alloy memory; these counters can overlap, so do not sum them
as unique lost spans. The
`AlloyTraceExportFailing` warning fires per cluster when failures continue for at least 10 minutes. Failed sends can be
retried; queue rejections mean spans were not queued. The alert needs sampled
trace traffic and available metrics. It cannot detect an Oracle export failure
if Oracle's metrics remote-write path also fails. It does not check Grafana's
Tempo query path, so verify that path with a synthetic trace as well. See the
[OpenTelemetry collector telemetry guide](https://opentelemetry.io/docs/collector/internal-telemetry/)
for the counter meanings.

Each alert increases its counter families separately before combining results.
This avoids duplicate label sets because `increase()` removes the metric name.

Run the alert rule checks from the GitOps repository root. They require Python 3
and Docker and do not touch the clusters:

```bash
python3 tests/observability/test_trace_export_alert.py
python3 tests/observability/test_alloy_scrape.py
python3 tests/observability/test_github_exporter.py
python3 tests/observability/test_alertmanager_routing.py
```

From the GitOps repository root, run the isolated collector privacy regression
tests after changing Alloy or its configuration. They use synthetic data and do
not touch the clusters. The log test requires Helm, Python 3, and Docker; the
trace test requires Python 3 and Docker. Both use the pinned Alloy
image. Add the Grafana Helm repository before running the log test:

```bash
helm repo add grafana https://grafana.github.io/helm-charts
python3 tests/observability/log_privacy.py
python3 tests/observability/test_alloy_positions_seed.py
python3 tests/observability/trace_privacy.py
```

### Validate development tracing

The development and production AI Deployments each have one replica and use
`Recreate`, so a rollout briefly interrupts inference. Backend metrics use
private port 9091, and AI metrics use port 9464. The deployed trace sampling
rate is 100 percent; metrics do not depend on sampling.

After both deployments roll out, check the following in Prometheus and Grafana:

1. `up{job="oracle-backend",namespace="disease-prediction"}` and
   `up{app="ai",namespace="disease-prediction-dev"}` return `1`.
2. Send a synthetic prediction and find its trace. Confirm it contains backend
   and AI spans, and check its log links and available metric exemplars. Export
   queues and log rate limits mean that a trace or log can still be missing.
3. Check Tempo and Alloy resource use, node disk space, trace privacy, and
   request latency. Production tracing is enabled at 100%; use normal
   production traffic to observe that path.

To stop the development pilot, revert the development deployments' tracing
configuration through GitOps. To stop production tracing, revert the
production application configuration through GitOps. Keep the public
trace-header filters in place. Existing traces expire under Tempo's retention
policy.

### Recover a stale Tailscale trace target

If the Tempo query or trace-ingest Service appeared after Oracle's egress proxy
started, the proxy may keep a missing or stale target even after the Service is
ready. This affects the deployed Tailscale 1.104.4 proxy; see
[Tailscale issue 21426](https://github.com/tailscale/tailscale/issues/21426).
First confirm that the Proxmox tailnet Services are advertised and the
Tailscale policy permits the Oracle egress proxy to reach them.

As a temporary recovery, add an extra key to the operator-managed ConfigMap from
the workstation. This requests a mounted-file refresh without restarting the
proxy pod. The refresh reconciles every target on the shared egress proxy.
Do not change its `binaryData` keys:

```bash
kubectl --context oracle-k3s -n tailscale patch configmap egress-proxies-egress-config \
  --type merge --patch "{\"data\":{\"observability-resync\":\"$(date +%s)\"}}"
```

Wait for the mounted ConfigMap to refresh. Check the proxy logs and verify both
Tempo queries and trace export with a synthetic trace. Also check the other
services that use this egress proxy. Then remove only the temporary key:

```bash
kubectl --context oracle-k3s -n tailscale patch configmap egress-proxies-egress-config \
  --type merge --patch '{"data":{"observability-resync":null}}'
```

The upstream issue is closed; check that a future proxy release includes the
fix before removing this recovery guidance.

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

Email includes critical alerts and a fixed allowlist of production and
infrastructure warnings. Watchdog, informational alerts (including the
informational `CPUThrottlingHigh` quota-ratio alert), InfoInhibitor,
non-critical development alerts, generic `TargetDown` warnings, and unmatched
warnings are discarded. CPU throttling remains visible in Grafana; the
informational rule can fire on short scrape bursts without host CPU pressure.
A critical alert with the same name still reaches email. Critical alerts are
grouped by cluster and severity, wait two minutes, and send changed group
updates no more often than every two hours. Email warnings cover application
failures and missing production metrics, Alloy, Tempo, and Alertmanager
failures, stale Hanko backups, production rollout failures, node and storage
risks, and monitoring configuration risks. Warning groups send changed-group
updates no more often than every six hours; unchanged groups repeat no sooner
than 24 hours.
Set the `recipients` value in the Vault-managed Alertmanager secret to a
comma-separated list; Alertmanager supports multiple RFC 5322 addresses in one
`to` field ([configuration](https://prometheus.io/docs/alerting/latest/configuration/#email_config)).
No recipient address is stored in Git. Each recipient consumes an email
delivery quota unit. Grouping reduces mail, but it does not enforce OCI quota
limits. The sender is shared with Authelia; confirm the live quota and preserve authentication mail headroom. The checked-in
Alertmanager egress policy permits the current OCI SMTP IP on TCP/587. Resolve
the hostname and update that `/32` if the provider changes it. Verify a
controlled email and authentication mail after setup or rotation. The
Alertmanager ingress policy permits Prometheus to scrape both Alertmanager on
TCP/9093 and its configuration reloader on TCP/8080.

Alert email uses a shared HTML and plain-text template. The subject shows the
state, alert count, severity, and cluster. Each alert shows its summary,
description, start time, and selected operational labels instead of the full
label set. The message links to Grafana's alert list, the Prometheus source
alert when available, and a dashboard. Add a `dashboard_url` annotation to a
Prometheus rule when a specific dashboard is available; otherwise the email
links to the Kubernetes cluster dashboard or the monitoring scrape dashboard.
Add `runbook_url` when a checked-in or maintained runbook exists. For example,
the production AI alerts link to the prediction telemetry dashboard.

Grafana's alerting guidance recommends a short summary, actionable description,
and dashboard or runbook links for first responders. See [Grafana alerting best
practices](https://grafana.com/docs/grafana/latest/alerting/guides/best-practices/)
and the [Prometheus notification template reference](https://prometheus.io/docs/alerting/latest/notifications/).

The production AI metrics listener uses the private Service port 9464. Its
ServiceMonitor target is
`up{job="ai",namespace="disease-prediction-prod",cluster="proxmox"}`.
`ProductionAiMetricsUnavailable` alerts if Prometheus has no successful scrape
of the production target for 10 minutes. Production AI exports 100% of traces to
the local Proxmox Alloy receiver on port 4318; its NetworkPolicy permits only
cluster DNS and that receiver for egress.

The production backend exposes its private management metrics listener on
port 9091. The Oracle Prometheus Agent discovers backend pods in both
application namespaces and remote-writes the selected metrics to Proxmox.
Network policy permits only that agent to scrape the production listener.
`ProductionBackendMetricsUnavailable` alerts if fewer than two backend targets
scrape successfully for 10 minutes. Production backend exports 100% of traces
to the local Oracle Alloy receiver on port 4318. Its egress policy grants only
that backend access to the receiver.

The Oracle Agent scrapes once per minute. Tracing adds no Prometheus time
series; check the Alloy send/queue/receiver counters, Tempo ingestion, the
seven-day Tempo retention, and Prometheus memory after rollout. Prometheus
peaked at 1,485 MiB against its former 1,536 MiB limit, so its request and
limit were raised. Do not enable the Tempo metrics generator without a separate
capacity test.

Backend image `0.1.0` has applied Flyway migrations V6–V9 in production, and
the application and schema are healthy. That rollout occurred before a
verified production backup was available. On 2026-12-15, an encrypted
post-migration V1–V9 baseline was created and restored into an isolated
temporary database. This baseline cannot undo the migration and is not a full
recovery test. The database has one instance on local-path storage and no
recurring off-node PostgreSQL backup target. See the [production database
backup procedure](prod-app-backup.md). Require a verified fresh backup before
future production releases that change the schema.

## Resource sizing

Oracle Grafana reached about 536 MiB and the Prometheus Agent about 134 MiB,
above their former 512 MiB and 128 MiB limits. Neither pod restarted. The Oracle
node had about 3.83 GiB of free memory at review, and the monitoring namespace
has no ResourceQuota. Grafana now requests 512 MiB and has a 768 MiB limit; the
Agent requests 128 MiB and has a 192 MiB limit. Together these changes add
192 MiB of memory requests and 320 MiB of limits. The node's aggregate pod
memory limits are about 104% of allocatable memory after the change, so keep
watching actual node use and memory pressure; the limit total is an overcommit
ceiling, not reserved memory. Proxmox Prometheus requests 1,536 MiB and
has a 2 GiB limit. It currently has about 186,500 head series, roughly 3.1 GiB
of blocks, and a 243 MiB write-ahead log. Its working set peaked at 1,485 MiB,
close to the former 1.5 GiB limit. The `PrometheusMemoryNearLimit` critical
alert fires above 90% of the current limit for 10 minutes.

The Infinity plugin runs inside Grafana's existing memory limit and uses the
Grafana data volume. A local test used about 37 MiB of process memory and 50 MiB
of plugin files; cluster usage can differ. Check Grafana memory and volume space
after installing or upgrading the plugin.

Before the move, peaks were 18 MiB for Alertmanager, 35 MiB for the operator,
36 MiB for kube-state-metrics, and 9 MiB for node-exporter. Proxmox uses
request/limit pairs of 32/64, 64/128, 48/96, and 16/32 MiB for those
components. Oracle uses the same 48/96 MiB kube-state-metrics and 16/32 MiB
node-exporter settings. The Oracle metrics ingress and Proxmox metrics egress
proxy each request 64 MiB. The Grafana dashboard sidecar peaked at 79 MiB, so
its 64/128 MiB settings stay. Requests reserve scheduler capacity; limits cap
use. Neither setting lowers a running process's current memory.

The Proxmox Loki pod requests 100m CPU and 384 MiB memory, with limits of
500m CPU and 768 MiB. Each Alloy deployment requests 25m CPU and 96 MiB memory,
with limits of 150m CPU and 256 MiB and a 128 MiB positions claim per cluster.
After a collector rollout, check working-set memory against that limit and
check for failed or refused spans before assessing the pilot. Oracle's Alloy
working set reached about 198 MiB before this change. Query
`container_memory_working_set_bytes{namespace="monitoring",container="alloy"}`
and `increase(otelcol_receiver_refused_spans_total[15m])` in Prometheus; also
check `otelcol_receiver_failed_spans_total`. Missing series do not prove zero
failures. Tempo requests 100m CPU and 512 MiB memory on Proxmox, with limits
of 500m CPU and 1 GiB. Keep an eye on these values as production traffic grows.

The GitHub Actions exporter requests 10m CPU and 32 MiB memory, with limits of
100m CPU and 128 MiB. Its Prometheus scrape drops generic Go, process, and HTTP
handler metrics, and caps retained samples at 15,000. The Oracle Prometheus
Agent requests 50m CPU and 192 MiB memory, with limits of 300m CPU and 384 MiB.
These additions use one replica each and no host log mounts.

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
2. Create a fine-grained GitHub token owned by `Disease-Prediction-ASET26`.
   Limit it to the repositories to monitor and grant repository permission
   **Actions: Read-only**. Store its plain-text value in the same OCI Vault as
   `github_actions_read_metadata`. Never put it in Git or command output. Grafana
   needs this Secret before its pod starts.
3. Add the Tailscale tag owners, service auto-approvers, and grants for
   TCP/8080, TCP/9100, TCP/9090, TCP/3100, TCP/3200, and TCP/4318 from the
   [Tailscale guide](tailscale.md#connect-selected-kubernetes-services).
   TCP/9090 carries Prometheus queries and remote writes; TCP/3100 carries
   Loki writes and queries; TCP/3200 and TCP/4318 carry Tempo queries and
   trace writes.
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
the **Operations** folder contains the Git-managed dashboards. Chart
default dashboards are disabled; the Oracle monitoring Application removes
old chart dashboard ConfigMaps after a healthy sync.

When rotating the GitHub token, create a new version of the OCI Vault secret,
wait for `externalsecret/github-actions-api` to sync, then restart Grafana so it
reads the new environment value. Confirm the job-attempt dashboard can query a
run without displaying the token:

```bash
kubectl --context oracle-k3s -n monitoring rollout restart deployment/monitoring-grafana
kubectl --context oracle-k3s -n monitoring rollout status deployment/monitoring-grafana --timeout=180s
```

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

To roll back tracing, disable it in each application through GitOps and wait
for the deployments to finish. Review the Argo CD diff and confirm new spans
stop arriving. Proxmox monitoring does not prune, so explicitly remove any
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
- [Grafana alerting best practices](https://grafana.com/docs/grafana/latest/alerting/guides/best-practices/)
- [Prometheus notification template reference](https://prometheus.io/docs/alerting/latest/notifications/)
- [Grafana Alloy Kubernetes log collection](https://grafana.com/docs/alloy/latest/collect/logs-in-kubernetes/)
- [Grafana Loki monolithic Helm installation](https://grafana.com/docs/loki/latest/setup/install/helm/install-monolithic/)
- [GitHub Actions exporter metrics and webhook setup](https://github.com/cpanato/github_actions_exporter)
- [Grafana Generic OAuth](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/generic-oauth/)
- [Authelia Grafana OIDC integration](https://www.authelia.com/integration/openid-connect/clients/grafana/)
