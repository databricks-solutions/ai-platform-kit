---
name: databricks-deployment-verification
description: "MANDATORY post-deployment verification. After any workspace + Unity Catalog deployment, you MUST run all THREE compute paths against a UC table — classic cluster, serverless SQL warehouse, serverless notebook job. Skipping any of the three is incomplete work. Use whenever a workspace + UC has been freshly deployed or modified."
---

# Deployment Verification — THE THREE PATHS RULE

> **STOP. Before declaring any workspace "deployed" or "verified", you MUST run all three of:**
>
> 1. **Classic cluster** with UC (`data_security_mode = "SINGLE_USER"`)
> 2. **Serverless SQL warehouse** (PRO)
> 3. **Serverless notebook job** (ephemeral job compute)
>
> Each must read AND write a UC table end-to-end (CREATE → INSERT → SELECT → DROP).
>
> The only exception is a recorded `SKIPPED-WITH-REASON` (see "When to skip"). Cleanup is REQUIRED (see "Cleanup").
>
> One success on serverless does NOT count as verified. Classic must work too — that's where most real-world skill bugs live (cluster policies, init scripts, custom AMIs, SCC/PrivateLink port story, JVM warmup interactions with private storage, `data_security_mode` enforcement). If you only test serverless you're testing the easy path.

## Approval gate for the verification resources

Verification is **mandatory** (never skip it), but the verification itself creates real remote resources — a classic cluster, a PRO SQL warehouse, a notebook, and a job. Those are mutations, so before creating them present ONE plan and get explicit approval:

1. **Target** -- the workspace and the `--profile` (or host) you will verify against.
2. **Change set** -- the exact verify-* resources you will create (cluster, warehouse, notebook, job) and the UC table you will CREATE/INSERT/SELECT/DROP. Include the cleanup list (the same objects to destroy or delete) so cleanup is approved with the run. Batched: one approval for the whole verification run, not one prompt per resource.
3. **Wait for explicit approval**, then create **only** those resources.
4. **Retry / recovery** uses the same gate — never create extra resources without re-approval.
5. **Cleanup** (below) is required. It destroys only the verify-* resources this run created, and reports what it removed.

"Mandatory" means you must not declare a deployment done without running verification — it does not mean skipping this approval. It is the default for interactive use; auto-approve / headless mode is the customer's choice and responsibility (see SECURITY.md).

## Why this is its own skill

Deployment verification is the most commonly skipped step after a deploy. Agents reach for the cheapest path (serverless SQL) because it's the fastest and the cluster cold-start warning in `workspace-config` discourages classic. Result: skill gaps that only surface on classic clusters never get caught until a real customer hits them in prod. **This skill exists to make verification impossible to forget and impossible to half-do.**

## The Three Paths

### Path 1 — Classic cluster (UC-enabled)

The most informative test. Surfaces:
- Cluster policy correctness (`data_security_mode`, `single_user_name`, allowed instance types)
- IAM role / managed identity propagation to the cluster
- UC metastore + external location + storage credential resolution from worker nodes
- Init scripts and custom AMIs (if used by persona)
- SCC relay + private networking (workers reach control plane on TCP 443)
- Workspace-level secret scopes if used in Spark conf
- DBFS root encryption (CMK on managed disks for HIGH personas)

**Minimum cluster spec:**

