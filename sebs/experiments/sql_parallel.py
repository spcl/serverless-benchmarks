# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Fixed TPC-H stage plans through native SeBS triggers; not a SQL optimizer."""
import copy
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Lock

from sebs.experiments.result import Result
from sebs.experiments.experiment import Experiment
from sebs.faas.function import Trigger
from sebs.utils import serialize


def validate_settings(settings):
    """Validate the sql-parallel settings and fill in defaults."""
    settings = copy.deepcopy(settings)
    allowed = {
        "queries",
        "workers",
        "repetitions",
        "memory",
        "threads",
        "duckdb-memory-mb",
        "input-size",
        "profile",
        "access-mode",
        "variants",
    }
    if set(settings) - allowed:
        raise ValueError("Unknown sql-parallel settings: " + str(sorted(set(settings) - allowed)))
    queries = settings.get("queries", ["q6"])
    if (
        not isinstance(queries, list)
        or not queries
        or any(not isinstance(q, str) or q not in {"q1", "q6", "q12"} for q in queries)
        or len(set(queries)) != len(queries)
    ):
        raise ValueError("queries must be a nonempty unique list of q1, q6, q12")
    workers = settings.get("workers", [1, 2, 4, 8, 16])
    if (
        not isinstance(workers, list)
        or not workers
        or any(type(w) is not int or not 1 <= w <= 64 for w in workers)
        or len(set(workers)) != len(workers)
    ):
        raise ValueError("workers must be unique integers between 1 and 64")
    defaults = {"repetitions": 3, "memory": 3008, "threads": 2, "duckdb-memory-mb": 1536}
    for key, default in defaults.items():
        settings.setdefault(key, default)
        if type(settings[key]) is not int or settings[key] < 1:
            raise ValueError(key + " must be a positive integer")
    if settings["memory"] < 128 or settings["memory"] > 10240:
        raise ValueError("memory must be between 128 and 10240 MiB for Lambda")
    if settings["duckdb-memory-mb"] > int(settings["memory"] * 0.75):
        raise ValueError("duckdb-memory-mb must leave at least 25% function memory headroom")
    settings.setdefault("input-size", "small")
    if settings["input-size"] not in {"test", "small", "large"}:
        raise ValueError("input-size must be test, small, or large")
    settings.setdefault("profile", False)
    if type(settings["profile"]) is not bool:
        raise ValueError("profile must be a boolean")
    settings.setdefault("access-mode", "httpfs")
    if settings["access-mode"] not in {"httpfs", "download", "azure"}:
        raise ValueError("Invalid access-mode")
    variants = settings.get("variants")
    if variants is not None:
        if not isinstance(variants, list) or not variants:
            raise ValueError("variants must be a nonempty explicit subset")
        parsed = []
        for variant in variants:
            if not isinstance(variant, dict) or set(variant) != {"mode", "workers"}:
                raise ValueError("variant must contain mode and workers")
            mode, count = variant["mode"], variant["workers"]
            if (
                mode not in ("single", "parallel")
                or type(count) is not int
                or (mode == "single" and count != 1)
                or (mode == "parallel" and count not in workers)
            ):
                raise ValueError("variant is outside configured worker counts")
            parsed.append((mode, count))
        if len(set(parsed)) != len(parsed):
            raise ValueError("Duplicate variant")
    settings.update(queries=queries, workers=workers)
    return settings


def validate_provider(settings, deployment):
    """Check provider constraints before data upload or function deployment."""
    name = deployment.name()
    if name not in ("aws", "gcp", "azure"):
        raise ValueError("sql-parallel supports AWS, GCP and Azure")
    if name == "azure":
        if not deployment.config.is_flex_consumption:
            raise ValueError("Azure sql-parallel requires plan=flex-consumption")
        if settings["memory"] not in (512, 2048, 4096):
            raise ValueError("Azure sql-parallel memory must be exactly 512, 2048 or 4096 MiB")
        flex = deployment.config.flex_consumption
        if flex.per_instance_concurrency != 1 or flex.always_ready_instances != 0:
            raise ValueError(
                "Azure sql-parallel requires per-instance-concurrency=1 and"
                " always-ready-instances=0"
            )
        scheduled_workers = (
            [v["workers"] for v in settings["variants"] if v["mode"] == "parallel"]
            if settings.get("variants") is not None
            else settings["workers"]
        )
        if max(scheduled_workers, default=1) > flex.maximum_instance_count:
            raise ValueError("Azure maximum-instance-count must cover the requested worker limit")
        if settings["access-mode"] not in ("azure", "download"):
            raise ValueError("Azure sql-parallel requires access-mode=azure or download")
    elif settings["access-mode"] == "azure":
        raise ValueError("access-mode=azure requires the Azure deployment")
    return "library" if name == "aws" else "http"


