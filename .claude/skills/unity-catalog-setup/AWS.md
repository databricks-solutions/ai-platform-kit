# Unity Catalog on AWS

AWS-specific patterns, resources, and gotchas for Unity Catalog setup.

## IAM UC Role Setup

AWS UC uses a cross-account IAM role. Its trust policy must allow (a) the Databricks UC master role and (b) the role itself (self-assume), both conditioned on `sts:ExternalId` = **the storage credential's external ID**. Databricks generates that ID when the storage credential is created ([docs](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/s3/s3-external-location-manual)); do not hardcode the Databricks account ID as the ExternalId.

Because the external ID only exists after the credential is created, the order is: storage credential (with the role ARN built as a string) → IAM role whose trust policy reads the credential's `external_id` → wait for IAM propagation → external locations. Terraform resolves this in one apply; no `null_resource` or AWS CLI trust edit is needed. The `databricks_aws_unity_catalog_assume_role_policy` data source generates the trust policy (UC master role + self-assume):

```hcl
data "aws_caller_identity" "current" {}

locals {
  uc_role_name = "${var.prefix}-uc-access"
  # Built as a string: the credential must exist before the role, so it cannot reference aws_iam_role.
  uc_role_arn  = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.uc_role_name}"
}

resource "databricks_storage_credential" "uc" {
  provider = databricks.workspace
  name     = "${var.prefix}-uc-credential"
  aws_iam_role {
    role_arn = local.uc_role_arn
  }
}

data "databricks_aws_unity_catalog_assume_role_policy" "uc" {
  aws_account_id = data.aws_caller_identity.current.account_id
  role_name      = local.uc_role_name
  external_id    = databricks_storage_credential.uc.aws_iam_role[0].external_id
}

resource "aws_iam_role" "uc" {
  name               = local.uc_role_name
  assume_role_policy = data.databricks_aws_unity_catalog_assume_role_policy.uc.json
}
```

The role's permissions policy needs S3 actions on every UC bucket **plus `sts:AssumeRole` on the role's own ARN**. Both the trust policy and this permission are required. This is the canonical UC action list (from the Databricks docs above); use it for the metastore bucket and every catalog bucket:

```hcl
data "aws_iam_policy_document" "uc_role_inline" {
  # S3 access on the metastore + catalog buckets
  statement {
    effect    = "Allow"
    actions   = [
      "s3:GetObject", "s3:PutObject", "s3:DeleteObject",
      "s3:ListBucket", "s3:GetBucketLocation",
      "s3:ListBucketMultipartUploads", "s3:ListMultipartUploadParts",
      "s3:AbortMultipartUpload",
    ]
    resources = flatten([
      for b in concat([aws_s3_bucket.metastore], values(aws_s3_bucket.catalog)) : [b.arn, "${b.arn}/*"]
    ])
  }

  # CRITICAL: self-assume must be in the role's own policy too. UC validates by having
  # the role assume itself. Trust policy alone fails with "non self-assuming role".
  statement {
    effect    = "Allow"
    actions   = ["sts:AssumeRole"]
    resources = [local.uc_role_arn]
  }

  # Only if the buckets use SSE-KMS: add kms:Decrypt, kms:Encrypt, kms:GenerateDataKey* on the key.
  # For Auto Loader file events, add the S3 notification / SNS / SQS actions listed in the docs.
}

resource "aws_iam_role_policy" "uc" {
  name   = "${var.prefix}-uc-access"
  role   = aws_iam_role.uc.id
  policy = data.aws_iam_policy_document.uc_role_inline.json
}

# IAM is eventually consistent: give the new trust policy time before UC validates it.
resource "time_sleep" "uc_role_propagation" {
  depends_on      = [aws_iam_role_policy.uc]
  create_duration = "60s"
}
```

Every `databricks_external_location` using this credential should `depends_on = [time_sleep.uc_role_propagation]`.

**Why both are required:** the trust policy says "this role MAY be assumed by ARN X"; the permissions policy says "this role MAY call sts:AssumeRole on resource Y". UC's validation flow has the role call `sts:AssumeRole` against itself, which requires the *action* in its own policy in addition to the trust permission. If you only have the trust statement, `databricks_storage_credential.validate()` fails with `"IAM role for storage credential was found to be non self-assuming"`.

## S3 Bucket Setup

- One bucket for the metastore root storage.
- One bucket per environment for per-env catalogs.
- All buckets: server-side encryption (AES256), public access blocked, versioning disabled (UC manages its own versioning), `BucketOwnerPreferred` object ownership (see gotchas).

