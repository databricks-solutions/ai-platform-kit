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
- **Removing the `deployer_temp` entry** -- explain once that the deployer machine loses access and state how future applies and destroys will reach the workspace (see IP access lists). Confirm, then do it through Terraform only.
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

- **A `range` on `num_workers` / `autoscale.max_workers` makes that attribute required.** To allow both fixed-size and autoscaling clusters, set `"isOptional": true` on those rules.
- **Enforce each tag key in one place:** don't fix the same key in a policy and in AWS workspace `custom_tags` (conflicting policy tags can make clusters invalid).

**Known provider/API quirks:**
- New workspaces auto-create a **Serverless Starter Warehouse** (users have CAN_USE, no tags): import and restrict it, or delete it, if policies must cover all compute.
- Account-level **Personal Compute** is ON by default and bypasses custom policies: disable it (account console, Settings > Feature enablement) or override the `personal-vm` policy family.
- `databricks_alert_v2.parent_path` must be `/Workspace/...`-prefixed, otherwise apply fails with "Provider produced inconsistent result".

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

Creating a list does not enable enforcement. Enforcement is the workspace setting `enableIpAccessLists`, set through Terraform (Terraform-only principle, see `platform-provisioning/SKILL.md`) with the workspace-level provider.

**CRITICAL: Self-lockout prevention.** Once enforcement is on, any plan, apply, or destroy from an IP that is not on a list fails, and the fix lives outside Terraform. So the deployer IP gets its own temporary, auto-detected entry:

```hcl
data "http" "deployer_ip" {
  url = "https://ifconfig.me"
}

variable "keep_deployer_access" {
  type    = bool
  default = true   # false only in the final removal apply (see lifecycle below)
}

# Temporary entry for the deployer/runner egress IP.
resource "databricks_ip_access_list" "deployer_temp" {
  count        = var.keep_deployer_access ? 1 : 0
  label        = "deployer_temp"
  list_type    = "ALLOW"
  ip_addresses = ["${chomp(data.http.deployer_ip.response_body)}/32"]
}

resource "databricks_ip_access_list" "allow_list" {
  label        = "allow_in"
  list_type    = "ALLOW"
  ip_addresses = var.allowed_ips   # customer CIDRs + NAT egress IP (see below); never the deployer IP

  # REQUIRED. Created in parallel, the API rejects this list with
  # "Your current IP ... will not be allowed to access the workspace under current configuration".
  depends_on = [databricks_ip_access_list.deployer_temp]
}

resource "databricks_workspace_conf" "this" {
  custom_config = {
    "enableIpAccessLists" = "true"
  }

  # Enforce only after every list exists, including the deployer entry.
  depends_on = [
    databricks_ip_access_list.allow_list,
    databricks_ip_access_list.deployer_temp,
  ]
}
```

The deployer IP is detected at plan time. If it changes (dynamic ISP, moving networks), the next plan fails with the same `Your current IP ...` error. Run from an allowed network; do not edit the list by hand.

**RULE: allow the NAT egress IP when there is no back-end PrivateLink.** Without back-end Private Link / PSC, classic clusters reach the control plane from the workspace's NAT public IP. If that IP is not on an ALLOW list, classic compute fails (clusters do not start, UC calls return 403). Whenever an IP access list is agreed, ask for this static IP and add it to `allowed_ips`:
- **Azure:** the NAT gateway public IP (or public IP prefix) attached to the workspace subnets.
- **AWS:** the Elastic IP of the NAT gateway in the workspace VPC.
- **GCP:** the Cloud NAT IP of the workspace VPC, with manual allocation of reserved static IPs (auto-allocated IPs can change).

### Temporary deployer entry: lifecycle

