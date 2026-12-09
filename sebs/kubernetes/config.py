# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Configuration shared by serverless platforms running on Kubernetes.

The platforms are self-hosted: SeBS deploys functions into an
existing cluster, using the self-hosted object and NoSQL storage. Subclasses
only set the platform name.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Type, cast

from sebs.cache import Cache
from sebs.faas.config import Config, Credentials, Resources
from sebs.storage.resources import SelfHostedResources
from sebs.utils import LoggingHandlers


class KubernetesCredentials(Credentials):
    """Empty credentials: the cluster is accessed through the kubectl configuration."""

    @staticmethod
    def deserialize(config: Dict[str, Any], cache: Cache, handlers: LoggingHandlers) -> Credentials:
        """Create empty credentials.

        Args:
            config: Unused configuration
            cache: Unused cache
            handlers: Unused logging handlers

        Returns:
            KubernetesCredentials instance
        """
        return KubernetesCredentials()

    def serialize(self) -> Dict[str, Any]:
        """Serialize credentials.

        Returns:
            Empty dictionary
        """
        return {}


class KubernetesResources(SelfHostedResources):
    """Self-hosted storage resources of a Kubernetes platform."""

    @staticmethod
    def typename() -> str:
        """Get the type name of resources.

        Returns:
            Type name
        """
        return "Kubernetes.Resources"

    @staticmethod
    def initialize(res: Resources, dct: Dict[str, Any]) -> None:
        """Load the resource ID.

        Args:
            res: Resources to initialize
            dct: Serialized resources
        """
        Resources.initialize(res, dct)

    @staticmethod
    def deserialize(config: Dict[str, Any], cache: Cache, handlers: LoggingHandlers) -> Resources:
        """Unsupported: resources depend on the platform name.

        Use KubernetesConfig.deserialize instead.

        Raises:
            NotImplementedError: Always
        """
        raise NotImplementedError()

    @staticmethod
    def load(
        name: str, config: Dict[str, Any], cache: Cache, handlers: LoggingHandlers
    ) -> KubernetesResources:
        """Load resources from the user configuration and the cache.

        Args:
            name: Platform name
            config: User configuration of the platform
            cache: Cache with stored configuration
            handlers: Logging handlers

        Returns:
            Resources with the resource ID and storage configuration
        """
        ret = KubernetesResources(name)
        ret.logging_handlers = handlers
        cached_config = cache.get_config(name)
        if cached_config and "resources" in cached_config:
            KubernetesResources.initialize(ret, cached_config["resources"])
        ret._deserialize(ret, config, cached_config)
        return ret


class KubernetesConfig(Config):
    """Configuration of a serverless platform deployed on Kubernetes.

    Attributes:
        namespace: Namespace of functions
        kubectl_exec: Path to kubectl; the active kubeconfig selects the cluster
        docker_registry: Registry for function images, reachable by the cluster nodes
            under the same name, e.g., a local registry at localhost:5000
        shutdown_storage: Stop the self-hosted storage on shutdown
        experimental_manifest: Use 'docker manifest inspect' to find images
    """

    NAME = ""

    namespace: str
    kubectl_exec: str
    docker_registry: Optional[str]
    shutdown_storage: bool
    experimental_manifest: bool

    def __init__(self, resources: KubernetesResources):
        """Initialize the configuration.

        Args:
            resources: Platform resources
        """
        super().__init__(name=self.NAME)
        self._credentials = KubernetesCredentials()
        self._resources = resources

    @property
    def credentials(self) -> KubernetesCredentials:
        """Get the credentials.

        Returns:
            Empty credentials
        """
        return self._credentials

    @property
    def resources(self) -> KubernetesResources:
        """Get the resources.

        Returns:
            Platform resources
        """
        return self._resources

    @staticmethod
    def initialize(cfg: Config, dct: Dict[str, Any]) -> None:
        """Set configuration values from a dictionary.

        Args:
            cfg: Configuration to initialize
            dct: User configuration merged with cached values
        """
        config = cast(KubernetesConfig, cfg)
        config.namespace = dct.get("namespace", "default")
        config.kubectl_exec = dct.get("kubectlExec", "kubectl")
        config.docker_registry = dct.get("dockerRegistry") or None
        config.shutdown_storage = dct.get("shutdownStorage", False)
        config.experimental_manifest = dct.get("experimentalManifest", False)

    @classmethod
    def deserialize(  # type: ignore[override]
        cls: Type[KubernetesConfig],
        config: Dict[str, Any],
        cache: Cache,
        handlers: LoggingHandlers,
    ) -> KubernetesConfig:
        """Load the configuration; user values take precedence over cached ones.

        Args:
            config: User configuration of the platform
            cache: Cache with stored configuration
            handlers: Logging handlers

        Returns:
            Platform configuration
        """
        res = cls(KubernetesResources.load(cls.NAME, config, cache, handlers))
        res.logging_handlers = handlers
        cls.initialize(res, {**(cache.get_config(cls.NAME) or {}), **config})
        return res

    def serialize(self) -> Dict[str, Any]:
        """Serialize the configuration.

        Returns:
            Dictionary with configuration and resources
        """
        return {
            "name": self.NAME,
            "namespace": self.namespace,
            "kubectlExec": self.kubectl_exec,
            "dockerRegistry": self.docker_registry,
            "shutdownStorage": self.shutdown_storage,
            "experimentalManifest": self.experimental_manifest,
            "resources": self._resources.serialize(),
        }

    def update_cache(self, cache: Cache) -> None:
        """Store the configuration in the cache.

        Args:
            cache: Cache to update
        """
        for key, value in self.serialize().items():
            if key not in ("name", "resources"):
                cache.update_config(val=value, keys=[self.NAME, key])
        self.resources.update_cache(cache)
