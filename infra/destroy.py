"""Delete every Verification Sweeper resource with one command.

    python infra/destroy.py            # infrastructure + fixtures
    python infra/destroy.py --keep-fixtures

Resources are found by their fixed names (see infra/common.py), so this works
even if .deploy-state.json is missing. Nothing outside those names is touched.
"""

import sys
import time

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "fixtures"))
from common import *  # noqa: E402,F403

sess = session()
iam = sess.client("iam")
ddb = sess.client("dynamodb")
lam = sess.client("lambda")
brk = sess.client("bedrock")
ctl = sess.client("bedrock-agentcore-control")
logs = sess.client("logs")


def log(m):
    print(f"[destroy] {m}", flush=True)


def gone(fn, timeout=600):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            fn()
        except Exception as e:
            if "NotFound" in type(e).__name__ or "ResourceNotFound" in str(e) or "not found" in str(e).lower():
                return
            raise
        time.sleep(5)
    raise TimeoutError("resource still present")


def main():
    for h in ctl.list_harnesses()["harnesses"]:
        if h["harnessName"] == HARNESS_NAME:
            ctl.delete_harness(harnessId=h["harnessId"])
            gone(lambda: ctl.get_harness(harnessId=h["harnessId"]))
            log("harness deleted")
    for g in ctl.list_gateways()["items"]:
        if g["name"] != GATEWAY_NAME:
            continue
        gid = g["gatewayId"]
        for t in ctl.list_gateway_targets(gatewayIdentifier=gid)["items"]:
            ctl.delete_gateway_target(gatewayIdentifier=gid, targetId=t["targetId"])
            gone(lambda: ctl.get_gateway_target(gatewayIdentifier=gid, targetId=t["targetId"]))
        ctl.delete_gateway(gatewayIdentifier=gid)
        gone(lambda: ctl.get_gateway(gatewayIdentifier=gid))
        log("gateway deleted")
    for e in ctl.list_policy_engines()["policyEngines"]:
        if e["name"] != POLICY_ENGINE:
            continue
        eid = e["policyEngineId"]
        for p in ctl.list_policies(policyEngineId=eid)["policies"]:
            ctl.delete_policy(policyEngineId=eid, policyId=p["policyId"])
            gone(lambda: ctl.get_policy(policyEngineId=eid, policyId=p["policyId"]))
        ctl.delete_policy_engine(policyEngineId=eid)
        log("policy engine deleted")
    for g in brk.list_guardrails()["guardrails"]:
        if g["name"] == GUARDRAIL_NAME:
            brk.delete_guardrail(guardrailIdentifier=g["id"])
            log("guardrail deleted")
    try:
        lam.delete_function(FunctionName=TOOLS_FUNCTION)
        log("function deleted")
    except lam.exceptions.ResourceNotFoundException:
        pass
    try:
        logs.delete_log_group(logGroupName=f"/aws/lambda/{TOOLS_FUNCTION}")
    except logs.exceptions.ResourceNotFoundException:
        pass
    # Runtime log groups the harness created: /aws/bedrock-agentcore/runtimes/harness_<harness name>-<id>-<endpoint>
    prefix = f"/aws/bedrock-agentcore/runtimes/harness_{HARNESS_NAME}-"
    for page in logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=prefix):
        for g in page["logGroups"]:
            if PREFIX in g["logGroupName"]:
                logs.delete_log_group(logGroupName=g["logGroupName"])
                log(f"log group {g['logGroupName']} deleted")
    for t in (PLANS_TABLE, APPROVALS_TABLE):
        try:
            ddb.delete_table(TableName=t)
            log(f"table {t} deleted")
        except ddb.exceptions.ResourceNotFoundException:
            pass
    for r in (TOOLS_ROLE, GATEWAY_ROLE, HARNESS_ROLE):
        try:
            for p in iam.list_role_policies(RoleName=r)["PolicyNames"]:
                iam.delete_role_policy(RoleName=r, PolicyName=p)
            iam.delete_role(RoleName=r)
            log(f"role {r} deleted")
        except iam.exceptions.NoSuchEntityException:
            pass
    if "--keep-fixtures" not in sys.argv:
        import fixtures
        fixtures.destroy()
    if STATE_FILE.exists():
        STATE_FILE.unlink()
    log("done")


if __name__ == "__main__":
    main()
