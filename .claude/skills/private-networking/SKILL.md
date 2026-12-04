---
name: databricks-private-networking
description: "Set up private networking for Databricks. Use when the user asks about private link, hub-spoke architecture, NCC (Network Connectivity Configuration), serverless connectivity to private resources, VPC endpoints, or private endpoints."
---

# Databricks Private Networking

## How to interact with the customer

Apply MODERATE pushback -- private networking adds significant complexity and ongoing maintenance burden.

- **"I need private link" without scope** -- you must ask: "Backend-only (cluster traffic private, UI/API still public) or full private link (everything private, requires VPN/ExpressRoute/DirectConnect to access UI and API)?"
- **Full private link without VPN/private connectivity** -- warn once: "With full private link, the workspace UI and API are only accessible from inside the private network. You will need VPN, ExpressRoute, or DirectConnect to reach the workspace. Are you sure?"
- **Clear spec with backend-only or full PL and VPN confirmed** -- no further design pushback. But applying it is a remote mutation: run it through the approval gate below.

## Approval gate for remote mutations

Before you create, modify, or delete any remote network resource (Private Link / Private Endpoint / PSC endpoint, NCC, VPC/VNet, subnet, DNS, route -- any `terraform apply` or `databricks ... create|delete|update`), present ONE plan and get explicit approval:

1. **Target** -- the account/workspace, the `--profile` (or host), and the cloud.
2. **Change set** -- every network resource to be created / modified / deleted, batched for the whole task. One approval for the set (like reviewing a `terraform plan`), not one prompt per resource.
3. **Wait for explicit approval**, then execute **only** the approved scope; if it changes, re-present and re-approve.
4. **Retry / recovery** uses the same gate. **Cleanup** is limited to resources this workflow created in this session and is reported to the user -- never delete pre-existing networking without asking (it can cut off workspace access).

This governs *what gets changed*, not design choices. It is the default for interactive use; auto-approve / headless mode is the customer's choice and responsibility (see SECURITY.md).

## When do you need this?

Not every deployment needs private link. Match the solution to the actual requirement.

- **Default (VNet/VPC injection + SCC)** is sufficient for most workloads. Cluster nodes have no public IPs, traffic to the control plane goes through a secure tunnel. This is already production-grade for most compliance frameworks.
- **Private link** is needed when: compliance explicitly requires no public endpoints, the organization operates a zero-trust network, or security policy prohibits any traffic traversing the public internet.
- **NCC (Network Connectivity Configuration)** is needed when: serverless compute must connect to private or on-premises resources. Classic clusters running in a VNet/VPC can reach VNet-peered or VPC-peered resources directly -- they do not need NCC.

  **Examples NCC covers** (the VM-fronting-an-ILB pattern in AZURE.md is just the simplest case — substitute the target):
  - Serverless SQL warehouse → on-prem PostgreSQL / MySQL / SQL Server reachable via ExpressRoute or VPN
  - Serverless notebook → private REST APIs behind a VNet/VPC
  - Serverless → any cloud resource with Private Link Service in front of it (self-managed DBs, custom services, partner SaaS PLS)
  - Lakehouse Federation connections to self-managed databases (not Azure-managed PaaS — those have their own private endpoint flow)

  In every case the architecture is identical: **Serverless → NCC private endpoint → customer Private Link Service → customer Internal Load Balancer → target resource**. The target swaps out; the connectivity stack does not.

## Network baselines per cloud

The minimum recommended baseline for any production deployment is VNet/VPC injection with Secure Cluster Connectivity (no_public_ip enabled). This gives you private compute nodes without the operational complexity of private link.

Once you know the customer's cloud, read the cloud-specific file for architecture patterns, step-by-step deployment guides, and gotchas:

- **Azure** -- read AZURE.md for private link patterns (single workspace, hub-spoke), NCC setup, and Azure-specific DNS and networking gotchas.
- **AWS** -- read AWS.md for VPC endpoint patterns (backend-only, full frontend+backend), NCC setup, and AWS-specific IAM and routing gotchas.
- **GCP** -- read GCP.md for Private Service Connect (PSC) backend-only and full front+back patterns, service attachment lookup, DNS, and GCP-specific gotchas (UC API + PSC-backend-only limitation, the deprecated `ngrok-psc-endpoint` slot, public_access_enabled day-2 trap).

## Serverless egress control (account network policies)

A **network policy** decides where serverless compute may send traffic (internet and cloud storage). **NCC** (below) decides how serverless reaches private targets. Use a network policy when the customer asks to restrict serverless outbound traffic, allow only specific buckets, or block internet destinations. Verify argument names against your pinned provider version.

| Resource (account-level provider) | Purpose | Notes |
|---|---|---|
| `databricks_account_network_policy` | `network_policy_id`, `egress.network_access` (`restriction_mode`, allowed internet and storage destinations, `policy_enforcement`) | Nested objects use attribute syntax (`egress = { ... }`), not blocks. |
| `databricks_workspace_network_option` | Binds a policy to a workspace: `workspace_id`, `network_policy_id` | Update-only. A workspace with no explicit binding uses `default-policy`. |

Rules:

