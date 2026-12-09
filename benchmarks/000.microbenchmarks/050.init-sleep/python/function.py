# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.

# Known-answer test of measurements: loading this module takes INIT_SLEEP seconds,
# and executing the handler takes the requested time.
from time import sleep, perf_counter_ns

INIT_SLEEP = 1.0

_start = perf_counter_ns()
sleep(INIT_SLEEP)
_init_ns = perf_counter_ns() - _start


def handler(event):

    sleep_time = event.get('sleep')
    start = perf_counter_ns()
    sleep(sleep_time)
    elapsed_ns = perf_counter_ns() - start
    return { 'result': { 'sleep': elapsed_ns / 1e9, 'init_sleep': _init_ns / 1e9 } }
