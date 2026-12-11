# SQL benchmarks through native SeBS commands

710.sql-query runs DuckDB inside the function over Parquet files in object storage.
It uses ordinary SeBS packaging, input preparation, triggers, caching, validation,
result processing and cleanup.
The separate 730.sql-parallel benchmark distributes Q1/Q6/Q12 across function
invocations through the native sql-parallel experiment.

## Supported execution paths

| Workload | AWS | Azure | GCP | Local/OpenWhisk |
|---|---|---|---|---|
| 710 whole query | Lambda + S3 | Functions + Blob | Functions + GCS | Object storage |
| 730 distributed query | Native library trigger + S3 | Native HTTP trigger + Blob, Flex | Native HTTP trigger + GCS | Not supported by the experiment runner |

The Azure paths require the separate Azure Flex Consumption implementation.

## Installation and credentials

SQL input preparation requires a Python 3.11+ SeBS environment with the tested
DuckDB 2.0.0. Other SeBS benchmarks retain Python 3.10 host support. The 710
function runtime must also be Python 3.11+; the supplied cloud examples use 3.11/3.12.

Docker must be available for SeBS dependency builds. Configure provider credentials
using the normal SeBS platform instructions. Edit the public subscription/project
placeholders in the selected example; never put cloud secrets into a tracked
configuration.

## Running a query

Copy the relevant `configs/sql-{aws,azure,gcp}.example.json` to a local configuration.
Select queries through `experiments.benchmark-inputs.710.sql-query.queries`. AWS/GCP
use `access_mode=httpfs`; Azure uses `access_mode=azure`. `download` is also supported
when an explicitly downloaded input is wanted. Provider extensions are bundled at
build time. GCS/httpfs requires `GCS_HMAC_KEY_ID` and `GCS_HMAC_SECRET` in the shell
performing deployment; SeBS passes these to the function.

```bash
sebs benchmark invoke 710.sql-query test --validate \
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

## Cleanup

Use the same config, deployment and cache as for the invocation. Remove the functions,
then the benchmark buckets and other deployment resources:

```bash
sebs resources cleanup --resource-type functions \
  --config configs/sql-aws.json --deployment aws --cache cache-sql-aws
sebs resources cleanup \
  --config configs/sql-aws.json --deployment aws --cache cache-sql-aws
```

Local result files are retained.
