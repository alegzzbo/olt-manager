#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")/.."
export PYTHONPATH="${PYTHONPATH:-.}"
venv/bin/python -S -m tools.olt_transport_policy .
venv/bin/python -S tests/test_transport_policy_and_wiring.py
venv/bin/python -S tests/test_rpc_service_core.py