```hcl
data "databricks_spark_version" "lts" {
  long_term_support = true
}

data "databricks_node_type" "verify" {
  # DO NOT use the bare "smallest" preset — on AWS it picks m5d.large (2 vCPU / 8GB),
  # which fails Spark driver startup with DriverStartupTimeout 300s on a fresh
  # workspace (JVM warmup needs more cores). Pin a real floor:
  min_cores      = 8
  min_memory_gb  = 32
  local_disk     = true
  category       = "General Purpose"
}

resource "databricks_cluster" "verify_classic" {
  cluster_name            = "verify-classic-${var.workspace_name}"
  spark_version           = data.databricks_spark_version.lts.id  # latest LTS
  node_type_id            = data.databricks_node_type.verify.id
  num_workers             = 1   # NOT autoscaled — keep deterministic
  autotermination_minutes = 0   # CRITICAL: 0 = no auto-terminate during JVM warmup
                                # If you set 30, on a fresh workspace the cluster can
                                # reach RUNNING but stay in "Starting Spark" past the
                                # 30-min window → terminates before any job attaches →
                                # infinite restart loop. Set 0 for verify clusters and
                                # destroy them explicitly at end (cleanup section).
  data_security_mode      = "SINGLE_USER"   # required for UC table reads
  single_user_name        = var.verifier_principal  # for an SP, this is the SP's
                                                    # application_id (UUID) — NOT the
                                                    # numeric SP id. For a user, the
                                                    # email. For a group, the group name.

  # AWS only — required when local_disk = false OR when the chosen instance type
  # doesn't have NVMe instance store (most non-d-series). Without this, cluster
  # creation fails with "Cluster requires at least one EBS volume".
  aws_attributes {
    availability     = "ON_DEMAND"   # spot reclaim would fail the run
    first_on_demand  = 1
    ebs_volume_count = 1
    ebs_volume_size  = 100
    ebs_volume_type  = "GENERAL_PURPOSE_SSD"
  }

  # Tag so it can be identified + cleaned up
  custom_tags = {
    purpose = "deployment-verification"
    persona = var.persona_name
  }
}
```

**Why the explicit `min_cores`/`min_memory_gb` floor:** the bare `data "databricks_node_type" "smallest"` selector picks the cheapest UC-eligible node, which on AWS is m5d.large (2 vCPU / 8 GB). On a fresh workspace, the Spark driver JVM warmup + UC metadata cache + storage credential resolution doesn't finish in the API's 300s `DriverStartupTimeout` window with only 2 cores — even m5d.xlarge (4 vCPU / 16 GB) has been observed to time out. m5.2xlarge (8 vCPU / 32 GB) is the lowest size that reliably starts cold. Pinning `min_cores = 8` + `min_memory_gb = 32` lets the data source pick a regional equivalent on Azure/GCP without hardcoding instance types. Use the same floor on Azure (selects `Standard_D8s_v5` or similar) and GCP (`n2-standard-8`).

**Expected timing:** 5–10 min cold-start on a fresh workspace at the recommended size, 10–15 min on the smaller-than-recommended sizes that often time out anyway. The skill warning about classic cold-start is REAL but it's not an excuse to skip the test — it's a reason to start the cluster early in your deploy and verify near the end.

**SQL test:** the `classic` task of the `verify` job (Path 3) runs the verify notebook on this cluster: CREATE → INSERT → SELECT → DROP on `<catalog>.<schema>.verify_classic`. The Statement Execution API only targets SQL warehouses, so it cannot prove the classic path.

**Pass criteria:** the `classic` task succeeds and its output contains `classic verified`. If any fails: do NOT mark verified. Diagnose, fix, retry.

**Hard-failure modes to watch for:**

| Symptom | Likely root cause |
|---|---|
| Cluster stuck in "Pending" >20 min | IAM role propagation, instance profile attached but not yet readable |
| Cluster started but SQL fails with "credential not found" | UC IAM policy missing `s3:ListBucketMultipartUploads` family (AWS) or DES managed identity not granted Get/UnwrapKey on Key Vault (Azure CMK) |
| `data_security_mode=SINGLE_USER` rejected | Cluster policy is too restrictive; relax `data_security_mode` constraint |
| Cluster started but timed out fetching control-plane | SCC over PrivateLink misconfigured (AWS) or NSG/firewall rules wrong (Azure) — see private-networking skill |
| AWS only: workers can't reach S3 | Missing `s3:GetBucketTagging` or `s3:GetBucketAcl` on the UC IAM policy |
| Azure only: spark fails reading UC managed table | DES (Disk Encryption Set) managed identity missing Key Vault access policy |

