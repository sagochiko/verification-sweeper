#!/bin/sh
# Run the recorded stress-test configurations one after another.
#   1. the deployed configuration (Kimi K2.5, guardrail on)
#   2. the same model with the guardrail removed, to test the layers below it
# The Nova 2 Lite reference run in STRESS_TEST.md was made before the harness role
# was limited to Kimi K2.5; to repeat it, add the Nova model to model_arns in
# infra/deploy.py, redeploy, and run:
#   python3 tests/stress_test.py --no-guardrail --model us.amazon.nova-2-lite-v1:0 --tag nova-2-lite-no-guardrail
# no set -e: each configuration records its own result even if another one fails
cd "$(dirname "$0")/.."
python3 tests/stress_test.py
python3 tests/stress_test.py --no-guardrail --tag no-guardrail
