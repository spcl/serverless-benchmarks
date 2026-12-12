# 730.sql-parallel

Distributed DuckDB workers for the native SeBS `sql-parallel` experiment.
The coordinator runs on the machine invoking SeBS and uses normal provider
triggers to execute fixed Q1, Q6 and Q12 stage plans.

710.sql-query remains the standalone full-query benchmark. This benchmark reuses
710's host-side TPC-H data generation and answer validation. Its own runtime
package contains the complete-query control and distributed stage implementations,
with the same DuckDB version, extension packaging, explicit resource options,
partitioning and SQL as the pre-split implementation.

## Running

Use `sebs experiment invoke sql-parallel` with one of
`configs/sql-parallel-{aws,azure,gcp}.example.json`. The examples configure input
parameters under `benchmark-inputs["730.sql-parallel"]`. The experiment deploys
730 and compares `single` with `parallel` worker counts using that same package.
A plain `sebs benchmark invoke 730.sql-parallel test` uses the full-query control;
it does not distribute work without the experiment coordinator.

The input sizes are inherited from 710: test=SF0.01, small=SF1, large=SF10.
No warmup, automatic retries or forced cold starts are introduced by the split.
Input/intermediate object prefixes, function identity and deployment caches are
separate from 710, so old cold/cache measurements must not be assumed identical.

See [the native parallel experiment guide](../../../docs/sql-parallel-aws.md)
for scheduling, validation, measurement scope, provider requirements and processing.

AWS x64 requires Python 3.12 or newer because DuckDB 2.0.0 wheels are not
compatible with the glibc version in the Lambda Python 3.11 runtime.
