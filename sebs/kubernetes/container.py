# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Function images of Kubernetes-based serverless platforms."""

from typing import Tuple

import docker

from sebs.config import SeBSConfig
from sebs.faas.container import DockerContainer
from sebs.kubernetes.config import KubernetesConfig


class KubernetesContainer(DockerContainer):
    """Builds function images and pushes them to the registry of the cluster.

    Subclasses set the platform name, which selects the Dockerfile.
    """

    def __init__(
        self,
        system_config: SeBSConfig,
        config: KubernetesConfig,
        docker_client: docker.client.DockerClient,
    ):
        """Initialize the image builder.

        Args:
            system_config: SeBS configuration
            config: Platform configuration with the registry
            docker_client: Docker client
        """
        super().__init__(system_config, docker_client, config.experimental_manifest)
        self.config = config

    def registry_name(
        self, benchmark: str, language_name: str, language_version: str, architecture: str
    ) -> Tuple[str, str, str, str]:
        """Get the registry, repository, tag, and URI of a function image.

        Args:
            benchmark: Benchmark name
            language_name: Language name
            language_version: Language version
            architecture: CPU architecture

        Returns:
            Registry name, repository name, image tag, and image URI
        """
        repository = self.system_config.docker_repository()
        registry = self.config.docker_registry
        if registry:
            repository = f"{registry}/{repository}"
        else:
            registry = "Docker Hub"
        tag = self.system_config.benchmark_image_tag(
            self.name(), benchmark, language_name, language_version, architecture
        )
        return registry, repository, tag, f"{repository}:{tag}"
