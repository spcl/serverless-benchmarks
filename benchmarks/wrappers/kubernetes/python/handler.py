# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Platform-independent part of the Python wrapper on Kubernetes platforms.

Besides the usual SeBS output, the wrapper reports timestamps (epoch seconds)
that split a cold invocation into stages:
  container_start: start of PID 1 in the container (clock-tick resolution, 10 ms);
                   for pods started before the request (pools), it precedes the request
  wrapper_load:    this module is imported by the platform runtime
  import_begin/import_end: loading the benchmark code and its dependencies
  request_begin:   the request reached the wrapper
  begin/end:       execution of the benchmark handler
"""
import datetime
import os
import socket
import threading
import time
import uuid

WRAPPER_LOAD = time.time()
CONTAINER_ID = str(uuid.uuid4())[0:8]

_function = None
_import = (None, None)
_cold = True
_cold_lock = threading.Lock()


def _container_start():
    try:
        with open("/proc/1/stat") as f:
            start_ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        # btime in /proc/stat is rounded to seconds; derive the exact boot time instead.
        boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        return boot + start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError):
        return None


CONTAINER_START = _container_start()


def load():
    """Import the benchmark once; runtimes call it during initialization."""
    global _function, _import
    if _function is None:
        begin = time.time()
        from function import function

        _function = function
        _import = (begin, time.time())


def invoke(event, request_id=None, request_begin=None):
    """Run the function; request_begin is the arrival time if the request waited in a queue."""
    global _cold
    request_begin = request_begin or time.time()
    # Only the first request in the process is cold, also under concurrent requests.
    with _cold_lock:
        is_cold, _cold = _cold, False
    load()
    request_id = request_id or str(uuid.uuid4())
    event["request-id"] = request_id
    event["income-timestamp"] = request_begin
    begin = datetime.datetime.now()
    ret = _function.handler(event)
    end = datetime.datetime.now()

    result = {"result": ret["result"]}
    if "measurement" in ret:
        result["measurement"] = ret["measurement"]
    return {
        "begin": begin.strftime("%s.%f"),
        "end": end.strftime("%s.%f"),
        "results_time": (end - begin) / datetime.timedelta(microseconds=1),
        "request_id": request_id,
        "is_cold": is_cold,
        "container_id": CONTAINER_ID,
        "hostname": socket.gethostname(),
        "timestamps": {
            "container_start": CONTAINER_START,
            "wrapper_load": WRAPPER_LOAD,
            "import_begin": _import[0],
            "import_end": _import[1],
            "request_begin": request_begin,
        },
        "result": result,
    }
