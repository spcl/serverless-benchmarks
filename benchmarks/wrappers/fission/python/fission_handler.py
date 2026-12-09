# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Entry point of a SeBS function in the Fission Python environment.

The environment imports this module when specializing a pod for the function,
which also loads the benchmark.
"""
import socket

from flask import request

import handler

handler.load()


def main():
    # SeBS probes the function after an update; a probe must not run the benchmark.
    if request.headers.get("X-SeBS-Probe"):
        return socket.gethostname()
    return handler.invoke(request.get_json(force=True, silent=True) or {})
