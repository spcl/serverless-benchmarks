# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Functions deployed on Kubernetes-based serverless platforms."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, cast

from sebs.benchmark import Benchmark
from sebs.faas.function import Function, FunctionConfig, Runtime, Trigger
from sebs.storage.config import S3CompatibleConfig, ScyllaDBConfig
from sebs.storage.resources import OBJECT_STORAGE_IMPLEMENTATIONS


@dataclass
class KubernetesFunctionConfig(FunctionConfig):
    """Configuration of a function running in a Kubernetes cluster.

    Attributes:
        docker_image: Image with the benchmark code and its dependencies
        object_storage: Object storage used by the function
        nosql_storage: NoSQL storage used by the function
        platform: Platform settings the function was deployed with
    """

    docker_image: str = ""
    object_storage: Optional[S3CompatibleConfig] = None
    nosql_storage: Optional[ScyllaDBConfig] = None
    platform: Optional[Dict[str, Any]] = None

    @staticmethod
    def deserialize(data: Dict[str, Any]) -> KubernetesFunctionConfig:
        """Deserialize the configuration.

        Args:
            data: Serialized configuration

        Returns:
            Function configuration
        """
        keys = list(KubernetesFunctionConfig.__dataclass_fields__.keys())
        data = {k: v for k, v in data.items() if k in keys}
        data["runtime"] = Runtime.deserialize(data["runtime"])
        if data.get("object_storage") is not None:
            storage_type = OBJECT_STORAGE_IMPLEMENTATIONS[data["object_storage"]["type"]]
            data["object_storage"] = storage_type.CONFIG_TYPE.deserialize(data["object_storage"])
        if data.get("nosql_storage") is not None:
            data["nosql_storage"] = ScyllaDBConfig.deserialize(data["nosql_storage"])
        return KubernetesFunctionConfig(**data)

    def serialize(self) -> Dict[str, Any]:
        """Serialize the configuration.

        Returns:
            Dictionary with all fields
        """
        return self.__dict__

    @staticmethod
    def from_benchmark(benchmark: Benchmark) -> KubernetesFunctionConfig:
        """Create the configuration from benchmark settings.

        Args:
            benchmark: Benchmark with memory, timeout, and runtime

        Returns:
            Function configuration
        """
        return super(KubernetesFunctionConfig, KubernetesFunctionConfig)._from_benchmark(
            benchmark, KubernetesFunctionConfig
        )


class KubernetesFunction(Function):
    """Function deployed on a Kubernetes-based serverless platform."""

    @property
    def config(self) -> KubernetesFunctionConfig:
        """Get the function configuration.

        Returns:
            Function configuration
        """
        return cast(KubernetesFunctionConfig, self._cfg)

    def replace_trigger(self, trigger: Trigger) -> None:
        """Replace all triggers of the trigger's type, e.g., after the endpoint changed.

        Args:
            trigger: New trigger
        """
        self._triggers[trigger.trigger_type()] = [trigger]

    @staticmethod
    def typename() -> str:
        """Get the type name of the function.

        Returns:
            Type name
        """
        return "Kubernetes.Function"

    @staticmethod
    def deserialize(cached_config: Dict[str, Any]) -> KubernetesFunction:
        """Deserialize the function and its triggers.

        Args:
            cached_config: Serialized function

        Returns:
            Function instance
        """
        from sebs.kubernetes.triggers import HTTPTrigger

        ret = KubernetesFunction(
            cached_config["benchmark"],
            cached_config["name"],
            cached_config["hash"],
            KubernetesFunctionConfig.deserialize(cached_config["config"]),
        )
        for trigger in cached_config["triggers"]:
            assert trigger["type"] == "HTTP", f"Unknown trigger type {trigger['type']}"
            ret.add_trigger(HTTPTrigger.deserialize(trigger))
        return ret
