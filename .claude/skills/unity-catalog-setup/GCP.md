# Unity Catalog on GCP

GCP-specific patterns, resources, and gotchas for Unity Catalog setup.

## GCS Bucket Setup

One GCS bucket for the metastore root storage, plus one per environment for per-env catalogs.

**Do not enable hierarchical namespace (HNS) on these buckets.** Unity Catalog external locations do not support GCS buckets with HNS enabled; leave `hierarchical_namespace` unset/disabled when creating them.

```hcl
resource "google_storage_bucket" "metastore" {
  name          = "${var.prefix}-uc-metastore"
  project       = var.google_project
  location      = var.google_region
  force_destroy = true
}
```

**Metastore storage root format:**
```
gs://<bucket-name>
```

**Per-env catalog storage:**
```
gs://<prefix>-catalog-dev/
gs://<prefix>-catalog-stg/
gs://<prefix>-catalog-prod/
```

## Auto-Generated Service Account

GCP UC uses a Databricks-managed service account that is auto-generated when you create the metastore data access credential. You do not create an IAM role manually -- Databricks provisions a GCP service account for you.

Only for a **dedicated** metastore you create here; an existing metastore you attach to already has its default data access.

```hcl
resource "databricks_metastore_data_access" "this" {
  provider     = databricks.workspace
  metastore_id = databricks_metastore.this.id
  name         = "${var.prefix}-data-access"
  is_default   = true

  databricks_gcp_service_account {}

  depends_on = [data.databricks_current_metastore.this]   # propagation gate, see below
}
```

After creation, grant the auto-generated SA access to the metastore GCS bucket:

```hcl
resource "google_storage_bucket_iam_member" "metastore_admin" {
  bucket = google_storage_bucket.metastore.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${databricks_metastore_data_access.this.databricks_gcp_service_account[0].email}"
}

resource "google_storage_bucket_iam_member" "metastore_reader" {
  bucket = google_storage_bucket.metastore.name
  role   = "roles/storage.legacyBucketReader"
  member = "serviceAccount:${databricks_metastore_data_access.this.databricks_gcp_service_account[0].email}"
}
```

The auto-generated SA email is only available after the `databricks_metastore_data_access` resource is created, so the IAM bindings must depend on it.

## Storage Credential for External Catalogs

For per-env catalogs with dedicated storage, create a separate storage credential. This also auto-generates a GCP service account:

```hcl
resource "databricks_storage_credential" "this" {
  provider = databricks.workspace
  name     = "${var.prefix}-storage-credential"

  databricks_gcp_service_account {}
}
```

Grant this SA `roles/storage.objectAdmin` and `roles/storage.legacyBucketReader` on each catalog bucket, then create external locations and catalogs with `MANAGED LOCATION`.

## Per-Environment Catalog Pattern

```hcl
resource "google_storage_bucket" "catalog_dev" {
  name     = "${var.prefix}-catalog-dev"
  project  = var.google_project
  location = var.google_region
}

resource "google_storage_bucket_iam_member" "catalog_dev_admin" {
  bucket = google_storage_bucket.catalog_dev.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${databricks_storage_credential.this.databricks_gcp_service_account[0].email}"
}

resource "databricks_external_location" "dev" {
  provider        = databricks.workspace
  name            = "${var.prefix}-catalog-dev"
  url             = "gs://${google_storage_bucket.catalog_dev.name}/"
  credential_name = databricks_storage_credential.this.name
}

resource "databricks_catalog" "dev" {
  provider       = databricks.workspace
  name           = "dev"
  storage_root   = "gs://${google_storage_bucket.catalog_dev.name}/"
  isolation_mode = "OPEN"
}
```

## Read-only external locations need TWO IAM roles

