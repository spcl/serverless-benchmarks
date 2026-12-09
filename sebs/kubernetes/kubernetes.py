# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Common base of serverless platforms deployed on Kubernetes.

Platforms describe functions with Kubernetes resources, which SeBS applies with
kubectl. Function images contain the benchmark code and all dependencies;
storage credentials are passed as environment variables. Subclasses implement
the platform-specific resources in `deploy` and `enforce_cold_start`.
"""

import hashlib
import json
import re
import subprocess
from abc import abstractmethod
from typing import Any, Dict, Optional, Tuple, Type, cast

import docker

from sebs.benchmark import Benchmark
from sebs.cache import Cache
from sebs.config import SeBSConfig
from sebs.experiments.config import SystemVariant
from sebs.faas import System
from sebs.faas.config import Resources
from sebs.faas.function import ExecutionResult, Function, Trigger
from sebs.kubernetes.config import KubernetesConfig
from sebs.kubernetes.container import KubernetesContainer
from sebs.kubernetes.function import KubernetesFunction, KubernetesFunctionConfig
from sebs.kubernetes.triggers import HTTPTrigger
from sebs.sebs_types import Language
from sebs.storage.resources import SelfHostedSystemResources
from sebs.storage.s3compatible import S3CompatibleStorage
from sebs.storage.scylladb import ScyllaDB
from sebs.utils import LoggingHandlers


class KubernetesSystem(System):
    """Serverless platform whose functions are Kubernetes resources."""

    _config: KubernetesConfig
    CONTAINER_TYPE: Type[KubernetesContainer]

    def __init__(
        self,
        system_config: SeBSConfig,
        config: KubernetesConfig,
        cache_client: Cache,
        docker_client: docker.client.DockerClient,
        logger_handlers: LoggingHandlers,
    ):
        """Initialize the platform.

        Args:
            system_config: SeBS configuration
            config: Platform configuration
            cache_client: Cache client
            docker_client: Docker client
            logger_handlers: Logging handlers
        """
        super().__init__(
            system_config,
            cache_client,
            docker_client,
            SelfHostedSystemResources(
                self.name(), config, cache_client, docker_client, logger_handlers
            ),
        )
        self._config = config
        self.logging_handlers = logger_handlers
        self._container_client = self.CONTAINER_TYPE(system_config, config, docker_client)

    def initialize(
        self, config: Dict[str, str] = {}, resource_prefix: Optional[str] = None, quiet=False
    ):
        """Select or create the resource ID.

        Args:
            config: Unused
            resource_prefix: Prefix of the resource ID
            quiet: Suppress logging
        """
        self.initialize_resources(select_prefix=resource_prefix, quiet=quiet)

    @property
    def config(self) -> KubernetesConfig:
        """Get the platform configuration.

        Returns:
            Platform configuration
        """
        return self._config

    @property
    def container_client(self) -> KubernetesContainer:
        """Get the image builder.

        Returns:
            Image builder of the platform
        """
        return self._container_client

    @staticmethod
    def function_type() -> Type[Function]:
        """Get the function type.

        Returns:
            KubernetesFunction
        """
        return KubernetesFunction

    def shutdown(self) -> None:
        """Stop the self-hosted storage if configured."""
        if self.config.shutdown_storage:
            if self.config.resources.storage_config:
                cast(S3CompatibleStorage, self.system_resources.get_storage()).stop()
            if self.config.resources.nosql_storage_config:
                cast(ScyllaDB, self.system_resources.get_nosql_storage()).stop()
        super().shutdown()

    def kubectl(self, *args: str, stdin: Optional[str] = None) -> str:
        """Run kubectl in the namespace of functions.

        Args:
            args: kubectl arguments
            stdin: Input of the command

        Returns:
            Standard output

        Raises:
            RuntimeError: If kubectl fails
        """
        cmd = [self.config.kubectl_exec, "-n", self.config.namespace, *args]
        try:
            ret = subprocess.run(cmd, input=stdin, capture_output=True, text=True, check=True)
        except FileNotFoundError:
            raise RuntimeError(f"Cannot run kubectl at {self.config.kubectl_exec}!")
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"kubectl {' '.join(args)} failed: {e.stderr.strip()}")
        return ret.stdout

    def apply(self, resource: Dict[str, Any]) -> None:
        """Create or update a Kubernetes resource.

        Args:
            resource: Resource definition
        """
        self.kubectl("apply", "-f", "-", stdin=json.dumps(resource))

    def package_code(
        self,
        directory: str,
        language: Language,
        language_version: str,
        architecture: str,
        benchmark: str,
        is_cached: bool,
    ) -> Tuple[str, float]:
        """Code packages are not supported; functions are deployed as images.

        Raises:
            RuntimeError: Always
        """
        raise RuntimeError(f"{self.name()} supports only container deployments!")

    def envs(self, code_package: Benchmark) -> Dict[str, str]:
        """Get environment variables with storage configuration for a function.

        Args:
            code_package: Benchmark

        Returns:
            Environment variables
        """
        envs: Dict[str, str] = {}
        if code_package.uses_storage:
            storage = cast(S3CompatibleStorage, self.system_resources.get_storage())
            envs.update(storage.config.envs())
        if code_package.uses_nosql:
            nosql = cast(ScyllaDB, self.system_resources.get_nosql_storage())
            envs.update(nosql.envs())
            for name, table in nosql.get_tables(code_package.benchmark).items():
                envs[f"NOSQL_STORAGE_TABLE_{name}"] = table
        return envs

    def image_digest(self, image_uri: str) -> str:
        """Pin an image to the digest of its pushed version.

        SeBS pushes rebuilt images under the same tag. Nodes keep pulled images,
        so a function deployed by tag can keep running the old code.

        Args:
            image_uri: Image with a tag

        Returns:
            Image with a digest, or the tagged image if the digest is unknown
        """
        repository = image_uri.rsplit(":", 1)[0]
        try:
            digests = self.docker_client.images.get(image_uri).attrs.get("RepoDigests", [])
        except docker.errors.ImageNotFound:
            digests = []
        digest = next((d for d in digests if d.startswith(f"{repository}@")), None)
        if digest is None:
            self.logging.warning(f"Unknown digest of {image_uri}, deploying by tag.")
        return digest or image_uri

    @abstractmethod
    def deploy(self, function: KubernetesFunction, code_package: Benchmark) -> HTTPTrigger:
        """Create or update the platform resources of a function and wait until it is ready.

        Args:
            function: Function with the image in its configuration
            code_package: Benchmark

        Returns:
            HTTP trigger of the function
        """
        pass

    def create_function(
        self,
        code_package: Benchmark,
        func_name: str,
        system_variant: SystemVariant,
        container_uri: Optional[str],
    ) -> KubernetesFunction:
        """Deploy a new function; an existing one with the same name is updated.

        Args:
            code_package: Benchmark
            func_name: Function name
            system_variant: Deployment variant, must be container
            container_uri: Function image

        Returns:
            Deployed function with an HTTP trigger
        """
        if not system_variant.is_container or container_uri is None:
            raise RuntimeError(f"{self.name()} supports only container deployments!")
        cfg = KubernetesFunctionConfig.from_benchmark(code_package)
        cfg.docker_image = self.image_digest(container_uri)
        if code_package.uses_storage:
            cfg.object_storage = cast(
                S3CompatibleStorage, self.system_resources.get_storage()
            ).config
        if code_package.uses_nosql:
            cfg.nosql_storage = cast(ScyllaDB, self.system_resources.get_nosql_storage()).config
        cfg.platform = self.platform_settings()
        function = KubernetesFunction(code_package.benchmark, func_name, code_package.hash, cfg)
        self.logging.info(f"Deploying function {func_name} with image {cfg.docker_image}.")
        trigger = self.deploy(function, code_package)
        trigger.logging_handlers = self.logging_handlers
        function.add_trigger(trigger)
        return function

    def update_function(
        self,
        function: Function,
        code_package: Benchmark,
        system_variant: SystemVariant,
        container_uri: Optional[str],
    ) -> None:
        """Deploy a new image of the function.

        Args:
            function: Function to update
            code_package: Benchmark
            system_variant: Deployment variant, must be container
            container_uri: New function image
        """
        if not system_variant.is_container or container_uri is None:
            raise RuntimeError(f"{self.name()} supports only container deployments!")
        func = cast(KubernetesFunction, function)
        func.config.docker_image = self.image_digest(container_uri)
        self.redeploy(func, code_package)

    def update_function_configuration(self, function: Function, code_package: Benchmark) -> None:
        """Apply changed memory, timeout, or storage settings.

        Args:
            function: Function to update
            code_package: Benchmark
        """
        self.redeploy(cast(KubernetesFunction, function), code_package)

    def redeploy(self, function: KubernetesFunction, code_package: Benchmark) -> None:
        """Deploy an existing function and replace its trigger.

        The endpoint can change with the platform configuration, e.g., the ingress
        or the node port.

        Args:
            function: Function
            code_package: Benchmark
        """
        trigger = self.deploy(function, code_package)
        trigger.logging_handlers = self.logging_handlers
        function.replace_trigger(trigger)

    def platform_settings(self) -> Dict[str, Any]:
        """Get the platform configuration that a deployed function depends on.

        Returns:
            Platform configuration without resources, and the address of the cluster
        """
        settings = {k: v for k, v in self.config.serialize().items() if k != "resources"}
        # kubectl selects the cluster; functions cached for another cluster are redeployed.
        server = "jsonpath={.clusters[0].cluster.server}"
        settings["cluster"] = self.kubectl("config", "view", "--minify", "-o", server)
        return settings

    def is_configuration_changed(self, cached_function: Function, benchmark: Benchmark) -> bool:
        """Check if the function settings, the platform settings, or the storage changed.

        Args:
            cached_function: Cached function
            benchmark: Benchmark

        Returns:
            True if the function must be updated
        """
        changed = super().is_configuration_changed(cached_function, benchmark)
        function = cast(KubernetesFunction, cached_function)
        settings = self.platform_settings()
        if function.config.platform != settings:
            function.config.platform = settings
            changed = True
        if benchmark.uses_storage:
            storage = cast(S3CompatibleStorage, self.system_resources.get_storage())
            if function.config.object_storage != storage.config:
                function.config.object_storage = storage.config
                changed = True
        if benchmark.uses_nosql:
            nosql = cast(ScyllaDB, self.system_resources.get_nosql_storage())
            if function.config.nosql_storage != nosql.config:
                function.config.nosql_storage = nosql.config
                changed = True
        return changed

    def default_function_name(
        self, code_package: Benchmark, resources: Optional[Resources] = None
    ) -> str:
        """Get a function name that is a valid Kubernetes resource name.

        Args:
            code_package: Benchmark
            resources: Resources with the resource ID

        Returns:
            Function name, e.g., sebs-abcd1234-110-dynamic-html-python-3-11
        """
        resource_id = resources.resources_id if resources else self.config.resources.resources_id
        name = (
            f"sebs-{resource_id}-{code_package.benchmark}-"
            f"{code_package.language_name}-{code_package.language_version}"
        )
        name = re.sub(r"[^a-z0-9-]", "-", name.lower())
        # Leave room for suffixes of derived resources, such as Knative revisions.
        # A hash of the full name keeps truncated names unique, e.g., across versions.
        if len(name) > 50:
            name = f"{name[:43].rstrip('-')}-{hashlib.sha1(name.encode()).hexdigest()[:6]}"
        return name

    def create_trigger(self, function: Function, trigger_type: Trigger.TriggerType) -> Trigger:
        """Get the HTTP trigger created with the function.

        Args:
            function: Function
            trigger_type: Must be HTTP

        Returns:
            HTTP trigger
        """
        if trigger_type != Trigger.TriggerType.HTTP:
            raise RuntimeError(f"{self.name()} supports only HTTP triggers!")
        return function.triggers(Trigger.TriggerType.HTTP)[0]

    def cached_function(self, function: Function) -> None:
        """Set logging handlers of cached triggers.

        Args:
            function: Cached function
        """
        for trigger in function.triggers(Trigger.TriggerType.HTTP):
            trigger.logging_handlers = self.logging_handlers

    def download_metrics(
        self,
        function_name: str,
        start_time: int,
        end_time: int,
        requests: Dict[str, ExecutionResult],
        metrics: dict,
    ) -> None:
        """No provider metrics: all timestamps are reported by the function wrapper.

        Args:
            function_name: Function name
            start_time: Start of the experiment
            end_time: End of the experiment
            requests: Results of invocations
            metrics: Metrics to update
        """
        pass

    def delete_function(self, func_name: str, function: Dict) -> None:
        """Delete a function.

        Args:
            func_name: Function name
            function: Cached function
        """
        self.remove(func_name)

    @abstractmethod
    def remove(self, func_name: str) -> None:
        """Delete the platform resources of a function.

        Args:
            func_name: Function name
        """
        pass

    def wait_for_pods_deleted(self, selector: str, timeout: int = 120) -> None:
        """Wait until all pods matching a label selector are gone.

        Args:
            selector: Label selector
            timeout: Timeout in seconds
        """
        self.kubectl("wait", "--for=delete", "pod", "-l", selector, f"--timeout={timeout}s")

    def disable_rich_output(self) -> None:
        """Disable rich output of image builds."""
        self.container_client.disable_rich_output = True
