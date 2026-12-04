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

A `0.0.0.0/0` route to `default-internet-gateway` plus Cloud NAT is open egress, and GCP allows all egress by default. Use the Databricks deny-by-default pattern: EGRESS allows at priority 1000-1099, one EGRESS deny-all at 1100. Never give the deny a number of 1099 or lower: lower numbers are evaluated first, so it would block the allows.

| Allow (EGRESS from the workspace subnet, priority 1000) | Destination | Protocol / ports |
|---|---|---|
| Intra-subnet (plus the matching INGRESS rule from provisioning) | workspace subnet CIDR | all |
| Google APIs, restricted VIP | `199.36.153.4/30` (use `199.36.153.8/30` private VIP only if APIs outside VPC SC are needed) | all |
| Google APIs | `34.126.0.0/18` | tcp:443 |
| Databricks control plane | PSC endpoint subnet (back-end PSC), or regional web app + SCC relay IPs from the IP/domain-by-region page | tcp:443, 8443-8451 |
| Legacy Hive metastore (only if HMS is used) | regional metastore IP | tcp:3306 |

The two Google API ranges also need static routes via `default-internet-gateway` and a Cloud DNS private zone for `googleapis.com` (`restricted.googleapis.com` A records `199.36.153.4`-`.7`, `*.googleapis.com` CNAME to it). Health-check ranges (`35.191.0.0/16`, `130.211.0.0/22`) are INGRESS, only needed behind a Google load balancer.

One allow as the template (repeat per table row), plus the deny:

```hcl
resource "google_compute_firewall" "egress_databricks" {
  name               = "${var.prefix}-egress-databricks"
  network            = google_compute_network.workspace.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = var.databricks_cp_ranges   # PSC endpoint subnet, or regional web app + SCC relay IPs
  allow {
    protocol = "tcp"
    ports    = ["443", "8443-8451"]
  }
}

resource "google_compute_firewall" "deny_egress" {
  name               = "${var.prefix}-deny-egress"
  network            = google_compute_network.workspace.id
  direction          = "EGRESS"
  priority           = 1100
  destination_ranges = ["0.0.0.0/0"]
  deny { protocol = "all" }
}
```

- **Alternative when PSC + Private Google Access cover everything:** remove the `0.0.0.0/0` route and Cloud NAT (keep the two API routes). This also blocks PyPI and Maven, so confirm the customer mirrors them. Otherwise keep Cloud NAT only for named internet allows at 1000-1099 (IP-based; FQDN objects need Cloud NGFW).
- Apply allows first, deny last. Verify on both planes (SKILL.md, "Classic compute egress").

Docs: https://docs.databricks.com/gcp/en/security/network/classic/firewall, https://docs.databricks.com/gcp/en/resources/ip-domain-region

## Network logging default

Enable VPC flow logs on the workspace subnet. Add the block to the existing `google_compute_subnetwork`:

```hcl
resource "google_compute_subnetwork" "workspace" {
  # ... existing name, network, region, ip_cidr_range, private_ip_google_access ...
  log_config {
    aggregation_interval = "INTERVAL_5_SEC"
    flow_sampling        = 0.5          # 1.0 for audit-heavy environments
    metadata             = "INCLUDE_ALL_METADATA"
  }
}
```

Sampling and interval drive Cloud Logging cost; agree them with the customer.

## Serverless egress control on GCP (network policy)

Use the policy in SKILL.md ("Serverless egress control"). A GCS storage destination takes only two fields; setting `region` fails with `Invalid fields for GOOGLE_CLOUD_STORAGE: region`, so do not copy AWS-style objects:

```hcl
{ storage_destination_type = "GOOGLE_CLOUD_STORAGE", bucket_name = var.allowed_gcs_bucket }
```

## NCC on GCP (private endpoint rules via PSC)

- On GCP an NCC private endpoint rule creates a Private Service Connect endpoint to a customer-managed service attachment.
- The provider reference for `databricks_mws_ncc_private_endpoint_rule` documents only AWS and Azure arguments. **Do not write GCP HCL from memory.** Confirm the arguments against your pinned provider version, or create the NCC and rules in the account console and record the result.
- Binding is the same: `databricks_mws_ncc_binding` (`network_connectivity_config_id`, `workspace_id`).
- NCCs are capped per region (`Too many Network Connectivity Configs ... in region`). Count existing NCCs in the target region first, reuse where possible, and delete only NCCs this workflow created.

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