When the external location is read-only (e.g., a customer's existing data lake bucket that UC must NOT write to), you need **both** of these roles on the bucket for the storage credential's SA:

```hcl
# Existing customer bucket: reference it, don't manage it
data "google_storage_bucket" "raw_data" {
  name = var.raw_data_bucket_name
}

# Dedicated credential so the read-only SA is separate from the read/write one
resource "databricks_storage_credential" "read_only" {
  provider  = databricks.workspace
  name      = "${var.prefix}-raw-readonly-credential"
  read_only = true

  databricks_gcp_service_account {}
}

resource "google_storage_bucket_iam_member" "raw_reader_object" {
  bucket = data.google_storage_bucket.raw_data.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${databricks_storage_credential.read_only.databricks_gcp_service_account[0].email}"
}

resource "google_storage_bucket_iam_member" "raw_reader_legacy" {
  bucket = data.google_storage_bucket.raw_data.name
  role   = "roles/storage.legacyBucketReader"
  member = "serviceAccount:${databricks_storage_credential.read_only.databricks_gcp_service_account[0].email}"
}
```

`objectViewer` alone is **not** enough — UC needs `legacyBucketReader` to enumerate the bucket. Mark the external location read-only on the Databricks side as well:

```hcl
resource "databricks_external_location" "raw_readonly" {
  provider        = databricks.workspace
  name            = "${var.prefix}-raw-readonly"
  url             = "gs://${data.google_storage_bucket.raw_data.name}/"
  credential_name = databricks_storage_credential.read_only.name
  read_only       = true
}
```

## Metastore assignment on GCP: new workspaces auto-bind to the default regional metastore

On GCP a new workspace is bound **at creation** to the account's metastore in that region (often an auto-provisioned default). Which metastore to use is decided in `SKILL.md` → *Metastore decision*; this section makes the choice stick in Terraform.

- **Attaching to the metastore the workspace auto-bound to:** still declare `databricks_metastore_assignment` with that id (so it is in state) and keep the gate below.
- **Any other metastore (existing or dedicated):** after the assignment applies, the workspace-side view lags 1–3 minutes. Workspace-level UC resources created in that window fail (`Storage Credential '…' does not exist`, `metastore_id must be empty or equal to the metastore id assigned to the workspace`). Gate them:

```hcl
resource "databricks_metastore_assignment" "this" {
  provider     = databricks.mws
  workspace_id = databricks_mws_workspaces.this.workspace_id
  metastore_id = databricks_metastore.this.id          # or var.existing_metastore_id
}

resource "time_sleep" "metastore_propagation" {
  depends_on      = [databricks_metastore_assignment.this]
  create_duration = "120s"
}

data "databricks_current_metastore" "this" {
  provider   = databricks.workspace
  depends_on = [time_sleep.metastore_propagation]
  lifecycle {
    postcondition {
      # id is the bound metastore id ("no_metastore" if none). On a deferred read it is unknown at plan,
      # so the check is deferred to apply instead of failing the plan.
      condition     = self.id == databricks_metastore_assignment.this.metastore_id
      error_message = "Workspace still bound to another metastore; wait a minute and re-apply (do NOT reassign via CLI)."
    }
  }
}
```

Put `depends_on = [data.databricks_current_metastore.this]` on **every workspace-level UC resource**: `databricks_metastore_data_access`, `databricks_storage_credential`, `databricks_external_location`, `databricks_catalog`, `databricks_schema`, `databricks_grants`, `databricks_workspace_binding`.

**If the gate still fails after >10 minutes**, re-create the assignment and the wait together. This is a remote mutation: run it through the approval gate, and apply only after reviewing a plan that shows exactly these two replacements:

```bash
terraform plan -out=tfplan \
  -replace=databricks_metastore_assignment.this -replace=time_sleep.metastore_propagation
terraform apply tfplan
```

Rules:
- **Never fix the binding with `databricks account metastore-assignments update` or a raw API call**; it drifts from state. Re-apply instead.
- **Never `-target` the assignment**; on GCP a targeted apply can plan a replacement of `databricks_mws_workspaces` (see `../platform-provisioning/gcp-2-deploy.md`).
- **SQL warehouses cache the metastore.** If one was running while the binding changed, restart it and confirm `SELECT current_metastore()` before verification.
- Tearing down a dedicated metastore needs `force_destroy = true` on `databricks_metastore`, which deletes all its catalogs: explicit customer approval only.

## Metastore owner when impersonation-created

When you create the metastore via `auth_type = "google-id"` impersonation, the SA becomes the recorded owner — NOT your human user. If you then try to manage the metastore from a U2M-authenticated session, you'll hit `Permission denied: only metastore owner can perform this operation`. Fix in Terraform: set `owner` on `databricks_metastore` to the account-level admin group (SA and human admins as members) and re-apply; no CLI ownership transfer.

## Explicit metastore privilege grants for the SA

Even when the workspace-creator SA has `account_admin` role, it does NOT automatically inherit `CREATE_EXTERNAL_LOCATION` / `CREATE_STORAGE_CREDENTIAL` / `CREATE_CATALOG` privileges on a metastore. If your workspace-level TF is applied as the SA (which it usually is), you must grant explicitly:

```hcl
resource "databricks_grants" "metastore_sa" {
  provider  = databricks.workspace
  metastore = databricks_metastore.this.id

  grant {
    principal  = var.databricks_workspace_creator_sa
    privileges = [
      "CREATE_EXTERNAL_LOCATION",
      "CREATE_STORAGE_CREDENTIAL",
      "CREATE_CATALOG",
    ]
  }
}
```

This is one of the most common mistakes — workspace-level UC applies fail with `Permission denied on metastore <id>` and the immediate reaction is "wrong SA / wrong auth", but the actual fix is granting the privileges.

## Eventual-consistency race: `databricks_metastore_data_access` ↔ `databricks_storage_credential`

The two auto-generated SAs are created in parallel. If a downstream resource references the storage credential's SA before that SA is fully written to GCP IAM, you can get a transient `permission denied` on the first `terraform apply` that resolves on a re-apply. Mitigation:

```hcl
resource "time_sleep" "wait_for_sa_propagation" {
  create_duration = "30s"
  triggers = {
    sc_sa  = databricks_storage_credential.this.databricks_gcp_service_account[0].email
    mda_sa = databricks_metastore_data_access.this.databricks_gcp_service_account[0].email
  }
}
```

Insert the `time_sleep` between the storage credential and any `google_storage_bucket_iam_member` that references its SA: set `member = "serviceAccount:${time_sleep.wait_for_sa_propagation.triggers["sc_sa"]}"` so the binding waits for the sleep (or add `depends_on`).

## GCS label-value character restrictions

GCS label values may contain only lowercase letters, digits, `_` and `-` (max 63 characters), so `@`, `.` and uppercase are rejected. The pattern `labels = { owner = "User@Example.com" }` errors at apply with a misleading message about value format. Slug the email:

```hcl
locals {
  owner_slug = substr(replace(replace(lower(var.customer_email), "@", "_at_"), ".", "_"), 0, 63)
}
resource "google_storage_bucket" "x" {
  labels = { owner = local.owner_slug }
}
```

## Lakehouse Federation to CloudSQL (PostgreSQL)

Federating CloudSQL into UC is not part of UC setup; do it after UC is working. Pointers:

- Manage it in Terraform: `databricks_connection` (`connection_type = "POSTGRESQL"`) plus a foreign `databricks_catalog` with `connection_name`. Supply the database password from a sensitive Terraform variable, stored if needed with `databricks_secret_scope` + `databricks_secret`; never put it on a command line or commit it to git. See [Lakehouse Federation for PostgreSQL](https://docs.databricks.com/gcp/en/query-federation/postgresql).
- Compute must reach CloudSQL over a **private IP** (VPC peering via `google_service_networking_connection`, or PSC); CloudSQL public IPs are not a compliant path from a customer-VPC workspace. Serverless needs an NCC private endpoint (see `private-networking`).
- Use a dedicated Postgres user with only the needed SELECT privileges.

## GCP Gotchas (historical, retained)

**Metastore data access requires workspace provider.** Unlike Azure and AWS where metastore data access uses the account provider, GCP requires the workspace provider for `databricks_metastore_data_access` because of the auto-generated SA flow. The metastore must be assigned to a workspace first.

**Two service accounts are generated.** One for the metastore data access (default credential) and one for the storage credential (external locations). They are different SAs with different emails. Grant bucket access to the correct one.

**SA email not available until after creation.** The auto-generated SA email is an output of the resource, so IAM bindings on GCS buckets must use `depends_on` or reference the SA email attribute directly (Terraform handles the dependency automatically when you reference the attribute).

**Simpler than Azure/AWS.** No IAM role trust policies, no access connectors, no managed identity role assignments. The auto-generated SA pattern handles most of the complexity. The main manual step is granting GCS bucket IAM roles to the auto-generated SAs.

**Account-level groups.** Same as other clouds -- create groups in Terraform with `databricks_group` on the account-level provider (`https://accounts.gcp.databricks.com`); see `identity-governance/SKILL.md`. These are visible across all workspaces via UC identity federation.
