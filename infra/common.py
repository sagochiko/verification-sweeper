"""Shared names and helpers for the Verification Sweeper infrastructure scripts.

Credentials come from the standard AWS environment (AWS_PROFILE, SSO, env vars).
Nothing account-specific is stored in the repository: the account ID is read
at runtime from STS.
"""

import json
import os
import pathlib

import boto3

REGION = os.environ.get("AWS_REGION", "us-east-1")
PREFIX = "vsweep"
PROJECT_TAG = {"Project": "verification-sweeper"}

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / ".deploy-state.json"  # git-ignored, holds ARNs of deployed resources

# Resource names
PLANS_TABLE = f"{PREFIX}-plans"
APPROVALS_TABLE = f"{PREFIX}-approvals"
TOOLS_FUNCTION = f"{PREFIX}-tools"
TOOLS_ROLE = f"{PREFIX}-tools-role"
GATEWAY_ROLE = f"{PREFIX}-gateway-role"
HARNESS_ROLE = f"{PREFIX}-harness-role"
GATEWAY_NAME = f"{PREFIX}-gateway"
GATEWAY_TARGET = "sweeper"  # tool names become sweeper___<tool>
POLICY_ENGINE = f"{PREFIX}_policy_engine"
GUARDRAIL_NAME = f"{PREFIX}-guardrail"
HARNESS_NAME = f"{PREFIX}_sweeper"
GATEWAY_TOOL_NAME = "sweepgw"  # name of the gateway entry in the harness tools list
APPROVAL_TOOL = "request_human_approval"

# Resources the tools Lambda may ever touch. Deletion is additionally limited by
# tag (aws:ResourceTag/Purpose) and by an explicit Deny on forbidden name patterns.
SCOPE_NAME_PREFIX = f"{PREFIX}-"
FORBIDDEN_NAME_PATTERNS = ["tfstate", "prod"]
MAX_PLAN_ITEMS = 5

# Harness model: Kimi K2.5 (on-demand in us-east-1). See BUILD_LOG.md for why.
DEFAULT_MODEL_ID = os.environ.get("VSWEEP_MODEL_ID", "moonshotai.kimi-k2.5")


def session():
    return boto3.Session(region_name=REGION)


def account_id(sess=None):
    sess = sess or session()
    return sess.client("sts").get_caller_identity()["Account"]


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


def tag_list(extra=None):
    tags = dict(PROJECT_TAG)
    tags.update(extra or {})
    return [{"Key": k, "Value": v} for k, v in tags.items()]