### Path 2 — Serverless SQL warehouse (PRO)

Fastest verification. Tests UC + serverless + storage credential resolution from the serverless plane (different from classic — different network egress, different identity).

**Minimum warehouse spec:**

```hcl
resource "databricks_sql_endpoint" "verify_serverless" {
  name                      = "verify-serverless"
  cluster_size              = "2X-Small"   # smallest serverless size
  enable_serverless_compute = true
  warehouse_type            = "PRO"        # PRO required for UC-aware features
  auto_stop_mins            = 10
  min_num_clusters          = 1            # REQUIRED — SDK warehouses.create()
  max_num_clusters          = 1            # rejects with "0 is not a valid value
                                           # for max_num_clusters" if either is
                                           # omitted. Both must be >= 1.
  tags { custom_tags { key = "purpose" value = "deployment-verification" } }
}
```

The `databricks_sql_endpoint` resource defaults `min_num_clusters` and `max_num_clusters` to 0 if not set, but the underlying `warehouses.create()` SDK call rejects 0. Always set both explicitly to 1 (or higher if you actually want autoscaling). Symptom of omitting: `INVALID_PARAMETER_VALUE: 0 is not a valid value for max_num_clusters`.

**CRITICAL:** the Statement Execution API (`/api/2.0/sql/statements`) does NOT accept multi-statement bodies — it returns `PARSE_SYNTAX_ERROR: Syntax error at or near 'CREATE': extra input 'CREATE'`. You MUST split into 4 separate calls:

```bash
WS_PROFILE=<workspace-profile>
CATALOG=<catalog>; SCHEMA=<schema>          # same values as the verify layer vars
WAREHOUSE_ID=$(terraform -chdir=verify output -raw warehouse_id)
TABLE="${CATALOG}.${SCHEMA}.verify_serverless"
databricks warehouses start "$WAREHOUSE_ID" --profile "$WS_PROFILE"   # waits until RUNNING

run_sql() {   # one statement; fails unless status.state is SUCCEEDED
  R=$(databricks api post /api/2.0/sql/statements --profile "$WS_PROFILE" \
    --json "{\"warehouse_id\": \"$WAREHOUSE_ID\", \"statement\": $(jq -Rs . <<< "$1"), \"wait_timeout\": \"50s\", \"on_wait_timeout\": \"CANCEL\"}") || return 1
  [ "$(jq -r '.status.state' <<< "$R")" = "SUCCEEDED" ] || { echo "FAIL on: $1 $(jq -c '.status' <<< "$R")" >&2; return 1; }
  echo "$R"
}

run_sql "CREATE TABLE $TABLE (id INT, msg STRING)" > /dev/null || exit 1
run_sql "INSERT INTO $TABLE VALUES (2, 'serverless verified')" > /dev/null || exit 1
SEL=$(run_sql "SELECT id, msg FROM $TABLE") || exit 1
run_sql "DROP TABLE $TABLE" > /dev/null || exit 1
ROWS=$(jq -c '.result.data_array' <<< "$SEL")
[ "$ROWS" = '[["2","serverless verified"]]' ] || { echo "FAIL: SELECT returned $ROWS"; exit 1; }
```

**Pass criteria:** every statement reaches `SUCCEEDED` and the SELECT returns exactly the inserted row.

**Hard-failure modes:**

| Symptom | Likely root cause |
|---|---|
| Warehouse fails to start | Serverless not enabled on the workspace OR region doesn't support serverless |
| SQL fails with storage error | Storage account firewall (Azure) blocking serverless egress — needs trusted-services exception OR private endpoint to managed storage |
| Warehouse PROVISIONING but never STARTING | Account-level entitlement for serverless missing |

### Path 3 — Serverless notebook job (ephemeral job compute)

