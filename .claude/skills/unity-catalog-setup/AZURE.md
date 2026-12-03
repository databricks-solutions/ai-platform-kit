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

Read this whenever the customer asked for no public network access, private storage, or customer-managed keys. These settings are REQUIRED before handover (see the rule in `SKILL.md` under Opinionated Defaults). Build them into the same approved deployment and list every one of them in the approval-gate change set. A staged ordering inside that deployment is covered under "Ordering gotchas" below. Do not hand over a public storage account. Deferring any of these settings needs an explicit customer decision, recorded in the handover.

**Scope: the requirement covers the UC storage account AND the workspace's own DBFS root storage account (`dbstorage...` in the managed RG).** The workspace side (`default_storage_firewall_enabled`, DBFS root CMK, managed-disk CMK) is in `platform-provisioning/AZURE.md`, "Workspace storage is in scope". Do both.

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
  - `private_link_access` with the access connector ID lets UC reach the account through the trusted resource path. It is a resource-instance rule, not a subnet rule.
  - Use exactly ONE of inline `network_rules {}` on `azurerm_storage_account` OR the separate `azurerm_storage_account_network_rules` resource. The provider docs say the two cannot be used together, and mixing them causes spurious diffs. Only one `azurerm_storage_account_network_rules` per account.
  - Deleting `azurerm_storage_account_network_rules` resets the account to its creation defaults, which can reopen public access. Do not delete it casually.
- `allow_nested_items_to_be_public = false` blocks anonymous access at the account level, on top of `container_access_type = "private"`.
- `shared_access_key_enabled = false` removes account keys and SAS-by-key. Only set it if nothing in the customer's estate depends on keys. Terraform's container creation then needs Entra ID auth, so set `storage_use_azuread = true` as a top-level argument of the `provider "azurerm"` block (not inside `features {}`; env var `ARM_STORAGE_USE_AZUREAD`).

**2. Private endpoints for BOTH `dfs` and `blob`**

ABFS traffic uses `dfs`. Create a private endpoint for BOTH subresources as the baseline, because the `blob` endpoint is also hit by some storage operations and a `dfs`-only setup leaves those resolving to the public endpoint. This is the rule for classic compute; the serverless NCC path uses the same two subresources (see the table in step 3). Confirm the exact subresource set with a test read from a workspace host after applying.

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

- Hub-spoke: reuse the shared `privatelink.dfs.core.windows.net` and `privatelink.blob.core.windows.net` zones. Do not create a second zone with the same name in the same DNS scope. Each spoke VNet needs its own zone-link.
- Keep the PE subnet with `private_endpoint_network_policies = "Disabled"` and do not list it in the storage `virtual_network_subnet_ids` (see the PE-only subnet gotcha in `platform-provisioning/azure-3-gotchas.md`).

**3. How Databricks still reaches the storage**

| Consumer | Path | What to configure |
|----------|------|-------------------|
| UC (metastore root, external locations) | Access connector managed identity | Storage roles from the table above, plus `private_link_access` for the connector (step 1). Storage credential and external location unchanged. |
| Classic compute (clusters, SQL on classic) | Workspace VNet, through the `dfs` and `blob` private endpoints | Zone links for both privatelink zones on the workspace VNet, so cluster DNS resolves storage to the PE IPs. Rule: direct PEs for BOTH `dfs` and `blob`. |
| Serverless (SQL warehouses, serverless jobs and notebooks) | NCC private endpoint rules | Rule: NCC rules for BOTH `dfs` and `blob`, the same baseline as the direct PEs above. The NCC steps are in `private-networking/AZURE.md` ("NCC to ADLS Gen2"), which states the same rule; do not duplicate that flow here. Without an NCC rule, serverless fails against the locked-down account (see the storage error row in `deployment-verification/SKILL.md`). |

**4. CMK for the storage account (when agreed)**

Key Vault first. Use purge protection, and access policies rather than RBAC if the workspace DBFS CMK in `platform-provisioning/AZURE.md` also uses them.

```hcl
resource "azurerm_key_vault" "cmk" {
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
  key_vault_id    = azurerm_key_vault.cmk.id
  tenant_id       = var.tenant_id
  object_id       = var.deployer_object_id
  key_permissions = ["Get", "Create", "Delete", "Purge", "Recover", "WrapKey", "UnwrapKey"]
}

resource "azurerm_key_vault_key" "storage" {
  name         = "${var.prefix}-storage-cmk"
  key_vault_id = azurerm_key_vault.cmk.id
  key_type     = "RSA"
  key_size     = 2048
  key_opts     = ["wrapKey", "unwrapKey"]
  depends_on   = [azurerm_key_vault_access_policy.deployer]
}

resource "azurerm_key_vault_access_policy" "storage_cmk" {
  key_vault_id    = azurerm_key_vault.cmk.id
  tenant_id       = azurerm_storage_account.catalog_dev.identity[0].tenant_id
  object_id       = azurerm_storage_account.catalog_dev.identity[0].principal_id
  key_permissions = ["Get", "WrapKey", "UnwrapKey"]
}

resource "azurerm_storage_account_customer_managed_key" "catalog_dev" {
  storage_account_id = azurerm_storage_account.catalog_dev.id
  key_vault_id       = azurerm_key_vault.cmk.id
  key_name           = azurerm_key_vault_key.storage.name
  depends_on         = [azurerm_key_vault_access_policy.storage_cmk]
}
```