def split_files(files, count):
    """Assign input files to at most count groups, round-robin."""
    if not files:
        raise ValueError("Cannot partition an empty input file list")
    groups = [[] for _ in range(min(count, len(files)))]
    for index, key in enumerate(files):
        groups[index % len(groups)].append(key)
    return groups


def parallel_query(query, tables, workers, prefix, stage):
    """stage(name, tasks, concurrency) returns benchmark result envelopes.

    Every producing stage completes before its consumer starts. Workers is an
    invocation limit, not a guarantee of distinct Lambda execution environments.
    """
    if query in {"q1", "q6"}:
        tasks = [
            {
                "stage": query + ".partial",
                "inputs": {"lineitem": group},
                "output": {"type": "object", "prefix": f"{prefix}/partial-{index}"},
            }
            for index, group in enumerate(split_files(tables["lineitem"], workers))
        ]
        outputs = stage("partial", tasks, workers)
    elif query == "q12":
        shuffled = {}
        for table in ["lineitem", "orders"]:
            tasks = [
                {
                    "stage": "q12.partition_" + table,
                    "inputs": {table: group},
                    "output": {
                        "type": "partitions",
                        "prefix": f"{prefix}/{table}-{index}",
                        "key": "orderkey",
                        "count": workers,
                    },
                }
                for index, group in enumerate(split_files(tables[table], workers))
            ]
            partitions = {}
            for output in stage("partition_" + table, tasks, workers):
                for partition, keys in output["result"]["partitions"].items():
                    partitions.setdefault(partition, []).extend(keys)
            shuffled[table] = partitions
        common = shuffled["lineitem"].keys() & shuffled["orders"].keys()
        tasks = [
            {
                "stage": "q12.join",
                "inputs": {t: shuffled[t][p] for t in shuffled},
                "output": {"type": "object", "prefix": f"{prefix}/join-{p}"},
            }
            for p in sorted(common, key=int)
        ]
        if not tasks:
            return []
        outputs = stage("join", tasks, workers)
    else:
        raise ValueError("Unsupported parallel query: " + query)
    partials = [output["result"]["key"] for output in outputs]
    return stage(
        "final",
        [{"stage": query + ".final", "inputs": {"partials": partials}, "output": {"type": "rows"}}],
        1,
    )[0]["result"]["rows"]


def schedule(settings):
    """Include the whole-query baseline and distributed one-worker control."""
    plan = []
    variants = (
        [(v["mode"], v["workers"]) for v in settings["variants"]]
        if settings.get("variants") is not None
        else [("single", 1)] + [("parallel", w) for w in settings["workers"]]
    )
    for repetition in range(settings["repetitions"]):
        # Rotate ordering rather than always giving a particular variant first access.
        shift = repetition % len(variants)
        ordered = variants[shift:] + variants[:shift]
        for query in settings["queries"]:
            for mode, workers in ordered:
                plan.append(
                    {"repetition": repetition + 1, "query": query, "mode": mode, "workers": workers}
                )
    return plan


def reconcile_journal(directory):
    """Recover recorded attempts without completing queries or replaying SQL."""
    directory = Path(directory)
    native = json.loads((directory / "invocations.json").read_text())
    tasks = json.loads((directory / "tasks.json").read_text())
    journal = directory / "task-journal.jsonl"
    if not journal.exists():
        return native

    def task_key(task):
        return task["run_id"], task["stage"], task["task"]

    known = {task_key(task) for task in tasks}
    with journal.open() as source:
        for line in source:
            # A killed writer may leave a partial final record. Never recover it.
            if not line.endswith("\n"):
                break
            entry = json.loads(line)
            task = entry["task"]
            key = task_key(task)
            if key not in known:
                tasks.append(task)
                known.add(key)
            execution = entry["execution"]
            if execution is None:
                continue
            invocations = native["_invocations"].setdefault(entry["function"], {})
            request_id = execution.get("request_id")
            already_saved = (
                request_id in invocations if request_id else execution in invocations.values()
            )
            if request_id:
                invocations.setdefault(request_id, execution)
            elif execution not in invocations.values():
                invocations.setdefault("journal-" + json.dumps(key), execution)
            for field, bound, compare in (
                ("client_begin", "begin_time", min),
                ("client_end", "end_time", max),
            ):
                timestamp = entry.get("epoch_times", {}).get(field)
                if timestamp is None:
                    # Old snapshots already include their recorded invocations' time range.
                    if already_saved:
                        continue
                    recorded = datetime.fromisoformat(execution["times"][field])
                    if recorded.tzinfo is None:
                        raise ValueError(
                            "Cannot recover the metrics window from a legacy journal with "
                            "timezone-naive timestamps. Supply epoch_times using the benchmark "
                            "machine's original timezone; do not infer it from this machine."
                        )
                    timestamp = recorded.timestamp()
                native[bound] = compare(native[bound], timestamp)

    # Keep runs.json/status.json untouched: a response is not a validated query.
    for name, value in (("tasks.json", tasks), ("invocations.json", native)):
        path = directory / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, indent=2) + "\n")
        temporary.replace(path)
    return native


