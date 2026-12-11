#!/usr/bin/env python3
"""
    Main CLI driver for SeBS.

    Defines all entry points for the CLI interface.
"""


import json
import glob
import logging
import functools
import os
from pathlib import Path
import sys
import traceback
from typing import cast, List, Optional

import click
import docker

import sebs
from sebs import SeBS
from sebs.sebs_types import Storage as StorageTypes
from sebs.sebs_types import NoSQLStorage as NoSQLStorageTypes
from sebs.sebs_types import SQLStorage as SQLStorageTypes
from sebs.regression import regression_suite
from sebs.utils import get_project_root, update_nested_dict, append_nested_dict, catch_interrupt
from sebs.faas import System as FaaSSystem
from sebs.faas.function import Trigger
from sebs.statistics import print_stats

deployment_client: Optional[FaaSSystem] = None
sebs_client: Optional[SeBS] = None


class ExceptionProcesser(click.Group):
    """Custom Click group that handles exceptions and ensures proper cleanup."""

    def __call__(self, *args, **kwargs):
        """Execute the command group with exception handling and cleanup."""
        try:
            return self.main(*args, **kwargs)
        except Exception as e:
            if sebs_client is not None:
                sebs_client.logging.error(e)
                sebs_client.logging.error("# Experiments failed! See out.log for details")
            else:
                logging.error(e)
                logging.error("# Experiments failed! See out.log for details")
            traceback.print_exc()
            raise SystemExit(1)
        finally:
            # Close
            if deployment_client is not None:
                deployment_client.shutdown()
            if sebs_client is not None:
                sebs_client.shutdown()


def simplified_common_params(func):
    """Decorator that adds simplified common CLI parameters for basic commands."""

    @click.option(
        "--config",
        required=True,
        type=click.Path(readable=True),
        help="Location of experiment config.",
    )
    @click.option("--output-dir", default=os.path.curdir, help="Output directory for results.")
    @click.option("--output-file", default="out.log", help="Output filename for logging.")
    @click.option(
        "--cache",
        default=os.path.join(os.path.curdir, "cache"),
        help="Location of experiments cache.",
    )
    @click.option("--verbose/--no-verbose", default=False, help="Verbose output.")
    @click.option(
        "--preserve-out/--no-preserve-out",
        default=True,
        help="Preserve current results in output directory.",
    )
    @click.option(
        "--language",
        default=None,
        type=click.Choice(["python", "nodejs", "java", "cpp"]),
        help="Benchmark language",
    )
    @click.option("--language-version", default=None, type=str, help="Benchmark language version")
    @click.option(
        "--language-variant",
        default=None,
        type=str,
        help="Benchmark language variant (e.g. bun, llrt, pypy)",
    )
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        """Internal Click wrapper."""
        return func(*args, **kwargs)

    return wrapper


def common_params(func):
    """Decorator that adds full common CLI parameters for deployment commands."""

    @click.option(
        "--update-code/--no-update-code",
        default=False,
        help="Update function code in cache and cloud deployment.",
    )
    @click.option(
        "--update-storage/--no-update-storage",
        default=False,
        help="Update benchmark storage files in cloud deployment.",
    )
    @click.option(
        "--deployment",
        default=None,
        type=click.Choice(["azure", "aws", "gcp", "local", "openwhisk"]),
        help="Cloud deployment to use.",
    )
    @click.option(
        "--architecture",
        default=None,
        type=click.Choice(["x64", "arm64"]),
        help="Target architecture",
    )
    @click.option(
        "--system-variant",
        default=None,
        type=str,
        help="Optional system-specific deployment variant interpreted by the selected platform.",
    )
    @click.option(
        "--resource-prefix",
        default=None,
        type=str,
        help="Resource prefix to look for.",
    )
    @simplified_common_params
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        """Internal Click wrapper."""
        return func(*args, **kwargs)

    return wrapper


def storage_params(func):
    """Decorator that adds CLI parameters for user-deployed storage."""

    @click.option(
        "--storage-configuration",
        type=str,
        multiple=True,
        help="JSON configuration of deployed storage, as written by 'sebs storage start'.",
    )
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        """Internal Click wrapper."""
        return func(*args, **kwargs)

    return wrapper


def validate_external_address(address: Optional[str]) -> Optional[str]:
    """Reject external storage addresses with a port.

    Each storage instance appends its own mapped port, so a single port
    would advertise the same endpoint for all storage types.
    """
    if address is not None and sebs.utils.address_has_port(address):
        raise click.BadParameter(
            f"'{address}' contains a port. Each storage instance appends its own mapped "
            "port; to advertise a different port, edit external_address in the generated "
            "storage configuration."
        )
    return address


