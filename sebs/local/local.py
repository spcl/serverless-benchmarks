# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Local execution platform for SeBS.

It runs serverless functions locally using Docker containers, providing a
development and testing environment that mimics serverless execution without requiring
cloud platform deployment.

The local platform provides:
- Docker-based function execution
- HTTP triggers for function invocation
- Memory profiling and measurement capabilities
- Port management for multiple concurrent functions
- Cross-platform support (Linux, macOS, Windows)

Key Classes:
    Local: Main system class implementing the local execution platform
"""

import os
import requests
import shutil
import time
from typing import cast, Dict, List, Optional, Type, Tuple  # noqa
from datetime import datetime
import subprocess
import socket

import docker

from sebs.cache import Cache
from sebs.config import SeBSConfig
from sebs.experiments.config import SystemVariant
from sebs.storage.resources import SelfHostedSystemResources
from sebs.utils import LoggingHandlers, docker_architecture, host_architecture, is_linux
from sebs.local.config import LocalConfig
from sebs.local.function import LocalFunction
from sebs.faas.function import Function, FunctionConfig, ExecutionResult, Trigger
from sebs.faas.system import System
from sebs.faas.config import Resources
from sebs.benchmark import Benchmark
from sebs.sebs_types import Language


class Local(System):
    """Local execution platform implementation.

    Attributes:
        DEFAULT_PORT: Default port number for function containers (9000)
        _config: Local platform configuration
        _remove_containers: Whether to automatically remove containers after use
        _memory_measurement_path: Path to memory measurement file
        _measure_interval: Interval for memory measurements (-1 disables)
    """

    DEFAULT_PORT = 9000
    # Seconds to wait for the function server to start
    STARTUP_TIMEOUT = 30

    @staticmethod
    def name() -> str:
        """Get the platform name.

        Returns:
            str: Platform name "local"
        """
        return "local"

    @staticmethod
    def typename() -> str:
        """Get the platform type name.

        Returns:
            str: Type name "Local"
        """
        return "Local"

    @staticmethod
    def function_type() -> "Type[Function]":
        """Get the function type for this platform.

        Returns:
            Type[Function]: LocalFunction class
        """
        return LocalFunction

    @property
    def config(self) -> LocalConfig:
        """Get the local platform configuration.

        Returns:
            LocalConfig: The platform configuration
        """
        return self._config

    @property
    def remove_containers(self) -> bool:
        """Get whether containers are automatically removed.

        Returns:
            bool: True if containers are removed after use
        """
        return self._remove_containers

    @remove_containers.setter
    def remove_containers(self, val: bool) -> None:
        """Set whether containers are automatically removed.

        Args:
            val: Whether to remove containers after use
        """
        self._remove_containers = val

    @property
    def measure_interval(self) -> int:
        """Get the memory measurement interval.

        Returns:
            int: Measurement interval in milliseconds, -1 if disabled
        """
        return self._measure_interval

    @property
    def measurements_enabled(self) -> bool:
        """Check if memory measurements are enabled.

        Returns:
            bool: True if measurements are enabled
        """
        return self._measure_interval > -1

    @property
    def measurement_path(self) -> Optional[str]:
        """Get the path to the memory measurement file.

        Returns:
            Optional[str]: Path to measurement file, or None if not set
        """
        return self._memory_measurement_path

    def __init__(
        self,
        sebs_config: SeBSConfig,
        config: LocalConfig,
        cache_client: Cache,
        docker_client: docker.client.DockerClient,
        logger_handlers: LoggingHandlers,
    ):
        """Initialize the local execution platform.

        Args:
            sebs_config: Global SeBS configuration
            config: Local platform configuration
            cache_client: Cache client for storing artifacts
            docker_client: Docker client for container management
            logger_handlers: Logging handlers for output
        """
        super().__init__(
            sebs_config,
            cache_client,
            docker_client,
            SelfHostedSystemResources(
                "local", config, cache_client, docker_client, logger_handlers
            ),
        )
        self.logging_handlers = logger_handlers
        self._config = config
        self._remove_containers = True
        self._memory_measurement_path: Optional[str] = None
        # disable external measurements
        self._measure_interval = -1

        self.initialize_resources(select_prefix="local")

    def shutdown(self) -> None:
        """Shut down the local platform.

        Performs cleanup operations including shutting down any storage instances.
        """
        super().shutdown()

    def package_code(
        self,
        directory: str,
        language: Language,
        language_version: str,
        architecture: str,
        benchmark: str,
        is_cached: bool,
    ) -> Tuple[str, float]:
        """Package function code for local execution.

        Creates a compatible code package structure for local execution that
        maintains compatibility across cloud providers. Reorganizes files into
        a module structure to handle relative imports properly.

        The packaging creates this structure:
        - function/
          - function.py
          - storage.py
          - resources/
        - handler.py

        Args:
            directory: Directory containing the function code
            language: Programming language (e.g., "python", "nodejs")
            language_version: Language version (e.g., "3.11", "20")
            architecture: Target architecture; must match the host's, since local
                containers run natively (a mismatch is reported as a warning)
            benchmark: Benchmark name
            is_cached: Whether the package is from cache

        Returns:
            Tuple[str, int]: (package_path, size_bytes)
        """

        # Function containers run on the Docker daemon's architecture, which can differ
        # from this process', e.g., for x86 Python under Rosetta on Apple Silicon.
        docker_arch = docker_architecture(self._docker_client)
        python_arch = host_architecture()
        running_on = f"Running on platform {docker_arch}"
        if python_arch != docker_arch:
            running_on += f", emulated as {python_arch}"
        if architecture != docker_arch:
            self.logging.warning(
                f"{running_on}. Packaging for {architecture}, but local functions run on "
                f"{docker_arch}: set the experiment's architecture to {docker_arch}, "
                "or dependencies with native code may not load."
            )
        elif python_arch != docker_arch:
            self.logging.info(f"{running_on}.")

        CONFIG_FILES = {
            "python": ["handler.py", "requirements.txt", ".python_packages"],
            "nodejs": ["handler.js", "package.json", "node_modules"],
        }
        package_config = CONFIG_FILES[language]
        function_dir = os.path.join(directory, "function")
        os.makedirs(function_dir)
        # move all files to 'function' except handler.py
        for file in os.listdir(directory):
            if file not in package_config:
                file = os.path.join(directory, file)
                shutil.move(file, function_dir)

        bytes_size = os.path.getsize(directory)
        mbytes = bytes_size / 1024.0 / 1024.0
        self.logging.info("Function size {:2f} MB".format(mbytes))

        return directory, bytes_size

    def _release_port(self, func: LocalFunction) -> None:
        """Return the host port of a stopped function container to the pool.

        Only non-Linux systems publish function containers on host ports.

        Args:
            func: Function whose container was stopped
        """
        if not is_linux():
            self.config.resources.allocated_ports.discard(func.port)

    def _release_stale_ports(self) -> None:
        """Release allocated ports that no running container publishes.

        Ports remain allocated when containers are stopped outside of this
        deployment client, e.g., with 'sebs local stop', or when SeBS exits
        without stopping them. Allocated ports are stored in the cache, so they
        would otherwise never become available again.
        """
        published = set()
        for container in self._docker_client.containers.list():
            for bindings in (container.ports or {}).values():
                for binding in bindings or []:
                    published.add(int(binding["HostPort"]))
        stale = self.config.resources.allocated_ports - published
        if stale:
            self.logging.info(f"Releasing ports of stopped containers: {sorted(stale)}")
            self.config.resources.allocated_ports.difference_update(stale)

    def _start_container(
        self, code_package: Benchmark, func_name: str, func: Optional[LocalFunction]
    ) -> LocalFunction:
        """Start a Docker container for function execution.

        Creates and starts a Docker container running the function code. Handles
        port allocation, environment setup, volume mounting, and health checking.
        Optionally starts memory measurement processes.

        Args:
            code_package: Benchmark code package to deploy
            func_name: Name of the function
            func: Optional existing function to update (for restarts)

        Returns:
            LocalFunction: Running function instance

        Raises:
            RuntimeError: If port allocation fails or container won't start
        """

        variant = code_package.language_variant
        language_version = code_package.language_version
        if variant != "default":
            language_version = f"{variant}.{language_version}"
        container_name = self._system_config.docker_image_name(
            self.name(), "run", code_package.language_name, language_version
        )

        environment = {
            "CONTAINER_UID": str(os.getuid()),
            "CONTAINER_GID": str(os.getgid()),
            "CONTAINER_USER": self._system_config.username(self.name(), code_package.language_name),
        }
        # Function containers share the Docker bridge with the storage containers,
        # so they use the internal addresses.
        if self.config.resources.storage_config:
            storage_envs = self.config.resources.storage_config.envs(external=False)
            environment = {**storage_envs, **environment}

        if code_package.uses_sql:
            environment.update(self.system_resources.get_sql_storage().envs(external=False))

        if code_package.uses_nosql:
            nosql_storage = self.system_resources.get_nosql_storage()
            environment = {**environment, **nosql_storage.envs(external=False)}

            for original_name, actual_name in nosql_storage.get_tables(
                code_package.benchmark
            ).items():
                environment[f"NOSQL_STORAGE_TABLE_{original_name}"] = actual_name

        # FIXME: make CPUs configurable
        # FIXME: configure memory
        # FIXME: configure timeout
        # cpuset_cpus=cpuset,
        # required to access perf counters
        # alternative: use custom seccomp profile
        container_kwargs = {
            "image": container_name,
            "command": f"/bin/bash /sebs/run_server.sh {self.DEFAULT_PORT}",
            "volumes": {code_package.code_location: {"bind": "/function", "mode": "ro"}},
            "environment": environment,
            "privileged": True,
            "security_opt": ["seccomp:unconfined"],
            "network_mode": "bridge",
            "remove": self.remove_containers,
            "stdout": True,
            "stderr": True,
            "detach": True,
            # "tty": True,
        }

        # If SeBS is running on non-linux platforms,
        # container port must be mapped to host port to make it reachable
        # Check if the system is NOT Linux or that it is WSL
        port = self.DEFAULT_PORT
        if not is_linux():
            self._release_stale_ports()
            port_found = False
            for p in range(self.DEFAULT_PORT, self.DEFAULT_PORT + 1000):
                # check no container has been deployed on docker's port p
                if p not in self.config.resources.allocated_ports:
                    # check if port p on the host is free
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        try:
                            s.bind(("127.0.0.1", p))
                            # The port is available
                            port = p
                            port_found = True
                            self.config.resources.allocated_ports.add(p)
                            break
                        except socket.error:
                            # The port is already in use
                            continue

            if not port_found:
                raise RuntimeError(
                    f"Failed to allocate port for container: No ports available between "
                    f"{self.DEFAULT_PORT} and {self.DEFAULT_PORT + 999}"
                )

            container_kwargs["command"] = f"/bin/bash /sebs/run_server.sh {port}"
            container_kwargs["ports"] = {f"{port}/tcp": port}

        container = self._docker_client.containers.run(**container_kwargs)  # type: ignore

        pid: Optional[int] = None
        if self.measurements_enabled and self._memory_measurement_path is not None:
            # launch subprocess to measure memory
            proc = subprocess.Popen(
                [
                    "python3",
                    "./sebs/local/measureMem.py",
                    "--container-id",
                    container.id,
                    "--measure-interval",
                    str(self._measure_interval),
                    "--measurement-file",
                    self._memory_measurement_path,
                ]
            )
            pid = proc.pid

        if func is None:
            function_cfg = FunctionConfig.from_benchmark(code_package)
            func = LocalFunction(
                container,
                port,
                func_name,
                code_package.benchmark,
                code_package.hash,
                function_cfg,
                pid,
            )
        else:
            func.set_container(container, port)
            func._measurement_pid = pid

        # Wait until server starts; emulated containers (e.g., x64 on arm64) start slower.
        max_attempts = int(Local.STARTUP_TIMEOUT / 0.25)
        attempts = 0
        while attempts < max_attempts:
            try:
                requests.get(f"http://{func.url}/alive")
                break
            except requests.exceptions.ConnectionError:
                time.sleep(0.25)
                attempts += 1

        if attempts == max_attempts:

            self.logging.error(
                f"Couldn't start {func_name} function at container "
                f"{container.id} , running on {func.url}"
            )

            if self.remove_containers:
                self.logging.error(
                    "Container is set to be removed, no logs available; if the error "
                    "persists, run function deployment without container removal."
                )
                raise RuntimeError(
                    f"Couldn't start {func_name} function at container {container.id}."
                )

            assert code_package.code_location
            output_filename = os.path.join(
                code_package.code_location,
                f"container_logs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt",
            )
            try:
                # timestamps=True adds the log time to each line
                # tail='all' ensures we get the full history
                logs = container.logs(
                    stdout=True, stderr=True, stream=False, timestamps=True
                ).decode("utf-8")

                with open(output_filename, "w") as f:
                    f.write("=" * 50 + "\n")
                    f.write(f"ID:   {container.id}\n")
                    f.write("=" * 50 + "\n\n")
                    f.write(logs)

            except Exception as e:
                self.logging.error(f"Error retrieving logs for container '{container.id}': {e}")

            raise RuntimeError(
                f"Couldn't start {func_name} function at container "
                f"{container.id}, check logs in: {output_filename}."
            )

        self.logging.info(
            f"Started {func_name} function at container {container.id} , running on {func._url}"
        )

        return func

    def create_function(
        self,
        code_package: Benchmark,
        func_name: str,
        system_variant: SystemVariant,
        container_uri: str | None,
    ) -> "LocalFunction":
        """Create a new function deployment. In practice, it starts a new Docker container.

        Args:
            code_package: Benchmark code package to deploy
            func_name: Name for the function
            system_variant: Selected deployment variant
            container_uri: Container URI (unused for local)

        Returns:
            LocalFunction: Created function instance

        Raises:
            NotImplementedError: If container deployment is requested
        """
        if system_variant.is_container:
            raise NotImplementedError("Container deployment is not supported in Local")
        return self._start_container(code_package, func_name, None)

    def update_function(
        self,
        function: Function,
        code_package: Benchmark,
        system_variant: SystemVariant,
        container_uri: str | None,
    ) -> None:
        """Update an existing function with new code.

        Stops the existing container and starts a new one with updated code.

        Args:
            function: Existing function to update
            code_package: New benchmark code package
            system_variant: Selected deployment variant
            container_uri: Container URI (unused)
        """
        if system_variant.is_container:
            raise NotImplementedError("Container deployment is not supported in Local")

        func = cast(LocalFunction, function)
        func.stop()
        self._release_port(func)
        self.logging.info("Allocating a new function container with updated code")
        self._start_container(code_package, function.name, func)

    def create_trigger(self, func: Function, trigger_type: Trigger.TriggerType) -> Trigger:
        """Create a trigger for function invocation.

        For local functions, only HTTP triggers are supported.

        Args:
            func: Function to create trigger for
            trigger_type: Type of trigger to create

        Returns:
            Trigger: Created trigger instance

        Raises:
            RuntimeError: If trigger type is not HTTP
        """
        from sebs.local.function import HTTPTrigger

        function = cast(LocalFunction, func)
        if trigger_type == Trigger.TriggerType.HTTP:
            trigger = HTTPTrigger(function._url)
            trigger.logging_handlers = self.logging_handlers
        else:
            raise RuntimeError("Not supported!")

        function.add_trigger(trigger)
        self.cache_client.update_function(function)
        return trigger

    def cached_function(self, function: Function) -> None:
        """Handle cached function setup.

        For local functions, no special handling is needed for cached functions.

        Args:
            function: Cached function instance
        """
        pass

    def is_configuration_changed(self, cached_function: Function, benchmark: Benchmark) -> bool:
        """Check the configuration, including the SQL settings of the container."""
        changed = super().is_configuration_changed(cached_function, benchmark)
        if benchmark.uses_sql:
            expected = self.system_resources.get_sql_storage().envs(external=False)
            container = cast(LocalFunction, cached_function).container
            container.reload()
            current = dict(
                value.split("=", 1)
                for value in container.attrs.get("Config", {}).get("Env", [])
                if "=" in value
            )
            changed = changed or any(current.get(key) != value for key, value in expected.items())
        return changed

    def can_reuse_cached_function(
        self, cached_function: Function, benchmark: Benchmark
    ) -> Optional[str]:
        """Check whether the container of a cached function is still running.

        A cached function can point to a stopped container, e.g., when replacing
        the container failed and containers are not removed automatically.

        Args:
            cached_function: Cached function selected from SeBS cache.
            benchmark: Benchmark requesting the function.

        Returns:
            str: if the function container is not running, None otherwise.
        """
        container = cast(LocalFunction, cached_function).container
        # The status is a snapshot from the last reload.
        try:
            container.reload()
        except docker.errors.NotFound:
            return f"container {container.short_id} no longer exists"
        if container.status != "running":
            return f"container {container.short_id} is not running (status: {container.status})"
        return None

    def update_function_configuration(self, function: Function, code_package: Benchmark) -> None:
        """Update function configuration.

        Args:
            function: Function to update
            code_package: Benchmark code package

        Raises:
            RuntimeError: Always raised as configuration updates are not supported
        """
        if code_package.uses_sql:
            self.update_function(
                function, code_package, code_package.system_variant, code_package.container_uri
            )
            return
        self.logging.error("Updating function configuration of local deployment is not supported")
        raise RuntimeError("Updating function configuration of local deployment is not supported")

    def download_metrics(
        self,
        function_name: str,
        start_time: int,
        end_time: int,
        requests: Dict[str, ExecutionResult],
        metrics: dict,
    ) -> None:
        """Download execution metrics.

        For local execution, metrics are not available from the platform.

        Args:
            function_name: Name of the function
            start_time: Start time for metrics collection
            end_time: End time for metrics collection
            requests: Execution requests to collect metrics for
            metrics: Dictionary to store collected metrics
        """
        pass

    def enforce_cold_start(self, functions: List[Function], code_package: Benchmark) -> None:
        """Enforce cold start for functions by replacing their containers.

        The next invocation runs in a new server process that imports the function again.
        A new container also picks up the current container settings.

        Args:
            functions: List of functions to enforce cold start on
            code_package: Benchmark code package
        """
        for func in functions:
            local_func = cast(LocalFunction, func)
            local_func.stop()
            self._release_port(local_func)
            self._start_container(code_package, local_func.name, local_func)
            self.cache_client.update_function(local_func)
        self.logging.info("Finished restarting containers enforcing cold starts.")

    @staticmethod
    def default_function_name(
        code_package: Benchmark, resources: Optional[Resources] = None
    ) -> str:
        """Generate default function name.

        Creates a standardized function name based on the code package and resources.

        Args:
            code_package: Benchmark code package
            resources: Optional resources instance for ID inclusion

        Returns:
            str: Generated function name
        """
        # Create function name
        if resources is not None:
            func_name = "sebs-{}-{}-{}-{}".format(
                resources.resources_id,
                code_package.benchmark,
                code_package.language_name,
                code_package.language_version,
            )
        else:
            func_name = "sebd-{}-{}-{}".format(
                code_package.benchmark,
                code_package.language_name,
                code_package.language_version,
            )
        return func_name

    @staticmethod
    def format_function_name(func_name: str) -> str:
        """Format function name for platform requirements.

        For local execution, no formatting is needed.

        Args:
            func_name: Function name to format

        Returns:
            str: Formatted function name (unchanged for local)
        """
        return func_name

    def start_measurements(self, measure_interval: int) -> Optional[str]:
        """Start memory measurements for function containers.

        Creates a temporary file for storing memory measurements and enables
        measurement collection at the specified interval.

        Args:
            measure_interval: Measurement interval in milliseconds

        Returns:
            Optional[str]: Path to measurement file, or None if measurements disabled
        """
        self._measure_interval = measure_interval

        if not self.measurements_enabled:
            return None

        # initialize an empty file for measurements to be written to
        import tempfile
        from pathlib import Path

        fd, self._memory_measurement_path = tempfile.mkstemp()
        Path(self._memory_measurement_path).touch()
        os.close(fd)

        return self._memory_measurement_path
