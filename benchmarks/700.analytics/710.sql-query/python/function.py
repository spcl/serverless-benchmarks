# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
import datetime
import decimal
import json
import math
import os
import re
import resource
import shutil
import tempfile
import time

import duckdb

from . import queries
from . import storage

client = storage.storage.get_instance()

# extensions are bundled by package.sh
EXTENSION_DIR = os.path.join(os.path.dirname(os.path.dirname(duckdb.__file__)), "duckdb_extensions")
# headroom for memory DuckDB does not track
MEMORY_LIMIT_FRACTION = 0.75
# request values end up in SQL statements and S3 keys
BUCKET_PATTERN = re.compile(r"sebs-benchmarks-[a-z0-9._-]+")
KEY_PATTERN = re.compile(r"[A-Za-z0-9._=/-]+")


def validate_event(event):
    if event.get("access_mode", "httpfs") not in ("httpfs", "azure", "download"):
        raise ValueError("Unsupported access mode")
    bucket = event["bucket"]
    if not BUCKET_PATTERN.fullmatch(bucket["bucket"]):
        raise ValueError("Invalid bucket name")
    if not KEY_PATTERN.fullmatch(bucket["output"]):
        raise ValueError("Invalid output prefix")

    selected = event.get("queries")
    if not isinstance(selected, list) or not selected:
        raise ValueError("Queries must be a non-empty list")
    if any(not isinstance(name, str) or name not in queries.QUERIES for name in selected):
        raise ValueError("Unsupported query ID")
    if len(set(selected)) != len(selected):
        raise ValueError("Duplicate query ID")

    for table, keys in event.get("tables", {}).items():
        if table not in queries.INPUT_TABLES:
            raise ValueError("Invalid table name")
        if not all(KEY_PATTERN.fullmatch(key) for key in keys):
            raise ValueError("Invalid object key")


def elapsed_us(begin):
    # monotonic clock, so that adjustments of the system clock do not affect durations
    return (time.perf_counter() - begin) * 1e6


def memory_limit_mb():
    if "AWS_LAMBDA_FUNCTION_MEMORY_SIZE" in os.environ:
        return int(os.environ["AWS_LAMBDA_FUNCTION_MEMORY_SIZE"])
    # Azure Consumption may expose cgroup v1 rather than v2.
    for filename in ["/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"]:
        try:
            with open(filename) as f:
                value = f.read().strip()
            if value != "max" and 0 < int(value) < 2**60:
                return int(value) // 2**20
        except (OSError, ValueError):
            pass
    # A query budget for the known Consumption host, not its billing memory.
    if "WEBSITE_INSTANCE_ID" in os.environ and "STORAGE_CONNECTION_STRING" in os.environ:
        return 1536
    return None


def thread_count():
    cpus = os.cpu_count()
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:
            quota, period = f.read().split()
        if quota != "max":
            cpus = min(cpus, math.ceil(int(quota) / int(period)))
    except OSError:
        pass
    return cpus


def storage_access():
    """Return the URL scheme and the DuckDB secret for direct access to storage."""
    # local functions get MINIO_*, OpenWhisk actions get MINIO_STORAGE_*
    address = os.environ.get("MINIO_ADDRESS") or os.environ.get("MINIO_STORAGE_CONNECTION_URL")
    if address:
        access_key = os.environ.get("MINIO_ACCESS_KEY") or os.environ["MINIO_STORAGE_ACCESS_KEY"]
        secret_key = os.environ.get("MINIO_SECRET_KEY") or os.environ["MINIO_STORAGE_SECRET_KEY"]
        return "s3", (
            "TYPE s3, KEY_ID '{}', SECRET '{}', ENDPOINT '{}', URL_STYLE 'path', USE_SSL false, "
            "REGION 'us-east-1'"
        ).format(access_key, secret_key, address)
    # set by SeBS on GCP, from the HMAC key of the deployment
    if "GCS_HMAC_KEY_ID" in os.environ:
        return "gs", "TYPE gcs, KEY_ID '{GCS_HMAC_KEY_ID}', SECRET '{GCS_HMAC_SECRET}'".format(
            **os.environ
        )
    if "AWS_SESSION_TOKEN" in os.environ:
        return "s3", (
            "TYPE s3, KEY_ID '{AWS_ACCESS_KEY_ID}', SECRET '{AWS_SECRET_ACCESS_KEY}', "
            "SESSION_TOKEN '{AWS_SESSION_TOKEN}', REGION '{AWS_REGION}'"
        ).format(**os.environ)
    raise RuntimeError(
        "Direct access to storage is not configured on this platform, use download mode."
    )