- Use the separate `azurerm_storage_account_customer_managed_key` resource with the SystemAssigned identity above. The inline `customer_managed_key {}` block on `azurerm_storage_account` requires `user_assigned_identity_id` (a UserAssigned identity), so pick one approach, not both. If you use the inline block, add `lifecycle { ignore_changes = [customer_managed_key] }` only when the key is managed elsewhere.
- Omit `key_version` to get automatic rotation.
- If the Key Vault uses `network_acls.default_action = "Deny"`, the deployer's apply fails with `ForbiddenByFirewall`. Follow the Key Vault gotcha in `platform-provisioning/AZURE.md`.

**5. DBFS root CMK (workspace)**

This is the workspace root storage, not the UC storage account above. It needs `customer_managed_key_enabled = true` on the workspace and the workspace's `storage_account_identity` granted on the Key Vault.

```hcl
resource "azurerm_databricks_workspace" "this" {
  # ...existing arguments...
  customer_managed_key_enabled = true
}

resource "azurerm_key_vault_access_policy" "dbfs" {
  key_vault_id    = azurerm_key_vault.cmk.id
  tenant_id       = azurerm_databricks_workspace.this.storage_account_identity[0].tenant_id
  object_id       = azurerm_databricks_workspace.this.storage_account_identity[0].principal_id
  key_permissions = ["Get", "WrapKey", "UnwrapKey"]
}

resource "azurerm_key_vault_key" "dbfs" {                 # same shape as the storage key above
  name         = "${var.prefix}-dbfs-cmk"
  key_vault_id = azurerm_key_vault.cmk.id
  key_type     = "RSA"
  key_size     = 2048
  key_opts     = ["wrapKey", "unwrapKey"]
  depends_on   = [azurerm_key_vault_access_policy.deployer]
}

resource "azurerm_databricks_workspace_root_dbfs_customer_managed_key" "this" {
  workspace_id     = azurerm_databricks_workspace.this.id
  key_vault_key_id = azurerm_key_vault_key.dbfs.id
  depends_on       = [azurerm_key_vault_access_policy.dbfs]
}
```

- `key_vault_id` on this resource is only needed when the Key Vault is in a different subscription from the workspace.
- Apply order matters: the workspace is created first (that is where `storage_account_identity` comes from), then the access policy, then the DBFS key resource. If the identity is not yet populated on the first pass, use a second apply.

**Read-back:** run `az storage account show -g <rg> -n <account> --query "{public:publicNetworkAccess, default:networkRuleSet.defaultAction, keySource:encryption.keySource}"` on BOTH the UC account and the workspace `dbstorage...` account in the managed RG. Expect `Disabled`/`Deny` and, with CMK, `Microsoft.Keyvault`.

**6. Ordering gotchas (read before applying)**

- **Public access off + Terraform outside the VNet = lost data-plane access.** `azurerm_storage_container` and the storage data plane are blocked for any machine not on an allowed network. The failure shows as a 403 "not authorized" or "Client address not authorized" on container create. Staged ordering inside the same approved deployment (the hardened end state is still required before handover):
  1. Apply the account, containers (`azurerm_storage_container` with `storage_account_id`), role assignments, and external locations/grants while public access is still on.
  2. Verify the private endpoints and DNS resolve from a workspace-VNet host.
  3. Turn public access off (`public_network_access_enabled = false`, or `default_action = "Deny"`) as a later step of that same approved change set, then verify again from a workspace-VNet host.
  Do not hand over with public access still on unless the customer explicitly chose to defer, and record that decision in the handover.
  Alternative: run Terraform from a runner inside the network (self-hosted agent or jump host). Do not "fix" a 403 by re-enabling public access without asking the customer.
- **Never mix inline and separate network rules** on the same account (see step 1).
- **Private DNS zones are per name, not per account.** Creating a second `privatelink.dfs.core.windows.net` zone in the same scope breaks resolution for the first.
- **CMK grant must exist before the key is assigned.** Keep the `depends_on` on the access policy, or the assignment fails with a key-unwrap error.
- **Purge protection is permanent.** Once enabled on the Key Vault, it cannot be turned off. Confirm the naming and region before apply.
- **Changing key or disabling public access on an existing account** can break live UC external locations. Confirm the change set with the customer first.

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
  scope                = azurerm_storage_account.catalog.id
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

**Catalog `isolation_mode` cannot be set during creation.** The API returns `INVALID_PARAMETER_VALUE` if you set `isolation_mode` in the create call. Create the catalog first, then PATCH it to `ISOLATED`, then immediately add the workspace binding. In Terraform, use a `null_resource` with `local-exec` or the REST API directly for the two-step flow.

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

**`storage_account_name` is deprecated on `azurerm_storage_container` (AzureRM 4.x).** Use `storage_account_id` instead. Old:
```hcl
resource "azurerm_storage_container" "uc" {
  name                  = "uc-metastore"
  storage_account_name  = azurerm_storage_account.uc.name   # DEPRECATED on 4.x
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

**Metastore ownership transfer.** If a service principal creates the metastore, the SP owns it and human admins cannot create catalogs. Transfer ownership via:
```bash
TOKEN=$(az account get-access-token --resource "2ff814a6-3304-4ab8-85cb-cd0e6f879c1d" --query accessToken -o tsv)
curl -X PATCH "https://{workspace_url}/api/2.1/unity-catalog/metastores/{metastore_id}" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"owner": "admin@company.com"}'
```