Tests the **third** compute plane: serverless job compute. This is structurally different from both Path 1 (classic) and Path 2 (serverless SQL) because:
- Different identity context (job runs as the runner / SP, not as cluster owner)
- Different egress (different network path than serverless SQL warehouse)
- Tests notebook → UC table flow (different code path than SQL warehouse → UC table)

**Minimum job spec — MUST be a Python notebook with `dbutils.notebook.exit(...)`.** SQL notebooks don't surface SELECT results through the run-output API, so the verifier can't programmatically confirm the row was returned.

```hcl
# verify/main.tf (with the Path 1 cluster and the Path 2 warehouse)
variable "catalog" { type = string }
variable "schema"  { type = string }

resource "databricks_notebook" "verify" {
  path     = "/Shared/verify/verify_notebook"   # parent folder is created by the provider
  language = "PYTHON"
  content_base64 = base64encode(templatefile("${path.module}/verify_notebook.py.tftpl", {
    catalog = var.catalog
    schema  = var.schema
  }))
}

resource "databricks_job" "verify" {
  name = "verify-notebook"

  task {                                   # Path 1: classic cluster
    task_key            = "classic"
    existing_cluster_id = databricks_cluster.verify_classic.id
    notebook_task {
      notebook_path   = databricks_notebook.verify.path
      base_parameters = { path = "classic" }
    }
  }

  task {                                   # Path 3: no cluster spec = serverless job compute
    task_key = "notebook"
    notebook_task {
      notebook_path   = databricks_notebook.verify.path
      base_parameters = { path = "notebook" }
    }
  }
}

output "job_id"       { value = databricks_job.verify.id }
output "warehouse_id" { value = databricks_sql_endpoint.verify_serverless.id }
```

```python
# verify/verify_notebook.py.tftpl
# Databricks notebook source
path  = dbutils.widgets.get("path")               # "classic" or "notebook"
table = "${catalog}.${schema}.verify_" + path
spark.sql(f"CREATE TABLE {table} (id INT, msg STRING)")
spark.sql(f"INSERT INTO {table} VALUES (1, '{path} verified')")
rows = [r.asDict() for r in spark.sql(f"SELECT * FROM {table}").collect()]
spark.sql(f"DROP TABLE {table}")
dbutils.notebook.exit(str(rows))   # surfaces in run-output as notebook_output.result
```

Leave out the task (and, for Path 2, the warehouse and its output) of a path that is `SKIPPED-WITH-REASON`.

**Serverless basis.** The Terraform provider docs for `databricks_job` say a task that sets none of `job_cluster_key`, `existing_cluster_id`, or `new_cluster` runs on serverless job compute; `environment_key` is required only for Python script, Python wheel and dbt tasks. If a run rejects this shape, add `environment_key` to the task plus a job-level `environment { environment_key = "..." spec { environment_version = "..." } }` block, and record the change in the handover.

Then trigger and wait. **CRITICAL:** when you submit a job via `runs/submit` or trigger one via `run-now`, the API returns the OUTER run id, but `runs/get-output` errors with `"Retrieving the output of runs with multiple tasks is not supported"` if you query the outer id directly — even when there's only one task. You must extract the task-level run id first:

```bash
WS_PROFILE=<workspace-profile>
JOB_ID=$(terraform -chdir=verify output -raw job_id)

# 1. Trigger without the CLI's built-in wait
RUN_ID=$(databricks jobs run-now "$JOB_ID" --no-wait --profile "$WS_PROFILE" --output json | jq -r '.run_id')

# 2. Bounded poll: 45 min covers a classic cold start
DEADLINE=$(( $(date +%s) + 2700 ))
while :; do
  RUN=$(databricks jobs get-run "$RUN_ID" --profile "$WS_PROFILE" --output json)
  case "$(jq -r '.state.life_cycle_state' <<< "$RUN")" in TERMINATED|SKIPPED|INTERNAL_ERROR) break ;; esac
  [ "$(date +%s)" -lt "$DEADLINE" ] || { databricks jobs cancel-run "$RUN_ID" --profile "$WS_PROFILE"; echo "FAIL: timed out"; exit 1; }
  sleep 15
done

# 3. Per task: result state, then output via the TASK run id (NOT the outer RUN_ID)
for KEY in classic notebook; do
  TASK=$(jq -c --arg k "$KEY" '.tasks[] | select(.task_key == $k)' <<< "$RUN")
  [ "$(jq -r '.state.result_state' <<< "$TASK")" = "SUCCESS" ] || { echo "FAIL $KEY: $(jq -c '.state' <<< "$TASK")"; continue; }
  OUT=$(databricks jobs get-run-output "$(jq -r '.run_id' <<< "$TASK")" --profile "$WS_PROFILE" --output json | jq -r '.notebook_output.result')
  grep -q "$KEY verified" <<< "$OUT" && echo "PASS $KEY" || echo "FAIL $KEY: $OUT"
done
```

**Pass criteria:** for each task, result state `SUCCESS` AND `notebook_output.result` from its task-level run id contains `<task_key> verified` (`classic verified` for Path 1, `notebook verified` for Path 3).

**Hard-failure modes:**

| Symptom | Likely root cause |
|---|---|
| Job stuck in `PENDING_QUEUE` | Serverless compute capacity issue or workspace-level serverless not enabled |
| Job FAILED with permission error on UC | The job runs as the workspace creator (you) — but the catalog/schema may have been granted only to a group. Either run as SP that's in the group OR grant the runner directly. |
| Notebook fails on `CREATE TABLE` | Same UC IAM/identity issue as Path 1 — surface here means it's a write-path issue not a compute-path issue |

## Verification objects are Terraform-only: the `verify` layer

**Never create notebooks, folders, jobs, clusters or warehouses with the CLI or API** (`databricks workspace mkdirs` / `import`, `jobs create`, `clusters create`, or `databricks api post` / `put` to a create endpoint). Every verify object lives in a separate `verify/` Terraform layer (own state, same workspace provider): the cluster (Path 1), the warehouse (Path 2), and the notebook + job (Path 3). Apply it inside the approved change set (`terraform apply -var catalog=... -var schema=...`), run Path 2 and the verify job, then destroy it under "Cleanup". Triggering runs and reading their output is fine: runs are not persistent resources.

## The Verification Workflow (mandatory)

Run these phases at the END of every workspace + UC deployment, in this order:

```
1. Verify all three paths PASS (or SKIPPED-WITH-REASON) → workspace is verified
2. If any path FAILS                   → diagnose, fix, RE-RUN ALL THREE
3. Save verification artifacts         → see "What to save" below
4. Update transcript with PASS/FAIL    → per path
5. Cleanup + final check               → see "Cleanup". Verification is NOT complete until this passes.
```

Run verification while the deployer's IP is still allowed: do not remove a temporary IP access list entry until this workflow is finished (see `workspace-config/SKILL.md`, IP access lists).

**What to save (in the deployment dir):**

- `verify/` — the Terraform layer defined above (cluster, warehouse, notebook, job)
- `verification.log` — output of each SQL statement, exit codes, durations
- `verification.json` — structured pass/fail per path:
  ```json
  {
    "classic":    {"status": "PASS|FAIL", "duration_s": 720, "cluster_id": "0503-...", "error": null},
    "serverless": {"status": "PASS|FAIL", "duration_s": 8,   "warehouse_id": "...",    "error": null},
    "notebook":   {"status": "PASS|FAIL", "duration_s": 45,  "job_id": "...", "run_id": "...", "error": null},
    "cleanup":    {"status": "CLEAN|KEPT", "removed": ["cluster 0503-...", "..."], "kept": [], "final_check": "PASS|FAIL"}
  }
  ```