1. **Enable with the deployer entry in place.** Create the lists and enable enforcement in one approved plan, with `keep_deployer_access = true`.
2. **Keep it through verification and handover.** `deployment-verification` runs from this IP.
3. **Remove it in its own final apply, from a network inside `allowed_ips`.** The API rejects deleting the entry that admits the caller, so this apply cannot run from the deployer IP. Use a VPN, bastion, or self-hosted runner in an allowed range, or a short-lived runner behind the workspace NAT whose egress IP is allowed. **If no such network is available in this session,** write the removal into the handover as a runbook step (runner, allowed CIDR, the commands below) and report it as **NOT DONE**. Otherwise, once the customer approves, set `keep_deployer_access = false`, run `terraform plan -out=tfplan`, and check that the plan contains exactly one change:
   ```bash
   terraform show -json tfplan | jq -r '[.resource_changes[] | select(.mode == "managed" and .change.actions != ["no-op"]) | .address] | join("\n")'
   # expected output, exactly one line:
   # databricks_ip_access_list.deployer_temp[0]
   ```
   If anything else is listed, do not apply. Apply those changes first in an earlier approved apply while the entry still exists, then re-plan.
4. **Never remove the entry outside Terraform.** No notebook, job, CLI or API call, and no UI edit. A runner that executes `terraform apply` (step 3) is fine: the change still goes through Terraform and the plan check.
5. **Later runs.** Every later `plan`, `apply`, and `destroy` needs a network inside `allowed_ips`; name it in the handover (runner location, allowed CIDR). Otherwise re-add the entry (`keep_deployer_access = true`) from an allowed network, run the change, and remove it again as in step 3.

**Recovery if locked out (last resort):** restore access from the cloud console (Azure portal > Databricks workspace > Networking, or the AWS/GCP equivalent), then fix the Terraform config and re-apply through the approval gate.

