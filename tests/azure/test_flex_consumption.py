# Copyright 2020-2026 ETH Zurich and the SeBS authors. All rights reserved.
from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from typing import TYPE_CHECKING, cast

import sebs
from sebs.faas.function import Trigger

if TYPE_CHECKING:
    import sebs.azure


class AzureFlexConsumption(unittest.TestCase):
    """Integration tests for Azure Functions Flex Consumption deployments.

    Tests Flex Consumption function creation, zip deployment, HTTP invocation,
    scale/memory reconfiguration, caching, and cleanup against live Azure.
    Requires Azure service principal credentials (AZURE_SECRET_APPLICATION_ID,
    AZURE_SECRET_TENANT, AZURE_SECRET_PASSWORD).
    """

    BENCHMARK_NAME = "110.dynamic-html"
    RESOURCE_PREFIX = "flexunit"

    BASE_CONFIG = {
        "deployment": {
            "name": "azure",
            "azure": {
                "region": os.environ.get("SEBS_AZURE_REGION", "swedencentral"),
                "plan": "flex-consumption",
                "flex-consumption": {
                    "maximum-instance-count": 40,
                    "always-ready-instances": 0,
                    "per-instance-concurrency": 1,
                },
            },
        },
        "experiments": {
            "deployment": "azure",
            "runtime": {"language": "python", "version": "3.11"},
            "update_code": False,
            "update_storage": False,
            "download_results": False,
            "architecture": "x64",
            "system_variant": "package",
        },
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp_dir.cleanup)
        cls.client = sebs.SeBS(cls.tmp_dir.name, cls.tmp_dir.name)

        cls.deployment_client = cast("sebs.azure.Azure", cls.client.get_deployment(cls.BASE_CONFIG))
        cls.addClassCleanup(cls.deployment_client.shutdown)

        # Pin a fresh ID: prefix matching must never attach this test to another run.
        resources = cls.deployment_client.config.resources
        resources.resources_id = f"{cls.RESOURCE_PREFIX}-{uuid.uuid4().hex[:8]}"
        group = f"sebs_resource_group_{resources.resources_id}"
        cli = cls.deployment_client.cli_instance
        exists = json.loads(
            cli.execute(f"az group exists --name {group} --only-show-errors").decode("utf-8")
        )
        if exists is not False:
            raise RuntimeError(f"Refusing to use an existing or unverified test group: {group}")
        if resources.resource_group(cli) != group:
            raise RuntimeError("Test resource group differs from the requested fresh group")
        # Register only this newly created group, including when later setup fails.
        cls.addClassCleanup(resources.delete_resource_group, cli, group, wait=False)
        cls.deployment_client.initialize()
        cls.experiment_config = cls.client.get_experiment_config(cls.BASE_CONFIG["experiments"])
        cls.benchmark = cls.client.get_benchmark(
            cls.BENCHMARK_NAME, cls.deployment_client, cls.experiment_config
        )
        cls.bench_input = cls.benchmark.prepare_input(
            system_resources=cls.deployment_client.system_resources, size="test"
        )

    def _get_function(self, suffix: str) -> sebs.azure.AzureFunction:
        """Create/get a function with the given suffix appended to the default name."""
        name = "{}-{}".format(self.deployment_client.default_function_name(self.benchmark), suffix)
        return cast(
            "sebs.azure.AzureFunction", self.deployment_client.get_function(self.benchmark, name)
        )

    def _invoke_sync(self, func: sebs.azure.AzureFunction, func_input: dict):
        """Invoke function via HTTP trigger and verify response."""
        triggers = func.triggers(Trigger.TriggerType.HTTP)
        self.assertGreater(len(triggers), 0, "No HTTP triggers found on function")
        ret = triggers[0].sync_invoke(func_input)
        self.assertFalse(ret.stats.failure)
        self.assertTrue(ret.request_id)
        self.assertGreater(ret.times.client, ret.times.benchmark)

    def _scale_config(self, func_name: str) -> dict:
        """Fetch live Flex Consumption scale config via Azure CLI."""
        rg = self.deployment_client.config.resources.resource_group(
            self.deployment_client.cli_instance
        )
        raw = self.deployment_client.cli_instance.execute(
            f"az functionapp scale config show --name {func_name} --resource-group {rg}"
        )
        return json.loads(raw.decode("utf-8"))

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------

    def test_create_and_invoke_flex_consumption_python(self):
        """Test Flex Consumption creation, zip deployment, and HTTP invocation."""
        func = self._get_function("flex")
        triggers = func.triggers(Trigger.TriggerType.HTTP)
        self.assertGreater(len(triggers), 0)
        self.assertTrue(triggers[0].url.startswith("https://"))

        # 110.dynamic-html requests 128 MB -> snaps to minimum Flex tier (512 MB)
        self.assertEqual(func.config.memory, 512)
        scale = self._scale_config(func.name)
        self.assertEqual(scale["instanceMemoryMB"], 512)
        self.assertEqual(scale["maximumInstanceCount"], 40)
        self.assertEqual(scale["triggers"]["http"]["perInstanceConcurrency"], 1)

        self._invoke_sync(func, self.bench_input)

    def test_update_flex_consumption_memory(self):
        """Test updating Flex Consumption instance memory via update_function_configuration."""
        func = self._get_function("flex")
        original_memory = self.benchmark.benchmark_config.memory
        try:
            self.benchmark.benchmark_config.memory = 2048
            self.deployment_client.update_function_configuration(func, self.benchmark)
            self.assertEqual(func.config.memory, 2048)

            scale = self._scale_config(func.name)
            self.assertEqual(scale["instanceMemoryMB"], 2048)

            self._invoke_sync(func, self.bench_input)
        finally:
            self.benchmark.benchmark_config.memory = original_memory

    def test_flex_consumption_caching(self):
        """Test that Flex Consumption functions and HTTP triggers are cached and reused."""
        func1 = self._get_function("flex")
        first_url = func1.triggers(Trigger.TriggerType.HTTP)[0].url

        func2 = self._get_function("flex")
        second_url = func2.triggers(Trigger.TriggerType.HTTP)[0].url

        self.assertEqual(first_url, second_url)


if __name__ == "__main__":
    unittest.main()
