# Unity Catalog on Azure

Azure-specific patterns, resources, and gotchas for Unity Catalog setup.

## Access Connector Setup

Azure UC uses an **Access Connector with System-Assigned Managed Identity** to access ADLS Gen2 storage. This replaces the IAM role pattern used on AWS.

```hcl
resource "azurerm_databricks_access_connector" "unity_catalog" {
  name                = "${var.prefix}-uc-access-connector"
  resource_group_name = var.resource_group_name
  location            = var.location
  identity {
    type = "SystemAssigned"
  }
}
```

The access connector's managed identity principal ID is used for all role assignments.

## ADLS Gen2 Storage

Each metastore and each per-env catalog needs its own storage account + container.

- Storage accounts must have `is_hns_enabled = true` (hierarchical namespace = ADLS Gen2).
- Replication: `GRS` for production, `LRS` acceptable for dev.
- Container access type: always `private`.

**Metastore storage root format:**
```
abfss://<container>@<storage_account>.dfs.core.windows.net/
```

**Per-env catalog storage:**
```
abfss://dev@st<prefix>catalogdev.dfs.core.windows.net/
abfss://stg@st<prefix>catalogstg.dfs.core.windows.net/
abfss://prod@st<prefix>catalogprod.dfs.core.windows.net/
```

### Storage network hardening and CMK

Read this whenever the customer asked for no public network access, private storage, or CMK. These settings are REQUIRED before handover (rule in `SKILL.md`, Opinionated Defaults): build them into the approved deployment, list each in the change set, and defer only by explicit customer decision recorded in the handover. Staged ordering is in step 6. **Scope: the UC storage account AND the workspace's DBFS root account (`dbstorage...`, step 5).**

**1. Disable public access and shared keys on the account**

```hcl
resource "azurerm_storage_account" "catalog_dev" {
  name                     = "st${var.prefix}catalogdev"   # 3-24 chars, lowercase alphanumeric only
  resource_group_name      = var.resource_group_name
  location                 = var.location
  account_tier             = "Standard"
  account_replication_type = "LRS"                          # GRS for prod, per above
  account_kind            = "StorageV2"
  is_hns_enabled           = true
  public_network_access_enabled   = false    # no public endpoint at all (preferred)
  allow_nested_items_to_be_public = false    # no anonymous container/blob access
  shared_access_key_enabled       = false    # Entra ID only; UC uses the access connector MI
  default_to_oauth_authentication = true
  min_tls_version                 = "TLS1_2"
  identity {
    type = "SystemAssigned"                  # needed for the CMK grant in step 4
  }
}
```

- `public_network_access_enabled = false` is the default target. When partial access is needed (for example, an operator IP or a trusted subnet), keep it `true` and restrict with network rules instead:
  ```hcl
  resource "azurerm_storage_account_network_rules" "catalog_dev" {
    storage_account_id = azurerm_storage_account.catalog_dev.id
    default_action     = "Deny"
    bypass             = ["AzureServices"]
    ip_rules           = []
    virtual_network_subnet_ids = []
    private_link_access {
      endpoint_resource_id = azurerm_databricks_access_connector.unity_catalog.id
    }
  }
  ```
  - `private_link_access` with the access connector ID is the trusted resource-instance path for UC (not a subnet rule).
  - Use exactly ONE of inline `network_rules {}` or the separate `azurerm_storage_account_network_rules` resource (mixing causes spurious diffs). Deleting the separate resource resets the account to creation defaults, which can reopen public access.
- `shared_access_key_enabled = false` removes account keys and SAS-by-key; set it only if nothing depends on keys. Terraform container creation then needs `storage_use_azuread = true` as a top-level argument of `provider "azurerm"` (not inside `features {}`).

**2. Private endpoints for BOTH `dfs` and `blob`**

ABFS traffic uses `dfs`, but some storage operations hit `blob`, so a `dfs`-only setup leaves those resolving to the public endpoint. Create both. Confirm with a test read from a workspace host after applying.

