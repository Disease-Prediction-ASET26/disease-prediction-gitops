# Operate the Disease Prediction stacks

Dev and production have separate frontends, backends, model workloads, database roles, and database
credentials. The frontend and backend run on Oracle K3s. The model workloads and PostgreSQL run on
Proxmox K3s. The two databases share one PostgreSQL instance and its availability, storage, and CPU.

| Environment | Public hostname         | Oracle namespace          | Proxmox namespace         | Database                  |
| ----------- | ----------------------- | ------------------------- | ------------------------- | ------------------------- |
| Dev         | `dev.pocket-doc.app`    | `disease-prediction`      | `disease-prediction-dev`  | `disease_prediction_dev`  |
| Production  | `health.pocket-doc.app` | `disease-prediction-prod` | `disease-prediction-prod` | `disease_prediction_prod` |

Both frontend routes are public. The frontend proxies `/api/` to its backend; the backend requires a
valid Hanko session for patient API requests. See the [Hanko guide](hanko.md) for the login and
authorization flow. The backend calls its environment's model service and PostgreSQL through
separate Tailscale egress proxies. PostgreSQL also uses TLS with hostname and CA verification. See
the [domain and ingress guide](../platform/domain-ingress.md) for route setup and the
[Tailscale guide](../platform/tailscale.md) for the required tags, service approvals, and access
grants.

```mermaid
flowchart LR
  browser[Browser] -->|HTTPS| edge[Cloudflare and Traefik]
  subgraph oracle[Oracle K3s]
    edge -->|Public request| frontend[Environment frontend]
    frontend -->|API| backend[Environment backend]
    backend -->|Private service| egress[Tailscale egress proxy]
  end
  subgraph proxmox[Proxmox K3s]
    ingress[Tailscale ingress proxy] -->|TCP 8000| model[Environment model]
    ingress -->|TCP 5432| database[(Shared PostgreSQL instance)]
  end
  egress -->|Tailscale| ingress
```

Each environment has a separate proxy identity and model service. Network policies restrict
application traffic to its environment's proxy. A proxy or cluster outage interrupts its
connections; the proxy groups and database have one replica each.

## Model releases

