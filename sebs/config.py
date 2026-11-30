# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""Configuration management for SeBS (Serverless Benchmarking Suite).

This module provides configuration management functionality for the SeBS framework,
including system configuration loading, Docker image management, and deployment
setting retrieval from the systems.json configuration file.

The SeBSConfig class serves as the central configuration manager that provides
access to platform-specific settings, language configurations, and deployment
options across different cloud providers and local deployments.
"""

import json
from typing import Dict, List, Optional

from sebs.utils import get_resource_path


class SeBSConfig:
    """Central configuration manager for SeBS framework.

    This class manages all configuration settings for the SeBS benchmarking suite,
    including system configurations, Docker settings, deployment options, and
    platform-specific parameters. It loads configuration from systems.json and
    provides convenient access methods for various configuration aspects.

    Attributes:
        _system_config (Dict): The loaded system configuration from systems.json.
        _image_tag_prefix (str): Custom prefix for Docker image tags.
    """

    def __init__(self) -> None:
        """Initialize SeBSConfig by loading system configuration.

        Loads the systems.json configuration file and initializes the image tag prefix.

        Raises:
            FileNotFoundError: If systems.json configuration file is not found.
            json.JSONDecodeError: If systems.json contains invalid JSON.
        """
        config_path = get_resource_path("configs", "systems.json")
        with open(config_path, "r") as cfg:
            self._system_config = json.load(cfg)
        self._image_tag_prefix = ""

    @property
    def image_tag_prefix(self) -> str:
        """Get the current Docker image tag prefix.

        Returns:
            str: The current image tag prefix.
        """
        return self._image_tag_prefix

    @image_tag_prefix.setter
    def image_tag_prefix(self, tag: str) -> None:
        """Set the Docker image tag prefix.

        Args:
            tag (str): The prefix to use for Docker image tags.
        """
        self._image_tag_prefix = tag

    def docker_repository(self) -> str:
        """Get the Docker repository name from configuration.

        Returns:
            str: The Docker repository name configured in systems.json.
        """
        return self._system_config["general"]["docker_repository"]

    def deployment_packages(self, deployment_name: str, language_name: str) -> Dict[str, str]:
        """Get deployment packages for a specific deployment and language.
        These are packages added by SeBS to the benchmark's list of dependencies.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'python', 'nodejs').

        Returns:
            Dict[str, str]: Dictionary mapping package names to their versions.
        """
        return self._system_config[deployment_name]["languages"][language_name]["deployment"][
            "packages"
        ]

    def deployment_module_packages(
        self, deployment_name: str, language_name: str
    ) -> Dict[str, List[str]]:
        """Get deployment module packages for a specific deployment and language, e.g.,
        packages specific to object or NoSQL storage.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'python', 'nodejs').

        Returns:
            Dict[str, List[str]]: Dictionary mapping benchmark modules to the package
                specifications installed for them, e.g., "boto3==1.28.3".
        """
        return self._system_config[deployment_name]["languages"][language_name]["deployment"][
            "module_packages"
        ]

    def deployment_files(self, deployment_name: str, language_name: str) -> List[str]:
        """Get deployment files list for a specific deployment and language.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'python', 'nodejs').

        Returns:
            List[str]: List of required deployment files.
        """
        return self._system_config[deployment_name]["languages"][language_name]["deployment"][
            "files"
        ]

    def deployment_variant_environment(
        self, deployment_name: str, language_name: str, variant: str
    ) -> Dict[str, str]:
        """Get the environment variables that functions of a language variant run with.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'java').
            variant (str): Language variant (e.g., 'c2').

        Returns:
            Dict[str, str]: Environment variables, empty if the variant sets none.
        """
        deployment = self._system_config[deployment_name]["languages"][language_name]["deployment"]
        return deployment.get("variant_environment", {}).get(variant, {})

    def deployment_variant_build_properties(
        self, deployment_name: str, language_name: str, variant: str
    ) -> Dict[str, str]:
        """Get the build properties of a language variant, e.g., MSBuild properties for .NET.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'dotnet').
            variant (str): Language variant (e.g., 'r2r').

        Returns:
            Dict[str, str]: Build properties, empty if the variant sets none.
        """
        deployment = self._system_config[deployment_name]["languages"][language_name]["deployment"]
        return deployment.get("variant_build_properties", {}).get(variant, {})

    def deployment_variant_packages(
        self, deployment_name: str, language_name: str, variant: str
    ) -> Dict[str, str]:
        """Get the packages that a language variant adds to the deployment packages.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'dotnet').
            variant (str): Language variant (e.g., 'native-aot').

        Returns:
            Dict[str, str]: Package names mapped to versions, empty if the variant adds none.
        """
        deployment = self._system_config[deployment_name]["languages"][language_name]["deployment"]
        return deployment.get("variant_packages", {}).get(variant, {})

    def deployment_variant_runtime(
        self, deployment_name: str, language_name: str, variant: str
    ) -> Optional[str]:
        """Get the platform runtime that a language variant runs on instead of the default.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'dotnet').
            variant (str): Language variant (e.g., 'native-aot').

        Returns:
            Optional[str]: Runtime name (e.g., 'provided.al2023'), None for the default runtime.
        """
        deployment = self._system_config[deployment_name]["languages"][language_name]["deployment"]
        return deployment.get("variant_runtime", {}).get(variant)

    def docker_image_types(self, deployment_name: str, language_name: str) -> List[str]:
        """Get available Docker image types for a deployment and language.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'python', 'nodejs').

        Returns:
            List[str]: List of available Docker image types.
        """
        return self._system_config[deployment_name]["languages"][language_name]["images"]

    def supported_language_versions(
        self, deployment_name: str, language_name: str, architecture: str
    ) -> List[str]:
        """Get supported language versions for a deployment, language, and architecture.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'python', 'nodejs').
            architecture (str): Target architecture (e.g., 'x64', 'arm64').

        Returns:
            List[str]: List of supported language versions.
        """
        languages = self._system_config.get(deployment_name, {}).get("languages", {})
        base_images = languages.get(language_name, {}).get("base_images", {})
        return list(base_images.get(architecture, {}).keys())

    def supported_architecture(self, deployment_name: str) -> List[str]:
        """Get supported architectures for a deployment platform.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').

        Returns:
            List[str]: List of supported architectures (e.g., ['x64', 'arm64']).
        """
        return self._system_config[deployment_name]["architecture"]

    def supported_variants(self, deployment_name: str, language_name: str) -> List[str]:
        """
        Return the list of language variants supported by a deployment platform.

        Falls back to ``["default"]`` when the key is absent so that platforms
        that haven't declared their variant support still work with the default
        variant.
        """
        languages = self._system_config.get(deployment_name, {}).get("languages", {})
        return languages.get(language_name, {}).get("supported_variants", ["default"])

    def supported_system_variants(self, deployment_name: str) -> List[str]:
        """Return the supported deployment variants for a platform."""
        return self._system_config[deployment_name]["deployments"]

    def default_system_variant(self, deployment_name: str) -> str:
        """Return the default deployment variant for a platform.

        The default is the first declared variant in ``systems.json``.

        Args:
            deployment_name: Name of the deployment platform.

        Returns:
            Default deployment variant for the platform.
        """
        variants = self.supported_system_variants(deployment_name)
        if not variants:
            raise RuntimeError(f"Deployment {deployment_name} has no configured system variants.")
        return variants[0]

    def benchmark_base_images(
        self, deployment_name: str, language_name: str, architecture: str
    ) -> Dict[str, str]:
        """Get base Docker images for benchmarks on a specific platform.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'python', 'nodejs').
            architecture (str): Target architecture (e.g., 'x64', 'arm64').

        Returns:
            Dict[str, str]: Dictionary mapping language versions to base image names.
        """
        return self._system_config[deployment_name]["languages"][language_name]["base_images"][
            architecture
        ]

    def version(self) -> str:
        """Get the SeBS framework version.

        Returns:
            str: The SeBS version string, or 'unknown' if not configured.
        """
        return self._system_config["general"].get("SeBS_version", "unknown")

    def previous_version(self) -> str:
        """Get the previous major SeBS framework version.

        This is used as a fallback version for Docker images that haven't been
        rebuilt for the current version. It allows new SeBS versions to use
        images from the previous stable version without requiring a full rebuild.

        Returns:
            str: The previous major version string, or 'unknown' if not configured.
        """
        return self._system_config["general"].get("previous_major_version", "unknown")

    def docker_image_name(
        self,
        system: str,
        image_type: str,
        language_name: Optional[str] = None,
        language_version: Optional[str] = None,
    ) -> str:
        """Generate standardized Docker image name for infrastructure images.

        Creates a standardized name format for Docker images used in the SeBS
        infrastructure (build, run, manage, function, dependencies images).

        Format: {repo}:{type}.{system}[.{lang}[.{version}]]-{sebs_version}

        Args:
            system (str): Deployment system name (e.g., 'aws', 'azure', 'local').
            image_type (str): Type of image (e.g., 'build', 'run', 'manage', 'function').
            language_name (Optional[str]): Programming language name (e.g., 'python', 'nodejs').
            language_version (Optional[str]): Language version (e.g., '3.9', '16').

        Returns:
            str: Complete Docker image name with repository and tag.
        """
        repo = self.docker_repository()
        tag = f"{image_type}.{system}"
        if language_name:
            tag += f".{language_name}"
        if language_version:
            tag += f".{language_version}"
        sebs_version = self.version()
        return f"{repo}:{tag}-{sebs_version}"

    def benchmark_image_name(
        self,
        system: str,
        benchmark: str,
        language_name: str,
        language_version: str,
        architecture: str,
        registry: Optional[str] = None,
        repository: Optional[str] = None,
    ) -> str:
        """Generate full Docker image name for a benchmark.

        Args:
            system (str): Deployment system name (e.g., 'aws', 'azure').
            benchmark (str): Benchmark name (e.g., '110.dynamic-html').
            language_name (str): Programming language name (e.g., 'python').
            language_version (str): Language version (e.g., '3.8').
            architecture (str): Target architecture (e.g., 'x64').
            registry (Optional[str]): Docker registry URL. If None, uses default repository.

        Returns:
            str: Complete Docker image name including registry and tag.
        """
        tag = self.benchmark_image_tag(
            system, benchmark, language_name, language_version, architecture
        )
        if repository is not None:
            repo_name = repository
        else:
            repo_name = self.docker_repository()
        if registry is not None:
            return f"{registry}/{repo_name}:{tag}"
        else:
            return f"{repo_name}:{tag}"

    def benchmark_image_tag(
        self,
        system: str,
        benchmark: str,
        language_name: str,
        language_version: str,
        architecture: str,
    ) -> str:
        """Generate Docker image tag for a benchmark container.

        Creates a standardized tag format that includes system, benchmark, language,
        version, architecture, optional prefix, and SeBS version.

        Format: function.{system}.{benchmark}.{language_name}-{language_version}-
                {architecture}[-{image_prefix}]-{sebs_version}

        Args:
            system (str): Deployment system name (e.g., 'aws', 'azure').
            benchmark (str): Benchmark name (e.g., '110.dynamic-html').
            language_name (str): Programming language name (e.g., 'python').
            language_version (str): Language version (e.g., '3.8').
            architecture (str): Target architecture (e.g., 'x64').

        Returns:
            str: Generated Docker image tag.
        """
        tag = f"function.{system}.{benchmark}.{language_name}-{language_version}-{architecture}"
        if self.image_tag_prefix:
            tag = f"{tag}-{self.image_tag_prefix}"
        sebs_version = self._system_config["general"].get("SeBS_version", "unknown")
        tag = f"{tag}-{sebs_version}"
        return tag

    def username(self, deployment_name: str, language_name: str) -> str:
        """Get the username for a specific deployment and language configuration.

        Args:
            deployment_name (str): Name of the deployment platform (e.g., 'aws', 'azure').
            language_name (str): Programming language name (e.g., 'python', 'nodejs').

        Returns:
            str: The username configured for the deployment and language combination.
        """
        return self._system_config[deployment_name]["languages"][language_name]["username"]
