---
name: databricks-workspace-config
description: "Configure Databricks workspace settings. Use when the user asks to create SQL warehouses, cluster policies, secret scopes, IP access lists, manage tokens, update workspace settings, or destroy infrastructure."
---

# Databricks Workspace Configuration

> **POST-DEPLOYMENT VERIFICATION IS MANDATORY.** Whenever you finish standing up a new workspace, a new cluster policy, a new SQL warehouse, or a new job-compute pattern, you MUST run all three paths from `deployment-verification/SKILL.md` (classic cluster + serverless SQL warehouse + serverless notebook job, all against a UC table). One-path verification is incomplete work. Read that skill before you call anything "done."

## How to interact with the customer

Apply MINIMAL pushback. These are day-2 operations -- the customer generally knows what they want.

- **PAT with no expiry requested** -- suggest once: "Want to set a 90-day lifetime? Tokens without expiry are a security risk if leaked." If they say no, create it without expiry.
- **Disabling IP access lists** -- confirm once: "This removes network restrictions -- all IPs will be able to reach the workspace API. Proceed?" Then do it.
- **terraform destroy** -- ALWAYS confirm before executing. This is irreversible. List what will be destroyed and get explicit yes/no.
- **Everything else** -- no pushback on *design choices* (warehouse sizes, policy definitions, secret values, config keys). But actually applying them is a remote mutation: run it through the approval gate below first.

## Approval gate for remote mutations

Before you create, modify, delete, start, stop, or otherwise mutate any remote resource (workspace, cluster, SQL warehouse, cluster policy, secret/scope, token, IP access list, catalog, grant, network resource -- any `terraform apply` or `databricks ... create|delete|update`), present ONE plan and get explicit approval:

1. **Target** -- the account/workspace, the `--profile` (or host), and the cloud.
2. **Change set** -- every resource to be created / modified / deleted, batched for the whole task. One approval for the set, like reviewing a `terraform plan` -- not one prompt per resource.
3. **Wait for explicit approval**, then execute **only** the approved scope. If the scope changes, re-present and re-approve.
4. **Retry / recovery** uses the same gate -- never widen scope or touch extra resources without re-approval.
5. **Cleanup** is limited to resources this workflow created in this session, and is reported to the user.

This governs *what gets changed*, not design choices (sizes, naming, defaults) -- don't over-ask those. It is the default for interactive use; running Claude Code in auto-approve / headless mode is the customer's choice and responsibility (see SECURITY.md).

## SQL warehouses

Manage serverless and pro SQL warehouses for BI and ad-hoc queries.

- **List** existing warehouses to see names, sizes, states, and types.
- **Create** with name, cluster_size (2X-Small through 4X-Large), auto_stop_mins (default 15), and warehouse_type.
- **Start** a stopped warehouse by ID.
- **Stop** a running warehouse by ID.

Recommend PRO warehouse type for any workspace with Unity Catalog. PRO supports fine-grained access control, data lineage, and serverless scaling. CLASSIC warehouses lack UC-aware features.

## Cluster policies

Control what users can configure when creating clusters.

- **List** all policies in the workspace.
- **Create** a policy with a name and JSON definition that restricts spark_version, node_type_id, autoscale ranges, and other cluster attributes.
- **Get** a specific policy by ID to inspect its definition.
- **Delete** a policy by ID.

Example restrictions: fix Spark version to a specific LTS release, allowlist specific node types, cap max_workers to prevent runaway costs.

## Secret scopes

Store sensitive values (API keys, connection strings, passwords) that notebooks and jobs can reference without exposing plaintext.

- **Create scope** with a name. Scopes are workspace-level.
- **Put secret** into a scope with a key and string value.
- **List secrets** in a scope. Returns metadata only (keys and timestamps) -- secret values are never returned by the API.
- **Delete** a secret or scope.

## IP access lists

Restrict which IP addresses can reach the workspace API and UI.

- **Create** an allow list (only these IPs can connect) or deny list (block these IPs).
- **List** existing access lists to audit current restrictions.

IP access lists must be enabled via workspace settings before they take effect. Creating a list does not automatically enable enforcement.

**CRITICAL: Self-lockout prevention.** When creating an IP access list, ALWAYS include the deployer's current IP address. If the allow list is enabled without the deployer's IP, Terraform loses API access to the workspace and cannot fix the list — manual intervention via the Azure/AWS console is required.

Pattern — auto-detect and include deployer IP:
```hcl
data "http" "deployer_ip" {
  url = "https://ifconfig.me"
}

resource "databricks_ip_access_list" "allow_list" {
  label     = "allow_in"
  list_type = "ALLOW"
  ip_addresses = concat(
    var.allowed_ips,
    ["${chomp(data.http.deployer_ip.response_body)}/32"]
  )
}
```

Recovery if locked out: disable IP access lists via the cloud console (Azure portal > Databricks workspace > Networking), fix the Terraform config, then re-apply.

## Token management

Manage personal access tokens (PATs) for API authentication.

- **List** existing tokens to see comments, creation dates, and expiry.
- **Create** a token with a comment describing its purpose and lifetime_seconds for expiry. Best practice: always set lifetime_seconds. A 90-day lifetime (7776000 seconds) is a reasonable default.
- **Revoke** a token by ID to immediately invalidate it.

## Workspace settings

Read and update workspace-level configuration keys.

Common settings:
- `enableTokensConfig` -- enable/disable PAT creation for the workspace.
- `maxTokenLifetimeDays` -- enforce a maximum token lifetime (0 means no limit).
- `enableIpAccessLists` -- enable/disable IP access list enforcement.

Get a setting to see its current value. Set a setting to change it. Some settings require workspace restart to take effect.

