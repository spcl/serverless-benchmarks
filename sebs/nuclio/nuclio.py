# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Nuclio platform.

Functions are NuclioFunction resources with a pre-built image: the benchmark,
its dependencies, and Nuclio's processor with its language wrapper. The Nuclio
controller creates a deployment and a service; SeBS invokes the function
through the node port of its HTTP trigger.

Nuclio keeps at least one replica of a function running unless scale to zero
is configured; then, cold starts happen on redeployment, not on requests.
"""

import json
import socket
import time
from typing import Any, Dict, List, cast

from sebs.benchmark import Benchmark
from sebs.faas.config import Config
from sebs.faas.function import Function
from sebs.kubernetes import KubernetesConfig, KubernetesSystem
from sebs.kubernetes.container import KubernetesContainer
from sebs.kubernetes.function import KubernetesFunction
from sebs.kubernetes.triggers import HTTPTrigger

# Nuclio runtime and "module:function" entry point of each language.
RUNTIME = {"python": "python:{}", "nodejs": "nodejs"}
HANDLER = {"python": "nuclio_handler:handler_main", "nodejs": "nuclio_handler:main"}


class NuclioConfig(KubernetesConfig):
    """Nuclio configuration.

    Attributes:
        node_address: Address of a cluster node, which exposes functions on node ports
        workers: Number of workers of the HTTP trigger, i.e., concurrent requests per replica
    """

    NAME = "nuclio"

    node_address: str
    workers: int

    @staticmethod
    def initialize(cfg: Config, dct: Dict[str, Any]) -> None:
        """Set configuration values from a dictionary.

        Args:
            cfg: Configuration to initialize
            dct: User configuration merged with cached values
        """
        KubernetesConfig.initialize(cfg, {"namespace": "nuclio", **dct})
        config = cast(NuclioConfig, cfg)
        config.node_address = dct["nodeAddress"]
        config.workers = dct.get("workers", 1)

    def serialize(self) -> Dict[str, Any]:
        """Serialize the configuration.

        Returns:
            Dictionary with configuration and resources
        """
        return {
            **super().serialize(),
            "nodeAddress": self.node_address,
            "workers": self.workers,
            # Stored with experiment results: a cold invocation is the first request of a
            # new process in a pod that is already running, i.e., without the pod start.
            "coldStart": "process",
        }


class NuclioContainer(KubernetesContainer):
    """Function images for Nuclio."""

    @staticmethod
    def name() -> str:
        """Get the platform name.

        Returns:
            Platform name
        """
        return "nuclio"

    @staticmethod
    def typename() -> str:
        """Get the type name.

        Returns:
            Type name
        """
        return "Nuclio.Container"


class Nuclio(KubernetesSystem):
    """Nuclio platform."""

    _config: NuclioConfig
    CONTAINER_TYPE = NuclioContainer

    @staticmethod
    def name() -> str:
        """Get the platform name.

        Returns:
            Platform name
        """
        return "nuclio"

    @staticmethod
    def typename() -> str:
        """Get the type name.

        Returns:
            Type name
        """
        return "Nuclio"

    @property
    def config(self) -> NuclioConfig:
        """Get the Nuclio configuration.

        Returns:
            Nuclio configuration
        """
        return self._config

    def resource(self, function: KubernetesFunction, code_package: Benchmark) -> Dict[str, Any]:
        """Get the NuclioFunction of a function.

        The state tells the controller that the image is built and the
        function can be deployed.

        Args:
            function: Function
            code_package: Benchmark

        Returns:
            NuclioFunction resource
        """
        memory = f"{function.config.memory}Mi"
        http = {
            "kind": "http",
            "numWorkers": self.config.workers,
            "attributes": {"serviceType": "NodePort"},
            "workerAvailabilityTimeoutMilliseconds": function.config.timeout * 1000,
        }
        return {
            "apiVersion": "nuclio.io/v1beta1",
            "kind": "NuclioFunction",
            "metadata": {
                "name": function.name,
                "namespace": self.config.namespace,
                "labels": {"nuclio.io/project-name": "default"},
            },
            "spec": {
                "image": function.config.docker_image,
                "runtime": RUNTIME[code_package.language_name].format(
                    code_package.language_version
                ),
                "handler": HANDLER[code_package.language_name],
                "env": [{"name": k, "value": v} for k, v in self.envs(code_package).items()],
                "resources": {"requests": {"memory": memory}, "limits": {"memory": memory}},
                "eventTimeout": f"{function.config.timeout}s",
                "minReplicas": 1,
                "maxReplicas": 1,
                "triggers": {"http": http},
                "build": {"codeEntryType": "image"},
            },
            "status": {"state": "waitingForResourceConfiguration"},
        }

    def deploy(self, function: KubernetesFunction, code_package: Benchmark) -> HTTPTrigger:
        """Create or update the NuclioFunction and wait until it is ready.

        Args:
            function: Function
            code_package: Benchmark

        Returns:
            HTTP trigger with the node port of the function
        """
        self.apply(self.resource(function, code_package))
        deadline = time.time() + 300
        while True:
            status = json.loads(
                self.kubectl("get", "nucliofunction", function.name, "-o", "jsonpath={.status}")
                or "{}"
            )
            if status.get("state") == "ready":
                break
            if status.get("state") in ("error", "unhealthy") or time.time() > deadline:
                raise RuntimeError(f"Deployment of {function.name} failed: {status}")
            time.sleep(1)
        # The node port accepts connections shortly after the function is ready.
        address = (self.config.node_address, status["httpPort"])
        while True:
            try:
                socket.create_connection(address, timeout=1).close()
                break
            except OSError:
                if time.time() > deadline:
                    raise RuntimeError(f"{function.name} is not reachable at {address}!")
                time.sleep(0.5)
        return HTTPTrigger(f"http://{address[0]}:{address[1]}")

    def enforce_cold_start(self, functions: List[Function], code_package: Benchmark) -> None:
        """Replace the pods of the functions and wait until the new ones are ready.

        The next request is the first one of a new process, but the pod is already
        running: the latency of this request does not contain the start of the pod.

        Args:
            functions: Functions
            code_package: Benchmark
        """
        self.logging.warning(
            "Nuclio functions keep one replica: cold invocations run in a new process, "
            "but their latency does not include the start of the pod."
        )
        for func in functions:
            self.kubectl("rollout", "restart", f"deployment/nuclio-{func.name}")
        for func in functions:
            self.kubectl("rollout", "status", f"deployment/nuclio-{func.name}", "--timeout=300s")

    def remove(self, func_name: str) -> None:
        """Delete the NuclioFunction; the controller removes its resources.

        Args:
            func_name: Function name
        """
        self.kubectl("delete", "nucliofunction", func_name, "--ignore-not-found")
