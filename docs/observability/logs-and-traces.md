# Logs and traces

Use this guide to understand collected fields, diagnose missing records, or maintain collectors.
Start with the [dashboard guide](../README.md) for routine inspection. Use
[operations](operations.md) for stack setup, resource checks, alerts, and removal. Run commands from
the GitOps repository root.

## Contents

- [Log fields and privacy](#log-and-pipeline-data)
- [Collector positions and rollout](#seed-positions-before-the-first-rollout)
- [Trace collection and storage](#trace-collection-and-storage)
- [Local regression checks](#local-regression-checks)
- [Development tracing check](#validate-development-tracing)
- [Stale Tailscale trace target](#recover-a-stale-tailscale-trace-target)
- [Host log retention](#host-log-retention)

## Log and pipeline data

Alloy reads container logs only from the app namespaces. Oracle Alloy reads `disease-prediction` and
`disease-prediction-prod` and keeps only frontend and backend pods. Proxmox Alloy reads
`disease-prediction-dev` and `disease-prediction-prod` and keeps only AI pods. The Kubernetes API
source avoids privileged host log mounts. Alloy uses the `cluster`, `namespace`, `app`, and
`container` labels; it keeps Loki label cardinality bounded. The pod name is retained as structured
metadata for frontend, backend, and AI log investigation, never as an indexed label. Pod UIDs remain
dropped.

### Route and source fields

Before writing logs, frontend Nginx maps request URIs to reviewed route templates, such as
`/reports/:assessmentId`; it replaces unknown paths with `/unmatched`. Dynamic IDs, invitation
tokens, query values, request bodies, headers, and client addresses are not written. Alloy accepts
only the same finite route list and stores `route` as structured metadata, never as a Loki label.
Alloy trims the record-ending line break returned by the Kubernetes log source before strict
parsing. A malformed or unrecognized access record becomes a fixed placeholder. Oracle Alloy counts
these fixed frontend placeholders in `frontend_unclassified_log_records_total`, with the bounded
reason `access` or `log`. Its application dimensions are app, container, namespace, and reason;
standard Alloy and Prometheus scrape labels identify the collector. The Oracle scrape allowlist
retains it. The Application Logs and Errors dashboard shows the one-hour count. A nonzero value
signals format drift; review and test the parser before accepting a new input format. Nginx writes
only emergency-level internal errors to container logs because its normal error format can contain
raw request paths. HTTP failures remain visible in sanitized access records with route, status, and
request/upstream durations. Imported Nginx error lines retain only their recognized severity; other
frontend lines also become fixed placeholders. Alloy filters common URLs, query strings, UUIDs,
email addresses, bearer tokens, and named fields used for symptoms, diagnoses, conditions, history,
clinical notes, medications, allergies, prediction text, names, contact details, birth dates,
credentials, and raw identifiers. Quoted scalar values are redacted in place. Before scrubbing
backend and AI application logs, Alloy captures only validated operational fields: canonical routes,
methods, status codes, durations, trace and span IDs, the backend's keyed actor pseudonym, and
bounded error fields. The event formatter rebuilds the safe request summary from those fields, so
their position after a sensitive value does not erase them. Unknown fields and free-form message
text are still excluded. Tomcat and Spring MVC failure records also retain their fixed source
family, canonical route, method, status, exception class, and application-relative source location.
A 5xx failure is classified as `ERROR`; other records keep their validated source severity.
Suppressed framework messages retain the family, route, method, and status without the original
message. If an unquoted sensitive value contains more than one word, Alloy keeps the safe prefix and
replaces the rest of that line so later words cannot leak. Alloy does not try to parse sensitive
arrays or objects with regular expressions. It keeps fields before the sensitive key and replaces
the rest of the line, including nested values and any fields after it. Recognized request fields are
rebuilt from the earlier validated captures. Canaries cover nested, dotted, multiword,
comma-separated, and bracket-containing values, including safe context placed after the sensitive
value. A request log may retain `actor_id` only in the backend's `usr_` plus 32 lowercase
hexadecimal keyed pseudonym form. This pseudonym is linkable personal data; raw account IDs and
email addresses are never used for correlation. The backend adds it only to authenticated
request-completion events; anonymous completion records have no actor field. Oracle Alloy also keeps
fixed-format assessment/report lifecycle checks, access-denial action/resource types, and
identity-provider refusal category and exception type. These records retain their source severity,
trace context, and keyed actor pseudonym when present; free-form tails and exception messages are
discarded. It also keeps selected backend operational events: report handoff and email notification
counts, fixed invitation/bootstrap outcomes, and access-audit action/resource/outcome values.
Failure records may include a validated exception class and an application-relative source class and
line. Other message text, exception messages, stacks, names, email addresses, record IDs, and
request content are discarded. The bounded Spring logger name is structured metadata, not a Loki
label. Recognized access records retain supported methods, status codes, and numeric Nginx request
and upstream durations. Route templates remain line fields or structured metadata in Loki, never
Loki labels. The successful-probe filter accepts the same optional trace and upstream timing fields
as the access parser. It drops successful kubelet probes before Loki and histogram processing;
browser requests to `/` remain visible with their validated duration. Oracle Alloy exposes the
validated Nginx `request_time_s` as the `loki_process_custom_frontend_request_duration_seconds`
histogram before Loki rate limiting; its only application dimensions are namespace, app, and the
fixed route template. There are 44 route templates, two namespaces, and 11 histogram series per
observed route/namespace pair (eight finite buckets, the infinite bucket, sum, and count), for at
most about 968 such series. Idle histograms expire from Alloy after 10 minutes. Backend request
metrics remain the API latency source; the frontend histogram helps find slow routes but is not an
SLO measurement. Frontend API records retain `trace_sampled=true` as structured metadata. Nginx
removes caller-supplied trace context and does not export a Tempo span. It records only the
validated trace ID returned by the backend. Backend and AI records can retain trace IDs for linking.

### Severity and fallback records

For recognized formats, Alloy adds a finite `level` value as Loki structured metadata, not an
indexed label. It preserves backend levels and Nginx severity; sanitized access records map 5xx to
`error` and other valid statuses to `info`. Spring Boot 4 backend records are parsed from the fixed
`timestamp LEVEL PID --- [application] [thread] [correlation] logger :` prefix. Alloy keeps the
validated level and bounded logger token as structured metadata, not labels, while rebuilding the
message from allowlisted fields. If the source level is missing on a validated `Request completed`
event, its numeric HTTP status supplies a bounded severity: 1xx–4xx is INFO and 5xx is ERROR. Other
unrecognized events keep no guessed level. The AI pipeline preserves its fixed `INFO` and `ERROR`
prefixes and marks 5xx records as `error`. Unrecognized formats get no guessed level. Loki
explicitly allows structured metadata and level discovery. Sanitized backend and AI fallback records
use a display-only `UNKNOWN` prefix when Alloy cannot parse the source level; they do not get a
`level` metadata value. The app-log error panels filter `level` metadata for error, fatal, and
critical records; they do not count a successful `error=false` field as an error. HTTP 5xx panels
remain separate so unclassified records can still be found by status. The production AI metrics
alert also checks a label-free telemetry readiness gauge, so one observed request series cannot hide
missing instrumentation. Repeated failed model readiness checks have a separate warning alert;
successful health and readiness probes stay quiet.

### Privacy boundary

Trace spans may retain a bounded exception type and a validated app-relative `exception.location`
value (or `external`), but never exception messages. Pattern filters cannot guarantee removal of
names or clinical data written as unstructured prose, including text in backend audit failures and
exception messages. Do not log request or response bodies or clinical data. Review new log formats
before sending them to Loki. Emit endpoint, status, duration, trace context, bounded error
type/category, and approved stage fields at the source; never depend on collector regexes as the
primary privacy boundary. Fixing filters does not clean records already in Loki; they remain until
retention removes them. Grafana grants the `admins` group its admin role and other signed-in
Authelia users the Viewer role. Both roles can read these logs.

Oracle Alloy discards the known successful frontend kubelet probe records before redaction and rate
limiting. Failed probes and other requests remain. Probe matching uses the request path, status, and
user agent in the existing development and production formats and the normalized source format. A
client can imitate that user agent on a successful request to the same path.

### Rate limits and dropped records

Alloy drops raw lines over 16 KiB, sanitizes known fields, then drops emitted lines over 8 KiB. After
sanitization, it matches known severe formats: the timestamped Spring Boot `WARN`/`ERROR` prefix,
normalized Nginx warning/error and 5xx access lines, the AI app's fixed-format sanitized Uvicorn
exception line, sanitized Uvicorn 5xx access lines, and fixed-route request-completion 5xx lines.
Unknown formats stay in the normal-log bucket; an `ERROR` or `WARN` word alone does not promote a
line.

The Proxmox AI pipeline maps both `WARN:` and Python's `WARNING:` prefix to the bounded warning
level. Oracle client-error events preserve only approved event kinds, including `api_server_error`,
and the bounded error type and route-group fields.

Each app and environment has a bounded log-rate budget. In production, the priority reserve is 1.2
lines/s and normal logs get 0.6 lines/s. In development, the rates are 0.21 and 0.09 lines/s. Oracle
frontend uses its normal allocation for two buckets: access records with a validated trace ID and
`trace_sampled=true` get 0.3 lines/s in production and 0.06 in development; other frontend normal
records get 0.3 and 0.03 lines/s. This keeps the frontend totals at 1.8 and 0.3 lines/s. Other
normal records and unknown formats stay in the normal bucket; recognized 5xx records stay in the
critical reserve.

Each bucket has five burst tokens. With three apps across both environments, the 8 KiB line ceiling
bounds the theoretical app payload to 50.4 KiB/s and the combined burst to 560 KiB, including the two
Oracle sampled-frontend buckets. Loki allows about 102 KiB/s and a 1 MiB burst. The remaining
room is for push encoding and labels; observed traffic can also include protocol overhead.

This is a bounded reserve, not a guarantee to retain every error during an error storm.
High-priority records above their per-app rate or five-line burst are still dropped. Unrecognized or
changed log formats use the normal bucket and can also be dropped. Use application error metrics as
the failure count; logs provide supporting detail. Loki itself rejects lines over 16 KiB. Alloy does
not retry Loki HTTP 429 responses and tries other failed writes at most once. The
`Alloy dropped lines (1h)` panel excludes intentional successful- probe drops. Its rate-limit
counters aggregate environment/class details; Loki delivery failures remain separate. Alloy's
internal metrics are scraped once per minute.

### Saved collector positions

Each Alloy stores source positions on its own 128 MiB local-path claim. This helps it resume after
pod replacement without rereading all available pod logs; the upstream Kubernetes source has also
[reported replay despite saved positions](https://github.com/grafana/alloy/issues/876). The first
rollout from `emptyDir` needs a positions snapshot. Without one it can replay old logs; the rate
limit may discard some during that replay, and unknown-format old logs can still contain private
text. Each collector uses `Recreate`, so its restart briefly interrupts log collection and trace
intake. Check collector readiness and drop counters after rollout. Kubernetes log rotation can
remove lines while a collector is down, and saved positions do not confirm Loki received a line.
Node or claim loss also loses the positions. Local-path claim sizes do not enforce a hard disk
quota; monitor node disk space. Keep the claim when moving or rolling back a collector if its
positions are still needed.

### Seed positions before the first rollout

Do this only for the first move from `emptyDir` to new claims. The snapshot reduces replay but
cannot eliminate it. Alloy saves positions every 10 seconds; the snapshot is older than the cutover
and cannot include pods discovered after it. Unknown-format old log lines may still expose private
text. Keep the source collectors running until both snapshots are copied. Delete both seed Jobs and
deny policies, then merge promptly and expect the automated Argo CD sync to begin the collector
rollout. Do not copy into an existing positions file or wait for a separate manual sync after
merging.

From the GitOps repository root, stage the versioned claims, deny-all network policies, and
temporary Jobs in both clusters before merging the change. The claims use `WaitForFirstConsumer`, so
the Jobs bind them on the collector nodes. Each Job uses the already pinned Alloy image, requests 5m
CPU and 16 MiB memory, has no service account token, and mounts only its positions claim and a small
memory volume. The NetworkPolicy denies Job ingress and egress.

If the Oracle kubeconfig context needs an API endpoint override, export `ORACLE_API_SERVER` and
`ORACLE_API_TLS_NAME` with the reachable HTTPS endpoint and its certificate name before running the
following Bash commands. They pass both options to every Oracle Kubernetes command and the seed
helper. Omit both variables when the context works without overrides. Do not disable TLS checks.

Run the following on the operator machine only when the merge can proceed immediately after the
script completes. It stops if either claim or NetworkPolicy already exists or any command fails. The
script copies each snapshot through the Kubernetes API without printing it or saving it locally. It
checks the source collector, claim, node, Job policies, and copy. It rejects a positions file older
than 30 seconds. A second matching NetworkPolicy that allows traffic blocks the copy.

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

Do not merge if either copy or Job fails. Complete the merge within two minutes of the first copy;
if that is not possible, stop and plan a fresh snapshot instead. This time limit bounds only the
cutover delay; it does not bound old log age for an absent cursor or guarantee zero replay.

After the merge, wait for both Alloy deployments and check log drops, memory, and trace receiver and
exporter failures before assessing the pilot. If a copy fails, do not roll out. Delete the temporary
Job and policy, preserve the claim, and inspect the failure without printing the positions file. A
partial seed file or an existing positions file blocks another copy and requires review. Jobs expire
10 minutes after completion; the NetworkPolicy requires explicit cleanup.

### Reconcile Alloy's Recreate strategy

Argo CD uses server-side apply for monitoring resources. When an Alloy Deployment changes from
Kubernetes' default `RollingUpdate` strategy to `Recreate`, server- side apply can retain defaulted
`rollingUpdate` fields. Kubernetes rejects that combination. The Alloy chart sets
`argocd.argoproj.io/sync-options: Replace=true` on each collector Deployment so Argo CD replaces
that resource with the complete valid manifest. Argo CD documents that the resource-level option
takes precedence over server-side apply. See its
[Replace sync option](https://argo-cd.readthedocs.io/en/release-3.5/user-guide/sync-options/#replace-resource-instead-of-applying-changes).
This override applies only to the Alloy Deployments.

After the sync, check both deployments and confirm each uses its existing positions claim.
`Recreate` stops the old collector before starting its replacement, so log and trace collection
pauses briefly. Run these commands from an operator shell with access to both cluster contexts:

```bash
kubectl --context oracle-k3s -n monitoring rollout status deployment/oracle-alloy
kubectl --context proxmox-k3s -n monitoring rollout status deployment/proxmox-alloy
kubectl --context oracle-k3s -n monitoring get deployment oracle-alloy \
  -o jsonpath='{.spec.strategy.type}{" "}{.spec.template.spec.volumes[?(@.name=="storage")].persistentVolumeClaim.claimName}{"\n"}'
kubectl --context proxmox-k3s -n monitoring get deployment proxmox-alloy \
  -o jsonpath='{.spec.strategy.type}{" "}{.spec.template.spec.volumes[?(@.name=="storage")].persistentVolumeClaim.claimName}{"\n"}'
```

## Log storage and delivery limits

At the maximum sustained rate and line size, the source pipelines can send about 4.5 GB per day of
uncompressed log payload, including about 89 GB from Oracle over a 30-day month. Failed writes can
increase network transfer. Actual traffic is normally much lower, but a sustained peak could fill
the node filesystem before seven-day retention removes older data. The 5 GiB local-path claim is a
storage request, not an enforced quota. Monitor filesystem space and log drops, and check
tenancy-wide data transfer in the OCI Console.

### Loki storage and access

Loki runs as one monolithic Proxmox pod with a 5 GiB local-path volume and seven-day retention.
Metric queries return at most 500 series, log queries at most 10,000 entries, and a query times out
after 30 seconds. Grafana's Loki data source requests up to 2,000 lines by default. Application
Overview's log panels request up to 1,000 lines per query. These display limits do not control
collection or retention. Loki's unauthenticated API is reachable only from selected monitoring pods
and the Proxmox Tailscale ingress proxies; the cross-cluster service is reachable only over Tailscale
TCP/3100. There is no public Loki route. The one-replica filesystem store is suitable for this
small, short-lived triage setup, not high availability or durable audit retention. A disk loss or
full volume can interrupt ingestion and lose logs. Increase retention or use object storage only
after sizing and access requirements are reviewed.

## Trace collection and storage

Tempo is a single Proxmox pod for development and production traces. It requests 100m CPU and 512
MiB RAM, has a 500m CPU and 1 GiB limit, and stores traces in a local 5 GiB claim with seven-day
retention. Ingestion is limited to 5,000 bytes per second with a 128 KiB burst. Local-path claims do
not enforce a hard disk quota, and storage overhead and delayed deletion can exceed this estimate.
Monitor node disk space and Tempo memory. This single local disk is not a durable or highly
available trace store; treat trace history as short-lived diagnostic data.

Proxmox Prometheus scrapes a small set of Tempo readiness, ingestion, block, compaction, retention,
and error metrics. In Prometheus, check `up{job="tempo",cluster="proxmox"}` and
`tempo_live_store_ready` before reviewing traces. `sum(tempodb_backend_bytes_total{job="tempo"})`
counts backend blocks, including blocks marked as compacted. It excludes some write-ahead log (WAL),
cache, and filesystem overhead, so it is not total claim usage or a hard limit. Check node
filesystem space separately.

To measure the allocated space in the Tempo volume, run the read-only Job from the GitOps repository
root. It runs on Tempo's node as the same non-root user. It prints one number: bytes allocated to
files in the volume, rounded to KiB. The scan is not an atomic snapshot and does not include deleted
files that are still open. A permission or scan error fails the Job instead of reporting a partial
size.

```bash
kubectl --context proxmox-k3s apply -f tests/observability/tempo-storage-check/networkpolicy.yaml
kubectl --context proxmox-k3s create -f tests/observability/tempo-storage-check/job.yaml
kubectl --context proxmox-k3s -n monitoring wait --for=condition=complete job/tempo-storage-check --timeout=150s
kubectl --context proxmox-k3s -n monitoring logs job/tempo-storage-check
kubectl --context proxmox-k3s delete -k tests/observability/tempo-storage-check --ignore-not-found
```

If the Job fails or the wait times out, inspect its status and logs. Delete the Job and
NetworkPolicy with the last command before trying again. The Job also expires 10 minutes after it
finishes; the NetworkPolicy requires cleanup.

After traces have been stored for more than seven days, compare
`increase(tempodb_retention_marked_for_deletion_total[24h])` and
`increase(tempodb_retention_deleted_total[24h])` with retention and compaction errors. Retention and
deletion run asynchronously; a short pilot or a period without trace blocks can show zero deletions.
The metrics do not prove that every trace is removed exactly at seven days.

### Trace fields and sampling

The application exporters and Alloy use bounded queues. Cross-cluster trace writes enter the Proxmox
Alloy receiver before reaching Tempo, so they pass through its privacy filter. Instrumented
applications omit request bodies, query values, clinical data, and exception messages from spans.
Alloy applies a second allowlist before forwarding traces; it keeps only valid exception types and
bounded `error.type` values, fixed `handled_server_error` categories, and relative exception
locations. Absolute filesystem paths are dropped. The public development and production routes
remove incoming trace context and baggage. Development and production tracing are enabled at 100%
sampling; the AI service follows the sampled parent trace. Nginx carries the trace ID and route
timing in its sanitized access record but does not export a span. Privacy allowlists, resource
limits, bounded queues, and seven-day retention remain in force. Metrics remain independent of trace
sampling. Loki has a low log rate limit, so a trace can exist without a matching log line.

Alloy preserves only the approved application service names and environments. Missing or invalid
resource values become `unknown`; app exporters should set `service.name` and
`deployment.environment.name` explicitly so spans remain grouped by service.

### Link a log to its request trace

Grafana links Prometheus exemplars to Tempo and links trace IDs in logs to Tempo. Tempo's
trace-to-logs link searches backend and AI logs by trace ID. Browser client-error events keep a
validated, non-zero `failed_trace_id` only as Loki structured metadata. In Explore, open the event
details and select **View failed request trace** to inspect the sampled trace for the original
failed request. This ID is not a Loki label or part of the displayed log line. Authenticated backend
requests add a keyed pseudonymous actor value to server spans and request-scoped log correlation. It
is derived from the Hanko subject with `DATA_ENCRYPTION_KEY`; raw subjects, names, email, and tokens
are not exported. The pseudonym is not added to metric labels or resource attributes. It lets
operators link sampled logs and traces for the same account while the key remains unchanged. Treat
it as linkable personal data; traces are retained for up to seven days and Grafana access remains
restricted. Use the development environment for synthetic end-to-end checks; do not create test
assessments in production. Submit an invented-symptom assessment through an existing verified
development account, then confirm the trace has backend and AI spans, the trace ID appears in
sanitized app logs, and Tempo links from logs and exemplars work. Nginx provides route timing and
trace-ID correlation in its sanitized access log, not a Tempo span. A Helm render does not prove
that the private network path or data links work. Production uses normal traffic and the same 100%
sampling policy.

### Collector failure alerts

Both Alloy scrape jobs retain trace receiver accepted, failed, and refused counters; memory-limiter
accepted and refused counters; and Tempo exporter sent spans, queue size/capacity, send failures,
and queue rejections. The `AlloyTraceReceiverFailing` warning fires per cluster when receipt
failures or refusals, or memory-limiter refusals, continue for at least 10 minutes. Inspect the
counters and Alloy memory; these counters can overlap, so do not sum them as unique lost spans. The
`AlloyTraceExportFailing` warning fires per cluster when failures continue for at least 10 minutes.
Failed sends can be retried; queue rejections mean spans were not queued. The alert needs sampled
trace traffic and available metrics. It cannot detect an Oracle export failure if Oracle's metrics
remote-write path also fails. It does not check Grafana's Tempo query path, so verify that path with
a synthetic trace as well. See the
[OpenTelemetry collector telemetry guide](https://opentelemetry.io/docs/collector/internal-telemetry/)
for the counter meanings.

Each alert increases its counter families separately before combining results. This avoids duplicate
label sets because `increase()` removes the metric name.

## Local regression checks

Run the alert rule checks from the GitOps repository root. They require Python 3 and Docker and do
not touch the clusters:

```bash
python3 tests/observability/test_trace_export_alert.py
python3 tests/observability/test_alloy_scrape.py
python3 tests/observability/test_github_exporter.py
python3 tests/observability/test_alertmanager_routing.py
```

From the GitOps repository root, run the isolated collector privacy regression tests after changing
Alloy or its configuration. They use synthetic data and do not touch the clusters. The log test
requires Helm, Python 3, and Docker; the trace test requires Python 3 and Docker. Both use the
pinned Alloy image. Add the Grafana Helm repository before running the log test:

```bash
helm repo add grafana https://grafana.github.io/helm-charts
python3 tests/observability/log_privacy.py
python3 tests/observability/test_alloy_positions_seed.py
python3 tests/observability/trace_privacy.py
```

### Validate development tracing

The development and production AI Deployments each have one replica and use `Recreate`, so a rollout
briefly interrupts inference. Backend metrics use private port 9091, and AI metrics use port 9464.
The deployed trace sampling rate is 100 percent; metrics do not depend on sampling.

After both deployments roll out, check the following in Prometheus and Grafana:

1. `up{job="oracle-backend",namespace="disease-prediction"}` and
   `up{app="ai",namespace="disease-prediction-dev"}` return `1`.
2. Send a synthetic prediction and find its trace. Confirm it contains backend and AI spans, and
   check its log links and available metric exemplars. Export queues and log rate limits mean that a
   trace or log can still be missing.
3. Check Tempo and Alloy resource use, node disk space, trace privacy, and request latency.
   Production tracing is enabled at 100%; use normal production traffic to observe that path.

To stop the development pilot, revert the development deployments' tracing configuration through
GitOps. To stop production tracing, revert the production application configuration through GitOps.
Keep the public trace-header filters in place. Existing traces expire under Tempo's retention
policy.

### Recover a stale Tailscale trace target

If the Tempo query or trace-ingest Service appeared after Oracle's egress proxy started, the proxy
may keep a missing or stale target even after the Service is ready. This affects the deployed
Tailscale 1.104.4 proxy; see
[Tailscale issue 21426](https://github.com/tailscale/tailscale/issues/21426). First confirm that the
Proxmox tailnet Services are advertised and the Tailscale policy permits the Oracle egress proxy to
reach them.

As a temporary recovery, add an extra key to the operator-managed ConfigMap from the workstation.
This requests a mounted-file refresh without restarting the proxy pod. The refresh reconciles every
target on the shared egress proxy. Do not change its `binaryData` keys:

```bash
kubectl --context oracle-k3s -n tailscale patch configmap egress-proxies-egress-config \
  --type merge --patch "{\"data\":{\"observability-resync\":\"$(date +%s)\"}}"
```

Wait for the mounted ConfigMap to refresh. Check the proxy logs and verify both Tempo queries and
trace export with a synthetic trace. Also check the other services that use this egress proxy. Then
remove only the temporary key:

```bash
kubectl --context oracle-k3s -n tailscale patch configmap egress-proxies-egress-config \
  --type merge --patch '{"data":{"observability-resync":null}}'
```

The upstream issue is closed; check that a future proxy release includes the fix before removing
this recovery guidance.

## Host log retention

Logs stay on the Oracle VM. The cluster does not run a log collector, so this policy adds no
Kubernetes workload.

| Log source                                          | Policy                                                                                                           |
| --------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| System journal                                      | Keep up to seven days on disk, capped at 256 MiB. Runtime is capped at 64 MiB.                                   |
| Pod logs in every namespace, including `monitoring` | Kubelet rotates at 10 MiB and keeps up to five files. A daily timer deletes rotated files older than seven days. |
| K3s containerd                                      | Rotate daily and compress old files. A daily timer deletes rotations older than seven days.                      |

This includes logs from Prometheus, Alertmanager, Grafana, and the other monitoring pods. The
cluster has no log collector, so pod logs stay on the Oracle VM. The seven-day limit applies to
rotated files; active files remain, and size-based rotation can remove older entries sooner. The
cleanup timer only deletes rotated files. The system journal can also remove entries sooner if it
reaches its size cap.

### Preview and apply

Connect to the cluster over Tailscale first. See the
[private access guide](../platform/tailscale.md). From the GitOps repository root, preview the host
changes:

```bash
ansible-playbook --check --diff \
  -i 'oracle-k3s,' \
  -u opc \
  --private-key "$HOME/.ssh/disease-prediction-oci.key" \
  clusters/oracle/automation/ansible/playbooks/log-retention.yml
```

Review the diff, then run the same command without `--check --diff` to apply it. This restarts
journald only if its settings change. It does not restart K3s. It also removes old rotated logs once
during apply, then daily from the systemd timer.

### Check retention

Run these commands from a private SSH session:

```bash
sudo journalctl --disk-usage
systemctl list-timers logrotate.timer k3s-log-prune.timer
sudo systemd-analyze cat-config systemd/journald.conf
sudo logrotate -d /etc/logrotate.conf
```

The journal configuration should show `MaxRetentionSec=7day` and `SystemMaxUse=256M`. The logrotate
command uses debug mode; it checks the configuration without rotating files.

### Change or remove the policy

Edit the tracked Ansible playbook to change the limits or age, then preview and apply it again. Keep
the playbook and this guide in sync.

To remove the seven-day policies, preview and run
`clusters/oracle/automation/ansible/playbooks/remove-log-retention.yml`:

```bash
ansible-playbook --check --diff \
  -i 'oracle-k3s,' \
  -u opc \
  --private-key "$HOME/.ssh/disease-prediction-oci.key" \
  clusters/oracle/automation/ansible/playbooks/remove-log-retention.yml
```

Review the diff, then run it again without `--check --diff`. It stops the K3s log cleanup timer and
removes its script, the containerd rule, and the journald drop-in. It keeps existing journal files
and `/var/log/journal`, so journald continues using disk storage with system defaults. The seven-day
age limit no longer applies.

### References

- [Kubernetes container log rotation](https://kubernetes.io/docs/concepts/cluster-administration/logging/)
- [K3s log locations](https://docs.k3s.io/faq#how-do-i-configure-containerd)
- [systemd journal settings](https://www.freedesktop.org/software/systemd/man/latest/journald.conf.html)