def parse_common_params(
    config,
    output_dir,
    output_file,
    cache,
    verbose,
    preserve_out,
    update_code,
    update_storage,
    deployment,
    language,
    language_version,
    language_variant,
    architecture,
    system_variant,
    resource_prefix: Optional[str] = None,
    initialize_deployment: bool = True,
    ignore_cache: bool = False,
    storage_configuration: Optional[List[str]] = None,
):
    """Parse and process common CLI parameters, initialize SeBS and deployment clients.

    Returns:
        (configuration object, output directory, logging filename, sebs client, deployment client)
    """
    global sebs_client, deployment_client
    try:
        config_obj = json.load(open(config, "r"))
    except FileNotFoundError:
        raise RuntimeError(f"Configuration file {config} not found.") from None

    os.makedirs(output_dir, exist_ok=True)
    logging_filename = os.path.abspath(os.path.join(output_dir, output_file))

    sebs_client = sebs.SeBS(cache, output_dir, verbose, logging_filename)
    output_dir = sebs.utils.create_output(output_dir, preserve_out, verbose)

    sebs_client.logging.info("Created experiment output at {}".format(output_dir))

    # CLI overrides JSON options
    update_nested_dict(config_obj, ["experiments", "runtime", "language"], language)
    update_nested_dict(config_obj, ["experiments", "runtime", "version"], language_version)
    update_nested_dict(config_obj, ["experiments", "runtime", "language-variant"], language_variant)
    update_nested_dict(config_obj, ["deployment", "name"], deployment)
    update_nested_dict(config_obj, ["experiments", "update_code"], update_code)
    update_nested_dict(config_obj, ["experiments", "update_storage"], update_storage)
    update_nested_dict(config_obj, ["experiments", "architecture"], architecture)
    update_nested_dict(config_obj, ["experiments", "system_variant"], system_variant)

    selected_deployment = config_obj.get("deployment", {}).get("name")
    if selected_deployment and "system_variant" not in config_obj.get("experiments", {}):
        config_obj["experiments"]["system_variant"] = sebs_client.config.default_system_variant(
            selected_deployment
        )

    # set the path the configuration was loaded from
    update_nested_dict(config_obj, ["deployment", "local", "path"], config)

    if storage_configuration is not None:
        for cfg_f in storage_configuration:
            sebs_client.logging.info(f"Loading storage configuration from {cfg_f}")

            cfg = json.load(open(cfg_f, "r"))
            append_nested_dict(config_obj, ["deployment", selected_deployment, "storage"], cfg)

    if initialize_deployment:
        deployment_client = sebs_client.get_deployment(
            config_obj, logging_filename=logging_filename
        )
        deployment_client.initialize(resource_prefix=resource_prefix)
    else:
        deployment_client = None

    if ignore_cache:
        sebs_client.ignore_cache()

    catch_interrupt()

    return config_obj, output_dir, logging_filename, sebs_client, deployment_client


@click.group(cls=ExceptionProcesser)
def cli():
    """SeBS - Serverless Benchmark Suite command-line interface."""
    pass


@cli.group()
def benchmark():
    """Benchmark management commands."""
    pass


@benchmark.command()
@click.argument("benchmark", type=str)  # , help="Benchmark to be used.")
@click.argument(
    "benchmark-input-size", type=click.Choice(["test", "small", "large"])
)  # help="Input test size")
@click.option("--repetitions", default=5, type=int, help="Number of experimental repetitions.")
@click.option(
    "--trigger",
    type=click.Choice(["library", "http"]),
    default="http",
    help="Function trigger to be used.",
)
@click.option(
    "--memory",
    default=None,
    type=int,
    help="Override default memory settings for the benchmark function.",
)
@click.option(
    "--timeout",
    default=None,
    type=int,
    help="Override default timeout settings for the benchmark function.",
)
@click.option(
    "--function-name",
    default=None,
    type=str,
    help="Override function name for random generation.",
)
@click.option(
    "--image-tag-prefix",
    default=None,
    type=str,
    help="Attach prefix to generated Docker image tag.",
)
@storage_params
@click.option(
    "--validate/--no-validate",
    default=False,
    help="Validate benchmark output after each invocation.",
)
@common_params
def invoke(
    benchmark,
    benchmark_input_size,
    repetitions,
    trigger,
    memory,
    timeout,
    function_name,
    image_tag_prefix,
    validate,
    **kwargs,
):
    """Invoke a benchmark function with specified configuration and measure performance."""
    (config, output_dir, logging_filename, sebs_client, deployment_client) = parse_common_params(
        **kwargs
    )

    if image_tag_prefix is not None:
        sebs_client.config.image_tag_prefix = image_tag_prefix

    experiment_config = sebs_client.get_experiment_config(config["experiments"])
    update_nested_dict(config, ["experiments", "benchmark"], benchmark)
    benchmark_obj = sebs_client.get_benchmark(
        benchmark,
        deployment_client,
        experiment_config,
        logging_filename=logging_filename,
    )

    if memory is not None:
        benchmark_obj.benchmark_config.memory = memory
    if timeout is not None:
        benchmark_obj.benchmark_config.timeout = timeout

    input_config = benchmark_obj.prepare_input(
        deployment_client.system_resources,
        size=benchmark_input_size,
        replace_existing=experiment_config.update_storage,
    )

    func = deployment_client.get_function(
        benchmark_obj,
        function_name if function_name else deployment_client.default_function_name(benchmark_obj),
    )

    # Update configuration

    result = sebs.experiments.ExperimentResult(experiment_config, deployment_client.config)
    result.begin()

    trigger_type = Trigger.TriggerType.get(trigger)
    triggers = func.triggers(trigger_type)
    if len(triggers) == 0:
        trigger = deployment_client.create_trigger(func, trigger_type)
    else:
        trigger = triggers[0]
    for i in range(repetitions):
        sebs_client.logging.info(f"Beginning repetition {i + 1}/{repetitions}")
        ret = trigger.sync_invoke(input_config)
        if ret.stats.failure:
            sebs_client.logging.info(f"Failure on repetition {i + 1}/{repetitions}")
            # deployment_client.get_invocation_error(
            #    function_name=func.name, start_time=start_time, end_time=end_time
            # )
        elif validate:
            output = ret.output.get("result", {})
            storage = (
                deployment_client.system_resources.get_storage()
                if benchmark_obj.uses_storage
                else None
            )
            error = benchmark_obj.validate_output(input_config, output, storage)
            if error is None:
                sebs_client.logging.info(
                    f"Repetition {i + 1}/{repetitions}: output validation passed"
                )
            else:
                sebs_client.logging.error(
                    f"Repetition {i + 1}/{repetitions}: output validation failed: {error}"
                )
        result.add_invocation(func, ret)
    result.end()

    result_file = os.path.join(output_dir, "experiments.json")
    with open(result_file, "w") as out_f:
        out_f.write(sebs.utils.serialize(result))
    sebs_client.logging.info("Save results to {}".format(os.path.abspath(result_file)))