```hcl
locals {
  catalog_envs = toset(["dev", "stg", "prod"])
}

resource "aws_s3_bucket" "metastore" {
  bucket        = "${var.prefix}-metastore"
  force_destroy = true
}

resource "aws_s3_bucket" "catalog" {
  for_each      = local.catalog_envs
  bucket        = "${var.prefix}-catalog-${each.key}"
  force_destroy = true
}

locals {
  uc_buckets = merge({ metastore = aws_s3_bucket.metastore }, aws_s3_bucket.catalog)
}

resource "aws_s3_bucket_public_access_block" "uc" {
  for_each                = local.uc_buckets
  bucket                  = each.value.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "uc" {
  for_each = local.uc_buckets
  bucket   = each.value.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "uc" {
  for_each = local.uc_buckets
  bucket   = each.value.id
  versioning_configuration {
    status = "Disabled"
  }
}

resource "aws_s3_bucket_ownership_controls" "uc" {
  for_each = local.uc_buckets
  bucket   = each.value.id
  rule {
    object_ownership = "BucketOwnerPreferred"
  }
}
```

### SSE-KMS / CMK-encrypted buckets

- The UC IAM role needs `kms:Decrypt`, `kms:Encrypt`, `kms:GenerateDataKey*` on the key ARN, or storage credential / external location validation fails on write.
- The KMS key policy must also allow the UC role; keep key administration in a separate statement for admin principals.

## Vending Machine Metastore

Many AWS accounts have an auto-provisioned (vending machine) metastore with no storage root URL. This has critical limitations:

**Default storage is serverless-only.** Data in the auto-provisioned metastore cannot be read by classic clusters. Attempting `spark.sql("SELECT ...")` on classic returns: "Databricks Default Storage cannot be accessed using Classic Compute. Please use Serverless compute."

**`CREATE CATALOG` fails without storage.** On a vending machine metastore with no storage root, `CREATE CATALOG` returns `INVALID_STATE: Metastore storage root URL does not exist`. You must either provide `MANAGED LOCATION` with an external location, or deploy your own metastore.

**The `main` catalog works for serverless only.** It was auto-created with managed (default) storage, so it works on serverless SQL warehouses but not on classic clusters.

**Recommendation:** Always deploy your own metastore with the `aws-unity-catalog` template for production. The vending machine metastore is only suitable for quick serverless-only testing.

## Per-Environment Catalog Storage Pattern

This is the proven production pattern for multi-env catalogs on AWS:

**1. One S3 bucket per environment:**
`aws_s3_bucket.catalog` (one per env, `for_each`) in [S3 Bucket Setup](#s3-bucket-setup) above. Create buckets in Terraform, never with `aws s3api`.

**2. IAM policy on the UC role covering all catalog buckets:**
One policy, one role. No separate roles needed per catalog. The `uc_role_inline` policy document in [IAM UC Role Setup](#iam-uc-role-setup) already covers every catalog bucket with the canonical action list.

**3. One storage credential (shared):**
`databricks_storage_credential.uc` from [IAM UC Role Setup](#iam-uc-role-setup). Reuse across all catalogs.

**4. External locations per bucket:**
One external location per environment bucket: `s3://<prefix>-catalog-dev/`, etc.

**5. Catalogs with `MANAGED LOCATION`:**
```sql
CREATE CATALOG dev MANAGED LOCATION 's3://<prefix>-catalog-dev/';
CREATE CATALOG stg MANAGED LOCATION 's3://<prefix>-catalog-stg/';
CREATE CATALOG prod MANAGED LOCATION 's3://<prefix>-catalog-prod/';
```

Use `CREATE CATALOG ... MANAGED LOCATION` (SQL), NOT `storage_root` in the REST API. In Terraform, `databricks_catalog.storage_root` is the managed location and is fine. `MANAGED LOCATION` correctly ties the catalog to the external location path. Data lands in `s3://bucket/__unitystorage/catalogs/<uuid>/`.

**6. Grant access:**
```sql
GRANT USE_CATALOG, USE_SCHEMA, SELECT ON CATALOG dev TO `account users`;
GRANT ALL_PRIVILEGES ON CATALOG dev TO `platform-admins`;
```
Without `USE_CATALOG` + `USE_SCHEMA` + `SELECT` on `account users`, catalogs do not appear in the UI even with `isolation_mode = OPEN`.

## AWS Gotchas

**IAM propagation delay.** Cross-account IAM roles take 10-30 seconds to propagate. The `time_sleep` in the template helps but is sometimes not enough. If apply fails with "Failed credential validation checks", re-run `terraform apply` -- the role will be propagated by then.

**Catalog `main` auto-created.** Databricks auto-creates a `main` catalog when a metastore is assigned. Always use a different name for your catalogs (e.g., `dev`, `stg`, `prod`).

**Metastore limit per region.** Each account can have a limited number of metastores per region. If you hit "has reached the limit for metastores in region", reuse an existing metastore or delete unused ones.

**Assign metastores with Terraform, not REST.** Use `databricks_metastore_assignment`. Hand-rolled calls to `/api/2.0/accounts/{id}/workspaces/{ws_id}/metastores/{ms_id}` commonly fail with `Invalid UUID string` (`PUT` there updates an existing assignment; creating one is `POST` with a `{"metastore_assignment": {...}}` body).

**SP needs explicit metastore permissions on foreign metastores.** If you assign a metastore someone else owns, the SP needs `CREATE_CATALOG`, `CREATE_EXTERNAL_LOCATION`, `CREATE_STORAGE_CREDENTIAL` grants on the metastore before it can create catalogs.

**Storage credential creation requires the SP to have rights on the metastore.** When the deploying SP is neither a metastore owner nor an Account Admin, `databricks_storage_credential` creation fails with auth errors. Don't make the SP the owner (the owner is an admin group, see `SKILL.md`): add the SP to that group, or grant it `CREATE_STORAGE_CREDENTIAL` / `CREATE_EXTERNAL_LOCATION` on the metastore with `databricks_grants`. Account Admin SPs need neither.

**IAM trust policy propagation race vs `databricks_external_location`.** After the IAM role's trust policy is created or updated with the storage credential's `external_id` (see [IAM UC Role Setup](#iam-uc-role-setup)), `databricks_storage_credential.validate()` may return PASS while a subsequent `databricks_external_location` create still 403s with `"AWS IAM role does not have READ permissions"`. The cause is eventual consistency on the IAM trust update (typically 30–60s). **Fix:** the `time_sleep.uc_role_propagation` resource above, with every `external_location` depending on it, OR retry the apply once on 403.

**External location required for catalogs on foreign metastores.** If using a metastore with no storage root (vending machine) or one you do not own, you must create a storage credential + external location for your own S3 bucket first, then `CREATE CATALOG ... MANAGED LOCATION 's3://...'`.

**Use modern privilege names.** The API rejects old names. Use `USE_CATALOG` (not `USAGE`), `USE_SCHEMA` (not `USAGE`), `CREATE_TABLE` (not `CREATE`), `CREATE_FUNCTION`, `CREATE_SCHEMA`.

**Using someone else's metastore requires storage access.** If you attach to an existing metastore you do not own, `CREATE TABLE` fails with `403 Forbidden from cloud storage provider` because the metastore's IAM role does not grant access to your data. Always deploy your own metastore for full control.

**AWS session token expiry.** AWS STS session tokens (from SSO or AssumeRole) expire after 1-12 hours. Unlike Azure CLI which auto-refreshes, expired AWS tokens cause immediate failures. Re-export fresh credentials before long Terraform runs.

**Account-level groups on AWS.** Create groups in Terraform with `databricks_group` on the account-level provider (`https://accounts.cloud.databricks.com`); see `identity-governance/SKILL.md`. These are visible across all workspaces via UC identity federation. Grant catalog/schema permissions using these group names as principals.

**Classic cluster UC access requires data_security_mode.** Classic clusters MUST have `data_security_mode` set to `SINGLE_USER` or `USER_ISOLATION` to access Unity Catalog tables. Without this, all UC queries return `[UC_NOT_ENABLED]`. This applies to verification tests and production clusters alike.

**First classic cluster on a new workspace may hang.** The first classic cluster with `USER_ISOLATION` on a brand-new workspace can hang 30-40 minutes during initial UC metadata resolution. This is transient — cancel, wait 5 minutes, retry. Or use `SINGLE_USER` mode which resolves faster.

**S3 bucket ownership on UC buckets.** All S3 buckets used by Unity Catalog (metastore root, catalog storage) must use `BucketOwnerPreferred` ownership — not the default `BucketOwnerEnforced`. Without this, Databricks storage validation fails with `PutWithBucketOwnerFullControl` errors.