```hcl
locals {
  storage_pe_subresources = toset(["dfs", "blob"])
}

resource "azurerm_private_dns_zone" "storage" {
  for_each            = local.storage_pe_subresources
  name                = "privatelink.${each.key}.core.windows.net"
  resource_group_name = var.dns_resource_group_name
}

resource "azurerm_private_dns_zone_virtual_network_link" "storage" {
  for_each              = local.storage_pe_subresources
  name                  = "${var.prefix}-${each.key}-link"
  resource_group_name   = var.dns_resource_group_name
  private_dns_zone_name = azurerm_private_dns_zone.storage[each.key].name
  virtual_network_id    = var.workspace_vnet_id
}

resource "azurerm_private_endpoint" "catalog_dev" {
  for_each            = local.storage_pe_subresources
  name                = "${var.prefix}-catalog-dev-${each.key}-pe"
  resource_group_name = var.resource_group_name
  location            = var.location
  subnet_id           = var.private_endpoint_subnet_id
  private_service_connection {
    name                           = "${var.prefix}-catalog-dev-${each.key}"
    private_connection_resource_id = azurerm_storage_account.catalog_dev.id
    subresource_names              = [each.key]
    is_manual_connection           = false
  }
  private_dns_zone_group {
    name                 = "storage-${each.key}"
    private_dns_zone_ids = [azurerm_private_dns_zone.storage[each.key].id]
  }
}
```

- Hub-spoke: reuse the shared `privatelink.dfs` / `privatelink.blob` zones (a second zone with the same name in one DNS scope breaks resolution) and link each spoke VNet.
- PE subnet: `private_endpoint_network_policies = "Disabled"`, and do not list it in the storage `virtual_network_subnet_ids` (see `platform-provisioning/azure-3-gotchas.md`).

**3. How Databricks still reaches the storage**

| Consumer | Path | What to configure |
|----------|------|-------------------|
| UC (metastore root, external locations) | Access connector managed identity | Storage roles from the table above, plus `private_link_access` for the connector (step 1). Storage credential and external location unchanged. |
| Classic compute (clusters, SQL on classic) | Workspace VNet, through the `dfs` and `blob` private endpoints | Zone links for both privatelink zones on the workspace VNet, so cluster DNS resolves storage to the PE IPs. |
| Serverless (SQL warehouses, serverless jobs and notebooks) | NCC private endpoint rules | NCC rules for BOTH `dfs` and `blob`: `private-networking/AZURE.md` ("NCC to ADLS Gen2"). Without them, serverless fails against the locked-down account. |

**4. CMK for the storage account (when agreed)**

One Key Vault (`azurerm_key_vault.this`) holds this key and the DBFS root and managed-disk keys from `platform-provisioning/AZURE.md`. Purge protection on; access policies, not RBAC.

```hcl
resource "azurerm_key_vault" "this" {
  name                       = "kv-${var.prefix}-cmk"          # 3-24 chars
  location                   = var.location
  resource_group_name        = var.resource_group_name
  tenant_id                  = var.tenant_id
  sku_name                   = "premium"
  purge_protection_enabled   = true                            # required for CMK; cannot be undone
  soft_delete_retention_days = 90
  enable_rbac_authorization  = false
}

resource "azurerm_key_vault_access_policy" "deployer" {
  key_vault_id    = azurerm_key_vault.this.id
  tenant_id       = var.tenant_id
  object_id       = var.deployer_object_id
  key_permissions = ["Get", "Create", "Delete", "Purge", "Recover", "WrapKey", "UnwrapKey"]
}

resource "azurerm_key_vault_key" "storage" {
  name         = "${var.prefix}-storage-cmk"
  key_vault_id = azurerm_key_vault.this.id
  key_type     = "RSA"
  key_size     = 2048
  key_opts     = ["wrapKey", "unwrapKey"]
  depends_on   = [azurerm_key_vault_access_policy.deployer]
}

resource "azurerm_key_vault_access_policy" "storage_cmk" {
  key_vault_id    = azurerm_key_vault.this.id
  tenant_id       = azurerm_storage_account.catalog_dev.identity[0].tenant_id
  object_id       = azurerm_storage_account.catalog_dev.identity[0].principal_id
  key_permissions = ["Get", "WrapKey", "UnwrapKey"]
}

resource "azurerm_storage_account_customer_managed_key" "catalog_dev" {
  storage_account_id = azurerm_storage_account.catalog_dev.id
  key_vault_id       = azurerm_key_vault.this.id
  key_name           = azurerm_key_vault_key.storage.name
  depends_on         = [azurerm_key_vault_access_policy.storage_cmk]
}
```