@benchmark.command()
@common_params
def process(**kwargs):
    """Process benchmark results and download cloud metrics."""
    (
        config,
        output_dir,
        logging_filename,
        sebs_client,
        deployment_client,
    ) = parse_common_params(**kwargs)

    result_file = os.path.join(output_dir, "experiments.json")
    sebs_client.logging.info("Load results from {}".format(os.path.abspath(result_file)))
    with open(result_file, "r") as in_f:
        config = json.load(in_f)
        experiments = sebs.experiments.ExperimentResult.deserialize(
            config,
            sebs_client.cache_client,
            sebs_client.generate_logging_handlers(logging_filename),
        )

    for func in experiments.functions():
        deployment_client.download_metrics(
            func,
            *experiments.times(),
            experiments.invocations(func),
            experiments.metrics(func),
        )

    output_file = os.path.join(output_dir, "results.json")
    with open(output_file, "w") as out_f:
        out_f.write(sebs.utils.serialize(experiments))
    sebs_client.logging.info("Save results to {}".format(output_file))


@benchmark.command()
@click.argument("results", type=click.Path(dir_okay=False, readable=True))
def statistics(results):
    """Display statistics from benchmark results file."""
    logger = logging.getLogger("Statistics")
    logger.setLevel(logging.INFO)
    logger = sebs.utils.ColoredWrapper("Statistics", logger)

    logging.info(f"Load results from {results}")
    with open(results, "r") as in_f:
        config = json.load(in_f)
        experiments = sebs.experiments.ExperimentResult.deserialize(config, None, None)

    print_stats(logger, experiments)


@benchmark.command()
@click.argument("benchmark", type=str)  # , help="Benchmark to be used.")
@click.option(
    "--function-name",
    default=None,
    type=str,
    help="Override function name for random generation.",
)
@click.option(
    "--image-tag-prefix",
    default=None,
    type=str,
    help="Attach prefix to generated Docker image tag.",
)
@common_params
def package(
    benchmark,
    function_name,
    image_tag_prefix,
    **kwargs,
):
    """Package a benchmark function without invoking it."""
    (
        config,
        output_dir,
        logging_filename,
        sebs_client,
        deployment_client,
    ) = parse_common_params(**kwargs)
    if image_tag_prefix is not None:
        sebs_client.config.image_tag_prefix = image_tag_prefix

    experiment_config = sebs_client.get_experiment_config(config["experiments"])
    update_nested_dict(config, ["experiments", "benchmark"], benchmark)
    benchmark_obj = sebs_client.get_benchmark(
        benchmark,
        deployment_client,
        experiment_config,
        logging_filename=logging_filename,
    )

    deployment_client.build_function(
        benchmark_obj,
        function_name if function_name else deployment_client.default_function_name(benchmark_obj),
    )


