# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Observe the lifecycle of pods with millisecond timestamps.

Timestamps stored by Kubernetes, such as creation time and container start,
have a resolution of one second. The watcher instead records the local time
when an event of the API server arrives; on a single-host cluster, this clock
is also the clock of functions and of the SeBS client.
"""

import json
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

from sebs.utils import LoggingBase

# Pod conditions recorded when they become true, in lifecycle order.
CONDITIONS = {
    "PodScheduled": "scheduled",
    "Initialized": "initialized",
    "ContainersReady": "containers_ready",
    "Ready": "ready",
}


class PodWatcher(LoggingBase):
    """Records when pods appear, change their conditions, and disappear.

    Use as a context manager around an experiment:

        with PodWatcher("kubectl", "default") as watcher:
            ...
        watcher.lifecycles("my-pod")[-1]["ready"]

    Attributes:
        pods: For each pod UID, the epoch time of the first observation of each
            lifecycle step: added, scheduled, initialized, containers_ready,
            ready, deleting, and deleted; plus the name, namespace, node, and
            labels of the pod.
    """

    def __init__(self, kubectl: str, namespace: Optional[str] = None):
        """Initialize the watcher.

        Args:
            kubectl: Path to kubectl
            namespace: Namespace to watch; all namespaces when None
        """
        super().__init__()
        self.pods: Dict[str, Dict[str, Any]] = {}
        scope = ["-n", namespace] if namespace else ["-A"]
        self._cmd = [kubectl, "get", "pods", *scope, "-w", "-o", "json", "--output-watch-events"]
        self._process: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stopped = threading.Event()

    def __enter__(self) -> "PodWatcher":
        """Start watching.

        Returns:
            The watcher
        """
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        """Stop watching.

        Args:
            args: Exception information, ignored
        """
        assert self._thread is not None
        self._stopped.set()
        # The thread may be starting the next watch; terminate until it has exited.
        while self._thread.is_alive():
            if self._process is not None:
                self._process.terminate()
            self._thread.join(timeout=0.1)

    def _watch(self) -> None:
        """Run kubectl watch; the API server closes watches after a timeout, so restart it."""
        while not self._stopped.is_set():
            self._process = subprocess.Popen(
                self._cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            self._read()
            self._process.wait()
            if not self._stopped.is_set():
                assert self._process.stderr is not None
                self.logging.warning(f"Pod watch ended, restarting: {self._process.stderr.read()}")

    def _read(self) -> None:
        """Parse the stream of watch events, one JSON document after another."""
        assert self._process is not None and self._process.stdout is not None
        decoder = json.JSONDecoder()
        buffer = ""
        for line in self._process.stdout:
            now = time.time()
            buffer += line
            try:
                event, end = decoder.raw_decode(buffer.lstrip())
            except json.JSONDecodeError:
                continue
            buffer = ""
            self._record(event, now)

    def _record(self, event: Dict[str, Any], now: float) -> None:
        """Store the first observation of each lifecycle step of a pod.

        Args:
            event: Watch event with type and pod
            now: Arrival time of the event
        """
        pod = event["object"]
        meta = pod["metadata"]
        # A deleted pod and its successor can share a name; the UID identifies one lifecycle.
        steps = self.pods.setdefault(
            meta["uid"],
            {
                "name": meta["name"],
                "namespace": meta.get("namespace"),
                "labels": meta.get("labels", {}),
            },
        )
        steps.setdefault("added", now)
        steps.setdefault("created", meta.get("creationTimestamp"))
        if pod["spec"].get("nodeName"):
            steps["node"] = pod["spec"]["nodeName"]
        for condition in pod.get("status", {}).get("conditions", []):
            if condition["status"] == "True" and condition["type"] in CONDITIONS:
                steps.setdefault(CONDITIONS[condition["type"]], now)
        if meta.get("deletionTimestamp"):
            steps.setdefault("deleting", now)
        if event["type"] == "DELETED":
            steps.setdefault("deleted", now)

    def find(self, label: str, value: str) -> List[Dict[str, Any]]:
        """Find pods by a label.

        Args:
            label: Label name
            value: Label value

        Returns:
            Records of matching pods
        """
        return [pod for pod in self.pods.values() if pod["labels"].get(label) == value]

    def lifecycles(self, name: str, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        """Find all pods that had a given name, oldest first.

        Args:
            name: Pod name
            namespace: Namespace of the pod; any namespace when None

        Returns:
            Records of matching pods
        """
        return [
            pod
            for pod in self.pods.values()
            if pod["name"] == name and namespace in (None, pod["namespace"])
        ]
