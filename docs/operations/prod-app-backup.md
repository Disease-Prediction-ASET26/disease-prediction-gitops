# Back up the production app database

Use this one-time procedure to create an encrypted copy of the production app
database. Before deploying a backend release that can change its schema,
create and verify a fresh copy. The current V1–V9 database baseline was
created and restored in an isolated temporary database on 2026-12-15, after
the V6–V9 migrations had already applied. That baseline cannot restore the
database to its pre-migration state. It exports only
`disease_prediction_prod` from the Proxmox CloudNativePG cluster, encrypts the
archive with a fresh AES-256-GCM data key wrapped by OCI Key Management, then
checks a restore in a temporary local PostgreSQL container. It does not back
up Hanko, the PostgreSQL cluster as a whole, the backend encryption key, or any
other service. It is not a scheduled disaster-recovery backup.

The production backend runs Flyway migrations at startup. Create and verify
the backup before the production deployment is allowed to start that release.
The dump has a consistent PostgreSQL snapshot, but restoring it replaces the
database with its earlier contents. Pause production writes before the backup
and keep them paused through migration checks and the rollback decision if the
backup must support rollback. The current public app has no GitOps-managed
maintenance switch; coordinate this window separately. If writes continue,
changes made after the snapshot will be lost if it is restored.

## Requirements

- Use a trusted Linux workstation with cgroup v2 and a user systemd session.
  Prevent the Python process and its children from using swap, or use verified
  encrypted swap. Do not leave a plaintext dump on disk. Core dumps are
  disabled by the script.
- The compressed archive is capped at 128 MiB and the export has a 10-minute
  timeout. The command keeps the dump in memory and fails closed if it exceeds
  the cap. A production database larger than this limit needs a separately
  reviewed capacity change; do not raise the cap without checking workstation
  memory and cluster load. The PostgreSQL manifest currently sets one instance,
  a 1 CPU / 1 GiB memory limit, and 10 GiB shared local storage for both app
  databases. `pg_dump` reads the production database and can use CPU and disk
  bandwidth; run it in a low-traffic window.
- Reserve about 1 GiB of free workstation memory for restore verification, plus
  memory for Docker and the operating system. The Python process is capped at
  512 MiB and the isolated PostgreSQL container at 512 MiB with no swap.
- Have `kubectl` access to context `proxmox-k3s`, the Oracle Terraform state
  with the `secrets_vault_id` output, and an OCI profile allowed to use the
  existing `disease-prediction-secrets-key` in that Vault. The installed OCI
  CLI Python environment must include the OCI SDK and `cryptography`.
- Have Docker available. Pull the pinned PostgreSQL image before verification;
  the restore command uses `--pull never`, `--network none`, a read-only root
  filesystem, bounded memory, and temporary filesystems only. The temporary
  container is removed when the command ends.
- Preserve the production backend's `data_encryption_key` in OCI Vault. This
  key is separate from the KMS key that protects the backup file. Restoring the
  database without the matching backend key leaves encrypted application
  fields unreadable. Do not print or put either key in Git, a command line, or
  logs.

## Create and verify the backup

Run from the GitOps repository root. Choose a protected directory outside Git
on storage separate from the cluster. The file is created with mode `0600`;
the command refuses to overwrite an existing path. Keep the directory
restricted to the operator.

```bash
OCI_PYTHON="$(head -n 1 "$(command -v oci)" | cut -c 3-)"
ORACLE_TERRAFORM_DIR="../disease-prediction-infra/terraform/oracle"
BACKUP_DIR="/secure/path"
BACKUP_FILE="$BACKUP_DIR/prod-app-pre-schema-release.enc"
install -d -m 0700 "$BACKUP_DIR"
docker pull postgres:18.6-alpine@sha256:9ba53c7d41ea093baf5c1ba635ba5434c4f979880527d49bb7d9237d3193085b
systemd-run --user --scope -p MemoryMax=512M -p MemorySwapMax=0 \
  "$OCI_PYTHON" scripts/backup-prod-app-database.py create \
  "$BACKUP_FILE" --terraform-dir "$ORACLE_TERRAFORM_DIR"
systemd-run --user --scope -p MemoryMax=512M -p MemorySwapMax=0 \
  "$OCI_PYTHON" scripts/backup-prod-app-database.py verify \
  "$BACKUP_FILE" --terraform-dir "$ORACLE_TERRAFORM_DIR"
```

Use `--profile NAME` after `--terraform-dir "$ORACLE_TERRAFORM_DIR"` when the
OCI profile is not `DEFAULT`. The script reads only the non-secret Vault OCID
from Terraform, locates the enabled AES key by name, and checks KMS access
before it exports data. It first checks `current_database()` inside the
selected PostgreSQL primary, then runs `pg_dump` for the one hard-coded
production database. The production database name and authenticated additional
data are fixed in this separate script; it does not reuse the development
backup path or development encryption context.

The encrypted file uses a binary envelope with a production-specific format
marker and authenticated additional data (AAD). It contains the wrapped data
key, nonce, and ciphertext, not a plaintext dump. The dump is streamed into
bounded memory and encrypted before writing. The program does not print database
contents, credentials, key identifiers, or the backup path. On failure it
prints only a generic error type. Do not enable shell tracing while running
these commands.

This procedure uses the existing project Vault AES key also used by the dev
backup, with a different production authenticated-data value and file format.
The production key is not a dedicated backup key; decide whether to provision
one before adopting recurring production backups.

The `verify` action decrypts the file in memory and restores it into a new
temporary database. It checks that `pg_restore` completes and the Flyway
history table can be read. The container has no network and no host database
mount; Docker must already have the pinned image locally because pulls are
disabled during verification. The check does not connect to production, update
the live database, start the application, test login, or verify decryption of
application fields. It is a restore-format check, not a full application
recovery test.

If either command fails, do not proceed with the migration. Check the
workstation's OCI profile and KMS permissions, Terraform state, cluster access,
Docker image, cgroup limits, and available memory. Do not retry to an existing
output path; choose a new protected filename. The script does not perform a
live restore. A production restore requires a separately reviewed recovery
plan, a matching `data_encryption_key`, and validation before cutover.

## Keep or remove the file

Keep the encrypted file until the production migration is accepted and the
team has made a retention decision. Record its location in the approved
private operations system, not Git or a shared terminal log. Deleting or
disabling `disease-prediction-secrets-key` makes the envelope unreadable;
rotating or losing the backend `data_encryption_key` can make restored fields
unreadable. Remove the file using the workstation's secure retention process
after it is no longer needed.

This procedure does not provide an automated off-node destination, recurring
schedule, approved retention period, recovery point objective, or recovery
time objective. The shared PostgreSQL PVC remains on the Proxmox node's local
storage. Keep the current encrypted baseline in its protected local directory
until a retention decision is made. Decide and test a durable production
backup and restore plan before treating this one-time copy as disaster
recovery.
