# Recover the single-node Oracle cluster

This runbook rebuilds the VM and recreates the GitOps-managed cluster after a VM or boot-volume
loss. The cluster has one node and no high availability. Terraform remote state and OCI Vault are
separate from the VM and must remain available. Use the
[infrastructure guide](https://github.com/Disease-Prediction-ASET26/disease-prediction-infra/blob/main/README.md)
for the full Terraform setup and destroy procedures, and the [bootstrap guide](bootstrap.md) to
reinstall Argo CD.

## Recovery sequence

```mermaid
flowchart LR
  state[Recover Terraform state and credentials] --> vm[Restore or recreate OCI VM]
  vm --> access[Re-enroll Tailscale and verify SSH/API]
  access --> k3s[Wait for K3s node Ready]
  k3s --> argo[Bootstrap Argo CD]
  argo --> eso[Restore ESO and fetch Vault values]
  eso --> apps[Restore app data before starting stateful apps]
```

## Before recovery

- Restore `terraform.tfvars`, the OCI API signing key, and the SSH private key from your secure
  backup. Do not retrieve or copy these from Git.
- Confirm the versioned `disease-prediction-tfstate` Object Storage bucket is available. Do not
  initialize against a new empty state file if OCI resources already exist; restore a prior bucket
  version or import the existing resources before planning.
- Check the OCI boot-volume backup in the Console. Terraform creates one baseline backup, not a
  recurring schedule. Verify its age and restore status; do not rely on it as an
  application-consistent data backup.
- The production app database has no recurring off-node backup configured. The one-time encrypted
  post-migration baseline described in the
  [production app database backup guide](../services/database-backup.md#production-backup) is only a
  recovery point for schema V1–V9; it does not restore the live database or replace a
  disaster-recovery backup. Do not start the app until its data recovery plan is known.

## Restore Terraform access

Install the pinned Terraform version and install the OCI CLI using the infrastructure guide.
Configure the local OCI CLI profile, then initialize the existing remote backend from
`disease-prediction-infra/terraform/oracle`:

```bash
cd "$HOME/Projects/disease-prediction/disease-prediction-infra/terraform/oracle"
namespace=$(oci os ns get --query data --raw-output)
terraform init \
  -backend-config="bucket=disease-prediction-tfstate" \
  -backend-config="namespace=${namespace}" \
  -backend-config="region=eu-frankfurt-1" \
  -backend-config="key=disease-prediction/terraform.tfstate" \
  -backend-config="config_file_profile=DEFAULT"
terraform state list
terraform plan -out=infra.tfplan
terraform show infra.tfplan
```

Review the saved plan before applying it. It must not destroy the VCN, subnet, Vault, or key. Stop
if Terraform proposes creating duplicate resources or if the state does not match the OCI Console.
Apply only the reviewed plan:

```bash
terraform apply infra.tfplan
rm infra.tfplan
terraform output secrets_vault_id
terraform output secrets_vault_region
```

If the VM must be recreated, cloud-init installs the pinned K3s release (`v1.37.1+k3s1` in the
current inventory), enables Kubernetes Secret encryption, and keeps Traefik and ServiceLB disabled.
Changing the cloud-init template does not update a running VM; use the infrastructure guide's VM
replacement steps.

## Re-establish private access

A replacement VM has a new SSH host key and Tailscale identity. Verify the SSH host-key fingerprint
through the OCI Console. After confirming the old VM is gone, retire its device in the Tailscale
admin console and create a fresh one-use, pre-approved auth key tagged `tag:oracle-k3s`. If public
SSH is disabled, set `admin_ssh_cidr` to your current public IPv4 `/32` temporarily, then review and
apply a Terraform plan that opens SSH only to that address. Do not open port 6443 or application
ports publicly.

After verifying the new SSH fingerprint, remove the stale `oracle-k3s` entry from the workstation's
`known_hosts` with `ssh-keygen -R oracle-k3s`. Follow the [Tailscale runbook](tailscale.md) to
enroll the VM and configure the workstation kubeconfig. Verify all three paths:

```bash
tailscale ping oracle-k3s
ssh -i "$HOME/.ssh/disease-prediction-oci.key" opc@oracle-k3s true
kubectl get nodes
```

After private SSH and kubectl both work, set `admin_ssh_cidr = null`, review the Terraform plan, and
apply only the change that removes the temporary public SSH rule.

## Reinstall K3s services and Argo CD

Check cloud-init and K3s on the replacement VM:

```bash
ssh -i "$HOME/.ssh/disease-prediction-oci.key" opc@oracle-k3s \
  'sudo cloud-init status --long && sudo systemctl is-active k3s && sudo /usr/local/bin/k3s kubectl get nodes'
```

The node must be Ready. Then follow the [Argo CD bootstrap guide](bootstrap.md): install the pinned
Helmfile release. Before installing Argo CD, restore the K3s-owned Gateway API chart and the Traefik
CRD bundle from their versioned source files. From the GitOps repo root:

```bash
scp -i "$HOME/.ssh/disease-prediction-oci.key" \
  clusters/oracle/k3s-host-manifests/gateway-api-crd.yaml \
  opc@oracle-k3s:/tmp/gateway-api-crd.yaml
scp -i "$HOME/.ssh/disease-prediction-oci.key" \
  clusters/oracle/k3s-host-manifests/traefik-crds.yaml \
  opc@oracle-k3s:/tmp/traefik-crds.yaml
ssh -i "$HOME/.ssh/disease-prediction-oci.key" opc@oracle-k3s \
  'sudo install -o root -g root -m 0644 /tmp/gateway-api-crd.yaml /var/lib/rancher/k3s/server/manifests/gateway-api-crd.yaml && sudo install -o root -g root -m 0644 /tmp/traefik-crds.yaml /var/lib/rancher/k3s/server/manifests/traefik-crds.yaml && rm -f /tmp/gateway-api-crd.yaml /tmp/traefik-crds.yaml'
kubectl -n kube-system get helmchart gateway-api-crd
kubectl wait --for=condition=Established crd/gatewayclasses.gateway.networking.k8s.io crd/gateways.gateway.networking.k8s.io crd/httproutes.gateway.networking.k8s.io crd/ingressroutes.traefik.io crd/ingressroutetcps.traefik.io crd/ingressrouteudps.traefik.io crd/middlewares.traefik.io crd/middlewaretcps.traefik.io crd/serverstransports.traefik.io crd/serverstransporttcps.traefik.io crd/tlsoptions.traefik.io crd/tlsstores.traefik.io crd/traefikservices.traefik.io --timeout=180s
```

Then review `kubectl diff -k clusters/oracle` and apply the checked-in cluster configuration once.
Argo CD restores the Applications, projects, namespaces, and platform add-ons from Git. Check that
the root Application and all child Applications are Synced and Healthy.

Argo CD restores Kubernetes configuration, not persistent application data. Only add application
workloads after their API contract and publishable ARM64 image are ready.

## Restore secrets from OCI Vault

Vault and its HSM-backed key are managed outside the VM in OCI. Do not recreate or destroy them as
part of a VM recovery. Use the infrastructure Terraform outputs for the non-secret Vault OCID and
region. Once ESO is Healthy, check that its `SecretStore` and `ExternalSecret` resources report
Ready without printing Secret data:

```bash
kubectl -n external-secrets get deployments,pods
kubectl -n disease-prediction get secretstore,externalsecret
kubectl -n auth-system get secretstore,externalsecret
```

The OCI dynamic group is matched to the K3s instance ID. Terraform must update that matching rule
for a replacement VM before ESO can read Vault. Add or rotate secret payloads through OCI Console or
another secure, non-logged workflow; never place them in Terraform state, Git, or command output.

## Backups before stateful workloads

Authelia stores its SQLite database, registered passkeys, and sessions in the
`auth-system/authelia-data` PVC using `local-path`. PVC data lives on the VM's boot volume; VM
replacement can delete it. The infrastructure inventory records one full boot-volume backup, which
is not an application-consistent database backup. Authelia's runbook documents a quiesced off-VM
backup and restore. Its account database and encryption keys remain in OCI Vault, but users must
register passkeys again if the SQLite data is lost.

The Disease Prediction production database is a separate CloudNativePG database on Proxmox local
storage. Its one-time backup is encrypted and operator-created, but no scheduled off-node PostgreSQL
backup or tested production cutover procedure is configured. For a future schema migration, use the
[production app database backup guide](../services/database-backup.md#production-backup) before
deploying the new backend. For VM, disk, or cluster recovery, do not assume that copy exists or is
current; first establish the encrypted backup destination, retention, matching backend key access,
and restore procedure.

Before merging another stateful workload, its operations guide must name the PVC and storage class,
a consistent backup method, an off-VM destination, retention, recovery point objective, and recovery
time objective. Check OCI storage and backup quotas before provisioning storage. Take an initial
backup and restore it to a separate PVC before the app stores important data. During recovery, keep
writers stopped, provision the PVC, restore and validate the backup, then start the workload. Argo
CD and ESO recreate configuration and secrets, but do not back up application data.
