---
name: databricks-unity-catalog-setup
description: "Set up Unity Catalog on Databricks workspaces. Use when the user asks to configure Unity Catalog, create a metastore, set up catalogs, schemas, external locations, storage credentials, or configure data governance. Covers Azure, AWS, and GCP."
---

# Unity Catalog Setup

Configure Unity Catalog end-to-end: metastores, storage credentials, external locations, catalogs, schemas, and grants.

## Resource naming convention

All resource names in this skill (and its cloud-specific files) use **`<prefix>`** as a placeholder. Substitute it with a unique value derived from the conversation — customer name, project name, or workspace name. Examples:

- `<prefix>-catalog-dev` → `acme-catalog-dev`
- `st<prefix>catalogdev` (Azure storage account, alphanumeric only) → `stacmecatalogdev`
- `gs://<prefix>-catalog-dev` → `gs://acme-catalog-dev`

**Never use `<prefix>` literally** — `<` and `>` are not valid in bash, SQL, HCL, or cloud resource names; literal use will fail loudly. **Never reuse a prefix across deployments in the same cloud account** — S3 / GCS bucket names and Azure storage account names are globally unique, and Databricks workspace names are unique per account.

If the customer hasn't provided a prefix, derive one from their workspace name or company name. Confirm it back to them before deploying.

## How to Interact with the Customer

Apply MODERATE pushback. Ask clarifying questions when the request is ambiguous, but execute immediately when requirements are clear.

**Must-ask if not specified:**
- No metastore decision made --> run the **Metastore decision** below (discover first, then ask). Never assume "create a new one".
- No storage strategy mentioned --> ask: "Do you want a self-managed metastore with your own storage, or are you using the Databricks-managed (vending machine) metastore?" Then recommend self-managed.
- No environment strategy mentioned --> ask: "Single catalog or per-environment catalogs (dev/stg/prod)?"

**Strong warnings (state once, then proceed if they insist):**
- Wants vending machine metastore for production --> warn: "Vending machine default storage is serverless-only. Classic compute cannot read it. I strongly recommend deploying a self-managed metastore with your own bucket/container."

**Hard stops (do not proceed):**
- Per-env catalogs sharing a single storage account/bucket --> refuse: "Each catalog must have its own dedicated storage account/bucket. Shared storage breaks blast-radius isolation and enables cross-environment data leakage. Create one storage account per catalog."
- DBFS for production data --> refuse: "DBFS is deprecated for production. Use external locations with UC-managed storage credentials."
- Workspace-local groups as UC grant principals --> refuse: "Unity Catalog requires account-level SCIM groups. Workspace-local groups are invisible to UC. Create account-level groups first."

**Clear request with storage strategy --> no unnecessary design questions.** But applying it is a remote mutation: run it through the approval gate below.

## Approval gate for remote mutations