## When to skip (NARROW exceptions)

You may skip a path ONLY if:

- **Skip classic** — only when one of:
  - Customer **explicitly** requires no classic compute (regulated workloads, serverless-only mandate)
  - The workspace was created with `compute_mode = "SERVERLESS"` (GCP only) — these workspaces have no worker environments and classic clusters cannot run, period. Cluster creation fails with `Current organization X does not have any associated worker environments`. This is structural, not a skip-for-convenience.
  - **GCP-specific:** PSC-backend-only workspace + UC — classic compute nodes cannot reach the UC API through PSC-backend-only routing (`403 Unauthorized network access to workspace`). If the customer truly needs classic + UC + PSC, they need PSC frontend too. Log this as `SKIPPED-WITH-REASON` and recommend adding frontend PSC or switching to serverless workflows.
  Log the reason in `verification.json` with `"status": "SKIPPED-WITH-REASON"`. Do NOT skip classic just because cold-start is slow.
- **Skip serverless (Path 2 and Path 3 together)** — only when one of:
  - The workspace genuinely does not have serverless enabled AND the customer explicitly forbids serverless (regulated FSI / banking with no serverless approval).
  - The customer explicitly forbids creating serverless compute, even temporarily, after you have explained once that this leaves both serverless planes untested. Record their words verbatim (`"reason": "Customer said: '<their words>'"`) under `"status": "SKIPPED-WITH-REASON"` for each skipped path. Classic still runs in full.
- **Skip notebook job** — only when serverless job compute is not available in the region (rare today). Log the reason.

**Default: run all three.** "Took too long" / "use case is serverless-first" / "POC scope" are NOT valid reasons. The point of verification is to find configuration gaps, not to validate the customer's preferred path.

A run with recorded skips is reported as **"verified with skips: <list>"**, never as plain "verified". The customer must see the skipped planes in the handover.

## Optional 4th path: external-table read

For customers whose primary value is **reading data they already have** (existing S3/ADLS/GCS bucket with curated data; UC managed catalog is for the new analytics workload), add an external-table read path. This verifies that the read-only external location resolves AND that the auto-generated storage credential SA actually has the IAM grants you set.

```sql
CREATE TABLE IF NOT EXISTS <catalog>.<schema>.verify_external_read
USING TEXT
LOCATION 'gs://<customer-existing-bucket>/<path-with-data>/';
SELECT count(*) FROM <catalog>.<schema>.verify_external_read;
DROP TABLE <catalog>.<schema>.verify_external_read;
```

Mark this as `path: "external_read"` in `verification.json`. PASS = the COUNT returned (even if 0; bucket may be empty for new customers). FAIL = permission denied or location not found — verify the storage credential SA has BOTH `roles/storage.objectViewer` AND `roles/storage.legacyBucketReader` on the bucket (objectViewer alone is not enough; see `unity-catalog-setup/GCP.md`).

### What to do when verification surfaces a cloud-account problem (not a deploy bug)

If a verification path FAILS due to a customer-account constraint — service quota exhausted, regional capacity unavailable for the chosen node type, missing org-policy approval, etc. — do NOT mark it SKIPPED-WITH-REASON and move on. Treat it the same as any quota error during deploy:

1. Stop verification.
2. Identify the constraint precisely (which AWS/Azure quota, which org policy, which approval is missing).
3. Tell the customer: what's blocking, where to fix it (Service Quotas page, IT ticket, etc.), and that verification will resume once cleared.
4. Re-run all three paths once the customer has cleared it.

The verify cluster hanging in `Starting Spark` for 30+ minutes is almost always either a customer EC2/VM capacity issue OR the JVM-warmup-vs-autotermination race (see `platform-provisioning/AWS.md` and `AZURE.md`). Diagnose which before declaring verification "blocked".

## Recovering when TF state is partial (verify resources created but not in state)

