# 710.sql-query

Runs TPC-H queries with [DuckDB](https://duckdb.org) over Parquet files in object storage.
The function runs Q1 (scan and group-by), Q3 (three-table join), Q6 (scan and filter),
Q12 (two-table join), and Q21 (memory-heavy, with correlated subqueries over `lineitem`) by default.
Set `queries` in the input to select a subset.

## Input sizes

Data is generated with the DuckDB `tpch` extension on the machine running SeBS, and cached
in the system's temporary directory.

| Size    | Scale factor | Target file size |
|---------|--------------|------------------|
| `test`  | 0.01         | 512 KB           |
| `small` | 1            | 16 MB            |
| `large` | 10           | 64 MB            |

To use another scale factor, set `SEBS_SQL_SCALE_FACTOR` when deploying. It applies the file size
of `large`, and overrides the selected input size.

Results are validated against the official TPC-H answers shipped with DuckDB at scale factors
0.01 and 1. Other scale factors have no official answers, so they are compared against a query
executed on the machine running SeBS.

## Data access

`access_mode` in the input selects how the function reads data:

* `httpfs` (default) reads ranges of the files directly from storage, so column pruning reduces
  the data transferred. It is implemented for S3, S3-compatible storage, and Google Cloud Storage
  with an HMAC key. On GCP, create an HMAC key for the service account in Cloud Storage → Settings →
  Interoperability, and export `GCS_HMAC_KEY_ID` and `GCS_HMAC_SECRET`. SeBS passes the HMAC key to
  functions that use storage, as environment variables of the function.
* `azure` reads Blob Storage directly through the bundled DuckDB Azure extension,
  using the connection string supplied by the SeBS Azure wrapper.
* `download` fetches whole files to local disk with the SeBS storage wrapper, and works on all
  platforms. Lambda's default `/tmp` holds only 512 MB, and SeBS does not change it.

Each query uses a new DuckDB connection with the external file cache disabled. DuckDB caches remote
data per instance, so a connection kept across warm invocations would measure queries that never
read from storage. Warm-instance caching is a behavior that could be studied on its own.

## Measurements

For each query, `measurement.queries` reports times in microseconds (`connect_time`, `setup_time`,
`query_time`), and the `bytes_read`, `get_requests` and `head_requests` reported by DuckDB.
`setup_time` includes downloads in `download` mode.

## Parallel execution

The native `sql-parallel` experiment coordinates a Starling-style execution over several function
instances, where workers exchange intermediate data through object storage:

* Q1 and Q6 aggregate groups of files, and then merge the partial aggregates.
* Q12 hash-partitions both tables on the join key, joins each partition, and then merges the results.

It runs these fixed plans through AWS Lambda library triggers or GCP HTTP triggers,
see [the parallel-query guide](../../../docs/sql-parallel-aws.md). It records
whole-query and per-task results, with explicit DuckDB threads/memory and a
single-invocation baseline. Intermediate objects are retained after the query for inspection.

## Request validation

Function URLs can be public, and the function puts values from the request into SQL statements and
storage requests. It therefore rejects requests with tables outside of a fixed list, unexpected
characters in object keys and prefixes, buckets not named `sebs-benchmarks-*`, or invalid partition
settings. This limits what a request can do, but it is not access control: anyone with the URL can
still read and write benchmark buckets and spend money. Remove public URLs after running experiments.

## One query per invocation

Query selection is in the SeBS experiment config:

```json
"benchmark-inputs": {
  "710.sql-query": {"queries": ["q6"]}
}
```

Place this object inside `experiments`. Supported IDs: `q1`, `q3`, `q6`, `q12`,
`q21`. One ID means one complete query per invocation. Multiple IDs retain the
sequential bundle behavior; omitting the setting runs all five as before.
Empty lists, duplicates, unsupported IDs, and unknown parameters are rejected
before SQL dataset generation/upload. Selection is saved in experiment metadata.

Query selection alone does not require reuploading. `--validate` checks only the
selected answers. `sebs experiment invoke perf-cost` with this config measures the
same selected query; `perf-cost` does not independently validate answers.
Increasing `concurrent-invocations` submits independent executions of the selected
query; it does not split a query.

SQL input generation and the 710 function runtime require Python 3.11+ for the
pinned DuckDB 2.0.0 engine. Other SeBS benchmarks retain Python 3.10 host support.