Train and review classifiers outside K3s. The deployed service does not train. Follow the
[model training and release guide](https://github.com/Disease-Prediction-ASET26/disease-prediction-ai/tree/develop/docs)
to package a reviewed classifier and record its digest and checksum. The dev release uses the
classifier pinned in `model-release-dev.json`. Production uses the separately approved classifier
pinned in `model-release-prod.json`. To promote a new classifier, update the production release file
and merge it through `develop` to `main`.

The release workflow builds and checks native AMD64 and ARM64 images. It includes the trained
classifier and the pinned ClinicalBERT and MiniLM assets. The runtime runs offline and does not
download weights or use a model cache at startup. A network policy denies outgoing connections from
the model pods. Its startup and readiness probes use `/ready` to load the model and parser assets
before serving requests. The liveness probe checks `/health` after startup completes. Each Proxmox
model pod requests 500m CPU and 2304 MiB memory and has limits of 1200m CPU and 3 GiB memory. Review
model outputs with representative inputs before accepting a release; a successful build does not
establish clinical usefulness.

## Secrets

Use the [Secrets guide](../platform/secrets.md) to create the OCI Vault secrets used by the Oracle
backend and registry pull. Store JSON payloads with these fields:

| OCI Vault secret                          | JSON properties                                        | Used by                            |
| ----------------------------------------- | ------------------------------------------------------ | ---------------------------------- |
| `disease-prediction-runtime-secrets`      | `data_encryption_key`, `admin_bootstrap_email`         | Dev backend                        |
| `disease-prediction-runtime-secrets-prod` | `data_encryption_key`, `admin_bootstrap_email`         | Production backend                 |
| `hanko-smtp-dev`                          | `host`, `port`, `username`, `password`, `from_address` | Dev Hanko and backend email        |
| `hanko-smtp-prod`                         | `host`, `port`, `username`, `password`, `from_address` | Production Hanko and backend email |
| `disease-prediction-ghcr-pull`            | `username`, `token`                                    | Both Oracle namespaces             |
| `proxmox-postgres-credentials`            | `password`                                             | Dev database login                 |
| `proxmox-postgres-credentials-prod`       | `password`                                             | Production database login          |
| `proxmox-postgres-server-ca`              | `ca_crt`                                               | Database TLS verification          |

Keep separate encryption keys and database passwords for each environment.

The backend and Hanko share the SMTP credential and sender for each environment. External Secrets
Operator (ESO) copies the existing Vault fields into a separate `disease-prediction-smtp` Kubernetes
Secret in each backend namespace. The two environments retain separate credentials. Sharing a
credential also shares its failure and rotation scope. During rotation, wait for both ESO
controllers to sync and restart both the affected Hanko and backend Deployments. Check both email
flows before removing the old credential. See the [Hanko guide](hanko.md).

The `backend-smtp-egress` NetworkPolicy allows backend pods to connect on TCP port 587 only to the
current IPv4 address of `smtp.email.eu-frankfurt-1.oci.oraclecloud.com`. Kubernetes NetworkPolicy
cannot match DNS names. Before changing the SMTP host, resolve its IPv4 addresses with
`dig +short <smtp-host> A` and update the `/32` destination in both dev and prod policies in the
same change. If the endpoint returns multiple addresses, add each address as its own `/32`. Confirm
SMTP delivery after Argo CD syncs the change. The policy intentionally fails closed if the provider
changes its endpoint address before GitOps is updated.

### Bootstrap the first administrator

The first administrator must have a working mailbox and must not already have an application account
in that environment. Use a named person's account, not a shared login. The development and
production addresses can differ. The admin account is separate from the `no-reply` sender.

1. Verify the matching frontend and backend images, the application URL and SMTP delivery. Resolve
   invitation-token logging in the frontend and other request logs before issuing an invitation.
   Opening the link sends its token in the URL to the server before the browser removes it from the
   address bar.
2. In OCI Vault, add `admin_bootstrap_email` to the matching runtime secret as a new version.
   Preserve `data_encryption_key` exactly. Set the value to the admin's single bare mailbox address,
   such as `person@example.com`, without a display name or address list; use an empty string to
   disable bootstrap. Do not put either value in Git, command output or logs.
3. Wait for `disease-prediction-admin-bootstrap` and `disease-prediction-smtp` to report
   `Ready=True` in the matching namespace. For the bootstrap secret, confirm the last successful
   sync is later than the new Vault version; an old `Ready=True` alone does not prove that the new
   value was fetched. ESO normally refreshes these entries every hour. The bootstrap field has a
   separate ExternalSecret so a missing field does not stop encryption-key synchronization. A
   missing field puts its ExternalSecret in error and may leave a previously synced value in place.
   Do not remove the field to disable bootstrap; use an empty string and confirm a successful sync.
4. Restart the backend Deployment and check its rollout. On startup, if no active administrator
   exists, it sends an invitation to that address. An existing application account at that address
   prevents the invitation. The backend can be healthy even when mail fails; check delivery and the
   backend's invitation error logs without displaying the link.
5. Open the received invitation in a private browser. Create a Hanko account with the invited
   address, or sign in if that Hanko identity already exists, then accept the invitation. Check that
   the admin console opens. Invite a second named administrator and test their access and recovery
   path.
6. After confirming access, set `admin_bootstrap_email` to an empty string, wait for a successful
   ESO sync after that update and restart the backend. Verify that both admins can sign in.
   Re-enable bootstrap deliberately only when needed.

An invitation is valid for seven days by default and becomes invalid after use or replacement. If
the bootstrap email fails, fix the cause and restart the backend after the pending invitation is at
least ten minutes old. A newer pending invitation is retained rather than reissued. A restart cannot
bootstrap an address that already has an application account, including a deactivated admin.
Escalate that case; do not modify database records as a routine recovery.

The GHCR token needs read-only package access. Proxmox Vault holds the database credentials and the
model registry pull credential. Follow the [Proxmox data services guide](proxmox-data-services.md)
to set up or rotate those values and configure Vault authentication. Do not put secret values in Git
or print Kubernetes Secrets.

Check synchronization without displaying values:

```bash
kubectl --context oracle-k3s -n disease-prediction get externalsecrets
kubectl --context oracle-k3s -n disease-prediction-prod get externalsecrets
kubectl --context proxmox-k3s -n disease-prediction-dev get externalsecrets
kubectl --context proxmox-k3s -n disease-prediction-prod get externalsecrets
```

Each required ExternalSecret should report `Ready=True` before its workload starts. The optional
bootstrap ExternalSecret must also be ready before use.

## Review and deploy changes

Before a production backend release that can apply database migrations, create and verify the
one-time production database backup by following the
[production app database backup guide](database-backup.md#production-backup). The backup must be
ready before the new backend starts. Coordinate a write pause for the backup and migration window if
rollback must not discard newer records.

Application CI builds and scans immutable images for AMD64 and ARM64. Each service has an
independent strict SemVer version. Bump the version in the service's source file when publishing
changed production content:

- Frontend: `package.json`.
- Backend: the root Maven `pom.xml` project version. Remove `-SNAPSHOT` for a release version.
- AI base and model-runtime images: the AI repository's root `VERSION` file.

CI publishes the stable `X.Y.Z` tag from `main` and a unique `X.Y.Z-dev.<short-sha>.<run>.<attempt>`
prerelease from `develop`. Pull request preview images use an
`X.Y.Z-pr.<number>.<short-sha>.<run>.<attempt>` prerelease. Tags have no `v` prefix or `+build`
metadata. CI rejects an attempt to point an existing stable tag at different image content.

The GitOps update pins both the readable tag and immutable digest, for example
`ghcr.io/disease-prediction-aset26/disease-prediction-be:0.0.1@sha256:<digest>`. The digest
identifies the image content that Kubernetes runs. Current digest-only refs will move to this form
on their next normal CI image update. A successful merge into `develop` updates the dev ref. A merge
into `main` updates the production ref, using the classifier approved in the production release file
for the model service. The GitHub App opens a GitOps pull request and merges it only after GitOps
validation and the secret scan pass. If a check fails or a newer source revision replaces the build,
inspect the workflow and the open pull request. Argo CD syncs the merged tag-plus-digest ref.

The GitHub App is installed only on the GitOps repository and needs Contents and Pull requests write
permissions. Configure `GITOPS_CLIENT_ID` and `GITOPS_APP_PRIVATE_KEY` as Actions secrets in each
application repository. GitOps `main` requires the GitHub Actions `validate` and
`secret-scan / secret-scan` checks and an up-to-date branch. These protections also prevent a
concurrent merge from bypassing the checks.

From the GitOps repository root, render and review changes before opening a pull request:

```bash
kubectl kustomize clusters/oracle
kubectl kustomize clusters/oracle/disease-prediction
kubectl kustomize clusters/oracle/disease-prediction-prod
kubectl kustomize clusters/oracle/auth/hanko
kubectl kustomize clusters/proxmox
kubectl kustomize clusters/proxmox/disease-prediction-ai/dev
kubectl kustomize clusters/proxmox/disease-prediction-ai/prod
git diff --check
git diff
```

Merge the checked pull request to `main`. Argo CD applies the Applications and their resources. Do
not apply managed manifests manually. After a change, check both clusters:

```bash
kubectl --context oracle-k3s -n argocd get applications
kubectl --context oracle-k3s -n disease-prediction get deployments,pods,services,httproutes
kubectl --context oracle-k3s -n disease-prediction-prod get deployments,pods,services,httproutes
kubectl --context proxmox-k3s -n disease-prediction-dev get deployments,pods,services
kubectl --context proxmox-k3s -n disease-prediction-prod get deployments,pods,services
kubectl --context proxmox-k3s -n postgres get cluster postgres
```

Check that both hostnames load without an Authelia login. Check a synthetic free-text and checklist
assessment. A backend returns 422 when the model cannot identify a symptom, 503 when it cannot
connect, and 502 for other upstream errors.

## Configuration and rollouts

Edit `config.env` in the matching Oracle application directory to change backend settings. Kustomize
adds a content hash to the generated ConfigMap name and updates the backend Deployment reference.
Argo CD applies the new ConfigMap before the Deployment. A configuration change therefore starts a
new backend pod. Hanko uses the same pattern for `hanko-dev-config.yaml` and
`hanko-prod-config.yaml`; see the [Hanko guide](hanko.md).

The Oracle dev frontend and backend and both Hanko Deployments use one replica with a surge of one
and no unavailable replicas during a rollout. Production uses two frontend and two backend replicas.
Its rollouts use no surge and allow one unavailable replica per Deployment, so one pod remains
available while Kubernetes replaces the other. The application namespace has no aggregate CPU or
memory quota; the shared Oracle VM and other workloads still bound available capacity. A failed
replacement leaves the other pod serving; check rollout status and events. These replicas share one
Oracle VM, so they do not protect against a VM or cluster outage. Readiness also does not prove a
request will succeed. Keep database migrations compatible with old and new versions while they
overlap.

The production backend's Hikari pool is capped at 10 connections per pod and keeps at least two idle
connections. The production PostgreSQL role allows 35 connections. That covers three backend pools
during a replacement, with five connections left for maintenance. Keep this limit in step with the
backend pool size and rollout strategy. Do not increase replicas or the pool size without checking
the PostgreSQL role limit and the single AI service's load.

External Secrets Operator updates Kubernetes Secrets separately. ConfigMap hashes do not cause a
rollout when a Secret changes. Follow the [Secrets guide](../platform/secrets.md) and the service's
rotation procedure.

The Oracle dev and production Applications automatically prune old generated backend ConfigMaps
after the other resources become healthy. Their generated ConfigMaps opt in to pruning. Other
resources require confirmation before pruning. In the Argo CD UI, review every pending deletion and
confirm only if all are intended. Confirmation applies to the Application's pending prune operation.
If a rollout fails, investigate it before removing the old ConfigMap. Automatic pruning remains
disabled for Hanko and the other Applications.

Prune confirmation does not protect resources when an Application is deleted with cascading
deletion. Follow the removal procedure below and back up data before removing any Application.

### Remove old generated ConfigMaps

Pruning is disabled for Hanko. After each Hanko configuration change and successful rollout, remove
its obsolete generated ConfigMaps to avoid leaving unused versions and the Application out of sync.
Run these commands from a machine with access to Oracle K3s:

```bash
kubectl --context oracle-k3s -n auth-system get configmaps
kubectl --context oracle-k3s -n auth-system get pods -o json | jq -r '
  .items[] | .metadata.name as $pod |
  ((.spec.volumes[]?.configMap.name // empty),
   (.spec.initContainers[]?.envFrom[]?.configMapRef.name // empty),
   (.spec.containers[]?.envFrom[]?.configMapRef.name // empty)) |
  "\($pod) \(.)"'
```

Check that the old pod has terminated and no pod lists the old ConfigMap. Select only obsolete
`hanko-dev-config` or `hanko-prod-config` names. Do not delete the current ConfigMap or other Hanko
ConfigMaps. Delete each confirmed obsolete name and check its Argo CD Application:

```bash
kubectl --context oracle-k3s -n auth-system delete configmap <obsolete-name>
kubectl --context oracle-k3s -n argocd get application hanko
```

For a rollback, restore the previous config in Git. Kustomize recreates its matching ConfigMap, and
Argo CD rolls out the restored reference.

## Roll back or remove a stack

To roll back, restore the previously working tag-plus-digest ref or manifest in a GitOps pull
request and merge it. Argo CD applies the restored version. Confirm the pod rollout and the route
afterward. Never promote a moving image tag as a rollback.

The Oracle Applications require confirmation to prune non-generated resources. The Proxmox
Applications use `prune: false`. To remove a stack, first remove its Application entries from the
Oracle and Proxmox `applications/kustomization.yaml` files and merge the change. Then delete the
corresponding Application objects with their resource finalizers so Argo CD removes their managed
workloads. For example, for production:

```bash
kubectl --context oracle-k3s -n argocd delete application disease-prediction-prod
kubectl --context proxmox-k3s -n argocd delete application disease-prediction-ai-prod
```

Check that the Deployments, Services, and HTTPRoute are gone before removing its secrets or
Tailscale access. Removing an application does not delete its PostgreSQL database. Follow the
[data services guide](proxmox-data-services.md) for database and Vault removal.