def azure_secret():
    connection_string = os.environ.get("STORAGE_CONNECTION_STRING")
    if not connection_string:
        raise RuntimeError("Azure access requires the SeBS STORAGE_CONNECTION_STRING setting")
    return "CONNECTION_STRING '{}'".format(connection_string.replace("'", "''"))


def connect(workdir, access_mode):
    secret = azure_secret() if access_mode == "azure" else None
    # new connection per query, otherwise warm runs read from DuckDB's cache instead of S3
    con = duckdb.connect(
        config={
            "extension_directory": EXTENSION_DIR,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "home_directory": workdir,
            "temp_directory": os.path.join(workdir, "spill"),
            "enable_external_file_cache": False,
            "threads": thread_count(),
        }
    )
    memory = memory_limit_mb()
    if memory is not None:
        con.execute("SET memory_limit='{}MB'".format(int(memory * MEMORY_LIMIT_FRACTION)))
    if access_mode == "httpfs":
        con.execute("LOAD httpfs")
        con.execute("CREATE SECRET storage ({})".format(storage_access()[1]))
    elif access_mode == "azure":
        try:
            con.execute("LOAD azure")
            # Use normal Linux CA discovery; the default static SDK transport
            # can point at a certificate path absent in Azure Functions.
            con.execute("SET azure_transport_option_type='curl'")
            con.execute("CREATE SECRET storage (TYPE azure, {})".format(secret))
        except Exception:
            con.close()
            # DuckDB errors can include the full CREATE SECRET statement.
            raise RuntimeError(
                "Azure storage initialization failed; check the bundled extension and storage setting"
            ) from None
    return con


def create_views(con, bucket, tables, access_mode, workdir):
    for table, keys in tables.items():
        if access_mode == "httpfs":
            scheme = storage_access()[0]
            paths = ["{}://{}/{}".format(scheme, bucket, key) for key in keys]
        elif access_mode == "azure":
            paths = ["az://{}/{}".format(bucket, key) for key in keys]
        else:
            paths = []
            for idx, key in enumerate(keys):
                paths.append(os.path.join(workdir, "{}-{}.parquet".format(table, idx)))
                client.download(bucket, key, paths[-1])
        con.execute("CREATE VIEW {} AS SELECT * FROM read_parquet({})".format(table, paths))


def json_value(value):
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value


def fetch_rows(con, sql):
    return [[json_value(value) for value in row] for row in con.execute(sql).fetchall()]


def run_statement(con, workdir, run):
    profile = os.path.join(workdir, "profile.json")
    con.execute("CALL enable_logging('HTTP')")
    con.execute("SET enable_profiling='json'")
    con.execute("SET profiling_output='{}'".format(profile))

    begin = time.perf_counter()
    result = run()
    query_time = elapsed_us(begin)

    # read before the next statement overwrites it
    with open(profile) as f:
        bytes_read = json.load(f)["io"]["total_bytes_read"]
    con.execute("PRAGMA disable_profiling")
    requests = dict(
        con.execute(
            "SELECT request.type, count(*) FROM duckdb_logs_parsed('HTTP') GROUP BY 1"
        ).fetchall()
    )

    return result, {
        "query_time": query_time,
        "bytes_read": bytes_read,
        "get_requests": requests.get("GET", 0),
        "head_requests": requests.get("HEAD", 0),
    }


def run_sql(bucket, tables, access_mode, execute):
    workdir = tempfile.mkdtemp()
    try:
        begin = time.perf_counter()
        con = connect(workdir, access_mode)
        connect_time = elapsed_us(begin)

        begin = time.perf_counter()
        create_views(con, bucket, tables, access_mode, workdir)
        setup_time = elapsed_us(begin)

        result, measurement = run_statement(con, workdir, lambda: execute(con, workdir))
        con.close()
        measurement.update({"connect_time": connect_time, "setup_time": setup_time})
        return result, measurement
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def run_queries(event):
    bucket = event["bucket"]["bucket"]
    access_mode = event.get("access_mode", "httpfs")
    tables = event["tables"]

    results = {}
    measurements = {}
    for name in event["queries"]:
        query_tables = {table: tables[table] for table in queries.TABLES[name]}
        results[name], measurements[name] = run_sql(
            bucket,
            query_tables,
            access_mode,
            lambda con, workdir: fetch_rows(con, queries.QUERIES[name]),
        )

    return {
        "result": {"queries": results},
        "measurement": {
            "access_mode": access_mode,
            "threads": thread_count(),
            "memory_limit_mb": memory_limit_mb(),
            "peak_rss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
            "queries": measurements,
        },
    }


def handler(event):
    validate_event(event)
    return run_queries(event)
