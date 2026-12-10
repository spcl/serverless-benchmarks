# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Knative Serving platform.

Each function is a Knative service running the function image. SeBS invokes
functions through the ingress (e.g., Kourier) and selects the service with the
Host header.
"""

import uuid
from typing import Any, Dict, List, cast

from sebs.benchmark import Benchmark
from sebs.faas.config import Config
from sebs.faas.function import Function
from sebs.kubernetes import KubernetesConfig, KubernetesSystem
from sebs.kubernetes.container import KubernetesContainer
from sebs.kubernetes.function import KubernetesFunction
from sebs.kubernetes.triggers import HTTPTrigger


class KnativeConfig(KubernetesConfig):
    """Knative configuration.

    Attributes:
        ingress: URL of the ingress, e.g., http://<node IP>:<Kourier node port>
        domain: Domain of Knative services (config-domain)
        container_concurrency: Maximum concurrent requests per pod; the function server
            handles one request at a time, so values other than 1 only queue in the pod
        max_scale: Maximum number of pods per function, 0 for no limit. Without a limit,
            the autoscaler adds a second pod for one stream of requests: with a
            concurrency of 1, a single request exceeds its target utilization of 70%.
    """

    NAME = "knative"

    ingress: str
    domain: str
    container_concurrency: int
    max_scale: int

    @staticmethod
    def initialize(cfg: Config, dct: Dict[str, Any]) -> None:
        """Set configuration values from a dictionary.

        Args:
            cfg: Configuration to initialize
            dct: User configuration merged with cached values
        """
        KubernetesConfig.initialize(cfg, dct)
        config = cast(KnativeConfig, cfg)
        config.ingress = dct["ingress"]
        config.domain = dct.get("domain", "sebs.local")
        config.container_concurrency = dct.get("containerConcurrency", 1)
        config.max_scale = dct.get("maxScale", 1)

    def serialize(self) -> Dict[str, Any]:
        """Serialize the configuration.

        Returns:
            Dictionary with configuration and resources
        """
        return {
            **super().serialize(),
            "ingress": self.ingress,
            "domain": self.domain,
            "containerConcurrency": self.container_concurrency,
            "maxScale": self.max_scale,
        }


class KnativeContainer(KubernetesContainer):
    """Function images for Knative."""

    @staticmethod
    def name() -> str:
        """Get the platform name.

        Returns:
            Platform name
        """
        return "knative"

    @staticmethod
    def typename() -> str:
        """Get the type name.

        Returns:
            Type name
        """
        return "Knative.Container"


class Knative(KubernetesSystem):
    """Knative Serving platform."""

    _config: KnativeConfig
    CONTAINER_TYPE = KnativeContainer
    # Changing this annotation creates a new revision; a counter could repeat
    # after perf-cost resets cold_start_counter, so the value is random.
    _revision_token = "0"
    # Knative's request timeout also covers the wait for a pod on a cold start,
    # unlike the function timeout of SeBS.
    STARTUP_ALLOWANCE = 60

    @staticmethod
    def name() -> str:
        """Get the platform name.

        Returns:
            Platform name
        """
        return "knative"

    @staticmethod
    def typename() -> str:
        """Get the type name.

        Returns:
            Type name
        """
        return "Knative"

    @property
    def config(self) -> KnativeConfig:
        """Get the Knative configuration.

        Returns:
            Knative configuration
        """
        return self._config

    def service(self, function: KubernetesFunction, code_package: Benchmark) -> Dict[str, Any]:
        """Get the Knative service of a function.

        Each revision starts without pods: the first request is a cold start
        that goes through the activator, like a request after scaling to zero.

        The autoscaler handles a request to a revision at zero at once only if it
        decided on zero pods before. For a new revision without metrics it makes no
        decision as long as it expects pods to scrape, and the first request waits
        for its next tick, up to 2 s. A target burst capacity of -1 keeps the
        activator in the path, so nothing is scraped, and the decision is zero from
        the first tick, for which deploy waits. With a concurrency of 1 the activator
        stays in the path anyway, since the default burst capacity is never reached.

        Args:
            function: Function
            code_package: Benchmark

        Returns:
            Service definition
        """
        memory = f"{function.config.memory}Mi"
        return {
            "apiVersion": "serving.knative.dev/v1",
            "kind": "Service",
            "metadata": {"name": function.name, "namespace": self.config.namespace},
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "autoscaling.knative.dev/initial-scale": "0",
                            "autoscaling.knative.dev/max-scale": str(self.config.max_scale),
                            # See the docstring: lets the autoscaler react to the
                            # first request of a new revision at once.
                            "autoscaling.knative.dev/target-burst-capacity": "-1",
                            "sebs.cold-start": self._revision_token,
                        }
                    },
                    "spec": {
                        "containerConcurrency": self.config.container_concurrency,
                        "timeoutSeconds": function.config.timeout + self.STARTUP_ALLOWANCE,
                        "containers": [
                            {
                                "image": function.config.docker_image,
                                "env": [
                                    {"name": k, "value": v}
                                    for k, v in self.envs(code_package).items()
                                ],
                                "resources": {
                                    "requests": {"memory": memory},
                                    "limits": {"memory": memory},
                                },
                            }
                        ],
                    },
                }
            },
        }

    def deploy(self, function: KubernetesFunction, code_package: Benchmark) -> HTTPTrigger:
        """Create or update the Knative service and wait until it is ready.

        Args:
            function: Function
            code_package: Benchmark

        Returns:
            HTTP trigger addressing the ingress with the service's host name
        """
        self.apply(self.service(function, code_package))
        # After an update, the service is still ready with its previous generation at first.
        service = f"ksvc/{function.name}"
        generation = self.kubectl("get", service, "-o", "jsonpath={.metadata.generation}")
        observed = f"--for=jsonpath={{.status.observedGeneration}}={generation}"
        self.kubectl("wait", service, observed, "--timeout=300s")
        self.kubectl("wait", service, "--for=condition=Ready", "--timeout=300s")
        # Until the autoscaler decided on zero pods, the first request waits for its tick.
        revision = self.kubectl("get", service, "-o", "jsonpath={.status.latestReadyRevisionName}")
        decided = "--for=jsonpath={.status.desiredScale}=0"
        self.kubectl("wait", f"podautoscaler/{revision}", decided, "--timeout=60s")
        host = f"{function.name}.{self.config.namespace}.{self.config.domain}"
        return HTTPTrigger(self.config.ingress, host)

    def enforce_cold_start(self, functions: List[Function], code_package: Benchmark) -> None:
        """Route functions to new revisions without pods.

        Once the new revision is ready, the route no longer sends requests to the
        old ones, so the next request scales the new revision from zero. Old
        revisions are deleted without waiting for their pods to drain.

        Args:
            functions: Functions
            code_package: Benchmark
        """
        self.cold_start_counter += 1
        self._revision_token = uuid.uuid4().hex[:8]
        for func in functions:
            self.redeploy(cast(KubernetesFunction, func), code_package)
            latest = self.kubectl(
                "get", "ksvc", func.name, "-o", "jsonpath={.status.latestReadyRevisionName}"
            )
            self.kubectl(
                "delete",
                "revisions",
                "-l",
                f"serving.knative.dev/service={func.name}",
                "--field-selector",
                f"metadata.name!={latest}",
                "--wait=false",
            )

    def remove(self, func_name: str) -> None:
        """Delete the Knative service.

        Args:
            func_name: Function name
        """
        self.kubectl("delete", "ksvc", func_name, "--ignore-not-found")
