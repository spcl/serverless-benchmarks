# Running 710.sql-query through native SeBS commands

710.sql-query runs DuckDB inside the function over Parquet files in object storage.
It uses ordinary SeBS packaging, input preparation, triggers, caching, validation,
result processing and cleanup.

## Supported execution paths

| Workload | AWS | Azure | GCP | Local/OpenWhisk |
|---|---|---|---|---|
| 710 whole query | Lambda + S3 | Functions + Blob | Functions + GCS | Object storage |

The Azure path requires the separate Azure Flex Consumption implementation.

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
