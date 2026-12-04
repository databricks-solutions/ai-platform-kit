# GCP — Gotchas

Sharp edges that have bitten real deploys.

## `custom_tags` is AWS-only on `databricks_mws_workspaces`

The Databricks accounts API for GCP rejects `custom_tags` with `custom_tags are only allowed for AWS workspaces`. Cross-cloud TF modules often set `custom_tags` for everyone — strip it on the GCP branch. Tag at GCP level via `google_compute_subnetwork.labels`, `google_storage_bucket.labels`, etc.

## `databricks_mws_vpc_endpoint` and `databricks_mws_networks` provider bugs under impersonation

Even with `google_service_account` + `auth_type = "google-id"` correctly set, the sdkv2 code path inside the Databricks Terraform provider can fall through to PAT/basic/oauth-m2m for these two specific resources. Symptom: `400 BAD_REQUEST: Failed to get oauth access token`.

Workaround:
1. Create the resource via the CLI under the same auth flow:
   ```bash
   NET_ID=$(DATABRICKS_AUTH_TYPE=google-id \
     DATABRICKS_GOOGLE_SERVICE_ACCOUNT=$SA_EMAIL \
     DATABRICKS_HOST=https://accounts.gcp.databricks.com \
     DATABRICKS_ACCOUNT_ID=<account-id> \
     databricks account networks create --json @network.json | jq -r .network_id)
   ```
2. `terraform import databricks_mws_networks.this $NET_ID` so subsequent applies are clean.

This is a provider bug. The other MWS resources (workspaces, credentials, private_access_settings, storage_configurations) honor `google_service_account` correctly via plugin-framework code paths.

## CMEK service-agent is created lazily — grant comes AFTER first workspace request

CMEK on GCP (`databricks_mws_customer_managed_keys`) requires the **Databricks GCP service agent** (`service-<projectnum>@gcp-sa-databricks.iam.gserviceaccount.com`) to have `roles/cloudkms.cryptoKeyEncrypterDecrypter` on the KMS key. **But this service agent doesn't exist in your project until Databricks bootstraps it on the FIRST workspace provision request.**

So a naive single-pass apply does:
1. Create KMS keyring + key
2. Try to grant `cloudkms.cryptoKeyEncrypterDecrypter` to `service-<num>@gcp-sa-databricks...` → 404, SA does not exist
3. Fails.

Two valid patterns:

**Pattern A — force-create the SA at plan time:**
```hcl
resource "google_project_service_identity" "databricks" {
  provider = google-beta
  project  = var.google_project
  service  = "databricksmanagedservices.googleapis.com"
}

resource "google_kms_crypto_key_iam_member" "managed_services" {
  crypto_key_id = google_kms_crypto_key.databricks.id
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = "serviceAccount:${google_project_service_identity.databricks.email}"
}
```

**Pattern B — two-phase apply:**
1. Phase 1: KMS resources + workspace WITHOUT `customer_managed_keys` config.
2. Workspace creation bootstraps the service agent.
3. Phase 2: grant `cloudkms.cryptoKeyEncrypterDecrypter` to the now-existing service agent, then patch the workspace to attach CMEK via the account API.

Pattern A is cleaner if `google-beta` is acceptable. Pattern B is safer if you want each phase to fail loudly.

Also: the workspace-creator SA itself needs `roles/cloudkms.admin` (or a custom role with `cloudkms.cryptoKeys.create`, `cloudkms.cryptoKeyVersions.create`, `cloudkms.cryptoKeys.getIamPolicy`, `cloudkms.cryptoKeys.setIamPolicy`) on the keyring it will create keys in. Editor + serviceAccountAdmin + projectIamAdmin from `gcp-1-auth.md` does NOT include this — grant explicitly for CMEK personas.

## Two Databricks-managed SAs in Unity Catalog setups

Setting up UC on GCP generates TWO different Databricks-managed service accounts:
1. **Metastore data access SA** — from `databricks_metastore_data_access` (account-level). Used for managed locations of the metastore.
2. **Storage credential SA** — from `databricks_storage_credential` (workspace-level). Used for external locations.

They are SEPARATE identities with separate emails. You must grant bucket IAM to the right one. See [`../unity-catalog-setup/GCP.md`](../unity-catalog-setup/GCP.md) for the full pattern.

## New workspaces auto-bind to the default regional metastore

On GCP a new workspace is bound **at creation** to the account's metastore in that region. Assigning a different one takes 1–3 minutes to reach the workspace, and workspace-level UC resources created in that window fail (`Storage Credential … does not exist`, `metastore_id must be … equal to the metastore id assigned to the workspace`). Which metastore to use: *Metastore decision* in `../unity-catalog-setup/SKILL.md`. The Terraform gate and rules (no CLI reassignment, no `-target`): `../unity-catalog-setup/GCP.md`.