@benchmark.command()
@click.argument(
    "benchmark-input-size", type=click.Choice(["test", "small", "large"])
)  # help="Input test size")
@click.option(
    "--benchmark-name",
    default=None,
    type=str,
    help="Run only the selected benchmark.",
)
@storage_params
@click.option(
    "--selected-architecture/--all-architectures",
    type=bool,
    default=False,
    help="Skip non-selected CPU architectures.",
)
@click.option(
    "--filter-output/--no-filter-output",
    type=bool,
    default=False,
    help="Filter resource IDs and URls from output.",
)
@common_params
def regression(
    benchmark_input_size,
    benchmark_name,
    storage_configuration,
    selected_architecture,
    filter_output,
    **kwargs,
):
    """Run regression test suite across benchmarks."""

    # for regression, deployment client is initialized locally
    # disable default initialization

    from pathlib import Path

    if Path(kwargs["cache"]) == Path("cache"):
        kwargs["cache"] = os.path.join(os.path.curdir, "regression-cache")

    (config, output_dir, logging_filename, sebs_client, _) = parse_common_params(
        initialize_deployment=False,
        storage_configuration=storage_configuration,
        **kwargs,
    )
    architecture = config["experiments"]["architecture"] if selected_architecture else None
    has_failures = regression_suite(
        sebs_client,
        config["experiments"],
        set((config["deployment"]["name"],)),
        config,
        kwargs["resource_prefix"],
        benchmark_name,
        architecture,
        filter_output,
    )
    # Exit with non-zero code if any tests failed
    sys.exit(1 if has_failures else 0)


@cli.group()
def storage():
    """Storage management commands for object, NoSQL and SQL storage.

    Storage operations have the following characteristics:
    - Start/stop plus SQL readiness and removal.
    - Object storage, NoSQL, SQL, or all configured backends.
    - Port and additional settings.

    Configuration is read from a JSON.
    """
    pass


@storage.command("start")
@click.argument("storage", type=click.Choice(["object", "nosql", "sql", "all"]))
@click.argument("config", type=click.Path(dir_okay=False, readable=True))
@click.option("--output-json", type=click.Path(dir_okay=False, writable=True), default=None)
@click.option(
    "--remove-containers/--no-remove-containers",
    default=True,
    help="Remove containers after stopping.",
)
@click.option(
    "--external-address",
    default=None,
    type=str,
    callback=lambda ctx, param, value: validate_external_address(value),
    help=(
        "Address (IP or hostname, without a port) advertised to benchmark functions. Each "
        "storage instance appends its mapped port. Defaults to the IP of the host's default "
        "network interface."
    ),
)
def storage_start(storage, config, output_json, remove_containers, external_address):
    """Start configured object, NoSQL and SQL storage services.

    The written configuration contains two addresses per storage instance: the
    address used by SeBS on this host, and the external address advertised to
    benchmark functions, which is required for functions running outside of the
    Docker bridge network, e.g., in a Kubernetes cluster.
    """
    import docker

    sebs.utils.global_logging()
    user_storage_config = json.load(open(config, "r"))
    if (
        storage == "sql" or (storage == "all" and "sql" in user_storage_config)
    ) and not output_json:
        raise click.UsageError("SQL storage requires --output-json to retain lifecycle state")

    if storage == "object" or (storage == "all" and "object" in user_storage_config):
        storage_type_name = user_storage_config["object"]["type"]
        storage_type_enum = StorageTypes(storage_type_name)

        storage_type = sebs.SeBS.get_storage_implementation(storage_type_enum)
        storage_config = sebs.SeBS.get_storage_config_implementation(storage_type_enum)
        config = storage_config.deserialize(user_storage_config["object"][storage_type_name])
        config.remove_containers = remove_containers
        if external_address is not None:
            config.external_address = external_address

        storage_instance = storage_type(docker.from_env(), None, None, True)
        storage_instance.config = config

        storage_instance.start()
        storage_instance.check_external_address()

        user_storage_config["object"][storage_type_name] = storage_instance.serialize()
    else:
        user_storage_config.pop("object", None)

    if storage == "nosql" or (storage == "all" and "nosql" in user_storage_config):
        storage_type_name = user_storage_config["nosql"]["type"]
        storage_type_enum = NoSQLStorageTypes(storage_type_name)

        storage_type = sebs.SeBS.get_nosql_implementation(storage_type_enum)
        storage_config = sebs.SeBS.get_nosql_config_implementation(storage_type_enum)
        config = storage_config.deserialize(user_storage_config["nosql"][storage_type_name])
        config.remove_containers = remove_containers
        if external_address is not None:
            config.external_address = external_address

        storage_instance = storage_type(docker.from_env(), None, config)

        storage_instance.start()
        storage_instance.check_external_address()

        key, value = storage_instance.serialize()
        user_storage_config["nosql"][key] = value
    else:
        user_storage_config.pop("nosql", None)

    if storage == "sql" or (storage == "all" and "sql" in user_storage_config):
        if not output_json:
            raise click.UsageError(
                "SQL storage requires --output-json under results/ to retain lifecycle state"
            )
        storage_type_name = user_storage_config["sql"]["type"]
        config_type = sebs.SeBS.get_sql_config_implementation(SQLStorageTypes(storage_type_name))
        sql_config = config_type.deserialize(user_storage_config["sql"][storage_type_name])
        if external_address is not None:
            sql_config.external_host = external_address
        sql_config.remove_containers = remove_containers
        storage_type = sebs.SeBS.get_sql_implementation(SQLStorageTypes(storage_type_name))
        storage_instance = storage_type.deserialize(sql_config)
        # Persist a usable attachment before waiting on asynchronous cloud startup.
        from sebs.storage.postgresql import protected_json

        user_storage_config["sql"][storage_type_name] = storage_instance.serialize()
        protected_json(Path(output_json), user_storage_config)
        storage_instance.start()
        user_storage_config["sql"][storage_type_name] = storage_instance.serialize()
    else:
        user_storage_config.pop("sql", None)

    if output_json:
        logging.info(f"Writing storage configuration to {output_json}.")
        from sebs.storage.postgresql import protected_json

        protected_json(Path(output_json), user_storage_config)
    else:
        logging.info("Writing storage configuration to stdout.")
        logging.info(json.dumps(user_storage_config, indent=2))


