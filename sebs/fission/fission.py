# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Fission platform.

Each function has its own Fission environment, whose runtime image is the
function image: Fission's Python or Node.js environment server with the benchmark and its
dependencies. The function package only names the entry point, which is part
of the image. Functions are invoked through HTTP triggers of the router.

Fission has two executors: poolmgr specializes a pod from a pool of generic,
running environment pods on the first request, while newdeploy runs a
deployment per function that scales from zero.
"""

import base64
import time
from typing import Any, Dict, List, Optional, cast

import requests

from sebs.benchmark import Benchmark
from sebs.faas.config import Config, Resources
from sebs.faas.function import Function
from sebs.kubernetes import KubernetesConfig, KubernetesSystem
from sebs.kubernetes.container import KubernetesContainer
from sebs.kubernetes.function import KubernetesFunction
from sebs.kubernetes.triggers import HTTPTrigger

# The package source is loaded by the environment and imports the actual entry point.
ENTRY_POINT = {
    "python": b"from fission_handler import main  # noqa\n",
    "nodejs": b"module.exports = require('/sebs/fission_handler.js');\n",
}


class FissionConfig(KubernetesConfig):
    """Fission configuration.

    Attributes:
        router: URL of the Fission router
        executor: Executor type, poolmgr or newdeploy
        pool_size: Number of generic pods per environment (poolmgr)
        idle_timeout: Seconds after which idle function pods are removed
    """

    NAME = "fission"

    router: str
    executor: str
    pool_size: int
    idle_timeout: int

    @staticmethod
    def initialize(cfg: Config, dct: Dict[str, Any]) -> None:
        """Set configuration values from a dictionary.

        Args:
            cfg: Configuration to initialize
            dct: User configuration merged with cached values
        """
        KubernetesConfig.initialize(cfg, dct)
        config = cast(FissionConfig, cfg)
        config.router = dct["router"]
        config.executor = dct.get("executor", "poolmgr")
        config.pool_size = dct.get("poolSize", 3)
        config.idle_timeout = dct.get("idleTimeout", 120)
        if config.executor not in ("poolmgr", "newdeploy"):
            raise RuntimeError(f"Unknown Fission executor {config.executor}!")

    def serialize(self) -> Dict[str, Any]:
        """Serialize the configuration.

        Returns:
            Dictionary with configuration and resources
        """
        return {
            **super().serialize(),
            "router": self.router,
            "executor": self.executor,
            "poolSize": self.pool_size,
            "idleTimeout": self.idle_timeout,
        }


class FissionContainer(KubernetesContainer):
    """Function images for Fission."""

    @staticmethod
    def name() -> str:
        """Get the platform name.

        Returns:
            Platform name
        """
        return "fission"

    @staticmethod
    def typename() -> str:
        """Get the type name.

        Returns:
            Type name
        """
        return "Fission.Container"


class Fission(KubernetesSystem):
    """Fission platform."""

    _config: FissionConfig
    CONTAINER_TYPE = FissionContainer
    # Fission's function timeout also covers the start of a pod on a cold start,
    # unlike the function timeout of SeBS.
    STARTUP_ALLOWANCE = 60

    @staticmethod
    def name() -> str:
        """Get the platform name.

        Returns:
            Platform name
        """
        return "fission"

    @staticmethod
    def typename() -> str:
        """Get the type name.

        Returns:
            Type name
        """
        return "Fission"

    @property
    def config(self) -> FissionConfig:
        """Get the Fission configuration.

        Returns:
            Fission configuration
        """
        return self._config

    def default_function_name(
        self, code_package: Benchmark, resources: Optional[Resources] = None
    ) -> str:
        """Get a function name that includes the executor type.

        Args:
            code_package: Benchmark
            resources: Resources with the resource ID

        Returns:
            Function name
        """
        name = super().default_function_name(code_package, resources)
        return f"{name}-{self.config.executor[:4]}"

    def resources(
        self, function: KubernetesFunction, code_package: Benchmark
    ) -> List[Dict[str, Any]]:
        """Get the environment, package, function, and HTTP trigger of a function.

        Args:
            function: Function
            code_package: Benchmark

        Returns:
            Fission resources
        """
        name = function.name
        ref = {"name": name, "namespace": self.config.namespace}
        memory = f"{function.config.memory}Mi"
        limits = {"requests": {"memory": memory}, "limits": {"memory": memory}}
        env = [{"name": k, "value": v} for k, v in self.envs(code_package).items()]

        def resource(kind: str, spec: Dict[str, Any]) -> Dict[str, Any]:
            """Wrap a specification into a Fission resource named after the function."""
            return {
                "apiVersion": "fission.io/v1",
                "kind": kind,
                "metadata": {"name": name, "namespace": self.config.namespace},
                "spec": spec,
            }

        environment = {
            "version": 3,  # poolsize takes effect from version 3 on
            # Fission merges this into the runtime container, named after the environment.
            "runtime": {
                "image": function.config.docker_image,
                "container": {"name": name, "env": env},
            },
            # Only poolmgr uses generic pods; newdeploy would keep them idle next to its deployment.
            "poolsize": self.config.pool_size if self.config.executor == "poolmgr" else 0,
            "resources": limits,
        }
        package = {
            "environment": ref,
            "deployment": {
                "type": "literal",
                "literal": base64.b64encode(ENTRY_POINT[code_package.language_name]).decode(),
            },
        }
        strategy = {
            "ExecutorType": self.config.executor,
            "MinScale": 0,
            "MaxScale": 1,
            "SpecializationTimeout": 120,
        }
        spec = {
            "environment": ref,
            "package": {"packageref": ref, "functionName": "main"},
            "InvokeStrategy": {"StrategyType": "execution", "ExecutionStrategy": strategy},
            "functionTimeout": function.config.timeout + self.STARTUP_ALLOWANCE,
            "idletimeout": self.config.idle_timeout,
            "resources": limits,
        }
        trigger = {
            "functionref": {"type": "name", "name": name},
            "relativeurl": f"/{name}",
            "methods": ["POST"],
        }
        return [
            resource("Environment", environment),
            {**resource("Package", package), "status": {"buildstatus": "none"}},
            resource("Function", spec),
            resource("HTTPTrigger", trigger),
        ]

    def deploy(self, function: KubernetesFunction, code_package: Benchmark) -> HTTPTrigger:
        """Create or update the Fission resources and wait until the new image is in place.

        Args:
            function: Function
            code_package: Benchmark

        Returns:
            HTTP trigger of the router
        """
        pods = ["get", "pods", "-l", f"functionName={function.name}", "-o", "name"]
        replaced = bool(self.kubectl(*pods).strip())
        for resource in self.resources(function, code_package):
            self.apply(resource)
        # The executor creates and updates the deployment asynchronously: the pool of generic
        # pods (poolmgr) or the deployment of the function (newdeploy). Until it runs the
        # new image, requests are served by the previous one.
        selector = f"environmentName={function.name},executorType={self.config.executor}"
        images = "jsonpath={.items[*].spec.template.spec.containers[*].image}"
        deadline = time.time() + 300
        while (
            function.config.docker_image
            not in self.kubectl("get", "deployment", "-l", selector, "-o", images).split()
        ):
            if time.time() > deadline:
                raise RuntimeError(f"Fission did not deploy the image of {function.name}!")
            time.sleep(0.5)
        self.kubectl("rollout", "status", "deployment", "-l", selector, "--timeout=300s")
        if self.config.executor == "poolmgr":
            # Pods specialized before an update would keep serving the old image.
            self.kubectl("delete", "pods", "-l", f"functionName={function.name}", "--wait=false")
        # The router adds the route of a new trigger asynchronously. The route accepts
        # only POST, so a GET is answered with 405 once the route exists, and 404 before.
        url = f"{self.config.router}/{function.name}"
        deadline = time.time() + 60
        while not self.has_route(url):
            if time.time() > deadline:
                raise RuntimeError(f"The Fission router has no route for {function.name}!")
            time.sleep(0.5)
        if replaced:
            # The router keeps its connection to the previous pod, which answers or fails
            # the next request while it terminates. The handler answers a probe with the
            # name of its pod and without running the benchmark; probe until a current pod
            # answers.
            names = "jsonpath={range .items[*]}{.metadata.name}={.metadata.deletionTimestamp} {end}"
            deadline = time.time() + 300
            while f"{self.probe(url)}=" not in self.kubectl(*pods[:-1], names).split():
                if time.time() > deadline:
                    raise RuntimeError(f"{function.name} does not answer after its update!")
                time.sleep(0.5)
        return HTTPTrigger(url)

    @staticmethod
    def has_route(url: str) -> bool:
        """Check if the router knows the HTTP trigger of a function.

        Args:
            url: URL of the function at the router

        Returns:
            True if the route exists
        """
        try:
            return requests.get(url, timeout=5).status_code == 405
        except requests.RequestException:
            return False

    @staticmethod
    def probe(url: str) -> Optional[str]:
        """Send a request that the function handler answers without running the benchmark.

        Args:
            url: URL of the function at the router

        Returns:
            Name of the pod that answered, or None if the request failed
        """
        try:
            response = requests.post(url, headers={"X-SeBS-Probe": "1"}, timeout=30)
            return response.text.strip() if response.status_code == 200 else None
        except requests.RequestException:
            return None

    def enforce_cold_start(self, functions: List[Function], code_package: Benchmark) -> None:
        """Wait until the functions have no pods, so that the next request is cold.

        poolmgr: the specialized pod is deleted, and the next request specializes a
        new pod from the pool. newdeploy: Fission's idle reaper scales the deployment
        to zero after idleTimeout; scaling it directly would bypass the executor,
        which then routes requests to a service without endpoints.

        Args:
            functions: Functions
            code_package: Benchmark
        """
        for func in functions:
            if self.config.executor == "poolmgr":
                self.kubectl("delete", "pods", "-l", f"functionName={func.name}", "--wait=false")
        for func in functions:
            self.wait_for_pods_deleted(
                f"functionName={func.name}", timeout=self.config.idle_timeout + 120
            )

    def remove(self, func_name: str) -> None:
        """Delete the Fission resources of a function.

        Args:
            func_name: Function name
        """
        for kind in ("httptrigger", "function", "package", "environment"):
            self.kubectl("delete", kind, func_name, "--ignore-not-found")