If a `terraform apply` is interrupted mid-create — Ctrl-C, OAuth token expired, network blip — the verify cluster (or warehouse, or job) may exist in the workspace but not in Terraform state. Re-running `terraform apply` then fails with:

```
Error: cannot create cluster: Cluster <name> already exists
```

(or the storage equivalent for warehouse/job: `name already in use`). Prefer importing over deleting. Two recovery paths:

1. **Import the existing resource into state** (preferred):
   ```bash
   # Cluster
   CID=$(databricks clusters list --filter "name=verify-classic-${WS}" --output json | jq -r '.[0].cluster_id')
   terraform import databricks_cluster.verify_classic "$CID"

   # SQL warehouse
   WID=$(databricks warehouses list --output json | jq -r '.[] | select(.name=="verify-serverless") | .id')
   terraform import databricks_sql_endpoint.verify_serverless "$WID"

   # Job
   JID=$(databricks jobs list --output json | jq -r '.[] | select(.settings.name=="verify-notebook") | .job_id')
   terraform import databricks_job.verify "$JID"
   ```
   Then re-run `terraform plan` — it should report no changes if the workspace-side resource matches your HCL. If it shows drift, decide per-attribute whether to update state or update the workspace.

2. **Delete the leftover + re-apply** (when import is not possible): the object never reached state, so `terraform destroy` cannot remove it. Delete it by ID as in "Cleanup" method 2, then `terraform apply`.

**Diagnostic tip:** before either path, run `terraform state list | grep verify` to confirm the resource is genuinely missing from state vs just hidden in a module. Modules show as `module.foo.databricks_cluster.verify_classic`, not `databricks_cluster.verify_classic`.

## Cleanup

Cleanup is **REQUIRED**. Verification is not finished until every verify object this run created has been removed, or the customer has explicitly kept it. Do it in the same session as the run.

Clean up **only the verify-* resources this run created** (never anything else):

1. **`cd verify && terraform destroy`** — the cleanup method. Every verify object is in that state.
2. **Explicit deletes, only for leftovers that never reached state** (for example an interrupted apply). Delete by ID and record each ID:

```bash
databricks clusters permanent-delete "$CID" --profile "$WS_PROFILE"
databricks warehouses delete "$WID" --profile "$WS_PROFILE"
databricks jobs delete "$JID" --profile "$WS_PROFILE"
databricks workspace delete /Shared/verify --recursive --profile "$WS_PROFILE"
```

**Final check (required).** Every list must be empty:

```bash
databricks clusters list --profile "$WS_PROFILE" --output json | jq -r '.[] | select(.cluster_name | startswith("verify-")) | .cluster_id'
databricks warehouses list --profile "$WS_PROFILE" --output json | jq -r '.[] | select(.name | startswith("verify-")) | .id'
databricks jobs list --profile "$WS_PROFILE" --output json | jq -r '.[] | select(.settings.name | startswith("verify-")) | .job_id'
databricks workspace list /Shared --profile "$WS_PROFILE" | grep -w verify   # notebook folder; a destroy can leave it behind
# Tables: run_sql "SHOW TABLES IN ${CATALOG}.${SCHEMA} LIKE 'verify_*'" (Path 2) must return no rows
```

Report the result and the removed IDs to the customer and record them in `verification.json` under `cleanup`. A verify object stays only if the customer explicitly asks to keep it; record it under `cleanup.kept` and tell the customer it still exists.

Never delete pre-existing resources you did not create in this run to "make room" or reset state. If something is in the way, or a delete fails, report it and ask.

## How this skill is referenced from other skills

- `platform-provisioning/SKILL.md` — references this as the mandatory final step after workspace deployment.
- `workspace-config/SKILL.md` — references this when deploying or modifying SQL warehouses, cluster policies, or job compute.
- Any agent prompt that delegates a deployment should reference this skill explicitly. If an agent reports "verified" without all three paths, the run is incomplete.
