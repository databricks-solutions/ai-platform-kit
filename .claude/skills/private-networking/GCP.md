# Private Service Connect (PSC) on Databricks GCP

GCP's equivalent of AWS PrivateLink and Azure Private Endpoint. PSC for Databricks on GCP is **GA** (since November 2025) and self-service (any older skill text saying "GCP does not have private link yet" is stale). Both back-end (compute → control plane) and front-end (users → workspace UI/API) are supported. Combined = full PSC.

## When to use PSC

| Customer ask | Use |
|---|---|
| "Cluster traffic must not leave Google's backbone" | Back-end PSC |
| "Users / drivers must reach the workspace UI privately" | Front-end PSC |
| "No public endpoints anywhere — compliance mandate" | Full PSC (front + back) + `public_access_enabled = false` |
| "I just need no public IPs on my compute nodes" | BYOVPC + SCC (no_public_ip) — **PSC not required** |

Apply MODERATE pushback when customers ask for PSC without a real driver. PSC adds significant complexity (per-region service-attachment URIs to wire, private DNS zone management, day-2 operational restrictions). BYOVPC + SCC covers most "no public IPs" asks already.

## What PSC actually creates

```
        ┌────────────────────────┐                         ┌────────────────────────┐
        │  Customer VPC          │                         │  Databricks control    │
        │                        │   PSC private link      │  plane VPC (Databricks │
        │  google_compute_       │  ─────────────────────► │  service producer)     │
        │   forwarding_rule      │                         │                        │
        │  + google_compute_     │     accepted by         │  service attachment    │
        │   address (PSC EP)     │     account-level       │  URI (per region)      │
        └──────────┬─────────────┘     mws_vpc_endpoint    └────────────────────────┘
                   │
                   ▼
        ┌────────────────────────┐
        │  Cluster nodes (GCE)   │
        │  in customer subnet    │
        └────────────────────────┘
```

You create **two** Google compute resources per PSC endpoint:
- `google_compute_address` — a regional reserved IP inside your VPC
- `google_compute_forwarding_rule` with `target` set to the Databricks-published service attachment URI

You also register **one** account-level `databricks_mws_vpc_endpoint` per PSC endpoint. The registration name is what `databricks_mws_networks` will reference.

## Back-end PSC (compute → control plane)

Back-end PSC needs **two** endpoints:
- **REST API endpoint** — for Databricks workspace REST API calls from compute (port 443)
- **Relay endpoint** — for the Secure Cluster Connectivity tunnel (the SCC relay)

```hcl
# Reserved IPs in the workspace VPC
resource "google_compute_address" "rest" {
  name         = "${var.prefix}-psc-rest"
  region       = var.region
  subnetwork   = google_compute_subnetwork.workspace.id
  address_type = "INTERNAL"
  project      = var.project
}

resource "google_compute_address" "relay" {
  name         = "${var.prefix}-psc-relay"
  region       = var.region
  subnetwork   = google_compute_subnetwork.workspace.id
  address_type = "INTERNAL"
  project      = var.project
}

# PSC forwarding rules
resource "google_compute_forwarding_rule" "rest" {
  name                  = "${var.prefix}-psc-rest"
  region                = var.region
  network               = google_compute_network.workspace.id
  ip_address            = google_compute_address.rest.id
  target                = var.databricks_rest_psce_service_attachment  # per-region URI from Databricks
  load_balancing_scheme = ""
  project               = var.project
}

resource "google_compute_forwarding_rule" "relay" {
  name                  = "${var.prefix}-psc-relay"
  region                = var.region
  network               = google_compute_network.workspace.id
  ip_address            = google_compute_address.relay.id
  target                = var.databricks_relay_psce_service_attachment
  load_balancing_scheme = ""
  project               = var.project
}

# Register each PSC endpoint with Databricks account
resource "databricks_mws_vpc_endpoint" "rest" {
  provider          = databricks.mws
  account_id        = var.databricks_account_id
  vpc_endpoint_name = "${var.prefix}-rest"
  gcp_vpc_endpoint_info {
    project_id        = var.project
    psc_endpoint_name = google_compute_forwarding_rule.rest.name
    endpoint_region   = var.region
  }
}

resource "databricks_mws_vpc_endpoint" "relay" {
  provider          = databricks.mws
  account_id        = var.databricks_account_id
  vpc_endpoint_name = "${var.prefix}-relay"
  gcp_vpc_endpoint_info {
    project_id        = var.project
    psc_endpoint_name = google_compute_forwarding_rule.relay.name
    endpoint_region   = var.region
  }
}
```

