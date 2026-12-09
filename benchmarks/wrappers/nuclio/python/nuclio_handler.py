# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Entry point of a SeBS function in the Nuclio Python runtime.

The runtime imports this module when the processor starts a worker,
which also loads the benchmark.
"""
import json

import handler

handler.load()


def handler_main(context, event):
    body = event.body
    if isinstance(body, (bytes, str)):
        body = json.loads(body or "{}")
    return handler.invoke(body, request_id=str(event.id) if event.id else None)