class SqlParallel(Experiment):
    """Run fixed TPC-H stage plans over several invocations of 730.sql-parallel."""

    @staticmethod
    def name():
        """Get the name of the experiment."""
        return "sql-parallel"

    @staticmethod
    def typename():
        """Get the type name of the experiment."""
        return "Experiment.SqlParallel"

    def prepare(self, sebs_client, deployment_client):
        """Deploy 730.sql-parallel, prepare its input, and create the trigger."""
        self._settings = validate_settings(self.config.experiment_settings(self.name()))
        native_trigger = validate_provider(self._settings, deployment_client)
        if deployment_client.name() == "aws":
            version = tuple(int(part) for part in str(self.config.runtime.version).split("."))
            if version < (3, 12):
                raise ValueError(
                    "AWS sql-parallel requires Python 3.12 or newer: DuckDB 2.0.0 "
                    "wheels require glibc 2.28+, but Lambda Python 3.11 uses glibc 2.26."
                )
        self._out = Path(sebs_client.output_dir) / self.name()
        self._out.mkdir(parents=True, exist_ok=True)
        if any(self._out.iterdir()):
            raise ValueError("Use a fresh output directory; sql-parallel state already exists")
        self._sebs, self._deployment = sebs_client, deployment_client
        self._benchmark = sebs_client.get_benchmark(
            "730.sql-parallel", deployment_client, self.config
        )
        self._input = self._benchmark.prepare_input(
            deployment_client.system_resources,
            size=self._settings["input-size"],
            replace_existing=self.config.update_storage,
        )
        memory = self._settings["memory"]
        self._benchmark.benchmark_config.memory = memory
        self._function = deployment_client.get_function(self._benchmark)
        # Azure and GCP use their standard SeBS HTTP triggers.
        trigger_type = Trigger.TriggerType.get(native_trigger)
        triggers = self._function.triggers(trigger_type)
        self._trigger = (
            triggers[0]
            if triggers
            else deployment_client.create_trigger(self._function, trigger_type)
        )
        self._storage = deployment_client.system_resources.get_storage()

    def _write(self, name, value):
        """Write a JSON file to the experiment output directory."""
        path = self._out / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, indent=2) + "\n")
        temporary.replace(path)

    def _checkpoint(self):
        """Save the recorded tasks, runs and invocations."""
        self._results.end()
        self._write("invocations.json", json.loads(serialize(self._results)))
        self._write("tasks.json", self._tasks)
        self._write("runs.json", self._runs)

    def _journal(self, record, execution):
        """Append one response/native report; caller holds the result lock.

        Each closed JSONL record survives a coordinator process failure. This
        does not promise fsync/power-loss durability. Full snapshots are built
        between logical queries, never in a measured stage.
        """
        entry = {
            "task": record,
            "function": self._function.name,
            "execution": json.loads(serialize(execution)) if execution is not None else None,
            # Convert while still on the benchmark machine, not during later processing.
            "epoch_times": (
                {
                    "client_begin": execution.times.client_begin.timestamp(),
                    "client_end": execution.times.client_end.timestamp(),
                }
                if execution is not None
                else {}
            ),
        }
        with (self._out / "task-journal.jsonl").open("a") as journal:
            journal.write(json.dumps(entry, separators=(",", ":")) + "\n")

    def _stage(self, name, tasks, limit):
        """Run the tasks of one stage with at most limit invocations in flight."""

        def execute(index, task):
            """Invoke one task and record its result."""
            payload = copy.deepcopy(self._input)
            payload.update(self._options)
            payload.update(task)
            if "stage" in task:
                payload["operation"] = "stage"
            begin = time.perf_counter()
            record = {
                "run_id": self._current,
                "stage": name,
                "task": index,
                "inputs": task.get("inputs"),
                "output_spec": task.get("output"),
                "outcome": "unknown",
                "failure": True,
                "started_s": begin - stage_begin,
            }
            envelope, execution = None, None
            try:
                execution = self._trigger.sync_invoke(payload)
                record.update(
                    request_id=execution.request_id,
                    cold_start=execution.stats.cold_start,
                    outcome="response",
                    failure=execution.stats.failure,
                )
                envelope = execution.output.get("result", {})
                if not execution.stats.failure:
                    if not isinstance(envelope, dict) or not isinstance(
                        envelope.get("result"), dict
                    ):
                        raise ValueError("Malformed benchmark response")
                    # Save responses and object keys; provider reports live in invocations.json.
                    record["response"] = envelope
            except Exception as error:
                record.update(failure=True, error=f"{type(error).__name__}: {error}")
            finally:
                response_done = time.perf_counter()
                record["client_s"] = response_done - begin
                record["response_done_s"] = response_done - stage_begin
                with self._lock:
                    record["record_lock_wait_s"] = time.perf_counter() - response_done
                    record_begin = time.perf_counter()
                    if execution is not None:
                        self._results.add_invocation(self._function, execution)
                    self._tasks.append(record)
                    checkpoint_begin = time.perf_counter()
                    self._journal(record, execution)
                    record["checkpoint_s"] = time.perf_counter() - checkpoint_begin
                    record["recording_s"] = time.perf_counter() - record_begin
                    record["recorded_s"] = time.perf_counter() - stage_begin
            return record, envelope

        stage_begin = time.perf_counter()
        with ThreadPoolExecutor(max_workers=limit) as pool:
            outcomes = list(pool.map(lambda indexed: execute(*indexed), enumerate(tasks)))
        self._stages.append(
            {
                "stage": name,
                "tasks": len(tasks),
                "max_in_flight": limit,
                "wall_s": time.perf_counter() - stage_begin,
                "checkpoint_s": sum(r["checkpoint_s"] for r, _ in outcomes),
                "recording_s": sum(r["recording_s"] for r, _ in outcomes),
                "max_record_lock_wait_s": max(r["record_lock_wait_s"] for r, _ in outcomes),
                "last_response_s": max(r["response_done_s"] for r, _ in outcomes),
                "launch_span_s": max(r["started_s"] for r, _ in outcomes)
                - min(r["started_s"] for r, _ in outcomes),
            }
        )
        if any(record["failure"] for record, _ in outcomes):
            raise RuntimeError("Stage failed; inspect tasks.json; no query retried")
        return [envelope for _, envelope in outcomes]

    def run(self):
        """Run the planned queries, validating each answer after timing."""
        if (self._out / "status.json").exists() or (self._out / "task-journal.jsonl").exists():
            raise ValueError("Run already recorded; use process or a fresh output directory")
        self._lock = Lock()
        self._tasks, self._runs = [], []
        self._results = Result(self.config, self._deployment.config)
        self._results.begin()
        self._options = {
            "threads": self._settings["threads"],
            "memory_limit_mb": self._settings["duckdb-memory-mb"],
            "profile": self._settings["profile"],
            "access_mode": self._settings["access-mode"],
        }
        plan = schedule(self._settings)
        trace = {
            "settings": self._settings,
            "input": self._input,
            "plan": plan,
            "automatic_retries": False,
            "warmup": False,
            "measurement_use": (
                "profile-off performance"
                if not self._settings["profile"]
                else "profile-on diagnostic"
            ),
            "validation_in_timing": False,
            "coordinator": "machine running SeBS",
            "coordinator_timing": (
                "v2: incremental journal included in stage/client; "
                "full snapshots between queries; overlapping lock waits are not additive"
            ),
            "task_evidence": (
                "task-journal.jsonl contains each response and native invocation; "
                "tasks.json/invocations.json are finalized snapshots"
            ),
            "intermediates": (
                "retained in benchmark output prefix; remove deployment after collection"
            ),
        }
        self._write("trace.json", trace)
        state = {"state": "running", "completed": 0, "total": len(plan), "current": None}
        self._write("status.json", state)
        try:
            for index, item in enumerate(plan):
                self._current = f"run-{index:04d}-{uuid.uuid4().hex[:12]}"
                self._stages = []
                state["current"] = {**item, "run_id": self._current}
                self._write("status.json", state)
                record = {**item, "run_id": self._current, "valid": False}
                self._runs.append(record)
                self._checkpoint()
                begin = time.perf_counter()
                if item["mode"] == "single":
                    outputs = self._stage("single", [{"queries": [item["query"]]}], 1)
                    rows = outputs[0]["result"]["queries"][item["query"]]
                else:
                    rows = parallel_query(
                        item["query"],
                        self._input["tables"],
                        item["workers"],
                        "sql-parallel/" + self._current,
                        self._stage,
                    )
                record.update(client_s=time.perf_counter() - begin, stages=self._stages, rows=rows)
                validation_input = {**self._input, "queries": [item["query"]]}
                error = self._benchmark.validate_output(
                    validation_input, {"result": {"queries": {item["query"]: rows}}}, self._storage
                )
                record.update(valid=error is None, validation_error=error)
                self._checkpoint()
                if error is not None:
                    raise RuntimeError("Invalid answer; inspect runs.json; no query retried")
                state["completed"] += 1
                self.logging.info(
                    f"{item['query']} {item['mode']} workers={item['workers']} "
                    f"valid=True client={record['client_s']:.3f}s"
                )
            state.update(state="complete", current=None)
        except BaseException as error:
            state.update(state="failed", error=f"{type(error).__name__}: {error}")
            raise
        finally:
            self._checkpoint()
            self._write("status.json", state)

    def process(
        self, sebs_client, deployment_client, directory, logging_filename, extend_time_interval
    ):
        """Download the provider metrics of the recorded invocations."""
        out = Path(directory) / self.name()
        results = Result.deserialize(
            reconcile_journal(out),
            sebs_client.cache_client,
            sebs_client.generate_logging_handlers(logging_filename),
        )
        for function in results.functions():
            begin, end = results.times()
            margin = max(0, extend_time_interval) * 60
            deployment_client.download_metrics(
                function,
                int(begin - margin),
                int(end + margin),
                results.invocations(function),
                results.metrics(function),
            )
        (out / "invocations-processed.json").write_text(serialize(results))
        self.logging.info(f"Saved provider metrics to {out / 'invocations-processed.json'}")
        summarize(out)