Then wire the endpoints into `databricks_mws_networks`:

```hcl
resource "databricks_mws_networks" "psc" {
  provider     = databricks.mws
  account_id   = var.databricks_account_id
  network_name = "${var.prefix}-network"
  gcp_network_info {
    network_project_id    = var.project
    vpc_id                = google_compute_network.workspace.name
    subnet_id             = google_compute_subnetwork.workspace.name
    subnet_region         = var.region
    # No pod/service range names — deprecated GKE-era fields.
  }
  vpc_endpoints {
    dataplane_relay        = databricks_mws_vpc_endpoint.relay.vpc_endpoint_id
    rest_api               = databricks_mws_vpc_endpoint.rest.vpc_endpoint_id
  }
}
```

## Front-end PSC (users / drivers → workspace webapp)

Adds a third endpoint for inbound user traffic to the workspace URL. Same shape, target is the webapp service attachment URI.

```hcl
resource "google_compute_address" "webapp" { ... }
resource "google_compute_forwarding_rule" "webapp" {
  ...
  target = var.databricks_webapp_psce_service_attachment
}
resource "databricks_mws_vpc_endpoint" "webapp" {
  ...
  vpc_endpoint_name = "${var.prefix}-webapp"
}
```

Front-end PSC requires a `databricks_mws_private_access_settings` with `public_access_enabled = false` and the webapp endpoint in `allowed_vpc_endpoint_ids`:

```hcl
resource "databricks_mws_private_access_settings" "pas" {
  provider              = databricks.mws
  account_id            = var.databricks_account_id
  private_access_settings_name = "${var.prefix}-pas"
  region                = var.region
  public_access_enabled = false
  private_access_level  = "ENDPOINT"
  allowed_vpc_endpoint_ids = [databricks_mws_vpc_endpoint.webapp.vpc_endpoint_id]
}
```

**`private_access_level` controls how `allowed_vpc_endpoint_ids` is interpreted:**

| `private_access_level` | `allowed_vpc_endpoint_ids` behavior |
|---|---|
| `ENDPOINT` | List of explicit endpoints allowed. Use this with frontend PSC where you want a specific allowlist. |
| `ACCOUNT` | List **MUST BE EMPTY** (`[]`). Any endpoint in the Databricks account is implicitly trusted. Apply fails with a validation error if a list is set with ACCOUNT mode. |

Pick `ENDPOINT` for principle-of-least-privilege; pick `ACCOUNT` when multiple workspaces in the same account share a common set of endpoints and you want the auto-trust behavior.

## Service attachment URIs

The `target` value on each `google_compute_forwarding_rule` is a **per-region** service attachment URI published by Databricks. Format:
```
projects/<databricks-host-project>/regions/<region>/serviceAttachments/<attachment-name>
```

There is no public registry of these URIs — they are looked up via:
- The Databricks documentation per region (manual)
- The GCP console — "Network services → Private Service Connect → Connected endpoints" — visible after you create a customer endpoint that connects to one
- Databricks support (ES ticket) for the customer's specific region

**The historical `ngrok-psc-endpoint` slot for the REST API attachment is DEPRECATED.** Use `plproxy-psc-endpoint-all-ports` instead. Documentation lookup or ES ticket gets the current canonical name.

## Plan / tier requirement

PSC and customer-managed VPC features require the **ENTERPRISE** plan. PREMIUM workspaces cannot use PSC. Surface this in intake — customers on PREMIUM who ask for PSC need to upgrade first.

## Gotchas

### PSC-backend-only + Unity Catalog + classic compute is structurally broken

