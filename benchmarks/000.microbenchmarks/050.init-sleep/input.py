# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.

from math import isfinite

# Execution time in seconds; initialization always takes INIT_SLEEP of the function.
# Sleeps are lower bounds: a sleep does not return early, but the scheduler can delay
# its end, and such delays are part of the measurement. The tolerance covers the timer.
INIT_SLEEP = 1.0
TOLERANCE = 0.01

size_generators = {
    'test' : 0.1,
    'small' : 0.5,
    'large': 2
}

def buckets_count():
    return (0, 0)

def generate_input(data_dir, size, benchmarks_bucket, input_paths, output_paths, upload_func, nosql_func):
    return { 'sleep': size_generators[size] }

def validate_output(data_dir: str | None, input_config: dict, output: dict, language: str, storage = None) -> str | None:

    result = output.get('result')
    if not isinstance(result, dict):
        return f"Expected sleep durations but got {result}"
    for key, expected in (('sleep', input_config.get('sleep')), ('init_sleep', INIT_SLEEP)):
        value = result.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
            return f"Expected {key} of at least {expected} s but got {result}"
        if value < expected * (1 - TOLERANCE):
            return f"Expected {key} of at least {expected} s but got {result}"

    return None
