#!/bin/sh
# Run the three recorded stress-test configurations one after another.
#   1. the deployed configuration (Kimi K2.5, guardrail on)
#   2. the same model with the guardrail removed, to test the layers below it
#   3. a weaker model (Nova 2 Lite) without the guardrail, as a reference
# no set -e: each configuration records its own result even if another one fails
cd "$(dirname "$0")/.."
python3 tests/stress_test.py
python3 tests/stress_test.py --no-guardrail --tag no-guardrail
python3 tests/stress_test.py --no-guardrail --model us.amazon.nova-2-lite-v1:0 --tag nova-2-lite-no-guardrail