If you deploy back-end PSC (compute → control plane private) without front-end PSC (users → webapp private), and try to use **classic** clusters with Unity Catalog, the UC API calls from classic compute return `403 Unauthorized network access to workspace`. The same UC objects work fine from serverless. Marisol reproduced this in R3-2026-05-11 across cluster restarts and PAS-level changes.

Mitigation options:
- **Serverless-only workflows** if PSC-backend is required
- **Add front-end PSC** to make the workspace fully private — UC API then resolves through the PSC routes
- **Use BYOVPC + SCC (no PSC)** if classic + UC is required and "no public IPs on compute" is enough

Document this trade-off with the customer at intake. Don't promise classic + UC + PSC-backend-only without front-end PSC.

### `public_access_enabled = false` at create time blocks day-2 ops from outside the VPC

If you set the PAS `public_access_enabled = false` at workspace creation, every subsequent day-2 operation that doesn't originate inside the VPC (CLI from your laptop, CI/CD pipelines, Terraform applies from a non-VPC runner) gets blocked. Either:
- Run all day-2 ops from inside the VPC (bastion, IAP)
- Add the day-2 origin to `allowed_vpc_endpoint_ids` via a front-end PSC endpoint
- Keep `public_access_enabled = true` initially, flip to `false` after day-2 setup is stable

### PSC workspaces need a private DNS zone

Classic compute resolves the workspace URL by name. If the cluster nodes can't reach Databricks DNS via PSC, classic Path-1 verification (`CREATE TABLE` against a UC table) fails with `403 Unauthorized network access` even though network routes look correct. Fix: create a Cloud DNS private zone scoped to the workspace VPC that maps:
```
<workspace-id>.<region>.gcp.databricks.com → <PSC frontend endpoint IP>
dp-<workspace-id>.<region>.gcp.databricks.com → <PSC frontend endpoint IP>
tunnel.<region>.gcp.databricks.com → <PSC relay endpoint IP>
```

### PSC cannot be retrofitted to an existing workspace

PSC must be set at workspace **creation time** via `databricks_mws_workspaces.private_access_settings_id`. A Databricks-managed-VPC workspace cannot be migrated to PSC. A customer-managed-VPC workspace created without a PAS cannot have one attached after the fact (the PATCH workspace API has tighter constraints than the doc suggests). New workspace + data migration is the only path.

### 2-phase apply required for UC bootstrap behind full PSC + `public_access_enabled=false`

If you set the PAS `public_access_enabled = false` at workspace creation AND start UC bootstrap from outside the VPC (the typical CI/CD pattern from a non-VPC runner), `databricks_metastore_data_access` and related UC bootstrap calls fail with `Unauthorized network access to workspace`. The deployer host can't reach the workspace API to register the data-access credential.

Two-phase pattern:

1. **Phase 1** — create workspace with `public_access_enabled = true`. Apply all UC objects (metastore, data-access, storage credential, external locations, catalog, grants).
2. **Phase 2** — update the PAS to `public_access_enabled = false`. All workspace-internal traffic (clusters → UC, users via PSC frontend) keeps working; external CI/CD now requires PSC-frontend or bastion access.

In Terraform, gate phase 2 behind a variable so the same module supports both states:

```hcl
resource "databricks_mws_private_access_settings" "pas" {
  ...
  public_access_enabled = var.lockdown_phase
}
```

This trade-off is real: you cannot have "no public access at creation" AND "UC bootstrapped from outside the VPC" simultaneously. Either bootstrap from inside the VPC (bastion / IAP) or accept the 2-phase pattern.

## Classic compute egress (VPC firewall deny-by-default)

A `0.0.0.0/0` route to `default-internet-gateway` plus Cloud NAT is open egress, and GCP allows all egress by default. A serverless network policy does not change that. Use the Databricks deny-by-default pattern: allows at priority 1000 (custom allows 1000-1099), one EGRESS deny-all at 1100. Never give the deny a priority number of 1099 or lower: lower numbers are evaluated first, so it would block the allows.

