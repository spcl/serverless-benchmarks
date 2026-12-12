# Distributed SQL through SeBS on AWS

## Execution and comparisons

The experiment deploys `730.sql-parallel`. The ordinary `710.sql-query` benchmark
is independent and is not modified or redeployed by this experiment. The single
control and distributed stages run from the same 730 package.

`sql-parallel` uses native SeBS Lambda library triggers. One complete logical
query is timed from the coordinator before submitting its first task until its
final rows arrive. This includes invocation, barriers, serialization, S3 reads
and intermediate writes, merging and coordinator checkpoint overhead. Validation
runs afterwards, outside query timing. The coordinator is the machine running
SeBS: use a cloud driver for final transport-sensitive comparisons.

A single Lambda function deployment handles all tasks, with separate invocations
scaling concurrently up to the configured worker limit. A worker count is an
invocation concurrency limit, not a guarantee of that many execution environments.

- `single`: the unchanged whole-query SQL in one invocation.
- `parallel`, one worker: partial stage plus merge, measuring distributed-plan overhead.
- `parallel`, 2/4/8/16/32 workers: the same stages with more concurrent invocations.
- Q6 filters files and sums partial revenues.
- Q1 combines grouped sums and counts; averages use global sums/counts.
- Q12 hash partitions both tables, joins corresponding partitions, then merges counts.

Input files are assigned once, round-robin, without rewriting input data. Effective
map task count is bounded by the number of files. Q12 table partitioning stages
currently run sequentially with barriers; pipelining and straggler replication are
not implemented. Empty join partitions are skipped. These are algorithm choices
and must be recorded when interpreting latency.

All variants use the same configured function allocation, explicit DuckDB thread
count, memory budget and profiling setting. More workers increase aggregate
resources. This is a scale-out experiment, not an equal-total-resource comparison.
Each invocation opens a fresh DuckDB connection and disables its external file
cache. OS, service and environment caches can still be warm. No warmup, query
retries or forced cold starts are added. Variant order rotates between repetitions;
this does not eliminate cache effects or substitute for independent repetitions.

## First run

Requirements: Docker/WSL integration, the repository virtual environment, AWS
credentials in the shell running SeBS, and permission to create the ordinary SeBS
Lambda/IAM/S3 deployment. Do not paste credentials into chat or configuration.

Create a local smoke configuration without modifying the tracked example:

```bash
python - <<'PY'
import json
from pathlib import Path
config = json.loads(Path('configs/sql-parallel-aws.example.json').read_text())
config['experiments']['sql-parallel'].update(workers=[1, 2], repetitions=1)
Path('configs/sql-parallel-aws.json').write_text(json.dumps(config, indent=2) + '\n')
PY
```

Set a valid SeBS execution role in `deployment.aws.resources.lambda-role` if your
account requires an existing role. The blank example uses SeBS role creation.
Use a separate cache to avoid changing earlier experiment deployments.
The following creates/uploads data and deploys one Lambda, then submits Q6 three
ways: whole-query, distributed one-worker, distributed two-worker (six invocations).
Allow roughly 5–15 minutes for the first image build/deployment; query execution
at SF1 should be much shorter. This is an estimate, not a timeout guarantee.

```bash
unset SEBS_SQL_SCALE_FACTOR
sebs experiment invoke sql-parallel \
  --config configs/sql-parallel-aws.json \
  --deployment aws \
  --cache cache-sql-parallel-aws \
  --output-dir results/sql-parallel-aws-smoke
```

Do not rerun the command against the same output directory. `status.json` records
completion or failure. A timeout can mean a task executed remotely even though
the coordinator did not receive the result. Inspect saved evidence before any
new attempt; no automatic resumption or query replay is supported.

Progress in a second terminal (read-only, immediate):

```bash
cat results/sql-parallel-aws-smoke/sql-parallel/status.json
```

Collect native reports without submitting SQL, then summarize saved results
(usually seconds to a few minutes; CloudWatch reports can arrive late):

```bash
sebs experiment process sql-parallel \
  --config configs/sql-parallel-aws.json \
  --deployment aws \
  --cache cache-sql-parallel-aws \
  --output-dir results/sql-parallel-aws-smoke
```

## Other providers

[Native Azure/GCP configurations and requirements](sql-serverless.md#sql-parallel-one-logical-query-across-function-workers) use the same fixed stage plans through SeBS HTTP triggers. Azure requires the separate Flex Consumption integration.

Native processing also writes `summary.json` and `summary.md`.
