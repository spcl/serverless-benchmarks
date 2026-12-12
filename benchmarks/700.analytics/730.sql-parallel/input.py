# Copyright 2020-2026 ETH Zurich and the SeBS authors. All rights reserved.
"""Reuse 710's input generation and validation for the distributed DuckDB worker."""
import importlib.util
from pathlib import Path

path = Path(__file__).resolve().parent.parent / "710.sql-query" / "input.py"
spec = importlib.util.spec_from_file_location("sebs_parallel_reference", path)
reference = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reference)

buckets_count = reference.buckets_count
input_id = reference.input_id
generate_input = reference.generate_input
validate_output = reference.validate_output