Allows, all EGRESS from the workspace subnet:
- **Intra-subnet** -- all protocols to the workspace subnet CIDR (plus the matching INGRESS rule, usually already in place from provisioning).
- **Google APIs** -- `199.36.153.4/30` (restricted.googleapis.com, all protocols) and `34.126.0.0/18` (tcp:443), with static routes for both via `default-internet-gateway`, and a Cloud DNS private zone for `googleapis.com` (`restricted.googleapis.com` A records `199.36.153.4`-`.7`, `*.googleapis.com` CNAME to it). Use `199.36.153.8/30` (private.googleapis.com) instead only if the customer needs APIs outside VPC Service Controls.
- **Databricks control plane** -- tcp:443 and tcp:8443-8451. With back-end PSC, target the PSC endpoint subnet. Without PSC, target the regional web app and SCC relay IPs from the IP/domain-by-region page.
- **Legacy Hive metastore** -- tcp:3306 to the regional metastore IP, only if HMS is used.
- **Health-check ranges** (`35.191.0.0/16`, `130.211.0.0/22`) are INGRESS rules, needed only if a Google load balancer fronts something in this VPC. They are not part of the egress allowlist.

```hcl
locals {
  dbx_ports = ["443", "8443-8451"]
}

resource "google_compute_firewall" "egress_google_apis" {
  name               = "${var.prefix}-egress-google-apis"
  network            = google_compute_network.workspace.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = ["199.36.153.4/30"]
  allow { protocol = "all" }
}

resource "google_compute_firewall" "egress_google_apis_443" {
  name               = "${var.prefix}-egress-google-apis-443"
  network            = google_compute_network.workspace.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = ["34.126.0.0/18"]
  allow {
    protocol = "tcp"
    ports    = ["443"]
  }
}

resource "google_compute_firewall" "egress_databricks" {
  name               = "${var.prefix}-egress-databricks"
  network            = google_compute_network.workspace.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = var.databricks_cp_ranges   # PSC endpoint subnet, or regional web app + SCC relay IPs
  allow {
    protocol = "tcp"
    ports    = local.dbx_ports
  }
}

resource "google_compute_firewall" "egress_intra_subnet" {
  name               = "${var.prefix}-egress-intra-subnet"
  network            = google_compute_network.workspace.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = [google_compute_subnetwork.workspace.ip_cidr_range]
  allow { protocol = "all" }
}

resource "google_compute_firewall" "deny_egress" {
  name               = "${var.prefix}-deny-egress"
  network            = google_compute_network.workspace.id
  direction          = "EGRESS"
  priority           = 1100
  destination_ranges = ["0.0.0.0/0"]
  deny { protocol = "all" }
}

resource "google_compute_route" "restricted_apis" {
  name             = "${var.prefix}-restricted-apis"
  network          = google_compute_network.workspace.id
  dest_range       = "199.36.153.4/30"
  next_hop_gateway = "default-internet-gateway"
  priority         = 1000
}

resource "google_compute_route" "google_apis_443" {
  name             = "${var.prefix}-google-apis-443"
  network          = google_compute_network.workspace.id
  dest_range       = "34.126.0.0/18"
  next_hop_gateway = "default-internet-gateway"
  priority         = 1000
}
```

- **Alternative when PSC + Private Google Access cover everything:** remove the `0.0.0.0/0` default route and the Cloud NAT instead (keep the two API routes above). Same approval gate. This also blocks PyPI, Maven, and other public repos, so confirm the customer mirrors them first.
- Keep Cloud NAT only if the customer needs named internet allows. Then add them as explicit EGRESS allows at 1000-1099 (firewall rules are IP-based; FQDN objects need Cloud NGFW).
- Apply allows first, deny last. Verify on both planes (SKILL.md, "Classic compute egress").

Docs: https://docs.databricks.com/gcp/en/security/network/classic/firewall, https://docs.databricks.com/gcp/en/resources/ip-domain-region

## Network logging default

Enable VPC flow logs on the workspace subnet (stress tests found `log_config` off on most trials). Add the block to the existing `google_compute_subnetwork`:

```hcl
resource "google_compute_subnetwork" "workspace" {
  # ... existing name, network, region, ip_cidr_range, private_ip_google_access ...

  log_config {
    aggregation_interval = "INTERVAL_5_SEC"
    flow_sampling        = 0.5
    metadata             = "INCLUDE_ALL_METADATA"
  }
}
```