@storage.command("stop")
@click.argument("storage", type=click.Choice(["object", "nosql", "sql", "all"]))
@click.argument("input-json", type=click.Path(exists=True, dir_okay=False, readable=True))
def storage_stop(storage, input_json):
    """Stop configured storage services; SQL storage retains its database."""
    sebs.utils.global_logging()
    with open(input_json, "r") as f:
        cfg = json.load(f)

    if storage in ["object", "all"] and "object" in cfg:
        storage_type = cfg["object"]["type"]

        storage_cfg = sebs.SeBS.get_storage_config_implementation(storage_type)
        config = storage_cfg.deserialize(cfg["object"][storage_type])

        logging.info(f"Stopping storage deployment of {storage_type}.")
        storage_instance = sebs.SeBS.get_storage_implementation(storage_type).deserialize(
            config, None, None
        )
        storage_instance.stop()
        logging.info(f"Stopped storage deployment of {storage_type}.")

    if storage in ["nosql", "all"] and "nosql" in cfg:
        storage_type = cfg["nosql"]["type"]

        storage_cfg = sebs.SeBS.get_nosql_config_implementation(storage_type)
        config = storage_cfg.deserialize(cfg["nosql"][storage_type])

        logging.info(f"Stopping nosql deployment of {storage_type}.")
        storage_instance = sebs.SeBS.get_nosql_implementation(storage_type).deserialize(
            config, None, None
        )
        storage_instance.stop()
        logging.info(f"Stopped nosql deployment of {storage_type}.")

    if storage in ("sql", "all") and "sql" in cfg:
        storage_type = cfg["sql"]["type"]
        config_type = sebs.SeBS.get_sql_config_implementation(SQLStorageTypes(storage_type))
        implementation = sebs.SeBS.get_sql_implementation(SQLStorageTypes(storage_type))
        instance = implementation.deserialize(config_type.deserialize(cfg["sql"][storage_type]))
        logging.info(json.dumps(instance.stop()))


@storage.command("status")
@click.argument("storage", type=click.Choice(["sql"]))
@click.argument("input-json", type=click.Path(exists=True, dir_okay=False))
def storage_status(storage, input_json):
    """Inspect a deployed SQL service without invoking benchmark queries."""
    cfg = json.loads(Path(input_json).read_text())["sql"]
    implementation = sebs.SeBS.get_sql_implementation(SQLStorageTypes(cfg["type"]))
    config_type = sebs.SeBS.get_sql_config_implementation(SQLStorageTypes(cfg["type"]))
    instance = implementation.deserialize(config_type.deserialize(cfg[cfg["type"]]))
    click.echo(json.dumps(instance.status(), indent=2))


@storage.command("remove")
@click.argument("storage", type=click.Choice(["sql"]))
@click.argument("input-json", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--delete-data",
    is_flag=True,
    help="Also delete the PostgreSQL database/volume (required on AWS).",
)
@click.option("--dry-run", is_flag=True, help="Show the owned resources without removing them.")
def storage_remove(storage, input_json, delete_data, dry_run):
    """Remove an owned SQL deployment; stop retains its database."""
    cfg = json.loads(Path(input_json).read_text())["sql"]
    implementation = sebs.SeBS.get_sql_implementation(SQLStorageTypes(cfg["type"]))
    config_type = sebs.SeBS.get_sql_config_implementation(SQLStorageTypes(cfg["type"]))
    instance = implementation.deserialize(config_type.deserialize(cfg[cfg["type"]]))
    click.echo(json.dumps(instance.remove(delete_data, dry_run), indent=2))


@cli.group()
def local():
    """Local deployment management commands."""
    pass


