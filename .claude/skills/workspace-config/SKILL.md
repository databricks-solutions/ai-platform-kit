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
- **Removing the `deployer_temp` entry** -- explain once that the deployer machine loses access and state how future applies and destroys will reach the workspace (see "After the deployer entry is removed" under IP access lists). Confirm, then do it through Terraform only.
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

A list does nothing until enforcement is on. Creating a list does not enable enforcement. Enforcement is the workspace setting `enableIpAccessLists`, and it is set through Terraform (Terraform-only principle, see `platform-provisioning/SKILL.md`), using the workspace-level provider:

```hcl
resource "databricks_workspace_conf" "this" {
  custom_config = {
    "enableIpAccessLists" = true
  }

  # Enforce only after every list exists, including the deployer entry.
  depends_on = [
    databricks_ip_access_list.allow_list,
    databricks_ip_access_list.deployer_temp,
  ]
}
```

**Read back every `workspace_conf` key after apply.** On the first apply of a fresh workspace a key can silently not persist (`maxTokenLifetimeDays` read back 730 after setting 30). Check each key with `databricks workspace-conf get-status <key>` (or a `terraform plan` that must be clean). If a value did not stick, re-apply through the approval gate and read it back again.

**CRITICAL: Self-lockout prevention.** Terraform reaches the workspace from the deployer's current IP. Once enforcement is on, any plan, apply, or destroy from an IP that is not on a list fails, and the fix lives outside Terraform. So the deployer IP always gets its own temporary entry, auto-detected, and it stays until the final approved apply.

```hcl
data "http" "deployer_ip" {
  url = "https://ifconfig.me"
}

variable "allowed_ips" {
  type        = list(string)   # customer CIDR ranges
  description = "Customer ranges allowed to reach the workspace"
}

variable "keep_deployer_access" {
  type    = bool
  default = true   # set to false only in the final, approved apply (see lifecycle below)
}

# Customer ranges only (plus the NAT egress IP, see below). Do not put the deployer IP here.
resource "databricks_ip_access_list" "allow_list" {
  label        = "allow_in"
  list_type    = "ALLOW"
  ip_addresses = var.allowed_ips

  # REQUIRED in every variant. Created in parallel, the API rejects this list with
  # "Your current IP ... will not be allowed to access the workspace under current configuration".
  depends_on = [databricks_ip_access_list.deployer_temp]
}

# Temporary entry for the deployer/runner egress IP.
resource "databricks_ip_access_list" "deployer_temp" {
  count        = var.keep_deployer_access ? 1 : 0
  label        = "deployer_temp"
  list_type    = "ALLOW"
  ip_addresses = ["${chomp(data.http.deployer_ip.response_body)}/32"]
}
```

Notes on this pattern:
- The deployer IP is detected at plan time. If the runner's IP changes (dynamic ISP, moving networks), the entry no longer matches and the next plan can fail with `Your current IP ... will not be allowed to access the workspace under current configuration`. The fix is to run from an allowed network, not to edit the list by hand.
- Treat multiple ALLOW lists as a union. Confirm this on the first apply by checking that `terraform plan` is clean from the deployer machine right after enforcement is enabled.

**RULE: allow the NAT egress IP when there is no back-end PrivateLink.** Without back-end Private Link / PSC, classic clusters reach the control plane from the workspace's NAT public IP. If that IP is not on an ALLOW list, classic compute fails (clusters do not start, UC calls return 403). Whenever an IP ACL is agreed at intake, ask for this IP and add it to `allowed_ips`:
- **Azure:** the NAT gateway public IP (or public IP prefix) attached to the workspace subnets.
- **AWS:** the Elastic IP of the NAT gateway in the workspace VPC.
- **GCP:** the Cloud NAT IP of the workspace VPC. Use manual allocation with reserved static IPs; auto-allocated IPs can change.
Use static IPs on every cloud so the entry stays valid. Serverless compute does not use this path.

### Temporary deployer entry: lifecycle

1. **Enable with the deployer entry in place.** Create the lists and enable `enableIpAccessLists` in one approved plan. Keep `keep_deployer_access = true`.
2. **Keep it through verification and handover.** `deployment-verification` runs from this IP, so it must still be allowed. Run verification before the entry is removed.
3. **Remove it in its own final apply, from a network inside `allowed_ips`, through Terraform only, with NO other workspace-level resources in the plan.** The API rejects deleting the entry that admits the caller (same `Your current IP ... will not be allowed` error), so this apply CANNOT run from the deployer IP. Run it from a VPN, bastion, or self-hosted runner in an allowed range, or from a short-lived runner behind the workspace NAT whose egress IP is allowed (for example an ephemeral job-cluster runner that executes `terraform apply`). **If no such runner exists in this session, do not work around it:** write the removal into the handover as a runbook step (runner, allowed CIDR, the commands below) and report it as **NOT DONE**. Never claim it was removed. Only when the customer approves the handover, set `keep_deployer_access = false` and run `terraform plan -out=tfplan`. Then check the plan before applying. It must contain exactly one change, the deletion of the deployer entry:
   ```bash
   terraform show -json tfplan | jq -r '[.resource_changes[] | select(.mode == "managed" and .change.actions != ["no-op"]) | .address] | join("\n")'
   # expected output, exactly one line:
   # databricks_ip_access_list.deployer_temp[0]
   ```
   If the output lists anything else (workspace settings, clusters, grants, catalogs, bindings, or any other create, update or delete), stop. Do not apply. Apply those changes in an earlier approved apply while the entry still exists, then re-plan and repeat the check. Apply the removal only when the check passes.
4. **Never remove the entry outside Terraform.** No notebook, job, CLI or API call, and no UI edit, is allowed to delete it. Those run inside the workspace and remove the access they depend on. This is the path that locked out earlier stress-test deployers. A runner that executes `terraform apply` (step 3) is fine: the change still goes through Terraform and the plan check.

### After the deployer entry is removed

Terraform needs access to the workspace for every later `plan`, `apply`, and `destroy`. Once `deployer_temp` is gone, the old IP is blocked, so the handover must say how the next run gets in. Pick one and write it down with the runner location and the allowed CIDR:
- **Preferred:** run from a network inside `allowed_ips` (VPN, bastion, or a self-hosted runner in an allowed range).
- **Otherwise:** from an allowed network, re-add the entry first (`keep_deployer_access = true`), run the change, then remove it again in its own approved apply.

`terraform destroy` follows the same rule. Confirm the network path before destroying; a destroy from a blocked IP fails partway through.

### Recovery if locked out

If the deployer is locked out, use the cloud console (Azure portal > Databricks workspace > Networking, or the AWS/GCP equivalent) to restore access, then fix the Terraform config and re-apply through the approval gate. This is a last resort. The temporary-entry lifecycle exists to prevent it.

### PrivateLink and IP access lists

- **AWS:** IP access lists do not restrict traffic that arrives over AWS PrivateLink. Users and runners on PrivateLink are not blocked by the lists. The lists still gate public-internet access, which is what the deployer entry covers.
- **Azure and GCP:** this kit does not verify how IP access lists interact with Azure Private Link or GCP Private Service Connect. Do not assume a private path bypasses the lists. Confirm against the Databricks docs for the customer's setup before relying on a private path to avoid lockout (see `private-networking/SKILL.md`).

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