**AWS PrivateLink:** IP access lists apply only to requests over the internet; private IP addresses from PrivateLink traffic cannot be blocked by them ([Databricks docs](https://docs.databricks.com/aws/en/security/network/front-end/ip-access-list)). The lists still gate public access, which is what the deployer entry covers.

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
- `enableIpAccessLists` -- enable/disable IP access list enforcement. Manage it through Terraform (`databricks_workspace_conf`), not by a direct API call; see IP access lists above.

Get a setting to see its current value. Set a setting to change it. Some settings require workspace restart to take effect.

## Audit logs and system tables

Pick the destination before writing any Terraform. Audit logging is a day-2 remote mutation, so put it in the approval plan.

| Destination | How | Cloud |
|---|---|---|
| **`system.access.audit` system table** | Query the table; no delivery resource. Public Preview. Dedicated-access compute needs DBR 15.4 LTS+, and the workspace needs serverless enabled. Offer it as the alternative whenever log delivery is blocked for the cloud. | All |
| **Account log delivery** (`databricks_mws_log_delivery`) | Delivers JSON audit logs to a customer bucket (account-level provider). | AWS |
| **Diagnostic settings** | Azure Monitor diagnostic settings on the workspace. Premium plan only, no account-level events; some services are only in the system table. Pick the log categories from the Azure Databricks audit-log doc. | Azure |

**GCP rule:** `databricks_mws_log_delivery` fails with `Invalid CredentialsId` (the provider sends an empty `credentials_id`), so use `system.access.audit`. Do not work around it with an account API call or `terraform import` (see [`../platform-provisioning/gcp-3-gotchas.md`](../platform-provisioning/gcp-3-gotchas.md)). If enabling system schemas fails with `Global UC is disabled for EnableSystemSchema`, there is no system-table path either: escalate to Databricks and record audit logging as NOT MET in the handover.

AWS delivery (verify argument names against your pinned provider version):

```hcl
resource "databricks_mws_log_delivery" "audit_logs" {
  account_id               = var.databricks_account_id
  credentials_id           = databricks_mws_credentials.log_writer.credentials_id                     # IAM role credential
  storage_configuration_id = databricks_mws_storage_configurations.log_bucket.storage_configuration_id # bucket policy in place first
  delivery_path_prefix     = "audit-logs"                                                            # no leading/trailing slash
  config_name              = "Audit Logs"
  log_type                 = "AUDIT_LOGS"
  output_format            = "JSON"
  # omit workspace_ids_filter to cover all workspaces, including future ones
}
```

- **A configuration cannot be deleted**, only set to `status = "DISABLED"` (the only updatable field). Import is not supported.
- **Max two enabled configurations** per account and per workspace. Disable the old one before creating a replacement.

## Baseline hardening

Proposed at intake (platform-provisioning Q8b); apply it unless the customer opts out. Deploy the cluster policy even when a no-compute gate blocks clusters (policies create no compute). `disable_legacy_access` and a non-`hive_metastore` default namespace only when the workspace is UC-only (`var.uc_only`).

```hcl
resource "databricks_workspace_conf" "baseline" {
  custom_config = {
    "maxTokenLifetimeDays"     = "90"    # default is 730
    "enableVerboseAuditLogs"   = "true"
    "enableResultsDownloading" = "false" # sensitive data; customer may opt out
  }
}
resource "databricks_restrict_workspace_admins_setting" "this" {
  restrict_workspace_admins { status = "RESTRICT_TOKENS_AND_JOB_RUN_AS" }  # needs account admin
}
resource "databricks_disable_legacy_access_setting" "this" {
  count = var.uc_only ? 1 : 0       # UC-only workspaces (no Hive metastore workloads)
  disable_legacy_access { value = true }
}
resource "databricks_default_namespace_setting" "this" {
  count = var.uc_only ? 1 : 0
  namespace { value = var.default_catalog }  # not hive_metastore
}
resource "databricks_cluster_policy" "uc_baseline" {
  name = "UC baseline"
  definition = jsonencode({
    "data_security_mode"      = { type = "allowlist", values = ["USER_ISOLATION", "SINGLE_USER"], defaultValue = "USER_ISOLATION" }
    "autotermination_minutes" = { type = "range", minValue = 10, maxValue = 60, defaultValue = 30 }
  })
}
# system.access: read it first (databricks system-schemas list <metastore_id>). On new metastores it is
# already MANAGED and declaring databricks_system_schema "access" fails ("Root object was present, but
# now absent"). Declare it only if the state is AVAILABLE.

# Azure only: ship workspace diagnostic logs (Premium tier)
resource "azurerm_monitor_diagnostic_setting" "dbx" {
  name                       = "${var.prefix}-dbx-diag"
  target_resource_id         = azurerm_databricks_workspace.this.id
  log_analytics_workspace_id = azurerm_log_analytics_workspace.this.id  # or storage_account_id
  dynamic "enabled_log" {
    for_each = ["accounts", "clusters", "dbfs", "jobs", "notebook", "secrets", "sqlPermissions",
                "ssh", "workspace", "unityCatalog", "databrickssql", "iamRole", "globalInitScripts"]
    content { category = enabled_log.value }
  }
}
```

**Read back every key after apply**: on a fresh workspace a conf key can fail to persist even though the apply succeeded. Re-apply if any value is wrong:
```bash
databricks workspace-conf get-status maxTokenLifetimeDays,enableVerboseAuditLogs,enableResultsDownloading
databricks settings restrict-workspace-admins get
databricks settings disable-legacy-access get
```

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

Two mitigation patterns where destroy/recreate is common:
1. Append a short random suffix to the workspace name: `${var.prefix}-ws-${random_id.suffix.hex}`
2. Use a date-suffixed name: `${var.prefix}-ws-$(date +%Y%m%d-%H%M)`

For real production destroys, the 1-hour cool-down is rarely a blocker. Just communicate it to the customer if they want immediate recreation under the same name.

## Cross-links

- For workspace creation and infrastructure provisioning, see **platform-provisioning**.
- For permissions, groups, and access control, see **identity-governance**.