@local.command()
@click.argument("benchmark", type=str)
@click.argument("benchmark-input-size", type=click.Choice(["test", "small", "large"]))
@click.argument("output", type=str)
@click.option("--deployments", default=1, type=int, help="Number of deployed containers.")
@storage_params
@click.option(
    "--measure-interval",
    type=int,
    default=-1,
    help="Interval duration between memory measurements in ms.",
)
@click.option(
    "--remove-containers/--no-remove-containers",
    default=True,
    help="Remove containers after stopping.",
)
@click.option(
    "--architecture",
    default=None,
    type=click.Choice(["x64", "arm64"]),
    help="Target architecture",
)
@simplified_common_params
def start(
    benchmark,
    benchmark_input_size,
    output,
    deployments,
    storage_configuration,
    measure_interval,
    remove_containers,
    architecture,
    **kwargs,
):
    """
    Start a given number of function instances and a storage instance.
    """

    (config, output_dir, logging_filename, sebs_client, deployment_client) = parse_common_params(
        update_code=False,
        update_storage=False,
        deployment="local",
        storage_configuration=storage_configuration,
        system_variant="package",
        architecture=architecture,
        **kwargs,
    )
    deployment_client = cast(sebs.local.Local, deployment_client)
    deployment_client.remove_containers = remove_containers
    result = sebs.local.Deployment()
    result.measurement_file = deployment_client.start_measurements(measure_interval)

    experiment_config = sebs_client.get_experiment_config(config["experiments"])
    benchmark_obj = sebs_client.get_benchmark(
        benchmark,
        deployment_client,
        experiment_config,
        logging_filename=logging_filename,
    )
    input_config = benchmark_obj.prepare_input(
        deployment_client.system_resources,
        size=benchmark_input_size,
        replace_existing=experiment_config.update_storage,
    )
    if benchmark_obj.uses_storage:
        result.set_storage(deployment_client.system_resources.get_storage())
    result.add_input(input_config)

    for i in range(deployments):
        func = deployment_client.get_function(
            benchmark_obj,
            deployment_client.default_function_name(
                benchmark_obj, deployment_client.config.resources
            ),
        )
        result.add_function(func)

    # Disable shutdown of storage only after we succed
    # Otherwise we want to clean up as much as possible
    deployment_client.shutdown_storage = False

    result.serialize(output)
    sebs_client.logging.info(f"Save results to {os.path.abspath(output)}")


@local.command()
@click.argument("input-json", type=str)
@click.argument("output-json", type=str, default="memory_stats.json")
# @simplified_common_params
def stop(input_json, output_json, **kwargs):
    """
    Stop function and storage containers.
    """

    sebs.utils.global_logging()

    logging.info(f"Stopping deployment from {os.path.abspath(input_json)}")

    deployment = sebs.local.Deployment.deserialize(input_json, None)
    deployment.shutdown(output_json)

    logging.info(f"Stopped deployment from {os.path.abspath(input_json)}")


@cli.group()
def experiment():
    """Experiment management commands for complex workflows."""
    pass


@experiment.command("invoke")
@click.argument("experiment", type=str)  # , help="Benchmark to be launched.")
@common_params
@storage_params
def experiment_invoke(experiment, **kwargs):
    """Invoke an experiment workflow."""
    (
        config,
        output_dir,
        logging_filename,
        sebs_client,
        deployment_client,
    ) = parse_common_params(**kwargs)
    experiment = sebs_client.get_experiment(experiment, config["experiments"])
    experiment.prepare(sebs_client, deployment_client)
    experiment.run()


@experiment.command("process")
@click.argument("experiment", type=str)  # , help="Benchmark to be launched.")
@click.option("--extend-time-interval", type=int, default=-1)  # , help="Benchmark to be launched.")
@common_params
def experiment_process(experiment, extend_time_interval, **kwargs):
    """Process experiment results and collect metrics."""
    (
        config,
        output_dir,
        logging_filename,
        sebs_client,
        deployment_client,
    ) = parse_common_params(**kwargs)
    experiment = sebs_client.get_experiment(experiment, config["experiments"])
    experiment.process(
        sebs_client,
        deployment_client,
        output_dir,
        logging_filename,
        extend_time_interval,
    )


@experiment.command("statistics")
@click.argument("experiment-results", type=click.Path(dir_okay=True, readable=True))
def experiment_statistics(experiment_results):
    """Display statistics from experiment results directory."""
    logger = logging.getLogger("Statistics")
    logger.setLevel(logging.INFO)
    logger = sebs.utils.ColoredWrapper("Statistics", logger)

    logging.info(f"Load experiment results from {experiment_results}")

    for f in glob.glob(os.path.join(experiment_results, "*.json")):
        if "processed" not in f:
            continue

        with open(f) as in_f:
            config = json.load(in_f)
            experiments = sebs.experiments.ExperimentResult.deserialize(config, None, None)
        # FIXME: this will only work for perf-cost
        fname = os.path.splitext(os.path.basename(f))[0].split("_")
        if len(fname) > 2:
            memory = int(fname[2].split("-")[0])
        else:
            memory = 0
        exp_type = fname[0]

        logger.info(f"Print results for {exp_type}, memory: {memory}")
        print_stats(logger, experiments)
        logger.info("------")


@cli.group()
def resources():
    """Cloud resource management commands."""
    pass