- The separate CMK resource works with the SystemAssigned identity. The inline `customer_managed_key {}` block needs a UserAssigned identity; pick one approach, not both. Omit `key_version` for automatic rotation.
- A Key Vault with `network_acls.default_action = "Deny"` fails the deployer's apply with `ForbiddenByFirewall` (see the Key Vault gotcha in `platform-provisioning/AZURE.md`). Purge protection is permanent, so confirm naming and region first.

**5. Workspace (DBFS root) storage and read-back**

The workspace `dbstorage...` account needs the same treatment (firewall, `dfs`/`blob` private endpoints, DBFS root CMK). Use `platform-provisioning/AZURE.md`, "Workspace storage is in scope", which also has the read-back for both accounts.

**6. Ordering gotchas (read before applying)**

- **Public access off + Terraform outside the VNet = 403 on the data plane** ("Client address not authorized" on container create). Staged ordering inside the same approved deployment:
  1. Apply the account, containers (`storage_account_id`), role assignments, and external locations/grants while public access is still on.
  2. Verify the private endpoints and DNS from a workspace-VNet host.
  3. Turn public access off as a later step of the same change set, then verify again.
  Or run Terraform from a runner inside the network. Never "fix" a 403 by re-enabling public access without asking, and never hand over with public access on unless the customer chose to defer (recorded).
- **Changing the key or disabling public access on an existing account** can break live external locations. Confirm with the customer first.

## Required Role Assignments

The access connector MI needs these roles on EACH storage account:

| Role | Scope | Purpose |
|------|-------|---------|
| Storage Blob Data Contributor | Storage account | Read/write data |
| Storage Queue Data Contributor | Storage account | Auto Loader file event notifications |
| Storage Account Contributor | Storage account | Auto-create queues for file events |
| EventGrid Data Contributor | Resource group | Event Grid subscriptions for file notifications |

The first three go on the storage account. EventGrid Data Contributor goes on the **resource group**, not the storage account. Without the Queue, Account Contributor, and EventGrid roles, Auto Loader file notification mode fails silently.

```hcl
locals {
  uc_storage_roles = [
    "Storage Blob Data Contributor",
    "Storage Queue Data Contributor",
    "Storage Account Contributor",
  ]
}

resource "azurerm_role_assignment" "uc_storage" {
  for_each             = toset(local.uc_storage_roles)
  scope                = azurerm_storage_account.catalog_dev.id   # repeat per catalog storage account
  role_definition_name = each.value
  principal_id         = azurerm_databricks_access_connector.unity_catalog.identity[0].principal_id
}

resource "azurerm_role_assignment" "uc_eventgrid" {
  scope                = "/subscriptions/${var.subscription_id}/resourceGroups/${var.resource_group_name}"
  role_definition_name = "EventGrid Data Contributor"
  principal_id         = azurerm_databricks_access_connector.unity_catalog.identity[0].principal_id
}
```

## Metastore Data Access

Register the access connector as the metastore's default data access credential:

```hcl
resource "databricks_metastore_data_access" "this" {
  provider     = databricks.accounts
  metastore_id = databricks_metastore.this.id
  name         = "${var.prefix}-uc-access-connector"
  azure_managed_identity {
    access_connector_id = azurerm_databricks_access_connector.unity_catalog.id
  }
  is_default = true
}
```

## Two-Phase Deploy

When deploying UC alongside workspace creation (especially with private link), the Terraform Databricks provider cannot reference the workspace URL from a resource attribute in the provider config block. This requires a two-phase deploy:

- **Phase 1:** Create workspaces, metastore, access connector, storage, role assignments, metastore assignment.
- **Phase 2:** Set workspace URLs in `tfvars`, re-apply to create catalogs, schemas, grants (workspace-level resources).

This applies to `azure-multi-workspace-privatelink` and `azure-workspace-full` templates.

## Storage Credential for External Catalogs

For per-env catalogs with dedicated storage, create a storage credential referencing the access connector, then external locations per container:

```hcl
resource "databricks_storage_credential" "this" {
  provider = databricks.workspace
  name     = lower("${var.prefix}-uc-credential")
  azure_managed_identity {
    access_connector_id = azurerm_databricks_access_connector.unity_catalog.id
  }
}

resource "databricks_external_location" "dev" {
  provider        = databricks.workspace
  name            = lower("${var.prefix}-catalog-dev")
  url             = "abfss://dev@${azurerm_storage_account.catalog_dev.name}.dfs.core.windows.net/"
  credential_name = databricks_storage_credential.this.name
}

resource "databricks_catalog" "dev" {
  provider         = databricks.workspace
  name             = "dev"
  storage_root     = databricks_external_location.dev.url
  isolation_mode   = "OPEN"
}
```