Every remote mutation here (metastore, catalog, schema, external location, storage credential, grant) goes through the approval gate in [`platform-provisioning/SKILL.md`](../platform-provisioning/SKILL.md#approval-gate-for-remote-mutations): one batched plan (target + full change set), explicit approval, then only the approved scope.
Cleanup is limited to resources this workflow created; never delete pre-existing catalogs, locations or grants without asking.

## Opinionated Defaults

These are the recommended production design. Apply them unless the user explicitly requests otherwise.

- **One metastore per region, shared by all workspaces in that region** -- the target state, not an API limit (some accounts hold many). A new workspace normally **attaches to the existing regional metastore**; see *Metastore decision* below.
- **Self-managed metastore with own storage** -- deploy your own S3 bucket / ADLS container / GCS bucket. Never rely on vending machine for production.
- **Metastore owner = an admin group, never the deployer.** Set `owner` (e.g. `owner = databricks_group.uc_admins.display_name`) on `databricks_metastore`, `databricks_catalog` and `databricks_external_location` to an account-level admin group, and put the deployer SP in that group so it keeps its rights. Existing deployer-owned metastore → set `owner` in Terraform (import first if unmanaged) and re-apply; don't change ownership with the CLI.
- **Per-environment catalogs with dedicated storage accounts/buckets** (MUST for multi-env). Each catalog (dev/stg/prod) gets its own storage account (ADLS) / S3 bucket / GCS bucket. This is not optional for production — it isolates blast radius, enables independent RBAC, and prevents cross-environment data leakage. Never share a single storage account across catalogs.
- **Workspace binding** -- prod catalog only visible in prod workspace. Set `isolation_mode = "ISOLATED"` on the catalog, then bind with `databricks_workspace_binding`:
  ```hcl
  resource "databricks_workspace_binding" "prod_catalog" {
    securable_name = databricks_catalog.prod.name
    securable_type = "catalog"
    workspace_id   = var.prod_workspace_id
    binding_type   = "BINDING_TYPE_READ_WRITE"
  }
  ```
  Do NOT use raw API calls or `null_resource` with `local-exec` — the Terraform resource manages state and lifecycle correctly. Also works for `storage_credential` and `external_location` securable types. Dev and stg catalogs can remain `OPEN`.
- **External locations over managed storage** -- own your data paths, control your storage layout. Use `MANAGED LOCATION` on catalogs pointing to external locations.
- **DBFS is deprecated** -- never store production data in DBFS. All new data goes through external locations.
- **Storage security requirements are REQUIRED before handover.** If the customer asked for no public network access, private storage, or customer-managed keys (CMK), the hardened end state is required: public access disabled (or network rules set to `Deny`), `allow_nested_items_to_be_public = false`, private endpoints for every storage subresource the workspace needs, and CMK wiring when CMK was requested. A staged ordering inside the same approved deployment is fine (for example, create containers while public access is still on, verify the private endpoints, then turn public access off, as described in `AZURE.md` "Ordering gotchas"). Deferring any of it is allowed only by an explicit customer decision, recorded in the handover. The plan presented at the approval gate MUST list each of these settings by name. On Azure, see "Storage network hardening and CMK" in `AZURE.md`.
- **Medallion schemas** -- bronze/silver/gold per catalog. This is the standard. Create them by default.
- **Underscores in all names** — catalog, schema, and table names must use underscores, not hyphens (`fraud_poc` not `fraud-poc`). Hyphens require backtick escaping in SQL, confuse BI tools, and break hive_metastore compatibility. When deriving names from prefixes, use `replace(name, "-", "_")`.
- **Account-level SCIM groups for all grants** -- no individual user grants, no workspace-local groups.
- **Service principals for jobs** -- not user identities. Per-env SPs for CI/CD pipelines.
- **Group-only grants** -- every UC permission goes to a group, never a user. Easier to audit, easier to rotate.
- **Modern privilege names** -- USE_CATALOG (not USAGE), USE_SCHEMA (not USAGE), CREATE_TABLE (not CREATE). Old names are rejected by the API.

## Metastore decision (do this at intake, before the plan)

1. **Discover** (read-only): `databricks account metastores list -o json | jq '.[] | select(.region=="<region>") | {metastore_id, name, owner, storage_root, created_at}'`, plus `databricks account metastore-assignments list <metastore_id>` per candidate. Classify:
   - **Reuse candidate** = self-managed: customer-owned `storage_root`, known owner, workspace assignments.
   - **Not for production** = auto-provisioned / vending-machine / default metastore without customer storage (on GCP the auto-bound regional default is often one), even if it is the only one.
   - **Orphan** = no assignments, missing or broken storage root, unknown owner. Reuse only after the customer takes ownership.
2. **Default: attach to the existing self-managed regional metastore.** One reuse candidate: show its name + id and confirm. In Terraform, do not declare `databricks_metastore`; pass the existing id to `databricks_metastore_assignment`. New catalogs still get their own storage, so isolation is unchanged.
3. **Dedicated metastore only when** the region has no reuse candidate, the customer wants isolation (tenant / compliance boundary), or the environment instructions say so (e.g. a sandbox account where each deployment must be self-contained). Name it `<prefix>-metastore-<region>` and state the reason in the plan.
4. **Several candidates or only orphans:** never pick silently or take the first `list` result. Show them and ask, or recommend dedicated.
5. **Never fix a Terraform-managed assignment with the CLI or raw API**; fix the Terraform and re-apply. Cloud propagation gotchas (GCP auto-bind) are in the cloud file.

## Workflow: UC via Terraform

**For new workspaces:** UC is part of the full workspace template (`*-workspace-full`). The workspace and UC deploy together.

**For existing workspaces:** Use the UC-only templates:
- `azure-unity-catalog` -- access connector + ADLS + metastore + catalog + schemas
- `aws-unity-catalog` -- IAM UC role + S3 + metastore + catalog + schemas
- `gcp-unity-catalog` -- GCS + metastore + auto-generated SA + catalog + schemas

Fetch reference patterns from the Databricks Terraform repos before writing any Terraform, in this order:
1. **`https://github.com/databricks-solutions/technical-services-solutions`** (path `workspace-setup/terraform-examples/`) — **START HERE.** Self-contained UC scenarios curated by Databricks Shared Technical Services. Notably `azure/azure-vnet-injection-uc/` (full UC stack: metastore + access connector + storage + external location + catalog) and the AWS/GCP BYOVPC scenarios with UC metastore create-or-attach.
2. **`https://github.com/databricks/terraform-databricks-sra`** — SRA-compliant UC patterns with enterprise hardening (CMK on UC managed storage, account-level group/SP management, log delivery).
3. **`https://github.com/databricks/terraform-databricks-examples`** — broader UC examples per cloud. Check the provider versions it pins against current releases before reusing it.

**IMPORTANT:** Once you know the cloud, read the cloud-specific file for this skill:
- Azure --> read `AZURE.md` in this skill directory
- AWS --> read `AWS.md` in this skill directory
- GCP --> read `GCP.md` in this skill directory

## Workflow: UC via SDK/API (No Terraform)

For existing workspaces where the customer explicitly does not want Terraform. The kit default is Terraform for every persistent resource (use the workflow above); these calls are the reference for that exception and still go through the approval gate.

**Step 1: Create metastore (account API) -- only if the Metastore decision above chose "dedicated"**
Otherwise skip to Step 3 and assign the existing regional metastore.
```
POST /api/2.0/accounts/{account_id}/metastores
{"metastore_info": {"name": "...", "storage_root": "s3://... or abfss://... or gs://...", "region": "..."}}
```
The creator owns it until you set `owner` to the admin group (see Opinionated Defaults).

**Step 2: Configure data access (cloud-specific)**
Read the cloud-specific file (AZURE.md / AWS.md / GCP.md) for the exact setup: IAM roles, access connectors, or GCP service accounts.

**Step 3: Assign metastore to workspace (account API)**
```
POST /api/2.0/accounts/{account_id}/workspaces/{workspace_id}/metastores/{metastore_id}
{"metastore_assignment": {"workspace_id": <workspace_id>, "metastore_id": "..."}}
```
`PUT` on the same path updates an existing assignment. In Terraform this is `databricks_metastore_assignment`.

**Step 4: Create catalogs + schemas (workspace API)**
Databricks auto-creates a `main` catalog on metastore assignment. Use a different name for your catalogs.
```sql
CREATE CATALOG dev MANAGED LOCATION 's3://<prefix>-catalog-dev/';
CREATE SCHEMA dev.bronze;
CREATE SCHEMA dev.silver;
CREATE SCHEMA dev.gold;
```

**Step 5: Grant access (workspace API)**
```sql
GRANT USE_CATALOG ON CATALOG dev TO `data-engineers`;
GRANT USE_SCHEMA, CREATE_TABLE, CREATE_FUNCTION ON SCHEMA dev.bronze TO `data-engineers`;
GRANT USE_SCHEMA, SELECT ON SCHEMA dev.gold TO `data-analysts`;
```

## External Location Hygiene

- **One storage account/bucket per environment.** `<prefix>-catalog-dev`, `<prefix>-catalog-stg`, `<prefix>-catalog-prod`.
- **One storage credential per cloud identity.** Reuse the same credential across catalogs where the same IAM role / access connector / SA has access to all buckets.
- **External locations: one per bucket/container.** Each maps to a single storage path.
- **Use `CREATE CATALOG ... MANAGED LOCATION` (SQL)** -- NOT `storage_root` in the REST API. `MANAGED LOCATION` correctly ties the catalog to the external location path. `storage_root` bypasses the binding.
- **Read access: grant only what the customer agreed.** A catalog does not appear in the UI for a principal without USE_CATALOG, even with `isolation_mode = OPEN`.
  - Broad read access agreed → grant `account users` USE_CATALOG + USE_SCHEMA + SELECT on each catalog.
  - Otherwise (production default) → grant them only to the agreed groups, not `account users`.

## Post-UC Checklist

After deploying Unity Catalog, verify every item:

1. Metastore attached to workspace(s)
2. Storage credentials created and marked as default
3. External locations created (one per bucket/container)
4. Per-env catalogs created with `MANAGED LOCATION` pointing to external locations
5. Medallion schemas created (bronze/silver/gold) in each catalog
6. UC permissions granted to account-level groups (not users, not workspace-local groups)
   - Metastore and catalogs owned by the admin group, not the deployer (`databricks account metastores get <id>` → `owner`)
7. **Human admins explicitly granted on UC objects.** When the deploying SP is the metastore/catalog/external-location owner, human admins (even workspace admins) cannot see those objects in the UI until you grant them. ALWAYS include a `databricks_grants` block giving the human-admin SCIM group `ALL_PRIVILEGES` on each catalog and `MANAGE` on each external location, OR transfer ownership of those objects to that group. Otherwise the customer's admins log in to a workspace where they can't see their own data. See `identity-governance/SKILL.md` error-handling section for the exact resource block.
8. Verify with test query on BOTH classic compute (1+ workers) AND serverless SQL
   - Classic: `spark.sql("SELECT * FROM dev.bronze.test_table")`
   - Serverless: run same query in SQL warehouse
   - If classic fails with "Databricks Default Storage cannot be accessed using Classic Compute" --> you are on vending machine storage, deploy self-managed metastore

## Cross-Links

- For workspace creation --> see `platform-provisioning` skill
- For groups, users, service principals, and RBAC --> see `identity-governance` skill
- For private networking --> see `private-networking` skill