@resources.command("list")
@click.argument("resource", type=click.Choice(["buckets", "resource-groups"]))
@common_params
def resources_list(resource, **kwargs):
    """List cloud resources such as storage buckets or resource groups."""
    (
        config,
        output_dir,
        logging_filename,
        sebs_client,
        deployment_client,
    ) = parse_common_params(**kwargs)

    if resource == "buckets":
        storage_client = deployment_client.system_resources.get_storage(False)
        buckets = storage_client.list_buckets()
        sebs_client.logging.info("Storage buckets:")
        for idx, bucket in enumerate(buckets):
            sebs_client.logging.info(f"({idx}) {bucket}")

    elif resource == "resource-groups":
        if deployment_client.name() != "azure":
            sebs_client.logging.error("Resource groups are only supported on Azure!")
            return

        groups = deployment_client.config.resources.list_resource_groups(
            deployment_client.cli_instance
        )
        sebs_client.logging.info("Resource grup:")
        for idx, bucket in enumerate(groups):
            sebs_client.logging.info(f"({idx}) {bucket}")


@resources.command("remove")
@click.argument("resource", type=click.Choice(["buckets", "resource-groups"]))
@click.argument("prefix", type=str)
@click.option("--wait/--no-wait", type=bool, default=True, help="Wait for completion of removal.")
@click.option(
    "--dry-run/--no-dry-run",
    type=bool,
    default=False,
    help="Simulate run without actual deletions.",
)
@common_params
def resources_remove(resource, prefix, wait, dry_run, **kwargs):
    """Remove cloud resources matching the specified prefix."""
    (
        config,
        output_dir,
        logging_filename,
        sebs_client,
        deployment_client,
    ) = parse_common_params(**kwargs)

    storage_client = deployment_client.system_resources.get_storage(False)
    if resource == "buckets":
        buckets = storage_client.list_buckets()
        for idx, bucket in enumerate(buckets):
            if len(prefix) > 0 and not bucket.startswith(prefix):
                continue

            sebs_client.logging.info(f"Removing bucket: {bucket}")
            if not dry_run:
                storage_client.clean_bucket(bucket)
                storage_client.remove_bucket(bucket)

    elif resource == "resource-groups":
        if deployment_client.name() != "azure":
            sebs_client.logging.error("Resource groups are only supported on Azure!")
            return

        groups = deployment_client.config.resources.list_resource_groups(
            deployment_client.cli_instance
        )
        for idx, group in enumerate(groups):
            if len(prefix) > 0 and not group.startswith(prefix):
                continue

            sebs_client.logging.info(f"Removing resource group: {group}")
            deployment_client.config.resources.delete_resource_group(
                deployment_client.cli_instance, group, wait
            )
    else:
        raise NotImplementedError(f"Resource {resource} not supported.")


@resources.command("cleanup")
@click.argument("resources-id", type=str, required=False, default=None)
@click.option(
    "--dry-run/--no-dry-run",
    type=bool,
    default=False,
    help="Simulate run without actual deletions.",
)
@click.option(
    "--resource-type",
    type=click.Choice(["functions"]),
    default=None,
    help="Clean up only specific resource type. If not specified, cleans up all resources.",
)
@common_params
def resources_cleanup(resources_id, dry_run, resource_type, **kwargs):
    """Clean up cloud resources created by SeBS experiments.

    By default, cleans up all resources (functions, storage, etc.).
    Use --resource-type to clean up only specific resource types.
    """
    (
        config,
        output_dir,
        logging_filename,
        sebs_client,
        deployment_client,
    ) = parse_common_params(**kwargs)

    try:
        if resource_type == "functions":
            # Clean up only functions
            deleted_functions = deployment_client.cleanup_functions(dry_run=dry_run)
            action = "found" if dry_run else "deleted"
            sebs_client.logging.info(f"Total functions {action}: {len(deleted_functions)}")
            if deleted_functions:
                for func_name in deleted_functions:
                    sebs_client.logging.info(f"  - {func_name}")
        else:
            # Clean up all resources (original behavior)
            result = deployment_client.cleanup_resources(dry_run=dry_run)
            total = sum(len(v) for v in result.values())
            action = "found" if dry_run else "deleted"
            sebs_client.logging.info(f"Total resources {action}: {total}")
    except NotImplementedError as e:
        sebs_client.logging.error(str(e))


@cli.group()
def docker_cmd():
    """Docker image management commands."""
    pass


