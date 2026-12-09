# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""HTTP server running a SeBS function in a Knative service."""
import json
import os
import queue
import signal
import threading
import time
import traceback
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import handler

invocations: queue.Queue = queue.Queue()


class Server(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Headers and body are written separately; with Nagle's algorithm, the body
    # waits for the delayed ACK of the headers on kept-alive connections (40 ms).
    disable_nagle_algorithm = True

    def do_POST(self):
        try:
            arrival = time.time()
            length = int(self.headers.get("Content-Length", 0))
            result: Future = Future()
            invocations.put((json.loads(self.rfile.read(length) or b"{}"), arrival, result))
            status, body = 200, result.result()
        except Exception as e:
            traceback.print_exc()
            status, body = 500, {"result": f"Error - invocation failed! Reason: {e}"}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    # Load the benchmark before listening, so that initialization
    # happens before Knative marks the container as ready.
    handler.load()
    server = ThreadingHTTPServer(("", int(os.getenv("PORT", "8080"))), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # Connections are served by threads, so an idle kept-alive connection does not
    # block others. The function runs in the main thread, one request at a time:
    # some libraries behave differently in other threads (igraph ignores the seed
    # of Python's random module there).
    # Python ignores SIGTERM as PID 1, and the pod would stay until its grace period
    # ends. Exit after the request that is running.
    signal.signal(signal.SIGTERM, lambda *_: invocations.put(None))
    while invocation := invocations.get():
        event, arrival, result = invocation
        try:
            result.set_result(handler.invoke(event, request_begin=arrival))
        except Exception as e:
            result.set_exception(e)
