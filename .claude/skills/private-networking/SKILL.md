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

This is a different control from NCC. A **network policy** decides where serverless compute is allowed to send traffic on the internet and to cloud storage. **NCC** (below) decides how serverless reaches private targets. Use a network policy when the customer asks to restrict outbound traffic from serverless, allow only specific buckets, or block internet destinations.

Terraform objects (all account-level, so use the account provider alias):

| Resource | Purpose | Notes |
|---|---|---|
| `databricks_account_network_policy` | Defines the policy: `network_policy_id`, `egress.network_access` (`restriction_mode`, allowed internet and storage destinations, `policy_enforcement`) | GA per provider docs. Verified against the provider reference. |
| `databricks_workspace_network_option` | Binds a policy to a workspace: `workspace_id`, `network_policy_id` | Update-only. It cannot be created or deleted, and a workspace with no explicit assignment uses `default-policy`. |

Rules:

- **`restriction_mode` is required** inside `network_access`. `FULL_ACCESS` is unrestricted. `RESTRICTED_ACCESS` allows only the listed destinations. Blocked internet destinations are enforced in both modes and take precedence over allows.
- **Internet destinations** use `internet_destination_type = "DNS_NAME"` plus `destination` (an FQDN). Blocked destinations accept DNS_NAME only.
- **Storage destinations are per-cloud and the fields differ.** Use the field set in the cloud file (AZURE.md, AWS.md, GCP.md). Never copy fields across clouds. The GCS shape is `bucket_name` plus `storage_destination_type` only. Sending `region` for GCS fails with `Invalid fields for GOOGLE_CLOUD_STORAGE: region. Only bucket_name, storage_destination_type are allowed.` (seen in stress testing).
- **Always set `policy_enforcement` explicitly.** The provider docs say that when it is omitted the enforcement mode defaults to ENFORCED. Start with `enforcement_mode = "DRY_RUN"`, which logs would-be denials to `system.access.outbound_network` (`DRY_RUN_DENIAL`) without blocking traffic. Review those denials with the customer. Change to `"ENFORCED"` only after the customer approves. Changing enforcement or internet access mode may require restarting compute or redeploying workloads. `dry_run_mode_product_filter` can scope dry run to specific products (empty means all products).
- **Propagation.** Workspace binding changes can take up to 24 hours to propagate.
- **Account limits.** A shared account has hit "maximum of 200 network policies" (seen in stress testing; the limit is not in the provider docs, so re-check it on the account). Reuse one policy per egress profile rather than one per workspace. Give every policy a unique, prefixed `network_policy_id` and record which workspaces bind to it.
- **Cleanup.** Rebind affected workspaces to `default-policy` (or the intended replacement) before destroying a policy. The rebind-before-destroy order is a precaution. Its exact requirement is not verified here.

Approval gate: creating a policy, binding a workspace, and changing enforcement from DRY_RUN to ENFORCED are all remote mutations. List each one in the change set. An ENFORCED policy can break serverless jobs that reach destinations you did not list, so get explicit approval for that step on its own.

## Classic compute egress (the network policy does not cover it)

A serverless network policy restricts **serverless only**. Classic clusters in the customer VNet/VPC egress through the customer's own routes, NAT, and firewall. A `RESTRICTED_ACCESS` policy next to a NAT gateway or a `0.0.0.0/0` route to the internet leaves classic egress open (seen in stress testing on Azure and GCP: `egress_restricted` failed).

When the customer agrees to restrict egress:

- **Restrict both.** Serverless with a network policy (above), classic with the per-cloud pattern: AZURE.md, GCP.md, AWS.md ("Classic compute egress").
- **Or say so plainly.** If you only restrict serverless, tell the customer "serverless egress is restricted, classic egress is not." Record the requirement as **not met** unless the customer explicitly accepts that scope.
- **Route, firewall, and NAT changes are remote mutations.** List them in the approval-gate change set. A wrong deny can stop clusters from starting, so apply the allows before the deny.
- **Verify on both planes.** From a classic cluster AND from serverless (notebook or SQL warehouse), call a host that is not allowlisted, for example `curl -sS -m 10 https://example.com` (classic, `%sh`) or the equivalent Python request on serverless. It must fail on both. Then start a fresh classic cluster and run `SELECT 1` to confirm the allowlist still covers Databricks traffic.

## Network logging default

Turn on flow logs on the workspace network by default. Flow logs are cheap, they show what got blocked, and stress tests found them missing on most GCP and AWS deployments.

- **Azure** -- VNet flow logs to a storage account (Network Watcher). Customer choice of retention.
- **GCP** -- `log_config` on the workspace subnet. See GCP.md ("Network logging default").
- **AWS** -- `aws_flow_log` on the workspace VPC to S3 or CloudWatch. See AWS.md ("Network logging default").

## NCC private endpoint rules (Terraform resources)

- `databricks_mws_network_connectivity_config` -- account-level. `name` must match `^[0-9a-zA-Z-_]{3,30}$`. `region` is immutable, and only workspaces in the same region can reference the NCC. Changing either field forces a new resource.
- `databricks_mws_ncc_private_endpoint_rule` -- one per target. Requires `network_connectivity_config_id`; the target arguments depend on the cloud (see the per-cloud files). Changing the target forces a new resource.
- `databricks_mws_ncc_binding` -- attaches an NCC to a workspace with `network_connectivity_config_id` and `workspace_id`.

**Rule lifecycle.** A rule's `connection_state` moves through:

| State | Meaning | Action |
|---|---|---|
| `CREATING` | Creation in progress | Wait |
| `PENDING` | Created and awaiting approval on the target side | Approve on the target (see per-cloud file) |
| `ESTABLISHED` | Approved; rule is live | Nothing |
| `CREATE_FAILED` | Creation failed | Read `error_message`, fix, recreate |
| `REJECTED` | Target owner rejected the connection | Investigate; recreate after the fix |
| `DISCONNECTED` | Removed by the target owner | Delete the rule |
| `EXPIRED` | Not approved within 14 days | Recreate |

Rules take effect only in `ESTABLISHED`. Approving a connection on the target side is a customer-side remote action, so list it in the approval plan.

**Per-cloud status:**

- **Azure** -- `resource_id` + `group_id` (for example `blob`, `dfs`) for a storage account, or `resource_id` + `domain_names` for a Private Link Service. See AZURE.md.
- **AWS** -- `endpoint_service` + `resource_names` (S3 bucket names) for S3, or `endpoint_service` + `domain_names` for a VPC endpoint service. See AWS.md.
- **GCP** -- Databricks docs describe NCC private endpoint rules as Private Service Connect endpoints on GCP. The provider reference for `databricks_mws_ncc_private_endpoint_rule` lists only AWS and Azure arguments, so **GCP HCL is not verified here**. See GCP.md.

**Limits.** NCC counts are per region. A shared account hit `Too many Network Connectivity Configs ... in region` (seen in stress testing). Count existing NCCs in the target region before creating new ones, and reuse one NCC per region where the workspaces can share it. Delete only NCCs this workflow created (see the approval gate). The per-region limits in the Azure and AWS files come from earlier notes and were not re-verified in this pass.

## Cross-links

- For workspace creation and infrastructure provisioning, see **platform-provisioning**.
- For Unity Catalog setup after workspace is provisioned, see **unity-catalog-setup**.
- For audit log delivery and `system.access` tables, see **workspace-config** (Audit logs section).
