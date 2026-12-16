#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")/.."
export PYTHONPATH="${PYTHONPATH:-.}"
venv/bin/python -S -m tools.olt_transport_policy .
venv/bin/python -S tests/test_stage5b_delta4d5e_d2_policy.py
venv/bin/python -S tests/test_stage5b_delta4d5e_d1_ast.py
venv/bin/python -S tests/test_stage5b_delta4d5e_d3_adversarial_cli.py
venv/bin/python -S tests/test_stage5a_rpc.py
venv/bin/python -S tests/test_stage5b_delta4d5d_d3d2.py
venv/bin/python -S tests/test_stage5b_delta4d5d_d3d3.py
venv/bin/python -S tests/test_stage5b_delta4d5d_d3a.py
venv/bin/python -S tests/test_stage5b_delta4d5e_c.py
venv/bin/python -S tests/test_stage5b_delta4d5e_b3.py
venv/bin/python -S tests/test_stage5b_delta4d5e_d4_runtime_integration.py