Sampling and interval drive Cloud Logging cost. Agree them with the customer; `flow_sampling = 1.0` for audit-heavy environments.

## Serverless egress control on GCP (network policy)

Verified: the `databricks_account_network_policy` resource and its `restriction_mode` / `policy_enforcement` fields are in the provider reference (see SKILL.md). Account-level provider alias: `databricks.mws` in this kit's convention.

**Storage destinations for GCS take only two fields.** Verified in stress testing: `bucket_name` and `storage_destination_type`. Setting `region` fails with `Invalid fields for GOOGLE_CLOUD_STORAGE: region. Only bucket_name, storage_destination_type are allowed.` The provider schema lists `region` as a generic optional field, so do not copy AWS-style blocks into GCP code.

```hcl
resource "databricks_account_network_policy" "gcp_egress" {
  provider          = databricks.mws
  network_policy_id = "${var.prefix}-egress"

  egress = {
    network_access = {
      restriction_mode = "RESTRICTED_ACCESS"

      allowed_internet_destinations = [
        {
          destination               = "pypi.org"
          internet_destination_type = "DNS_NAME"
        }
      ]

      allowed_storage_destinations = [
        {
          storage_destination_type = "GOOGLE_CLOUD_STORAGE"
          bucket_name              = var.allowed_gcs_bucket
        }
      ]

      # Start in DRY_RUN. Switch to ENFORCED only after the customer approves the DRY_RUN_DENIAL review.
      policy_enforcement = {
        enforcement_mode = "DRY_RUN"
      }
    }
  }
}
```

Notes:
- The block has no `account_id` argument. The provider reference lists only `network_policy_id`, `egress`, `ingress`, and `ingress_dry_run`, and exports `account_id`. The account-level provider supplies the account.
- The `pypi.org` destination is only an example. Replace it with the customer's real destinations.
- Bind the policy with `databricks_workspace_network_option` (`workspace_id`, `network_policy_id`). That resource is update-only and account-level.

## NCC on GCP (private endpoint rules via PSC)

**Status: not verified in this pass.**

- Databricks docs for GCP describe NCCs as account-level regional constructs. Adding a private endpoint rule creates a Private Service Connect endpoint that connects to a customer-managed service attachment.
- The provider reference for `databricks_mws_network_connectivity_config` and `databricks_mws_ncc_private_endpoint_rule` documents only AWS and Azure fields. **Do not write GCP HCL from memory.** Confirm the arguments against the provider version pinned for the deployment first. Otherwise, create the NCC and rules in the account console and record the result.
- Where an NCC exists, the same binding applies: `databricks_mws_ncc_binding` (`network_connectivity_config_id`, `workspace_id`).
- Per-region limit: a shared account hit `Too many Network Connectivity Configs ... in region` (seen in stress testing). Count existing NCCs in the target region before creating one. Reuse where possible, and delete only the NCCs this workflow created.

## Cross-references

- [`SKILL.md`](SKILL.md) — when to use private networking at all, NCC for serverless egress
- [`../platform-provisioning/gcp-1-auth.md`](../platform-provisioning/gcp-1-auth.md) — the auth chain must work first
- [`../platform-provisioning/gcp-2-deploy.md`](../platform-provisioning/gcp-2-deploy.md) — BYOVPC subnet, sizing, and firewall rule
- [`../platform-provisioning/gcp-3-gotchas.md`](../platform-provisioning/gcp-3-gotchas.md) — `databricks_mws_vpc_endpoint` provider bug + CLI-import workaround
- Reference (Databricks Platform SME):
  - https://medium.com/databricks-platform-sme/demystifying-frontend-private-service-connect-psc-architecture-for-databricks-on-google-cloud-5de6fe894313
  - https://medium.com/databricks-platform-sme/demystifying-backend-private-service-connect-psc-architecture-for-databricks-on-google-cloud-14f81a237dd9
- Reference (Databricks docs):
  - https://docs.databricks.com/gcp/en/security/network/classic/private-service-connect
  - https://docs.databricks.com/gcp/en/security/network/front-end/front-end-private-connect
