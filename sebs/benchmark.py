# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""
Module for handling benchmarks in the Serverless Benchmarking Suite (SeBS).

This module provides classes for benchmark configuration, code packaging, and execution.
It handles the preparation of code packages with dependencies for deployment to
various serverless platforms, including caching mechanisms to avoid redundant builds.
"""
from __future__ import annotations

import datetime
import glob
import json
import subprocess
import os
import shutil
import textwrap
from abc import abstractmethod
from typing import Any, Callable, Dict, List, Optional, Tuple

import docker
from uv import find_uv_bin

from sebs import dependencies
from sebs.cpp_dependencies import CppDependencies

from sebs.config import SeBSConfig
from sebs.cache import Cache
from sebs.faas.config import Resources
from sebs.faas.container import DockerContainer
from sebs.faas.resources import SystemResources
from sebs.faas.storage import PersistentStorage
from sebs.manifest import Build, BuilderImage
from sebs.utils import (
    find_benchmark,
    get_project_root,
    get_resource_path,
    ensure_benchmarks_data,
    LoggingBase,
    sha256_files,
)
from sebs.sebs_types import BenchmarkModule, Language
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sebs.experiments.config import Config as ExperimentConfig, SystemVariant


class LanguageSpec:
    """
    Represents a language with its supported variants for a benchmark.

    Parses the config language settings, supports both the legacy format
    (e.g. "python") and the new dict format:

    {"language": "nodejs", "variants": ["default", "bun", "llrt"]}

    The legacy format is treated as having just the "default" variant.
    """

    def __init__(self, language: "Language", variants: List[str]):
        """Initialize a language specification.

        Args:
            language: The programming language
            variants: List of supported runtime variants for this language
        """
        self._language = language
        self._variants = variants

    @property
    def language(self) -> "Language":
        """Get the programming language.

        Returns:
            Language: The programming language
        """
        return self._language

    @property
    def variants(self) -> List[str]:
        """Get the list of supported runtime variants.

        Returns:
            List[str]: List of variant names (e.g., ["default", "pypy"])
        """
        return self._variants

    @staticmethod
    def deserialize(val) -> LanguageSpec:
        """Deserialize a language specification from config.

        Args:
            val: Either a string (legacy format) or dict with language and variants

        Returns:
            LanguageSpec: Deserialized language specification
        """
        if isinstance(val, str):
            return LanguageSpec(Language.deserialize(val), ["default"])
        return LanguageSpec(
            Language.deserialize(val["language"]),
            val.get("variants", ["default"]),
        )

    def serialize(self) -> dict:
        """Serialize the language specification to a dictionary.

        Returns:
            dict: Dictionary with language and variants keys
        """
        return {
            "language": self._language.value,
            "variants": self._variants,
        }


class BenchmarkConfig:
    """
    Configuration for a benchmark in the Serverless Benchmarking Suite.

    This class stores the configuration parameters for a benchmark, including
    timeout, memory allocation, supported languages, and included modules.

    Attributes:

        timeout: Maximum execution time in seconds
        memory: Memory allocation in MB
        languages: List of supported programming languages
        modules: List of benchmark modules/features required

    """

    def __init__(
        self,
        timeout: int,
        memory: int,
        language_specs: List["LanguageSpec"],
        modules: List[BenchmarkModule],
        cpp_dependencies: Optional[List[CppDependencies]] = None,
    ):
        """
        Initialize a benchmark configuration.

        Args:
            timeout: Maximum execution time in seconds
            memory: Memory allocation in MB
            languages: List of supported programming languages
            modules: List of benchmark modules/features required
        """
        self._timeout = timeout
        self._memory = memory
        self._language_specs = language_specs
        self._modules = modules
        self._cpp_dependencies = cpp_dependencies or []

    @property
    def timeout(self) -> int:
        """
        Get the maximum execution time in seconds.

        Returns:
            int: The timeout value
        """
        return self._timeout

    @timeout.setter
    def timeout(self, val: int):
        """
        Set the maximum execution time in seconds.

        Args:
            val: The new timeout value
        """
        self._timeout = val

    @property
    def memory(self) -> int:
        """
        Get the memory allocation in MB.

        Returns:
            int: The memory allocation
        """
        return self._memory

    @memory.setter
    def memory(self, val: int):
        """
        Set the memory allocation in MB.

        Args:
            val: The new memory allocation value
        """
        self._memory = val

    @property
    def language_specs(self) -> List[LanguageSpec]:
        """Get the list of language specifications with their variants.

        Returns:
            List[LanguageSpec]: Language specifications for this benchmark
        """
        return self._language_specs

    @property
    def languages(self) -> List[Language]:
        """
        Get the list of supported programming languages.

        Returns:
            List[Language]: Supported programming languages
        """
        return [spec.language for spec in self._language_specs]

    @property
    def modules(self) -> List[BenchmarkModule]:
        """
        Get the list of benchmark modules/features required.

        Returns:
            List[BenchmarkModule]: Required benchmark modules
        """
        return self._modules

    def supported_variants(self, language: Language) -> List[str]:
        """Return the list of variants supported for the given language,
        or [] if the language has no implementation in this benchmark."""
        for spec in self._language_specs:
            if spec.language == language:
                return spec.variants
        return []

    def supports(self, language: Language, variant: str) -> bool:
        """Return True when language + variant combination is declared in config.json."""
        return variant in self.supported_variants(language)

    @staticmethod
    def deserialize(json_object: dict) -> BenchmarkConfig:
        """
        Create a BenchmarkConfig instance from a JSON object.

        Args:
            json_object: Dictionary containing benchmark configuration

        Returns:
            BenchmarkConfig: A new instance with the deserialized data
        """
        return BenchmarkConfig(
            json_object["timeout"],
            json_object["memory"],
            [LanguageSpec.deserialize(x) for x in json_object["languages"]],
            [BenchmarkModule(x) for x in json_object["modules"]],
            cpp_dependencies=[
                CppDependencies.deserialize(x) for x in json_object.get("cpp_dependencies", [])
            ],
        )


class Benchmark(LoggingBase):
    """
    Creates code package representing a benchmark with all code and assets.

    This class handles building, packaging, and deploying benchmark code for
    serverless platforms.
    This includes copying source files, adding deployment-specific wrappers,
    adding deployment-specific dependencies, and installing application dependencies
    within Docker images corresponding to the target cloud deployment.
    Code packages are cached.

    The behavior of this class, particularly the `build` method, depends on the
    state of the SeBS cache:

    1. If no cache entry exists for the benchmark (for the current language, deployment, etc.),
       a new code package is built.
    2. If a cache entry exists, the hash of the benchmark's source directory is computed
       and compared with the hash of cached package. If they differ, or if an update is forced,
       the package is rebuilt.
    3. Otherwise (cache entry exists and hash matches), the cached code package is used.

    Attributes:
        benchmark: Name of the benchmark
        benchmark_path: Path to the benchmark directory
        benchmark_config: Configuration for the benchmark
        code_package: Dictionary with code package information
        functions: Dictionary of functions for this benchmark
        code_location: Location of the code package
        is_cached: Whether the benchmark is cached
        is_cached_valid: Whether the cached benchmark is valid
        code_size: Size of the code package in bytes
        container_uri: URI of the container for container deployments
        language: Programming language for the benchmark
        language_name: Name of the programming language
        language_version: Version of the programming language
        has_input_processed: Whether input processing has been performed
        uses_storage: Whether the benchmark uses cloud storage
        uses_nosql: Whether the benchmark uses NoSQL databases
        architecture: CPU architecture of the deployment target
        system_variant: Deployment variant selected for the target provider

    """

    _hash_value: Optional[str]

    @staticmethod
    def typename() -> str:
        """
        Get the type name of this class.

        Returns:
            str: The type name
        """
        return "Benchmark"

    @property
    def benchmark(self) -> str:
        """
        Get the benchmark name.

        Returns:
            str: Name of the benchmark
        """
        return self._benchmark

    @property
    def benchmark_path(self) -> str:
        """
        Get the path to the benchmark directory.

        Returns:
            str: Path to the benchmark directory
        """
        assert self._benchmark_path is not None
        return self._benchmark_path

    @property
    def benchmark_config(self) -> BenchmarkConfig:
        """
        Get the benchmark configuration.

        Returns:
            BenchmarkConfig: Configuration for the benchmark
        """
        return self._benchmark_config

    @property
    def code_package(self) -> Dict[str, Any]:
        """
        Get the cached code package information, if available.
        This typically includes 'location' (relative to cache_dir), 'hash', and 'size'.

        Returns:
            Dict[str, Any]: Dictionary with code package information
        """
        assert self._code_package is not None
        return self._code_package

    @property
    def functions(self) -> Dict[str, Any]:
        """
        Get the cached information about deployed functions associated
        with this benchmark for the current deployment, keyed by function name.

        Returns:
            Dict[str, Any]: Dictionary of functions
        """
        assert self._functions is not None
        return self._functions

    @property
    def code_location(self) -> str | None:
        """
        Get the absolute path to the prepared code package.
        If cached, it points to the location within the SeBS cache directory.
        Otherwise, it points to the build output directory.

        Returns:
            str: Path to the code package
        """
        if self._code_package:
            if "location" in self.code_package:
                """
                Access cached code package instead of a built one.
                """
                return os.path.join(self._cache_client.cache_dir, self.code_package["location"])
            return None
        else:
            return self._code_location

    @property
    def is_cached(self) -> bool:
        """
        Check if the benchmark is cached.

        Returns:
            bool: True if cached, False otherwise
        """
        return self._is_cached

    @is_cached.setter
    def is_cached(self, val: bool):
        """
        Set whether the benchmark is cached.

        Args:
            val: True if cached, False otherwise
        """
        self._is_cached = val

    @property
    def is_cached_valid(self) -> bool:
        """
        True if a cached code package exists and its hash matches the current
        benchmark source code hash.

        Returns:
            bool: True if valid, False otherwise
        """
        return self._is_cached_valid

    @is_cached_valid.setter
    def is_cached_valid(self, val: bool):
        """
        Set whether the cached benchmark is valid.

        Args:
            val: True if valid, False otherwise
        """
        self._is_cached_valid = val

    @property
    def code_size(self) -> int:
        """
        Get the size of the code package in bytes.

        Returns:
            int: Size in bytes
        """
        return self._code_size

    @property
    def container_uri(self) -> str:
        """
        Get the URI of the container for container deployments.

        Returns:
            str: Container URI

        Raises:
            AssertionError: If container URI is None
        """
        assert self._container_uri is not None
        return self._container_uri

    @property
    def language(self) -> Language:
        """
        Get the programming language for the benchmark.

        Returns:
            Language: Programming language
        """
        return self._language

    @property
    def language_name(self) -> str:
        """
        Get the name of the programming language, e.g., "python".

        Returns:
            str: Name of the language
        """
        return self._language.value

    @property
    def language_variant(self) -> str:
        """Get the language runtime variant.

        Returns:
            str: The runtime variant (e.g., "default", "pypy", "bun")
        """
        return self._language_variant

    @property
    def language_version(self) -> str:
        """
        Get the version of the programming language, e.g. "3.8".

        Returns:
            str: Version of the language
        """
        return self._language_version

    @property
    def has_input_processed(self) -> bool:
        """
        Check if input processing has been performed.

        Returns:
            bool: True if processed, False otherwise
        """
        return self._input_processed

    @property
    def uses_storage(self) -> bool:
        """
        Check if the benchmark uses cloud storage.

        Returns:
            bool: True if using storage, False otherwise
        """
        return self._uses_storage

    @property
    def uses_nosql(self) -> bool:
        """
        Check if the benchmark uses NoSQL databases.

        Returns:
            bool: True if using NoSQL, False otherwise
        """
        return self._uses_nosql

    @property
    def architecture(self) -> str:
        """
        Get the CPU architecture of the deployment target.

        Returns:
            str: Architecture name (e.g., 'x86_64', 'arm64')
        """
        return self._architecture

    @property
    def system_variant(self) -> SystemVariant:
        """Return the selected deployment variant for this benchmark."""
        return self._system_variant

    @property
    def system_variant_suffix(self) -> str | None:
        """Return the selected deployment variant for this benchmark."""
        return self._system_variant_suffix

    @property  # noqa: A003
    def hash(self) -> str:
        """
        Get the hash of the benchmark code.

        Computes a SHA-256 hash over the paths (relative to the project root) and
        contents of benchmark's source files. It identifies the source in the
        reproducibility manifest and determines if code has changed since the last build.

        Returns:
            str: SHA-256 hash as a hexadecimal string
        """
        self._hash_value = sha256_files(self.source_files(), str(get_project_root()))
        return self._hash_value

    @hash.setter  # noqa: A003
    def hash(self, val: str):
        """
        Set the hash of the benchmark code.

        Used only for testing purposes.

        Args:
            val: SHA-256 hash as a hexadecimal string
        """
        self._hash_value = val

    def __init__(
        self,
        benchmark: str,
        deployment_name: str,
        config: "ExperimentConfig",
        system_config: SeBSConfig,
        output_dir: str,
        cache_client: Cache,
        docker_client: docker.client.DockerClient,
        system_variant_suffix: Optional[str] = None,
        verbose: bool = False,
    ):
        """
        Initialize a Benchmark instance.

        Sets up a benchmark for a specific deployment platform, including configuration,
        language runtime, and caching. Loads the benchmark configuration from the JSON file
        and validates the language support.

        Args:
            benchmark: Name of the benchmark
            deployment_name: Name of the deployment platform (e.g., 'aws', 'azure')
            config: Experiment configuration
            system_config: SeBs system configuration
            output_dir: Directory for output files
            cache_client: Cache client for caching code packages
            docker_client: Docker client for building dependencies
            system_variant_suffix: Optional provider-local system variant suffix
            verbose: Print verbose build logs.

        Raises:
            RuntimeError: If the benchmark is not found or doesn't support the language
        """
        super().__init__()
        self._benchmark = benchmark
        self._deployment_name = deployment_name
        self._experiment_config = config
        self._language = config.runtime.language
        self._language_version = config.runtime.version
        assert config.runtime.variant is not None
        self._language_variant = config.runtime.variant.value
        self._architecture = self._experiment_config.architecture
        self._system_variant = config.system_variant
        self._system_variant_suffix = system_variant_suffix
        self._verbose = verbose

        benchmark_path = find_benchmark(self.benchmark, "benchmarks")
        if not benchmark_path:
            raise RuntimeError("Benchmark {benchmark} not found!".format(benchmark=self._benchmark))
        self._benchmark_path = benchmark_path

        with open(os.path.join(self.benchmark_path, "config.json")) as json_file:
            self._benchmark_config: BenchmarkConfig = BenchmarkConfig.deserialize(
                json.load(json_file)
            )
        if not self.benchmark_config.supports(self.language, self._language_variant):
            raise RuntimeError(
                "Benchmark {} not available for language {} variant {}".format(
                    self.benchmark, self.language, self._language_variant
                )
            )
        self._cache_client = cache_client
        self._docker_client = docker_client
        self._system_config = system_config
        self._code_location: Optional[str] = None
        self._output_dir = os.path.join(
            output_dir,
            f"{benchmark}_code",
            self._language.value,
            self._language_variant,
            self._language_version,
            self._architecture,
            (
                "container"
                if self._system_variant.is_container
                else (
                    f"package_{self._system_variant_suffix}"
                    if self._system_variant_suffix
                    else "package"
                )
            ),
        )
        self._container_uri: Optional[str] = None
        self._prepared_inputs: Dict[str, dict] = {}

        # verify existence of function in cache
        self.query_cache()
        if config.update_code:
            self._is_cached_valid = False

        # Try to ensure benchmarks-data exists
        ensure_benchmarks_data(self.logging)

        # Load input module
        self._benchmark_data_path = find_benchmark(self._benchmark, "benchmarks-data")
        self._benchmark_input_module = load_benchmark_input(self._benchmark_path)

        # Check if input has been processed
        self._input_processed: bool = False
        self._uses_storage: bool = False
        self._uses_nosql: bool = False

    def source_files(self) -> List[str]:
        """
        List the files that define the benchmark's code package.

        This includes language-specific files, the variant overlay (or patch),
        deployment wrappers, and the wrappers shared by all deployments.
        The order is deterministic for a given directory content.

        Returns:
            List[str]: Paths of all source files
        """
        directory = os.path.join(self.benchmark_path, self.language_name)
        language = self.language
        variant = self._language_variant
        FILES = {
            Language.PYTHON: ["*.py", "pyproject.toml", "uv.lock"],
            Language.NODEJS: ["*.js", "package.json"],
            Language.JAVA: ["*.java", "pom.xml"],
            Language.CPP: ["*.cpp", "*.hpp", "dependencies.json"],
            Language.RUST: ["*.rs", "Cargo.toml", "Cargo.lock"],
        }
        NON_LANG_FILES = ["*.sh", "*.json"]
        selected_files = FILES[language] + NON_LANG_FILES

        def matching(source_dir: str) -> List[str]:
            """Files in `source_dir` that match the selected patterns, each listed once."""
            # Patterns overlap, e.g., package.json and *.json; list each file once.
            return sorted(
                {
                    f
                    for pattern in selected_files
                    for f in glob.glob(os.path.join(source_dir, pattern))
                }
            )

        files = matching(directory)
        # For rust, also hash the src directory recursively, with all files that the
        # crate may embed, e.g., templates included with include_str!.
        if language == Language.RUST:
            src_dir = os.path.join(directory, "src")
            for root, dirs, dir_files in os.walk(src_dir):
                dirs.sort()
                files.extend(os.path.join(root, file) for file in sorted(dir_files))
        # Include variant overlay files (or patch) so that a change
        # to the variant directory invalidates the cached package.
        if variant != "default":
            variant_dir = os.path.join(directory, variant)
            if os.path.isdir(variant_dir):
                patch_file = os.path.join(variant_dir, "patch.diff")
                if os.path.exists(patch_file):
                    files.append(patch_file)
                else:
                    files.extend(matching(variant_dir))
        files.extend(self._wrapper_files(self._deployment_name))
        files.extend(self._wrapper_files("common"))
        return files

    def _wrapper_files(self, wrappers_dir: str) -> List[str]:
        """
        List the wrapper files of a wrapper directory, e.g., a deployment or `common`.

        Args:
            wrappers_dir: Name of the directory in `benchmarks/wrappers`

        Returns:
            List[str]: Sorted paths of the wrapper files for the benchmark's language
        """
        WRAPPERS = {
            Language.PYTHON: ["*.py"],
            Language.NODEJS: ["*.js"],
            Language.JAVA: ["src"],
            Language.CPP: ["*.cpp", "*.hpp"],
            # Rust doesn't use wrapper files
            Language.RUST: [],
        }
        files: List[str] = []
        for pattern in WRAPPERS[self.language]:
            wrappers = get_resource_path(
                "benchmarks", "wrappers", wrappers_dir, self.language_name, pattern
            )
            for f in sorted(glob.glob(str(wrappers))):
                if os.path.isdir(f):
                    for root, dirs, dir_files in os.walk(f):
                        dirs.sort()
                        files.extend(os.path.join(root, file) for file in sorted(dir_files))
                else:
                    files.append(f)
        return files

    def serialize(self) -> dict:
        """
        Serialize the benchmark to a dictionary.

        Returns:
            dict: Dictionary containing size and hash of the benchmark code
        """
        return {"size": self.code_size, "hash": self.hash}

    @property
    def build_info(self) -> Optional[Build]:
        """How the current code package was built, as recorded at build time.

        Returns:
            Build dictionary, or None if the cached package predates build recording.
        """
        return self._code_package.get("build") if self._code_package else None

    @property
    def prepared_inputs(self) -> Dict[str, dict]:
        """Payloads generated by `prepare_input` during this session, keyed by input size."""
        return self._prepared_inputs

    def query_cache(self) -> None:
        """
        Query the cache for existing benchmark code packages and functions.

        Checks if there's a cached code package or container for this benchmark
        and deployment combination. Updates the cache status fields based on
        whether the cache exists and if it's still valid (hash matches).
        """
        if self.system_variant.is_container:
            self._code_package = self._cache_client.get_container(self._deployment_name, self)
            if self._code_package is not None:
                self._container_uri = self._code_package["image-uri"]
        else:
            self._code_package = self._cache_client.get_code_package(self._deployment_name, self)

        self._functions = self._cache_client.get_functions(
            deployment=self._deployment_name,
            benchmark=self._benchmark,
            language=self.language,
        )

        if self._code_package is not None:
            # compare hashes
            current_hash = self.hash
            old_hash = self._code_package["hash"]
            self._code_size = self._code_package["size"]
            self._is_cached = True
            self._is_cached_valid = current_hash == old_hash
        else:
            self._is_cached = False
            self._is_cached_valid = False

    def copy_code(self, output_dir: str) -> None:
        """Copy benchmark source code to output directory.

        Copies language-specific source files and dependency files from the
        benchmark directory to the output directory for deployment preparation.
        Handles Python requirements files, Node.js package.json files, and Java projects.

        Args:
            output_dir: Destination directory for copied files
        """
        FILES = {
            Language.PYTHON: ["*.py"],
            Language.NODEJS: ["*.js", "package.json"],
            Language.JAVA: [],
            Language.CPP: ["*.cpp", "*.hpp", "dependencies.json"],
            Language.RUST: ["Cargo.toml", "Cargo.lock"],
        }
        path = os.path.join(self.benchmark_path, self.language_name)
        if self.language == Language.JAVA:
            # In Java, we copy the entire nested directory.
            shutil.copytree(path, output_dir, dirs_exist_ok=True)
            return
        for file_type in FILES[self.language]:
            for f in glob.glob(os.path.join(path, file_type)):
                shutil.copy2(os.path.join(path, f), output_dir)

        # For Rust, copy the entire src directory
        if self.language == Language.RUST:
            src_path = os.path.join(path, "src")
            if os.path.exists(src_path):
                dest_src = os.path.join(output_dir, "src")
                if os.path.exists(dest_src):
                    shutil.rmtree(dest_src)
                shutil.copytree(src_path, dest_src)

        if self._language_variant != "default":
            variant_dir = os.path.join(path, self._language_variant)
            if not os.path.isdir(variant_dir):
                raise RuntimeError(
                    "Variant directory not found for benchmark {} language {} "
                    "variant {}: {}".format(
                        self.benchmark, self.language_name, self._language_variant, variant_dir
                    )
                )

            patch_file = os.path.join(variant_dir, "patch.diff")
            if os.path.exists(patch_file):
                # Patch-based variant: a unified diff (patch.diff) is applied on top of the
                # default implementation.  Use this when the variant only needs small
                # targeted changes to the base code (e.g. swapping async I/O for sync I/O
                # in a runtime that lacks full async support).
                # Apply unified diff on top of the already-copied base files
                import patch_ng

                pset = patch_ng.fromfile(patch_file)
                if not pset or not pset.apply(strip=1, root=output_dir):
                    raise RuntimeError(
                        "Failed to apply patch {} for variant {}".format(
                            patch_file, self._language_variant
                        )
                    )
                self.logging.info(
                    "Applied patch for variant {} ({})".format(self._language_variant, patch_file)
                )
            else:
                # Overlay-based variant: the variant directory contains a complete
                # replacement set of source files that fully override the default
                # implementation.  All files from the variant directory are copied
                # on top of the already-placed base files.  Use this when the variant
                # is substantially different from the default (e.g. a full rewrite).
                for file_type in FILES[self.language]:
                    for f in glob.glob(os.path.join(variant_dir, file_type)):
                        shutil.copy2(f, output_dir)
                self.logging.info(
                    "Applied file overlay for variant {}".format(self._language_variant)
                )

    def add_benchmark_data(self, output_dir: str) -> None:
        """Add benchmark-specific data and assets to output directory.

        Executes benchmark initialization scripts (init.sh) if present in
        the benchmark directory. These scripts typically download or generate
        additional data files required by the benchmark.

        Args:
            output_dir: Directory where benchmark data should be added
        """
        cmd = "/usr/bin/env bash '{benchmark_path}/init.sh' '{output_dir}' false {architecture}"
        paths = [
            self.benchmark_path,
            os.path.join(self.benchmark_path, self.language_name),
        ]
        for path in paths:
            if os.path.exists(os.path.join(path, "init.sh")):
                full_cmd = cmd.format(
                    benchmark_path=path,
                    output_dir=output_dir,
                    architecture=self._experiment_config._architecture,
                )
                self.logging.debug("Adding benchmark data with command: {}".format(full_cmd))
                result = subprocess.run(
                    full_cmd,
                    shell=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                output = result.stdout.decode("utf-8", errors="replace").strip()
                if output:
                    self.logging.debug("init.sh output:\n{}".format(output))
                if result.returncode != 0:
                    raise RuntimeError(
                        "init.sh failed (exit {}): {}".format(result.returncode, output)
                    )

    def _merge_rust_cargo_toml(
        self, wrapper_cargo_path: str, benchmark_cargo_path: str, output_dir: str
    ):
        """
        Merge benchmark Cargo.toml dependencies into wrapper Cargo.toml.
        The wrapper Cargo.toml is the base, and benchmark dependencies are added/merged.
        Uses simple string-based approach to extract and merge [dependencies] sections.
        """
        import re

        # Ensure output_dir is absolute for consistent path handling
        output_dir = os.path.abspath(output_dir)

        with open(wrapper_cargo_path, "r") as f:
            wrapper_content = f.read()

        with open(benchmark_cargo_path, "r") as f:
            benchmark_content = f.read()

        # Extract dependencies from benchmark Cargo.toml
        deps_match = re.search(r"\[dependencies\](.*?)(?=\n\[|\Z)", benchmark_content, re.DOTALL)
        if not deps_match:
            # No dependencies in benchmark, just copy wrapper
            output_cargo = os.path.join(output_dir, "Cargo.toml")
            with open(output_cargo, "w") as f:
                f.write(wrapper_content)
            return

        benchmark_deps_lines = deps_match.group(1).strip().split("\n")

        # Extract existing dependency names from wrapper to avoid duplicates
        wrapper_deps_match = re.search(
            r"\[dependencies\](.*?)(?=\n\[|\Z)", wrapper_content, re.DOTALL
        )
        existing_deps = set()
        if wrapper_deps_match:
            for line in wrapper_deps_match.group(1).split("\n"):
                line = line.strip()
                if line and not line.startswith("#"):
                    # Extract dependency name (before = or {)
                    dep_name = re.split(r"[=\s{]+", line)[0].strip()
                    if dep_name:
                        existing_deps.add(dep_name)

        # Add benchmark dependencies that aren't already in wrapper
        new_deps = []
        for line in benchmark_deps_lines:
            line = line.strip()
            if line and not line.startswith("#"):
                dep_name = re.split(r"[=\s{]+", line)[0].strip()
                if dep_name and dep_name not in existing_deps:
                    new_deps.append(line)
                    existing_deps.add(dep_name)

        # Merge dependencies into wrapper content
        if new_deps:
            if wrapper_deps_match:
                # Insert new dependencies before the end of [dependencies] section
                deps_section_start = wrapper_deps_match.start()
                deps_section_end = wrapper_deps_match.end()
                deps_content = wrapper_deps_match.group(1)

                # Build merged dependencies section
                merged_deps = deps_content.rstrip()
                for dep_line in new_deps:
                    merged_deps += "\n" + dep_line
                merged_deps += "\n"

                # Reconstruct wrapper content with merged dependencies
                merged_content = (
                    wrapper_content[:deps_section_start]
                    + "[dependencies]"
                    + merged_deps
                    + wrapper_content[deps_section_end:]
                )
            else:
                # Add [dependencies] section if it doesn't exist
                if not wrapper_content.endswith("\n"):
                    wrapper_content += "\n"
                merged_content = wrapper_content + "\n[dependencies]\n"
                for dep_line in new_deps:
                    merged_content += dep_line + "\n"
        else:
            merged_content = wrapper_content

        # Write merged Cargo.toml (output_dir is already absolute)
        output_cargo = os.path.join(output_dir, "Cargo.toml")
        # Ensure directory exists
        os.makedirs(output_dir, exist_ok=True)
        with open(output_cargo, "w") as f:
            f.write(merged_content)
            f.flush()
            os.fsync(f.fileno())  # Force write to disk
        # Verify it was written (with a small delay for filesystem sync)
        import time

        time.sleep(0.01)  # Small delay for filesystem to sync
        if not os.path.exists(output_cargo):
            # Try to get more info about what went wrong
            parent_dir = os.path.dirname(output_cargo)
            raise RuntimeError(
                f"Failed to write merged Cargo.toml to {output_cargo}. "
                f"Parent directory exists: {os.path.exists(parent_dir)}, "
                "Parent directory contents: "
                f"{os.listdir(parent_dir) if os.path.exists(parent_dir) else 'N/A'}"
            )

    def add_deployment_files(self, output_dir: str) -> None:
        """Add deployment-specific wrapper files to output directory.

        Copies platform-specific wrapper files (handlers, adapters) that
        integrate the benchmark code with the target FaaS platform's
        execution environment.

        Files are sourced from `benchmarks/wrappers/{deployment_name}/{language_name}/`,
        plus the wrappers in `benchmarks/wrappers/common/{language_name}/` shared by all
        deployments.

        Args:
            output_dir: Directory where deployment files should be added
        """
        handlers_dir = get_resource_path(
            "benchmarks", "wrappers", self._deployment_name, self.language_name
        )
        handlers = [
            os.path.join(handlers_dir, file)
            for file in self._system_config.deployment_files(
                self._deployment_name, self.language_name
            )
        ]
        handlers.extend(self._wrapper_files("common"))

        # Copy wrapper files first (except Cargo.toml for Rust, which we'll merge)
        for file in handlers:
            destination = os.path.join(output_dir, os.path.basename(file))
            if os.path.basename(file) == "Cargo.toml" and self.language == Language.RUST:
                # Skip copying wrapper Cargo.toml directly - we'll merge it instead
                continue
            if os.path.isdir(file):
                shutil.copytree(file, destination, dirs_exist_ok=True)
            else:
                if not os.path.exists(destination):
                    shutil.copy2(file, destination)

        # For Rust, merge Cargo.toml files after copying other wrapper files
        if self.language == Language.RUST:
            # Ensure output_dir is absolute for consistent path handling
            output_dir_abs = os.path.abspath(output_dir)
            wrapper_cargo = os.path.join(handlers_dir, "Cargo.toml")
            benchmark_cargo = os.path.join(output_dir_abs, "Cargo.toml")
            self.logging.info(
                f"Rust Cargo.toml merge: wrapper={wrapper_cargo} "
                f"(exists: {os.path.exists(wrapper_cargo)}), benchmark={benchmark_cargo} "
                f"(exists: {os.path.exists(benchmark_cargo)})"
            )
            if os.path.exists(wrapper_cargo) and os.path.exists(benchmark_cargo):
                # Merge dependencies from benchmark Cargo.toml into wrapper Cargo.toml
                self.logging.info("Merging Rust Cargo.toml files")
                # The merge function reads benchmark_cargo and writes merged content
                # to output_dir/Cargo.toml
                # Since benchmark_cargo IS output_dir/Cargo.toml, the merge overwrites it
                # So we don't need to remove benchmark_cargo - it's already been
                # overwritten with merged content
                self._merge_rust_cargo_toml(wrapper_cargo, benchmark_cargo, output_dir_abs)
                merged_path = os.path.join(output_dir_abs, "Cargo.toml")
                # The merge function should have raised an error if it failed, but verify anyway
                if not os.path.exists(merged_path):
                    # List directory contents for debugging
                    dir_contents = (
                        os.listdir(output_dir_abs) if os.path.exists(output_dir_abs) else []
                    )
                    raise RuntimeError(
                        f"Merged Cargo.toml was not created at {merged_path}. "
                        f"Directory contents: {dir_contents}"
                    )
                self.logging.info(f"Merged Cargo.toml successfully written to {merged_path}")
            elif os.path.exists(wrapper_cargo):
                # Only wrapper Cargo.toml exists, just copy it
                wrapper_dest = os.path.join(output_dir_abs, "Cargo.toml")
                self.logging.info(f"Only wrapper Cargo.toml exists, copying to {wrapper_dest}")
                shutil.copy2(wrapper_cargo, wrapper_dest)
            elif os.path.exists(benchmark_cargo):
                # Only benchmark Cargo.toml exists, copy it (shouldn't happen normally)
                benchmark_dest = os.path.join(output_dir_abs, "Cargo.toml")
                self.logging.warning(
                    f"Only benchmark Cargo.toml exists, copying to {benchmark_dest}"
                )
                # Keep it as-is since wrapper should always exist
            else:
                self.logging.error(
                    "Neither wrapper nor benchmark Cargo.toml found! "
                    f"Wrapper: {wrapper_cargo}, Benchmark: {benchmark_cargo}"
                )
                raise RuntimeError(
                    f"Cargo.toml not found: wrapper at {wrapper_cargo} "
                    f"or benchmark at {benchmark_cargo}. "
                    "Both should exist for Rust builds."
                )

    def add_deployment_package_python(self, output_dir: str) -> None:
        """Export the benchmark's uv lockfile into a hash-pinned requirements.txt.

        Every Python benchmark ships a `pyproject.toml` and `uv.lock` in its
        source directory. Each deployment is an extra with the packages of the
        SeBS wrappers for the benchmark's modules (generated from
        `module_packages` in systems.json), so `uv export --extra <deployment>`
        yields the complete, reproducible install input.

        Args:
            output_dir: Directory containing the code package being built

        Raises:
            RuntimeError: If the lockfile is stale
        """
        command = [
            find_uv_bin(),
            "export",
            "--directory",
            os.path.join(self._benchmark_path, self.language_name),
            "--locked",
            "--quiet",
            "--format",
            "requirements.txt",
            "--no-emit-project",
            "--no-header",
            # benchmarks may pin packages from extra indexes, e.g., CPU-only torch
            "--emit-index-url",
            "--extra",
            self._deployment_name,
        ]
        self.logging.info(
            "Exporting locked dependencies for {deployment}: {cmd}".format(
                deployment=self._deployment_name, cmd=" ".join(command)
            )
        )
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                "uv export failed for {benchmark} ({deployment}):\n{err}".format(
                    benchmark=self.benchmark,
                    deployment=self._deployment_name,
                    err=result.stderr,
                )
            )

        # Always create the requirements file: the installers expect it, even
        # when the benchmark has no dependencies for this deployment.
        with open(os.path.join(output_dir, "requirements.txt"), "w") as f:
            f.write(result.stdout)

    def add_deployment_package_nodejs(self, output_dir: str) -> None:
        """Add the deployment packages and the benchmark's lockfile for this deployment.

        See `sebs.dependencies.add_nodejs_lockfile`.

        Args:
            output_dir: Directory containing the package.json file to extend
        """
        dependencies.add_nodejs_lockfile(
            output_dir,
            os.path.join(self._benchmark_path, self.language_name),
            self._language_variant,
            self._system_config,
            self._deployment_name,
            [module.value for module in self._benchmark_config.modules],
        )

    def format_maven_dependency(self, group_artifact: str, version: str) -> str:
        """Helper method to format Java system dependencies.
        Dependencies in system.json are in "group:artifact": version format;
        this function converts them to proper Maven <dependency> blocks.

        Args:
            group_artifact: name of library to add to benchmark
            version: library version

        Returns:
            XML-formatted block inserted into pom.xml
        """
        group_id, artifact_id = group_artifact.split(":")
        return f"""
        <dependency>
            <groupId>{group_id}</groupId>
            <artifactId>{artifact_id}</artifactId>
            <version>{version}</version>
        </dependency>"""

    def add_deployment_package_java(self, output_dir: str):
        """Extend benchmark's pom.xml with system-specific packages.
        All Java dependencies for each platform are defined in systems.json.

        Args:
            output_dir: benchmark directory containing pom.xml to modify

        Raises:
            ValueError: when benchmark's pom.xml is missing placeholder
        """
        pom_path = os.path.join(output_dir, "pom.xml")
        with open(pom_path, "r") as f:
            pom_content = f.read()

        packages = self._system_config.deployment_packages(
            self._deployment_name, self.language_name
        )

        dependency_blocks = ""
        if len(packages):
            for key, val in packages.items():
                dependency_name = key.strip('"').strip("'")
                dependency_version = val.strip('"').strip("'")
                dependency_blocks += (
                    self.format_maven_dependency(dependency_name, dependency_version) + "\n"
                )

        if "<!-- PLATFORM_DEPENDENCIES -->" not in pom_content:
            raise ValueError(
                "pom.xml template is missing <!-- PLATFORM_DEPENDENCIES --> placeholder"
            )

        pom_content = pom_content.replace(
            "<!-- PLATFORM_DEPENDENCIES -->", dependency_blocks.strip()
        )

        with open(pom_path, "w") as f:
            f.write(pom_content)

    def add_deployment_package_cpp(self, output_dir: str) -> None:
        """Generates CMakeLists.txt file for C++ benchmark.

        The CMake file contains multiple steps:
        * Basic definition of benchmark target.
        * Packaging instructions for AWS.
        * Linking dependencies required by the benchmark.
        * Linking AWS SDK and Hiredis.

        Args:
            output_dir: Benchmark directory
        """

        files = ["handler.cpp", "utils.cpp", "main.cpp"]
        if BenchmarkModule.STORAGE in self.benchmark_config.modules:
            files.append("storage.cpp")
        if BenchmarkModule.NOSQL in self.benchmark_config.modules:
            files.append("key-value.cpp")
        # TODO: add module for redis
        files_str = " ".join(files)

        cmake_script = f"""
        cmake_minimum_required(VERSION 3.9)
        set(CMAKE_CXX_STANDARD 14)
        # set(CMAKE_CXX_FLAGS "-Os")
        project(benchmark LANGUAGES CXX)
        set(CMAKE_CXX_STANDARD 17)
        add_executable(
            ${{PROJECT_NAME}} {files_str}
        )
        target_include_directories(${{PROJECT_NAME}} PRIVATE ".")

        target_compile_features(${{PROJECT_NAME}} PRIVATE "cxx_std_14")
        target_compile_options(${{PROJECT_NAME}} PRIVATE "-Wall" "-Wextra")

        find_package(aws-lambda-runtime)
        target_link_libraries(${{PROJECT_NAME}} PRIVATE AWS::aws-lambda-runtime)
        """

        for dependency in self._benchmark_config._cpp_dependencies:
            cmake_script += CppDependencies.to_cmake_list(dependency)

        """
            FIXME: we disabled Hiredis as this is currently not used.
            We need a proper module for that.
        """

        cmake_script += """

        # find_package(PkgConfig REQUIRED)
        # set(ENV{PKG_CONFIG_PATH} "/opt/lib/pkgconfig")
        # pkg_check_modules(HIREDIS REQUIRED IMPORTED_TARGET hiredis)

        # target_include_directories(${PROJECT_NAME} PUBLIC PkgConfig::HIREDIS)
        # target_link_libraries(${PROJECT_NAME} PUBLIC PkgConfig::HIREDIS)

        # this line creates a target that packages your binary and zips it up
        aws_lambda_package_target(${PROJECT_NAME})
        """

        self.logging.info(
            f"CPP benchmark {self.benchmark} has "
            + str(len(self._benchmark_config._cpp_dependencies))
            + " dependencies."
        )

        build_script = os.path.join(output_dir, "CMakeLists.txt")
        with open(build_script, "w") as script_file:
            script_file.write(textwrap.dedent(cmake_script))

    def add_deployment_package(self, output_dir: str) -> None:
        """Add deployment packages based on programming language.

        Delegates to language-specific package addition methods to include
        platform-specific dependencies in the deployment package.

        Args:
            output_dir: Directory where deployment packages should be added

        Raises:
            NotImplementedError: If the language is not supported
        """

        if self.language == Language.PYTHON:
            self.add_deployment_package_python(output_dir)
        elif self.language == Language.NODEJS:
            self.add_deployment_package_nodejs(output_dir)
        elif self.language == Language.JAVA:
            self.add_deployment_package_java(output_dir)
        elif self.language == Language.CPP:
            self.add_deployment_package_cpp(output_dir)
        elif self.language == Language.RUST:
            # Rust dependencies are managed by Cargo, no additional packages needed
            pass
        else:
            raise NotImplementedError

    @staticmethod
    def directory_size(directory: str) -> float:
        """Calculate total size of all files in a directory.

        Recursively calculates the total size in bytes of all files
        within the specified directory and its subdirectories.

        Args:
            directory: Path to the directory to measure

        Returns:
            int: Total size in bytes of all files in the directory
        """
        from pathlib import Path

        root = Path(directory)
        sizes = [f.stat().st_size for f in root.glob("**/*") if f.is_file()]
        return sum(sizes) / 1024.0 / 1024.0

    def builder_image_name(self) -> Tuple[str, str]:
        """Image names of builder Docker images for preparing benchmarks.

        Returns two image names for fallback behavior:
        - Current version image (tagged with current SeBS version)
        - Previous version image (tagged with previous major SeBS version)

        This allows new SeBS versions to use images from the previous stable
        version without requiring a complete rebuild of all images.

        Returns:
            Tuple of (previous_version_image_name, current_version_image_name).
        """
        base_image_name = "build.{deployment}.{language}.{runtime}".format(
            deployment=self._deployment_name,
            language=self.language_name,
            runtime=self.language_version,
        )
        # Current version image (try this first)
        current_version_image_name = "{base}-{version}".format(
            base=base_image_name,
            version=self._system_config.version(),
        )
        # Previous major version image (fallback)
        previous_version_image_name = "{base}-{version}".format(
            base=base_image_name,
            version=self._system_config.previous_version(),
        )

        return previous_version_image_name, current_version_image_name

    def resolve_builder_image(self) -> Optional[BuilderImage]:
        """Find the builder image, pulling it if needed.

        Tries the current SeBS version image first and falls back to the
        previous major version image.

        Returns:
            Reference, ID, and registry digests of the available builder image,
            or None if the platform has no builder image for the language.

        Raises:
            RuntimeError: when neither image exists locally or can be pulled.
        """
        # do we have docker image for this run and language?
        if "build" not in self._system_config.docker_image_types(
            self._deployment_name, self.language_name
        ):
            return None
        repo_name = self._system_config.docker_repository()
        previous_version_image_name, current_version_image_name = self.builder_image_name()
        for name in (current_version_image_name, previous_version_image_name):
            reference = f"{repo_name}:{name}"
            try:
                image = self._docker_client.images.get(reference)
            except docker.errors.ImageNotFound:
                try:
                    self.logging.info(f"Docker pull of image {reference}")
                    image = self._docker_client.images.pull(repo_name, name)
                except docker.errors.APIError as e:
                    self.logging.warning(f"Docker pull of image {reference} failed: {e}")
                    continue
            builder: BuilderImage = {
                "name": reference,
                "id": image.attrs["Id"],
                "repo_digests": image.attrs.get("RepoDigests", []),
            }
            return builder
        raise RuntimeError(
            f"Neither {current_version_image_name} nor {previous_version_image_name} "
            "builder image is available!"
        )

    def install_dependencies(self, output_dir: str, builder_image: Optional[str]) -> None:
        """Install benchmark dependencies using Docker.

        Uses Docker containers to install language-specific dependencies
        (pip packages for Python, npm packages for Node.js) in an environment
        matching the target deployment platform.
        Pulls a pre-built Docker image specific to the deployment, language, and
        runtime version. Mounts the output directory into the container and runs
        an installer script (`/sebs/installer.sh`) within the container.

        Tries current SeBS version image first, falls back to previous major version
        image if the current version image is not available. This allows new SeBS
        versions to use images from the previous stable version without requiring
        a complete rebuild.

        Args:
            output_dir: Directory containing the code package to build
            builder_image: Builder image, or None if the platform has no builder image

        Raises:
            docker.errors.ContainerError: If dependency installation fails
        """
        if builder_image is None:
            self.logging.info(
                (
                    "There is no Docker build image for {deployment} run in {language}, "
                    "thus skipping the Docker-based installation of dependencies."
                ).format(deployment=self._deployment_name, language=self.language_name)
            )
            # For Rust, this is a fatal error - we need the build image
            if self.language == Language.RUST:
                raise RuntimeError(
                    f"Docker build image is required for Rust but not configured for "
                    f"{self._deployment_name}/{self.language_name}. "
                    "Please ensure 'build' is in the 'images' list in configs/systems.json"
                )
        else:
            # Create set of mounted volumes
            volumes = {os.path.abspath(output_dir): {"bind": "/mnt/function", "mode": "rw"}}
            package_script = os.path.abspath(
                os.path.join(self._benchmark_path, self.language_name, "package.sh")
            )
            # does this benchmark has package.sh script?
            if os.path.exists(package_script):
                volumes[package_script] = {
                    "bind": "/mnt/function/package.sh",
                    "mode": "ro",
                }

            # run Docker container to install packages
            PACKAGE_FILES = {
                Language.PYTHON: "requirements.txt",
                Language.NODEJS: "package.json",
                Language.CPP: "CMakeLists.txt",
                Language.JAVA: "pom.xml",
                Language.RUST: "Cargo.toml",
            }
            file = os.path.join(output_dir, PACKAGE_FILES[self.language])
            if os.path.exists(file):
                try:
                    self.logging.info(
                        "Docker build of benchmark dependencies in container "
                        f"of image {builder_image}"
                    )
                    self.logging.info(
                        "Docker mount of benchmark code from path {path}".format(
                            path=os.path.abspath(output_dir)
                        )
                    )
                    container = self._docker_client.containers.run(
                        builder_image,
                        volumes=volumes,
                        environment={
                            "CONTAINER_UID": str(os.getuid()),
                            "CONTAINER_GID": str(os.getgid()),
                            "CONTAINER_USER": "docker_user",
                            "APP": self.benchmark,
                            "PLATFORM": self._deployment_name.upper(),
                            "TARGET_ARCHITECTURE": self._experiment_config._architecture,
                        },
                        remove=False,
                        detach=True,
                    )
                    try:
                        exit_code = container.wait()
                        stdout = container.logs()

                        error_log_path: str = ""
                        if exit_code["StatusCode"] != 0:
                            error_log_path = os.path.join(output_dir, "error.log")
                        elif self._verbose:
                            error_log_path = os.path.join(output_dir, "build.log")

                        if exit_code["StatusCode"] != 0 or self._verbose:
                            with open(error_log_path, "wb") as error_file:
                                error_file.write(stdout)

                        if exit_code["StatusCode"] != 0:
                            self.logging.error(
                                f"Build failed! Container exited with "
                                f"code {exit_code['StatusCode']}"
                            )
                            self.logging.error(f"Logs saved to {error_log_path}")
                            raise RuntimeError("Package build failed!")

                        self.logging.debug(f"Build Build logs saved to {error_log_path}")
                    finally:
                        container.remove()

                    # Pass to output information on optimizing builds.
                    # Useful for AWS where packages have to obey size limits.
                    build_output = stdout.decode("utf-8")
                    for line in build_output.split("\n"):
                        if "size" in line:
                            self.logging.info("Docker build: {}".format(line))

                    # For Rust, check if bootstrap binary was created
                    if self.language == Language.RUST:
                        bootstrap_path = os.path.join(output_dir, "bootstrap")
                        if not os.path.exists(bootstrap_path):
                            self.logging.error("Rust build failed: bootstrap binary not found!")
                            self.logging.error(
                                "Build output:\n{}".format(build_output[-2000:])
                            )  # Last 2000 chars
                            raise RuntimeError("Rust build failed: bootstrap binary not created")
                except docker.errors.ContainerError as e:
                    self.logging.error("Package build failed!")
                    self.logging.error(f"Stderr: {e.stderr}")
                    self.logging.error(f"Docker mount volumes: {volumes}")
                    # For Rust, also check bootstrap even if ContainerError occurred
                    if self.language == Language.RUST:
                        bootstrap_path = os.path.join(output_dir, "bootstrap")
                        if not os.path.exists(bootstrap_path):
                            self.logging.error(
                                "Rust bootstrap binary not found after Docker build failure!"
                            )
                    raise e from None
            elif self.language == Language.RUST:
                # Package file doesn't exist
                error_msg = f"Package file {file} not found in {output_dir}"
                self.logging.error(error_msg)
                # List files in output_dir for debugging
                files_in_dir = os.listdir(output_dir) if os.path.exists(output_dir) else []
                self.logging.error(f"Files in output_dir: {files_in_dir}")
                raise RuntimeError(
                    f"{error_msg}. For Rust, Cargo.toml must exist after merging wrapper "
                    "and benchmark files. "
                    "Check that Cargo.toml merge completed successfully."
                )

    def recalculate_code_size(self) -> float:
        """Recalculate and update the code package size.

        Measures the current size of the output directory and updates
        the internal code size tracking.

        Returns:
            int: Updated code package size in bytes
        """
        self._code_size = Benchmark.directory_size(self._output_dir)
        return self._code_size

    def build(
        self,
        package_build_step: Callable[[str, Language, str, str, str, bool], Tuple[str, float]],
        container_client: DockerContainer | None,
        container_build_step: Callable[[str, Language, str, str, str, bool], Tuple[str, float]]
        | None,
    ) -> Tuple[bool, str | None, SystemVariant, str | None]:
        """Build the complete benchmark deployment package.

        Orchestrates the entire build process for a benchmark, including:
        - Code copying and dependency installation
        - Adding benchmark data and deployment-specific files
        - Running platform-specific build and packaging steps
          (e.g., zipping, creating container image).
        - Cache validation and reuse if possible
        - Cache updates after successful build

        Args:
            package_build_step: Platform-specific build function for code package
            container_client: Docker client for building container images (if container deployment)
            container_build_step: Platform-specific build function for container deployments

        Returns:
            Tuple containing:
                - bool: Whether a new build was performed (False if cached)
                - str: Path to the built code package
                - SystemVariant: Selected deployment variant
                - str: Container URI (empty string if not container deployment)
        """
        # Skip build if files are up to date and user didn't enforce rebuild
        if self.is_cached and self.is_cached_valid:
            if self.system_variant.is_container:
                if self._container_uri is None:
                    assert container_client is not None
                    self._container_uri = container_client.push_to_registry(
                        self.benchmark,
                        self.language_name,
                        self.language_version,
                        self.architecture,
                    )
                    self._cache_client.update_container_uri(
                        self._deployment_name,
                        self,
                        self._container_uri,
                    )
                self.logging.info(
                    "Using cached benchmark {} from container image {}".format(
                        self.benchmark, self.container_uri
                    )
                )
                return False, None, self.system_variant, self.container_uri
            else:
                self.logging.info(
                    "Using cached benchmark {} at {}".format(self.benchmark, self.code_location)
                )
                return False, self.code_location, self.system_variant, None

        msg = (
            "no cached code package/container."
            if not self.is_cached
            else "cached code package is not up to date/build enforced."
        )
        self.logging.info("Building benchmark {}. Reason: {}".format(self.benchmark, msg))
        # clear existing cache information
        self._code_package = None

        # create directory to be deployed
        if os.path.exists(self._output_dir):
            shutil.rmtree(self._output_dir)
        os.makedirs(self._output_dir)

        self.copy_code(self._output_dir)
        self.add_benchmark_data(self._output_dir)
        self.add_deployment_files(self._output_dir)
        self.add_deployment_package(self._output_dir)

        # For Rust, remove any existing Cargo.lock to ensure it's regenerated
        # with correct constraints
        if self.language == Language.RUST:
            cargo_lock = os.path.join(self._output_dir, "Cargo.lock")
            if os.path.exists(cargo_lock):
                self.logging.info(
                    f"Removing existing Cargo.lock at {cargo_lock} to ensure regeneration "
                    "with correct dependency versions"
                )
                os.remove(cargo_lock)

        """
            We have two main build paths:
            (1) Code Package. There, we finish by installing dependencies,
                and let the platform figure out the details of code package,
                such as exact directory distribution.
            (2) Container build. There, we install all dependencies inside the container.
        """

        self._container_uri = None
        # Only C++ function images build in a builder stage; others install dependencies
        # on top of the runtime image.
        builder = (
            self.resolve_builder_image()
            if not self.system_variant.is_container or self.language == Language.CPP
            else None
        )
        builder_image = builder["name"] if builder else None
        if self.system_variant.is_container:
            assert container_client is not None

            """
                Generate custom Dockerfile for C++ benchmarks
            """
            if self.language == Language.CPP:
                from sebs.cpp_dependencies import CppDependencies

                template_path = os.path.join(
                    get_resource_path("dockerfiles"),
                    self._deployment_name,
                    "cpp",
                    "Dockerfile.function",
                )
                with open(template_path, "r") as f:
                    dockerfile_template = f.read()

                dockerfile_content = CppDependencies.generate_dockerfile(
                    self._benchmark_config._cpp_dependencies,
                    dockerfile_template,
                    self._system_config.version(),
                    previous_version=self._system_config.previous_version(),
                    docker_client=self._docker_client,
                    docker_repository=self._system_config.docker_repository(),
                    logger=self.logging,
                )
                dockerfile_path = os.path.join(self._output_dir, "Dockerfile")
                with open(dockerfile_path, "w") as f:
                    f.write(dockerfile_content)

                self.logging.info(
                    f"Generated custom Dockerfile for C++ benchmark with "
                    f"{len(self._benchmark_config._cpp_dependencies)} explicit dependencies"
                )

            _, self._container_uri, self._code_size = container_client.build_base_image(
                os.path.abspath(self._output_dir),
                self.language,
                self.language_version,
                self.architecture,
                self.benchmark,
                self.is_cached_valid,
                builder_image,
            )
            self.logging.info(
                f"Created function container {self._container_uri},"
                f" code package (source hash: {self.hash}), for run on {self._deployment_name}"
                f" with {self.language_name}:{self.language_version}"
            )

            """
                OpenWhisk requires a code package in addition to the container.
            """

            if container_build_step is not None:
                self._code_location, self._code_size = package_build_step(
                    os.path.abspath(self._output_dir),
                    self.language,
                    self.language_version,
                    self.architecture,
                    self.benchmark,
                    self.is_cached_valid,
                )

        else:
            self.install_dependencies(self._output_dir, builder_image)

            # For Rust, verify bootstrap binary exists after dependency installation
            if self.language == Language.RUST:
                bootstrap_path = os.path.join(self._output_dir, "bootstrap")
                if not os.path.exists(bootstrap_path):
                    self.logging.error(
                        f"Rust bootstrap binary not found at {bootstrap_path} "
                        "after install_dependencies!"
                    )
                    raise RuntimeError(
                        f"Rust build failed: bootstrap binary not created at {bootstrap_path}. "
                        "Check Docker build logs above for compilation errors."
                    )

            self._code_location, self._code_size = package_build_step(
                os.path.abspath(self._output_dir),
                self.language,
                self.language_version,
                self.architecture,
                self.benchmark,
                self.is_cached_valid,
            )
            self.logging.info(
                (
                    "Created code package (source hash: {hash}), for run on {deployment}"
                    + " with {language}:{runtime}"
                ).format(
                    hash=self.hash,
                    deployment=self._deployment_name,
                    language=self.language_name,
                    runtime=self.language_version,
                )
            )

        """
            Update can handle both update of an existing cache structure
            or creating an entirely new one.
        """
        build_info: Build = {
            "built": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "builder_image": builder,
        }
        self._cache_client.update_code_package(self._deployment_name, self, build_info)
        self.query_cache()

        return (
            True,
            self._code_location,
            self._system_variant,
            self._container_uri,
        )

    def prepare_input(
        self,
        system_resources: SystemResources,
        size: str,
        replace_existing: bool = False,
    ) -> Dict[str, str]:
        """Prepare benchmark input data and allocate cloud resources.

        Locates the benchmark's input generator module (`input.py`), determines
        storage requirements (object storage buckets, NoSQL tables), and invokes
        the `generate_input` function from the module to create and upload
        input data. Handles the setup of cloud storage buckets and NoSQL databases
        required by the benchmark.
        Updates the cache with storage details after successful preparation.

        Args:
            system_resources: Cloud system resources manager
            size: Benchmark workload size ('small', 'medium', 'large')
            replace_existing: Whether to replace existing input data

        Returns:
            Dict[str, str]: Input configuration for the benchmark function
        """
        if hasattr(self._benchmark_input_module, "buckets_count"):
            buckets = self._benchmark_input_module.buckets_count()
            storage = system_resources.get_storage(replace_existing)
            input, output = storage.benchmark_data(self.benchmark, buckets)

            self._uses_storage = len(input) > 0 or len(output) > 0

            storage_func = storage.uploader_func
            bucket = storage.get_bucket(Resources.StorageBucketType.BENCHMARKS)
        else:
            input = []
            output = []
            storage_func = None
            bucket = None

        """
            Handle key-value storage.
            This part is optional - only selected benchmarks implement this.
        """
        if hasattr(self._benchmark_input_module, "allocate_nosql"):
            nosql_storage = system_resources.get_nosql_storage()
            for (
                name,
                table_properties,
            ) in self._benchmark_input_module.allocate_nosql().items():
                nosql_storage.create_benchmark_tables(
                    self._benchmark,
                    name,
                    table_properties["primary_key"],
                    table_properties.get("secondary_key"),
                )

            self._uses_nosql = True
            nosql_func = nosql_storage.write_to_table
        else:
            nosql_func = None

        # buckets = mod.buckets_count()
        # storage.allocate_buckets(self.benchmark, buckets)
        # Get JSON and upload data as required by benchmark
        input_config = self._benchmark_input_module.generate_input(
            self._benchmark_data_path,
            size,
            bucket,
            input,
            output,
            storage_func,
            nosql_func,
        )

        # Cache only once we data is in the cloud.
        if hasattr(self._benchmark_input_module, "buckets_count"):
            self._cache_client.update_storage(
                storage.deployment_name(),
                self._benchmark,
                {
                    "buckets": {
                        "input": storage.input_prefixes,
                        "output": storage.output_prefixes,
                        "input_uploaded": True,
                    }
                },
            )

        if hasattr(self._benchmark_input_module, "allocate_nosql"):
            nosql_storage.update_cache(self._benchmark)

        self._input_processed = True
        self._prepared_inputs[size] = input_config

        return input_config

    def validate_output(
        self, input_config: dict, output: dict, storage: Optional[PersistentStorage] = None
    ) -> str | None:
        """Validate benchmark output against expected values.

        Delegates to the benchmark's input module `validate_output` function
        if it is defined. Passes the optional storage client through when the
        module's validator declares a ``storage`` parameter. Logs a warning and
        returns an error message when no validation function is available.

        Args:
            input_config: The input configuration used to invoke the benchmark
            output: The output returned by the benchmark function handler
            storage: Optional persistent storage client for download-based checks

        Returns:
            None if validation passes, or a string describing the failure reason
        """
        if hasattr(self._benchmark_input_module, "validate_output"):
            fn = self._benchmark_input_module.validate_output
            return fn(self._benchmark_data_path, input_config, output, str(self._language), storage)

        self.logging.warning(f"Benchmark {self._benchmark} does not implement validate_output.")
        return f"Benchmark {self._benchmark} does not implement validate_output"

    def code_package_modify(self, filename: str, data: bytes) -> None:
        """
        Updates a specific file within the code package without rebuilding
        the entire package. Currently only supports ZIP archive packages.
        This is used in experiments that modify the size of input package.

        Does not support resizing containers or Azure deployments (non-ZIP).

        Args:
            filename: Name of the file to modify within the package
            data: New content for the file as bytes

        Raises:
            NotImplementedError: If the code package is not a ZIP archive
        """
        if not self.system_variant.is_container and self.code_package_is_archive():
            assert self.code_location is not None
            self._update_zip(self.code_location, filename, data)
            new_size = self.code_package_recompute_size() / 1024.0 / 1024.0
            self.logging.info(f"Modified zip package {self.code_location}, new size {new_size} MB")
        else:
            raise NotImplementedError()

    def code_package_is_archive(self) -> bool:
        """Check if the code package is an archive file.

        Determines whether the code package is stored as an archive file
        (ZIP) rather than a directory structure.

        Returns:
            bool: True if package is a ZIP archive, False if it's a directory
        """

        if self.system_variant.is_container:
            return False

        code_location = self.code_location
        assert code_location is not None
        if os.path.isfile(code_location):
            extension = os.path.splitext(code_location)[1]
            return extension in [".zip"]
        return False

    def code_package_recompute_size(self) -> float:
        """Recalculate the size of the code package file.

        Updates the internal size tracking after modifications to the
        code package file.

        Returns:
            float: Updated package size in bytes
        """
        if self.system_variant.is_container:
            raise NotImplementedError()

        if self.code_location is None:
            raise RuntimeError("Code location is not set!")

        bytes_size = os.path.getsize(self.code_location)
        self._code_size = bytes_size
        return bytes_size

    @staticmethod
    def _update_zip(zipname: str, filename: str, data: bytes) -> None:
        """Update a file within a ZIP archive.

        Replaces the content of a specific file within a ZIP archive
        while preserving all other files and archive metadata.

        Creates a temporary zip file, copies all items from the original except
        the target file (if it exists), and adds/replaces the target file with
        new data. Finally, replaces the original zip with the temporary one.
        Based on method from:
        https://stackoverflow.com/questions/25738523/how-to-update-one-file-inside-zip-file-using-python

        Args:
            zipname: Path to the ZIP archive to modify
            filename: Name of the file to update within the archive
            data: New content for the file as bytes
        """
        import zipfile
        import tempfile

        # generate a temp file
        tmpfd, tmpname = tempfile.mkstemp(dir=os.path.dirname(zipname))
        os.close(tmpfd)

        # create a temp copy of the archive without filename
        with zipfile.ZipFile(zipname, "r") as zin:
            with zipfile.ZipFile(tmpname, "w") as zout:
                zout.comment = zin.comment  # preserve the comment
                for item in zin.infolist():
                    if item.filename != filename:
                        zout.writestr(item, zin.read(item.filename))

        # replace with the temp archive
        os.remove(zipname)
        os.rename(tmpname, zipname)

        # now add filename with its new data
        with zipfile.ZipFile(zipname, mode="a", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(filename, data)


class BenchmarkModuleInterface:
    """Interface definition for benchmark input modules.
    Useful for static type hinting with mypy and documentation.

    This class defines the interface that benchmark input modules
    must implement to provide input data generation, storage allocation,
    and NoSQL database setup for benchmarks.

    All methods are static as they operate on benchmark data rather than
    instance state. Benchmark modules are dynamically loaded from the
    input.py file in each benchmark directory.
    """

    @staticmethod
    @abstractmethod
    def buckets_count() -> Tuple[int, int]:
        """Get the number of storage buckets required by the benchmark.

        Returns:
            Tuple[int, int]: Number of (input_buckets, output_buckets) needed
        """
        pass

    @staticmethod
    @abstractmethod
    def allocate_nosql() -> Dict[str, Dict[str, str]]:
        """Define NoSQL table requirements for the benchmark.

        Returns:
            Dict containing table definitions with primary and secondary keys:
            {
                'table_name': {
                    'primary_key': 'key_field_name',
                    'secondary_key': 'optional_secondary_key_name'
                }
            }
        """
        pass

    @staticmethod
    @abstractmethod
    def generate_input(
        data_dir: Optional[str],
        size: str,
        benchmarks_bucket: Optional[str],
        input_paths: List[str],
        output_paths: List[str],
        upload_func: Optional[Callable[[int, str, str], None]],
        nosql_func: Optional[
            Callable[[str, str, dict, Tuple[str, str], Optional[Tuple[str, str]]], None]
        ],
    ) -> Dict[str, str]:
        """Generate benchmark input data and configuration.

        Creates the input data files and configuration needed for benchmark
        execution, uploading data to cloud storage and NoSQL databases as needed.

        Args:
            data_dir: Directory containing benchmark data files
            size: Benchmark workload size ('small', 'medium', 'large')
            benchmarks_bucket: Name of the cloud storage bucket for data
            input_paths: List of input data paths in cloud storage
            output_paths: List of output data paths in cloud storage
            upload_func: Function for uploading files to cloud storage
            nosql_func: Function for writing data to NoSQL databases

        Returns:
            Dict[str, str]: Input configuration dictionary for the benchmark
        """
        pass

    @staticmethod
    def validate_output(
        data_dir: str | None,
        input_config: dict,
        output: dict,
        language: str,
        storage: Optional[PersistentStorage],
    ) -> str | None:
        """Validate benchmark output against expected values.

        Checks that the benchmark function's output is correct for the given
        input. This optional method can be implemented in each benchmark's
        input.py to enable output validation during regression testing.

        Args:
            data_dir: Directory containing benchmark data files (if exists)
            input_config: The input configuration used to invoke the benchmark
            output: The output returned by the benchmark function handler
            language: Benchmark implementation language (e.g., 'python', 'nodejs')
            storage: Storage interface for downloading output files if needed for validation

        Returns:
            None if validation passes, or a string describing the failure reason
        """
        return None


def load_benchmark_input(benchmark_path: str) -> BenchmarkModuleInterface:
    """Dynamically load the input module for a benchmark.

    Loads the input.py file from the benchmark directory and returns it
    as a module interface for generating benchmark input data.

    Args:
        benchmark_path: Path to the benchmark directory containing input.py

    Returns:
        BenchmarkModuleInterface: Loaded input module with benchmark-specific
            input generation functions

    Raises:
        FileNotFoundError: If input.py is not found in the benchmark directory
        ImportError: If the input module cannot be loaded
    """
    # Look for input generator file in the directory containing benchmark
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("input", os.path.join(benchmark_path, "input.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod  # type: ignore