## Firewall naming: not `db-<subnet-name>-ingress`, and names are project-global

Databricks creates and owns a firewall rule named `db-<subnet-name>-ingress` when it launches a BYO VPC workspace; pre-creating one in Terraform makes launch fail with `compute.firewalls.update` errors. Name your intra-subnet rule something else (e.g. `${var.prefix}-intra-subnet`). Firewall names are project-global, so subnet names must be unique across regions in a project.

## Failed workspace launch leaves `databricks_mws_networks` "in use"

After a failed launch the network configuration stays attached to the failed workspace, and a retry errors with `in use by another workspace`. Replace it with the retry (use your own resource address), through the approval gate and only after reviewing a plan that shows the replacement:

```bash
terraform plan -out=tfplan -replace=databricks_mws_networks.byovpc
terraform apply tfplan
```

## GCS label-value character restrictions

GCS bucket labels reject `@` and `.` characters. The pattern of `labels = { owner = var.customer_email }` fails at apply with no obvious explanation if the email contains `.` or `@`. Map emails to safe slugs:
```hcl
locals {
  owner_slug = replace(replace(var.customer_email, "@", "_at_"), ".", "_")
}
resource "google_storage_bucket" "x" {
  ...
  labels = { owner = local.owner_slug }
}
```

## SQL warehouse tag regex (no `+` character)

Databricks SQL warehouse tag values match `^([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9]?$`. Tag values like `prod+gold` or `sandbox+verification` fail. Use `-` or `_` separators.

## BANNED workspace name reuse delay

Deleting a workspace puts the name in a `BANNED` state for approximately **1 hour**. You cannot reuse the name immediately after destroy. Either wait, or append a short random suffix to workspace names (`${var.prefix}-ws-${random_id.suffix.hex}`) so destroy/recreate cycles in dev loops aren't blocked.

## PREMIUM vs ENTERPRISE tier availability

`pricing_tier = "PREMIUM"` may be unavailable in some GCP Databricks subscriptions (only ENTERPRISE offered). Follow the "Pricing tier" rules in `SKILL.md` (derive, confirm, stop on a mismatch; never silently downgrade), and read back the created `pricing_tier` before reporting done.

## Customer ID intake check — project_id ≠ account_id

GCP project IDs (like `gcp-sandbox-field-eng`) and Databricks GCP account IDs (UUID like `f187f55a-9d3d-...`) get confused by customers regularly. Always confirm both separately in intake:
- GCP project ID (string like `prod-customer-001`)
- Databricks account ID (UUID, fetch from `accounts.gcp.databricks.com/o/<account-id>/` URL)

Reject 12-digit numeric IDs offered as Databricks account IDs — that's the AWS account ID format.

## Workspace creation time

Empirical timing on `gcp-sandbox-field-eng` (measured before the GCE migration — re-measure if it looks off):
- Simple SERVERLESS workspace: ~25-40 seconds
- HYBRID workspace with BYOVPC: ~60-90 seconds for workspace create + ~10-15 min for first classic cluster boot
- PSC backend-only: same as HYBRID

The "10-15 min for workspace create" warning in older docs reflects the old synchronous HYBRID timing. Most of the wait is now the first classic cluster boot, not workspace creation.

## Workspace-level provider auth quirk

Even with `google_service_account` + `account_admin` role correctly set, the workspace-level provider can return `Unauthorized access to Org` on UC CREATE_* calls. Workaround on the workspace-level provider only:
```hcl
provider "databricks" {
  alias    = "workspace"
  host     = databricks_mws_workspaces.this.workspace_url
  profile  = "gcp-account"   # U2M cached profile
}
```
Keep `google-id` on the account-level provider; switch only the workspace provider. Or transfer UC object ownership to the SA explicitly via the account API before workspace-level applies.

## `databricks_mws_log_delivery` fails with `Invalid CredentialsId` on GCP

The provider sends an empty `credentials_id`, and its docs describe only an AWS IAM role credential, so GCP log delivery through Terraform fails. Do NOT create a delivery configuration outside Terraform (account API call or `terraform import`): import is not supported, configurations cannot be deleted (only disabled), and at most two can be enabled, so a workaround leaves drift you cannot clear. Use `system.access.audit` instead, or escalate if system schemas cannot be enabled (see "Audit logs and system tables" in `../workspace-config/SKILL.md`).

## Cross-references

- [`gcp-1-auth.md`](gcp-1-auth.md) — auth fundamentals
- [`gcp-2-deploy.md`](gcp-2-deploy.md) — workspace deploy patterns
- [`../private-networking/GCP.md`](../private-networking/GCP.md) — PSC details and its UC gotcha
- [`../unity-catalog-setup/GCP.md`](../unity-catalog-setup/GCP.md) — orphan metastores, two-SA pattern