## Azure Gotchas

**Databricks lowercases all names.** Storage credentials, catalogs, external locations, schemas -- all get lowercased by the API. Always use `lower()` in Terraform for any name that might contain uppercase characters. Without this, Terraform reports "Provider produced inconsistent final plan" on every apply.

**Catalog `isolation_mode`: set it on `databricks_catalog`, bind with `databricks_workspace_binding`.** The raw create API returns `INVALID_PARAMETER_VALUE` if `isolation_mode` is in the create call, but the Terraform provider handles the create-then-update for you: set `isolation_mode = "ISOLATED"` on `databricks_catalog` (this also binds the workspace it was created from) and add a `databricks_workspace_binding` per additional workspace, as shown in `SKILL.md` (Opinionated Defaults → Workspace binding). Do not use `null_resource`/`local-exec` or REST PATCH calls for this.

**Two-phase deploy for private link + UC.** Terraform provider config blocks cannot reference resource attributes for `host`. If the workspace URL comes from a `databricks_mws_workspace` resource, the workspace provider cannot be initialized in the same apply. Deploy workspaces first, then set URLs in tfvars and re-apply.

**Storage container names must be lowercase AND have no underscores.** Azure container naming is `^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$` — lowercase alphanumerics + hyphens only, 3–63 chars, must start/end alphanumeric. **No underscores allowed.** This collides directly with UC catalog naming convention (which requires underscores: `acme_prod` not `acme-prod`). Symptom: `400 BadRequest: only lowercase alphanumeric characters and hyphens allowed`.

**Pattern**: keep the catalog name as-is and DERIVE the container name with `replace(name, "_", "-")`:
```hcl
locals {
  catalog_name   = "${var.prefix}_prod"               # acme_prod  (UC: underscore)
  container_name = replace(local.catalog_name, "_", "-")  # acme-prod  (Azure: hyphen)
}
```
Use `lower()` on top of that if the prefix might have uppercase. Do NOT cargo-cult lowercase from the rest of this file without also handling the underscore rewrite — `lower("acme_prod")` is still `acme_prod` and Azure rejects it.

**`storage_account_name` on `azurerm_storage_container` fails on AzureRM 4.x (`Unsupported argument`).** Use `storage_account_id` instead. Old:
```hcl
resource "azurerm_storage_container" "uc" {
  name                  = "uc-metastore"
  storage_account_name  = azurerm_storage_account.uc.name   # rejected on 4.x
  container_access_type = "private"
}
```
New (AzureRM 4.x):
```hcl
resource "azurerm_storage_container" "uc" {
  name               = "uc-metastore"
  storage_account_id = azurerm_storage_account.uc.id        # required on 4.x
}
```
Old form throws `Error: Unsupported argument` on AzureRM provider >= 4.0. Pin provider version explicitly in `required_providers` if you need to control which form applies.

**`databricks_mws_permission_assignment` does NOT work on Azure.** It is AWS/GCP only. On Azure, account-level groups are visible in workspaces via UC identity federation automatically -- no explicit workspace assignment needed.

**Azure CLI token expiry (~60 min).** Long Terraform applies (workspace creation + DNS operations) can exceed the token lifetime. If apply fails with `ExpiredAuthenticationToken`, re-run `az login` and `terraform apply` -- Terraform picks up where it left off.

**Tenant mismatch.** Always set `azure_tenant_id` on ALL Databricks provider blocks. Without it, the provider fetches the management token from the user's home tenant, not the Databricks account tenant, causing `IncorrectClaimException` errors.

**Metastore ownership transfer.** If a service principal creates the metastore, the SP owns it and human admins cannot create catalogs. Set the owner in Terraform with the `owner` argument, so the change is in the reviewed plan and stays in state:
```hcl
resource "databricks_metastore" "this" {
  provider = databricks.accounts
  # ...
  owner    = var.metastore_admin_group   # account-level group, e.g. "platform-admins"
}
```
The same `owner` argument exists on `databricks_catalog`, `databricks_external_location` and `databricks_storage_credential`. Do not transfer ownership with a raw REST `PATCH`.