def summarize(directory):
    """Read local evidence; efficiency uses billed compute, not total dollar cost."""
    from statistics import mean, median

    directory = Path(directory)
    runs = json.loads((directory / "runs.json").read_text())
    tasks = json.loads((directory / "tasks.json").read_text())
    provider = directory / "invocations-processed.json"
    if not provider.exists():
        provider = directory / "invocations.json"
    native = json.loads(provider.read_text())
    invocations = {
        key: value
        for function in native["_invocations"].values()
        for key, value in function.items()
    }

    def usage(attempts):
        """Sum the billed GB-seconds, or None if billing is incomplete."""
        bills = [invocations.get(t.get("request_id"), {}).get("billing", {}) for t in attempts]
        complete = bool(attempts) and all(
            t.get("outcome") == "response"
            and b.get("_billed_time") is not None
            and b.get("_memory") is not None
            for t, b in zip(attempts, bills)
        )
        return (
            sum(b["_memory"] / 1024 * b["_billed_time"] / 1000 for b in bills) if complete else None
        )

    def temperature(attempts):
        """Classify a run as cold, warm or unknown."""
        if not attempts:
            return "unknown"
        flags = [
            invocations.get(t.get("request_id"), {})
            .get("stats", {})
            .get("cold_start", t.get("cold_start"))
            for t in attempts
        ]
        if any(flag is True for flag in flags):
            return "cold"
        return "warm" if all(flag is False for flag in flags) else "unknown"

    groups = {}
    for run in runs:
        groups.setdefault((run["query"], run["mode"], run["workers"]), []).append(run)
    summary = []
    for (query, mode, workers), records in groups.items():
        ids = {record["run_id"] for record in records}
        attempts = [task for task in tasks if task["run_id"] in ids]
        total_usage = usage(attempts)
        latencies = [r["client_s"] for r in records if "client_s" in r]
        all_valid = all(r.get("valid") is True and "client_s" in r for r in records)
        row = {
            "query": query,
            "mode": mode,
            "workers": workers,
            "runs": len(records),
            "valid": sum(r.get("valid") is True for r in records),
            "mean_s": mean(latencies) if latencies else None,
            "median_s": median(latencies) if latencies else None,
            "invocation_attempts": len(attempts),
            "billing_complete": total_usage is not None,
            "intermediate_bytes_written": sum(
                t.get("response", {}).get("result", {}).get("bytes_written", 0) for t in attempts
            ),
            "billed_GB_seconds": total_usage,
            "GB_seconds_per_query": total_usage / len(records)
            if total_usage is not None and all_valid
            else None,
        }
        temperatures = {}
        for label in ["warm", "cold", "unknown"]:
            selected = [
                r
                for r in records
                if temperature([t for t in attempts if t["run_id"] == r["run_id"]]) == label
            ]
            selected_ids = {r["run_id"] for r in selected}
            samples = [
                r["client_s"] for r in selected if r.get("valid") is True and "client_s" in r
            ]
            selected_usage = usage([t for t in attempts if t["run_id"] in selected_ids])
            temperatures[label] = {
                "runs": len(selected),
                "valid": len(samples),
                "mean_s": mean(samples) if samples else None,
                "GB_seconds_per_query": selected_usage / len(selected)
                if selected and len(samples) == len(selected) and selected_usage is not None
                else None,
            }
        row["temperature"] = temperatures
        summary.append(row)

    def compare(row, baseline):
        """Compute speedup and compute efficiency against the baseline."""
        speedup = (
            baseline["mean_s"] / row["mean_s"]
            if baseline and baseline.get("mean_s") and row.get("mean_s")
            else None
        )
        base_usage = baseline.get("GB_seconds_per_query") if baseline else None
        own_usage = row.get("GB_seconds_per_query")
        relative = own_usage / base_usage if base_usage and own_usage is not None else None
        row.update(
            speedup=speedup,
            relative_compute_usage=relative,
            compute_efficiency=speedup / relative if speedup is not None and relative else None,
        )

    for row in summary:
        baseline = next(
            (r for r in summary if r["query"] == row["query"] and r["mode"] == "single"), None
        )
        valid_baseline = baseline if baseline and baseline["valid"] == baseline["runs"] else None
        compare(row, valid_baseline if row["valid"] == row["runs"] else None)
        for label, values in row["temperature"].items():
            compare(values, baseline["temperature"][label] if baseline else None)

    def number(value, digits=3):
        """Format a number for the Markdown table."""
        return f"{value:.{digits}f}" if value is not None else "n/a"

    lines = [
        (
            "| Query | Mode | Workers | Valid | Mean s | Speedup | GB-s/query | Relative compute | "
            "Compute efficiency | Warm/cold/unknown runs |"
        ),
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in summary:
        counts = "/".join(
            str(row["temperature"][label]["runs"]) for label in ["warm", "cold", "unknown"]
        )
        lines.append(
            f"| {row['query']} | {row['mode']} | {row['workers']} | {row['valid']}/{row['runs']} | "
            f"{number(row['mean_s'])} | {number(row['speedup'], 2)} | "
            f"{number(row['GB_seconds_per_query'])} | "
            f"{number(row['relative_compute_usage'], 2)} | "
            f"{number(row['compute_efficiency'], 2)} | {counts} |"
        )
    lines.extend(
        [
            "",
            "Warm-only comparisons (a run is warm only when every task is known warm):",
            "",
            (
                "| Query | Mode | Workers | Warm runs | Mean s | Speedup | GB-s/query | Compute "
                "efficiency |"
            ),
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in summary:
        warm = row["temperature"]["warm"]
        lines.append(
            f"| {row['query']} | {row['mode']} | {row['workers']} | "
            f"{warm['valid']}/{warm['runs']} | "
            f"{number(warm['mean_s'])} | {number(warm['speedup'], 2)} | "
            f"{number(warm['GB_seconds_per_query'])} | {number(warm['compute_efficiency'], 2)} |"
        )
    note = (
        "Compute efficiency = speedup / relative billed GB-seconds per query; higher is "
        "better, baseline=1. "
        "This is a latency-compute tradeoff score, not a percentage cost saving or total "
        "dollar cost. "
        "S3, invocation charges, storage and coordinator costs are excluded. "
        "Cold means at least one task reported cold; it does not mean all tasks were cold. "
        "Incomplete billing/invalid runs do not yield compute efficiency. "
        "Cold-start classification does not establish identical data-cache conditions."
    )
    path = directory / "summary.json"
    path.write_text(json.dumps({"groups": summary, "cost_note": note}, indent=2) + "\n")
    (directory / "summary.md").write_text("\n".join(lines) + "\n\n" + note + "\n")
    print("\n".join(lines))
    print(note)
    print("Saved:", path, directory / "summary.md")
    return summary