## Audit logs and system tables

Pick the destination before writing any Terraform. Audit logging is a day-2 remote mutation, so put it in the approval plan.

| Destination | How | Cloud |
|---|---|---|
| **`system.access.audit` system table** | Query the table. No Terraform delivery resource. Databricks docs mark it **Public Preview**. Queries from dedicated-access compute need Databricks Runtime 15.4 LTS or above, and the workspace must have serverless compute enabled. | All |
| **Account log delivery** (`databricks_mws_log_delivery`) | Delivers to a customer bucket. Shape differs by cloud (below). | AWS verified. GCP does not work through Terraform today (see below). |
| **Diagnostic settings** | Azure Monitor diagnostic settings on the workspace. | Azure (see below) |

**Offer the system table as the alternative** whenever log delivery is blocked or unverified for the cloud. On GCP, `system.access.audit` is the recommendation only when system schemas can be enabled. If enabling fails with the "Global UC is disabled" error below, there is no system-table path either: escalate to Databricks and record audit logging as NOT MET in the handover.

### `databricks_mws_log_delivery` (AWS)

Verified against the provider reference. The resource requires an account-level provider.

- `log_type` (required): `BILLABLE_USAGE` (use `output_format = "CSV"`) or `AUDIT_LOGS` (use `output_format = "JSON"`).
- `credentials_id` (required): an IAM role credential from `databricks_mws_credentials`. The provider page describes this as an AWS IAM role.
- `storage_configuration_id` (required): from `databricks_mws_storage_configurations`, a bucket configured for delivery. The bucket policy the page describes must be in place first.
- `delivery_path_prefix`: no leading or trailing slash.
- `workspace_ids_filter`: omit it to apply the configuration to all workspaces, including future ones.
- `status`: `ENABLED` or `DISABLED`. This is the only field you can update.

```hcl
resource "databricks_mws_log_delivery" "audit_logs" {
  account_id               = var.databricks_account_id
  credentials_id           = databricks_mws_credentials.log_writer.credentials_id
  storage_configuration_id = databricks_mws_storage_configurations.log_bucket.storage_configuration_id
  delivery_path_prefix     = "audit-logs"
  config_name              = "Audit Logs"
  log_type                 = "AUDIT_LOGS"
  output_format            = "JSON"
}
```

Limits that bite stress-test re-runs:

- **You cannot delete a log delivery configuration.** You can only set `status = "DISABLED"`.
- **Max two enabled account-level configurations**, and max two enabled per workspace. Re-enabling a disabled configuration fails if it would exceed these limits. Disable the old one before you create a replacement.
- **Import is not supported** per the provider docs. Plan around that.

### `databricks_mws_log_delivery` (GCP)

Not usable through Terraform today. The provider page covers only AWS and describes only an AWS IAM role credential. Stress testing on GCP failed with `Invalid CredentialsId` because the provider sends an empty `credentials_id`. Do not work around this with an account API call or `terraform import` (see [`../platform-provisioning/gcp-3-gotchas.md`](../platform-provisioning/gcp-3-gotchas.md)). Use `system.access.audit` if system schemas can be enabled; otherwise escalate to Databricks and record audit log delivery as NOT MET.

### Azure diagnostic settings

Verified from the Azure Databricks audit log doc:

- Diagnostic-settings delivery **requires the Premium plan** (the doc says so).
- Diagnostic logs **do not include account-level events**.
- Some services are unavailable through diagnostic settings. For those, the doc says to enable the audit log system table.
- Azure Databricks keeps its own copy of audit logs for up to one year.

Terraform for the diagnostic setting itself is not verified in this pass. The category names are also unverified, so pick them in the portal from the Microsoft doc list (learn.microsoft.com/azure/databricks/admin/account-settings/audit-logs).

### Global UC error when enabling system schemas

Stress testing on GCP failed with `cannot create system schema: Global UC is disabled for EnableSystemSchema`. **The cause is not documented in the pages checked here.** Do not assume a fix. This error also blocks the `system.access.audit` path, so escalate to Databricks and record audit logging as NOT MET in the handover. Do not substitute a log delivery workaround.

## Destroying infrastructure

Tear down Terraform-managed infrastructure.

- **List** past Terraform runs to find the deployment you want to destroy.
- **Get outputs** from a run to see what resources exist (workspace URLs, resource IDs).
- **Destroy** a run to tear down all resources it created.

ALWAYS ask for user confirmation before destroying. Show the user what will be destroyed (workspace name, resource group, VPC, etc.) and wait for explicit approval. Terraform destroy is irreversible -- deleted workspaces, storage accounts, and networking resources cannot be recovered.

### Workspace name reuse after destroy

When you destroy a Databricks workspace, the workspace name enters a `BANNED` state on the account side for approximately **1 hour** before it can be reused. Symptom on immediate re-create:

```
Error: workspace name "<name>" is currently BANNED — try again later or pick a new name
```

- **GCP and AWS:** consistent ~1hr delay
- **Azure:** the workspace resource name is managed by Azure, but the Databricks-side display name follows the same rule

Two mitigation patterns for stress-test / dev-loop scenarios where destroy/recreate is common:
1. Append a short random suffix to the workspace name: `${var.prefix}-ws-${random_id.suffix.hex}`
2. Use a date-suffixed name: `${var.prefix}-ws-$(date +%Y%m%d-%H%M)`

For real production destroys, the 1-hour cool-down is rarely a blocker. Just communicate it to the customer if they want immediate recreation under the same name.

## Cross-links

- For workspace creation and infrastructure provisioning, see **platform-provisioning**.
- For permissions, groups, and access control, see **identity-governance**.
