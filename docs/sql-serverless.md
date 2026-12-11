# SQL benchmarks through native SeBS commands

710.sql-query runs DuckDB inside the function. 720.sql-postgresql sends a complete
query to a separate PostgreSQL service. The sql-parallel experiment uses 710's
fixed partial/shuffle/join/merge stages across concurrent function invocations.
This guide covers the combined integration; 720 and sql-parallel come from
separate companion PRs. All three use ordinary SeBS packaging, input preparation, triggers, caching,
validation, result processing and cleanup. No evaluation driver service is needed;
the machine running SeBS is the coordinator.

## Supported execution paths

| Workload | AWS | Azure | GCP | Local/OpenWhisk |
|---|---|---|---|---|
| 710 whole query | Lambda + S3 | Functions + Blob | Functions + GCS | Object storage |
| 720 whole query | Lambda + private PostgreSQL VM | Flex Functions + private PostgreSQL VM | Gen2 Functions + private PostgreSQL VM | PostgreSQL Docker service |
| sql-parallel Q1/Q6/Q12 | Native library trigger | Native HTTP trigger, Flex | Native HTTP trigger | Not supported by the experiment runner |
| sql-workload arrivals | Native trigger | Native HTTP trigger | Native HTTP trigger | Use a supported native trigger |

The Azure paths require the separate Azure Flex Consumption implementation. The
SQL-specific Azure adapter additionally attaches private networking, managed
identity/Key Vault and owned-resource cleanup. It does not replace the generic
Flex deployment used by 710 and sql-parallel. GCP PostgreSQL requires function-gen2.

## Installation and credentials

SQL input preparation requires a Python 3.11+ SeBS environment with the tested
DuckDB 2.0.0. Other SeBS benchmarks retain Python 3.10 host support. The 710
function runtime must also be Python 3.11+; the supplied cloud examples use 3.11/3.12.
For 720 install the optional host client as well:

```bash
pip install -e '.[sql]'
```

Docker must be available for SeBS dependency builds. Configure provider credentials
using the normal SeBS platform instructions. Edit the public subscription/project
placeholders in the selected example; never put cloud secrets into a tracked
configuration. Database passwords are generated privately by the storage backend.
Cloud function environments carry secret/identity references, and cloud PostgreSQL
connections verify the server certificate. Direct Docker connections are explicitly
private, without TLS. Use a matching storage and function provider/region.

## 710: one complete query

Copy the relevant `configs/sql-{aws,azure,gcp}.example.json` to a local configuration.
Select queries through `experiments.benchmark-inputs.710.sql-query.queries`. AWS/GCP
use `access_mode=httpfs`; Azure uses `access_mode=azure`. `download` is also supported
when an explicitly downloaded input is wanted. Provider extensions are bundled at
build time. GCS/httpfs requires `GCS_HMAC_KEY_ID` and `GCS_HMAC_SECRET` in the shell
performing deployment; SeBS passes these to the function.

```bash
sebs benchmark invoke 710.sql-query test \
  --config configs/sql-aws.json --deployment aws \
  --cache cache-sql-aws --output-dir results/sql-aws/test
sebs benchmark process \
  --config configs/sql-aws.json --deployment aws \
  --cache cache-sql-aws --output-dir results/sql-aws/test
sebs benchmark statistics results/sql-aws/test/results.json
```

Use the selected provider's config, deployment name, cache and output directory for
Azure/GCP. For an explicit function allocation, pass the normal `--memory` option;
Azure Flex accepts 512, 2048 or 4096 MB. Do not describe Azure 4096 MB as equal to the
historical AWS 3008 MB allocation or infer equal CPU capacity from thread counts.

`test`, `small` and `large` select SF0.01, SF1 and SF10. The existing
`SEBS_SQL_SCALE_FACTOR` override is available for other sizes. Data generation and
upload are outside invocation timing. Input identity/cache tracking prevents one
input size from silently reusing another size's uploaded files.

## 720: PostgreSQL storage and query invocation

Copy both `configs/storage-postgresql-PROVIDER.example.json` and
`configs/sql-postgresql-PROVIDER.example.json` for the selected provider. Fill the
storage configuration's prerequisites: AWS subnet and Ubuntu AMI, Azure
subscription, or GCP project/zone/network. Azure deployment identity needs resource
creation and scoped role-assignment permissions. GCP uses application-default
credentials. Cloud storage start creates a separately billed database VM and
support resources; it does not execute a benchmark query.

```bash
sebs storage start sql configs/storage-postgresql-aws.json \
  --output-json results/sql-aws/postgresql-storage.json
sebs storage status sql results/sql-aws/postgresql-storage.json
sebs benchmark invoke 720.sql-postgresql test \
  --config configs/sql-postgresql-aws.json --deployment aws \
  --storage-configuration results/sql-aws/postgresql-storage.json \
  --cache cache-postgresql-aws --output-dir results/sql-aws/postgresql-test
sebs benchmark process \
  --config configs/sql-postgresql-aws.json --deployment aws \
  --cache cache-postgresql-aws --output-dir results/sql-aws/postgresql-test
sebs benchmark statistics results/sql-aws/postgresql-test/results.json
```