@docker_cmd.command("build")
@click.option(
    "--deployment",
    default=None,
    type=click.Choice(["local", "aws", "azure", "gcp", "openwhisk"]),
    help="Deployment platform to build images for",
)
@click.option(
    "--image-type",
    default=None,
    type=click.Choice(["build", "dependencies", "run", "manage"]),
    help="Type of Docker image to build",
)
@click.option(
    "--language",
    default=None,
    type=click.Choice(["python", "nodejs", "java", "cpp"]),
    help="Programming language",
)
@click.option("--language-version", default=None, type=str, help="Language version")
@click.option(
    "--architecture",
    default="x64",
    type=click.Choice(["x64", "arm64"]),
    help="Target architecture",
)
@click.option(
    "--platform",
    default=None,
    type=str,
    help="Optional Docker platform (e.g., linux/amd64) to override host architecture.",
)
@click.option(
    "--multi-platform/--no-multi-platform",
    default=False,
    type=bool,
    help="When true, build multi-platform images (requires QEMU support)",
)
@click.option(
    "--dependency-type",
    default=None,
    type=str,
    help="Specific dependency for cpp (opencv, boost, etc.)",
)
@click.option("--parallel", default=1, type=int, help="Number of parallel workers")
@click.option("--verbose/--no-verbose", default=False, help="Enable verbose output")
def docker_build(
    deployment,
    image_type,
    language,
    language_version,
    architecture,
    platform,
    multi_platform,
    dependency_type,
    parallel,
    verbose,
):
    """Build Docker images for SeBS infrastructure."""
    from sebs.config import SeBSConfig
    from sebs.docker_builder import DockerImageBuilder

    config = SeBSConfig()

    try:
        builder = DockerImageBuilder(config, get_project_root(), verbose=verbose)
    except docker.errors.DockerException:
        sys.exit(1)

    failed = builder.build(
        deployment=deployment,
        image_type=image_type,
        language=language,
        language_version=language_version,
        architecture=architecture,
        dependency_type=dependency_type,
        platform=platform,
        multi_platform=multi_platform,
        parallel=parallel,
    )
    _exit_on_failed_images("build", failed)


def _exit_on_failed_images(operation: str, failed: List[str]) -> None:
    """Exit with status 1 and list the images whose build or push failed.

    Args:
        operation: 'build' or 'push'
        failed: Names of the failed images
    """
    if failed:
        click.echo(f"Failed to {operation} {len(failed)} image(s):", err=True)
        for name in failed:
            click.echo(f"  {name}", err=True)
        sys.exit(1)


@docker_cmd.command("push")
@click.option(
    "--deployment",
    default=None,
    type=click.Choice(["local", "aws", "azure", "gcp", "openwhisk"]),
    help="Deployment platform to push images for",
)
@click.option(
    "--image-type",
    default=None,
    type=click.Choice(["build", "dependencies", "run", "manage"]),
    help="Type of Docker image to push",
)
@click.option(
    "--language",
    default=None,
    type=click.Choice(["python", "nodejs", "java", "cpp"]),
    help="Programming language",
)
@click.option("--language-version", default=None, type=str, help="Language version")
@click.option(
    "--architecture",
    default="x64",
    type=click.Choice(["x64", "arm64"]),
    help="Target architecture",
)
@click.option(
    "--dependency-type",
    default=None,
    type=str,
    help="Specific dependency for cpp (opencv, boost, etc.)",
)
@click.option(
    "--multi-platform/--no-multi-platform",
    default=False,
    type=bool,
    help="When true, skip multi-platform images: their build already pushed them",
)
@click.option("--verbose/--no-verbose", default=False, help="Enable verbose output")
def docker_push_images(
    deployment,
    image_type,
    language,
    language_version,
    architecture,
    dependency_type,
    multi_platform,
    verbose,
):
    """Push Docker infrastructure images to registry.

    This command pushes infrastructure images (build, run, manage, dependencies)
    to DockerHub. Images must be built locally first using 'docker build'.
    Pass the same --multi-platform flag as to 'docker build'.
    """
    from sebs.config import SeBSConfig
    from sebs.docker_builder import DockerImageBuilder

    config = SeBSConfig()

    try:
        builder = DockerImageBuilder(config, get_project_root(), verbose=verbose)
    except docker.errors.DockerException:
        sys.exit(1)

    failed = builder.push(
        deployment=deployment,
        image_type=image_type,
        language=language,
        language_version=language_version,
        architecture=architecture,
        dependency_type=dependency_type,
        multi_platform=multi_platform,
    )
    _exit_on_failed_images("push", failed)


def main():
    """Entry point for the SeBS CLI application."""
    cli()


if __name__ == "__main__":
    main()


@storage.command("preflight")
@click.argument("storage", type=click.Choice(["sql"]))
@click.option("--region", default="us-east-1", show_default=True)
@click.option("--provider", type=click.Choice(["aws", "azure"]), default="aws", show_default=True)
@click.option(
    "--subscription", default=None, help="Azure subscription UUID for read-only preflight."
)
@click.option("--vm-size", default="Standard_D2s_v5", show_default=True)
def storage_preflight(storage, region, provider, subscription, vm_size):
    """Read-only cloud prerequisites before starting SQL storage."""
    if provider == "azure":
        if not subscription:
            raise click.UsageError("--subscription is required for Azure SQL preflight")
        from sebs.storage.azure_postgresql import preflight

        preflight(subscription, region, vm_size)
    else:
        from sebs.storage.aws_postgresql import preflight

        preflight(region)