- **`restriction_mode` is required** inside `network_access`: `FULL_ACCESS` or `RESTRICTED_ACCESS` (only listed destinations). Blocked internet destinations (DNS_NAME only) are enforced in both modes and win over allows.
- **Internet destinations** use `internet_destination_type = "DNS_NAME"` plus `destination` (an FQDN).
- **Storage destinations differ per cloud.** Use the field set in the cloud file; never copy across clouds.
- **Always set `policy_enforcement` explicitly.** Omitted means ENFORCED. Start with `enforcement_mode = "DRY_RUN"`, which logs would-be denials to `system.access.outbound_network` (`DRY_RUN_DENIAL`) without blocking. Review them with the customer and switch to `"ENFORCED"` only after approval. Changing enforcement may require restarting compute.
- **Propagation.** Workspace binding changes can take up to 24 hours.
- **Reuse.** Accounts cap the number of policies, so use one policy per egress profile, not per workspace. Give each a unique, prefixed `network_policy_id` and record which workspaces bind to it.
- **Cleanup.** Rebind affected workspaces to `default-policy` (or the replacement) before destroying a policy.

```hcl
resource "databricks_account_network_policy" "egress" {
  provider          = databricks.mws
  network_policy_id = "${var.prefix}-egress"
  egress = {
    network_access = {
      restriction_mode = "RESTRICTED_ACCESS"
      allowed_internet_destinations = [
        { destination = "pypi.org", internet_destination_type = "DNS_NAME" }   # example; use the customer's list
      ]
      allowed_storage_destinations = [
        # one object per bucket/account, fields per cloud file
      ]
      policy_enforcement = { enforcement_mode = "DRY_RUN" }   # ENFORCED only after approval
    }
  }
}

resource "databricks_workspace_network_option" "this" {   # update-only: first apply moves the workspace onto the policy
  provider          = databricks.mws
  workspace_id      = var.workspace_id
  network_policy_id = databricks_account_network_policy.egress.network_policy_id
}
```

Approval gate: creating a policy, binding a workspace, and moving DRY_RUN to ENFORCED are remote mutations. An ENFORCED policy can break serverless jobs that reach unlisted destinations, so get approval for that step on its own.

## Classic compute egress (the network policy does not cover it)

A network policy restricts **serverless only**. Classic clusters egress through the customer's own routes, NAT, and firewall, so a `RESTRICTED_ACCESS` policy next to a NAT gateway or a `0.0.0.0/0` internet route leaves classic egress open.

When the customer agrees to restrict egress:

- **Restrict both planes.** Serverless with a network policy, classic with the per-cloud pattern in AZURE.md, AWS.md, GCP.md ("Classic compute egress"). If only serverless is restricted, say so plainly and record the requirement as **not met** unless the customer explicitly accepts classic egress staying open.
- **Route, firewall, and NAT changes are remote mutations.** List them in the change set. Apply the allows before the deny, or new clusters fail to start.
- **Verify on both planes.** From a classic cluster (`%sh curl -sS -m 10 https://example.com`) and from serverless (the equivalent Python request), a non-allowlisted host must fail. Then start a fresh classic cluster and run `SELECT 1` to confirm Databricks traffic still flows.

## Network logging default

Turn on flow logs on the workspace network by default. They are cheap and show what got blocked.

- **Azure** -- VNet flow logs to a storage account (Network Watcher), retention per customer.
- **GCP** -- `log_config` on the workspace subnet (GCP.md, "Network logging default").
- **AWS** -- `aws_flow_log` on the workspace VPC (AWS.md, "Network logging default").

## NCC private endpoint rules (Terraform resources)

```hcl
resource "databricks_mws_network_connectivity_config" "ncc" {
  provider = databricks.mws
  name     = "ncc-${var.prefix}"   # ^[0-9a-zA-Z-_]{3,30}$
  region   = var.region            # immutable; must match the workspaces
}

resource "databricks_mws_ncc_binding" "ncc" {
  provider                       = databricks.mws
  network_connectivity_config_id = databricks_mws_network_connectivity_config.ncc.network_connectivity_config_id
  workspace_id                   = var.workspace_id
}
```

Add one `databricks_mws_ncc_private_endpoint_rule` per target; its target arguments are per cloud (see the cloud files) and changing them forces a new resource.

**Rule lifecycle (`connection_state`).** `CREATING` → `PENDING` (approve on the target side; a customer-side action, so list it in the plan) → `ESTABLISHED` (the only state where the rule works). `CREATE_FAILED` or `REJECTED`: read `error_message`, fix, recreate. `DISCONNECTED` (removed by the target owner): delete the rule. `EXPIRED` (not approved within 14 days): recreate.

**Per cloud:** Azure uses `resource_id` + `group_id` (storage) or `resource_id` + `domain_names` (Private Link Service). AWS uses `endpoint_service` + `resource_names` (S3) or `endpoint_service` + `domain_names` (VPC endpoint service). GCP: see GCP.md.

**Limits.** NCCs and private endpoints are capped per account per region (numbers in the cloud files). Count existing NCCs in the target region before creating one, reuse one NCC per region where workspaces can share it, and delete only NCCs this workflow created.

## Cross-links

- For workspace creation and infrastructure provisioning, see **platform-provisioning**.
- For Unity Catalog setup after workspace is provisioned, see **unity-catalog-setup**.
- For audit log delivery and `system.access` tables, see **workspace-config** (Audit logs section).