Use the same sequence with the Azure/GCP example and deployment. The storage
backend loads the generated Parquet values into native PostgreSQL tables, adds
primary keys, analyzes them and records a dataset fingerprint. Each function
checks this fingerprint. The shared runtime executes Q1/Q3/Q6/Q12/Q21 as unchanged
whole statements, with read-only connections, fresh/reuse policy and an explicit
statement deadline. Configure these under `benchmark-inputs.720.sql-postgresql`.
Queries are never automatically retried. Longer queries can exceed a provider HTTP
response deadline even when the PostgreSQL statement limit is longer; an ambiguous
client failure must be inspected before submitting another attempt.

The `sql-workload` block in the examples specifies ordered arrivals (`at`, seconds)
and a `max-in-flight` limit. Equal offsets represent a burst; excess arrivals queue
at the coordinator. Execute and process this native experiment with:

```bash
sebs experiment invoke sql-workload \
  --config configs/sql-postgresql-aws.json --deployment aws \
  --storage-configuration results/sql-aws/postgresql-storage.json \
  --cache cache-postgresql-aws --output-dir results/sql-aws/postgresql-workload
sebs experiment process sql-workload \
  --config configs/sql-postgresql-aws.json --deployment aws \
  --cache cache-postgresql-aws --output-dir results/sql-aws/postgresql-workload
```

Validation occurs after the timed replay. Saved requests distinguish queue delay,
service latency, schedule-relative latency, failures and answer validation. A
single-query function invocation and a workload replay use the same benchmark.

## sql-parallel: one logical query across function workers

This experiment deploys the separate `730.sql-parallel` benchmark. It leaves
`710.sql-query` unchanged and runs its single-query control and distributed stages
from the same 730 worker package.

Copy `configs/sql-parallel-PROVIDER.example.json`. Configure query IDs Q1/Q6/Q12,
input size, repetitions, worker limits and the shared per-invocation thread/memory
budget. Counts 1/2/4/8/16/32 are supported (validation allows up to 64). The actual
number of map tasks is bounded by input file count, and provider quota/capacity can
limit realized concurrency. A worker is an invocation, not a reserved physical CPU.

Azure uses 4096 MB, `access-mode=azure`, per-instance concurrency 1, zero always-ready
instances and a maximum instance count covering the selected worker limit. The
runner rejects unsupported allocations instead of silently rounding them. AWS
examples retain 3008 MB/two threads/1536 MB DuckDB budget. GCP has its own explicitly
configured CPU and function allocation. More workers increase aggregate resources.

```bash
sebs experiment invoke sql-parallel \
  --config configs/sql-parallel-aws.json --deployment aws \
  --cache cache-sql-parallel-aws --output-dir results/sql-aws/parallel
sebs experiment process sql-parallel \
  --config configs/sql-parallel-aws.json --deployment aws \
  --cache cache-sql-parallel-aws --output-dir results/sql-aws/parallel
```

Processing writes `summary.json` and `summary.md`; no extra script is required.
The same commands use the Azure/GCP configs and deployment names. Whole-query and
parallel variants share the allocation and input. Distributed one-worker execution
includes partial/merge overhead and differs from the single whole-query plan.
Stages retain their existing barriers and round-robin assignment; Q12 shuffles
both tables by order key before joining partitions. Correctness uses the official
answers. Query timing includes coordinator submission, barriers, intermediate
storage, merge and journaling; validation is outside timing. Runs use fresh output
directories and do not automatically warm up or replay failed tasks.

Native invocation/provider reports and the benchmark measurements are retained.
Billed GB-seconds, where supplied by a provider, are usage rather than a complete
dollar cost. The summary's compute-efficiency score is not total-cost savings.
No Azure billing is inferred from handler duration. Monetary report generation,
request-accounting diagnostics, VM comparisons and controlled idle/cold campaigns
are separate evaluation tooling and are not required to run these benchmarks.
Use existing SeBS experiments for general perf/cold/warm work; the separately
proposed warm-up experiment should be reused rather than duplicated.

## Cleanup

Use the same config/cache as deployment. First remove functions through
`sebs resources cleanup --resource-type functions`. For 720 then preview and remove
the owned database/support resources:

```bash
sebs storage remove sql results/sql-aws/postgresql-storage.json --delete-data --dry-run
sebs storage remove sql results/sql-aws/postgresql-storage.json --delete-data
sebs storage status sql results/sql-aws/postgresql-storage.json
```

`stop` retains database state and may retain billable disks/support resources;
`remove --delete-data` is the complete database teardown. AWS removal can need a
retry after Lambda network interfaces drain; keep its role until then. Wait for
provider deletion to complete. Finally run normal SeBS resource cleanup to remove
benchmark buckets and other deployment resources. Local result files are retained.
