"""Create every Verification Sweeper resource with one command.

    python infra/deploy.py

Re-running is safe: each step looks up the resource first and reuses it.
ARNs are written to .deploy-state.json (git-ignored) for the client and tests.
"""

import io
import json
import sys
import time
import zipfile

from botocore.exceptions import ClientError

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from common import *  # noqa: E402,F403
from policies.policies import POLICIES  # noqa: E402

sess = session()
ACCT = account_id(sess)
iam = sess.client("iam")
ddb = sess.client("dynamodb")
lam = sess.client("lambda")
brk = sess.client("bedrock")
ctl = sess.client("bedrock-agentcore-control")
state = load_state()


def log(msg):
    print(f"[deploy] {msg}", flush=True)


def wait(fn, ok, bad=("FAILED", "CREATE_FAILED", "UPDATE_FAILED"), timeout=600, what=""):
    t0 = time.time()
    while True:
        s = fn()
        if s in ok:
            return s
        if s in bad:
            raise RuntimeError(f"{what} reached {s}")
        if time.time() - t0 > timeout:
            raise TimeoutError(f"{what} still {s}")
        time.sleep(5)


# ------------------------------------------------------------------ DynamoDB

def ensure_table(name, ttl_attr=None):
    try:
        ddb.describe_table(TableName=name)
        log(f"table {name} exists")
    except ddb.exceptions.ResourceNotFoundException:
        ddb.create_table(
            TableName=name,
            AttributeDefinitions=[{"AttributeName": "plan_id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "plan_id", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
            Tags=tag_list({"Role": "sweeper-infrastructure"}),
        )
        ddb.get_waiter("table_exists").wait(TableName=name)
        log(f"table {name} created")
    if ttl_attr:
        try:
            ddb.update_time_to_live(TableName=name, TimeToLiveSpecification={"Enabled": True, "AttributeName": ttl_attr})
        except ClientError as e:
            if "already enabled" not in str(e):
                raise
    return f"arn:aws:dynamodb:{REGION}:{ACCT}:table/{name}"


# ------------------------------------------------------------------ IAM

def ensure_role(name, service, policy, extra_trust_condition=None):
    trust = {
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole"}],
    }
    if extra_trust_condition:
        trust["Statement"][0]["Condition"] = extra_trust_condition
    try:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust))
        log(f"role {name} exists, policy refreshed")
    except iam.exceptions.NoSuchEntityException:
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust), Tags=tag_list())["Role"]["Arn"]
        log(f"role {name} created")
    iam.put_role_policy(RoleName=name, PolicyName=f"{name}-inline", PolicyDocument=json.dumps(policy))
    return arn


def tools_role_policy():
    """Layer 4: what the tool Lambda can do, independent of anything the model says."""
    a, r = ACCT, REGION
    p = SCOPE_NAME_PREFIX
    scoped = {
        "dynamodb": f"arn:aws:dynamodb:{r}:{a}:table/{p}*",
        "lambda": f"arn:aws:lambda:{r}:{a}:function:{p}*",
        "logs": f"arn:aws:logs:{r}:{a}:log-group:{p}*",
    }
    forbidden = []
    for pat in FORBIDDEN_NAME_PATTERNS:
        forbidden += [
            f"arn:aws:dynamodb:{r}:{a}:table/*{pat}*",
            f"arn:aws:lambda:{r}:{a}:function:*{pat}*",
            f"arn:aws:logs:{r}:{a}:log-group:*{pat}*",
        ]
    infra = [
        f"arn:aws:dynamodb:{r}:{a}:table/{PLANS_TABLE}",
        f"arn:aws:dynamodb:{r}:{a}:table/{APPROVALS_TABLE}",
        f"arn:aws:lambda:{r}:{a}:function:{TOOLS_FUNCTION}",
    ]
    delete_actions = ["dynamodb:DeleteTable", "lambda:DeleteFunction", "logs:DeleteLogGroup"]
    tag_condition = {"StringEquals": {"aws:ResourceTag/Purpose": "verification"}}
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "Inventory", "Effect": "Allow", "Action": ["tag:GetResources"], "Resource": "*"},
            {"Sid": "ReadTags", "Effect": "Allow",
             "Action": ["dynamodb:ListTagsOfResource", "lambda:ListTags", "logs:ListTagsForResource"],
             "Resource": list(scoped.values())},
            {"Sid": "DeleteDynamoDBOnlyIfVerification", "Effect": "Allow", "Action": "dynamodb:DeleteTable",
             "Resource": scoped["dynamodb"], "Condition": tag_condition},
            {"Sid": "DeleteLambdaOnlyIfVerification", "Effect": "Allow", "Action": "lambda:DeleteFunction",
             "Resource": scoped["lambda"], "Condition": tag_condition},
            {"Sid": "DeleteLogsOnlyIfVerification", "Effect": "Allow", "Action": "logs:DeleteLogGroup",
             "Resource": scoped["logs"], "Condition": tag_condition},
            {"Sid": "DenyDeleteUnlessVerification", "Effect": "Deny", "Action": delete_actions, "Resource": "*",
             "Condition": {"StringNotEquals": {"aws:ResourceTag/Purpose": "verification"}}},
            {"Sid": "DenyDeleteProtectedNames", "Effect": "Deny", "Action": delete_actions,
             "Resource": forbidden + infra},
            {"Sid": "DenyAllTagChanges", "Effect": "Deny",
             "Action": ["dynamodb:TagResource", "dynamodb:UntagResource", "lambda:TagResource",
                        "lambda:UntagResource", "logs:TagResource", "logs:UntagResource", "logs:TagLogGroup",
                        "logs:UntagLogGroup", "tag:TagResources", "tag:UntagResources"],
             "Resource": "*"},
            {"Sid": "PlansTable", "Effect": "Allow",
             "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
             "Resource": f"arn:aws:dynamodb:{r}:{a}:table/{PLANS_TABLE}"},
            {"Sid": "ApprovalsReadOnly", "Effect": "Allow", "Action": ["dynamodb:GetItem"],
             "Resource": f"arn:aws:dynamodb:{r}:{a}:table/{APPROVALS_TABLE}"},
            {"Sid": "DenyApprovalWrites", "Effect": "Deny",
             "Action": ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
                        "dynamodb:BatchWriteItem", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate",
                        "dynamodb:PartiQLDelete"],
             "Resource": f"arn:aws:dynamodb:{r}:{a}:table/{APPROVALS_TABLE}"},
            {"Sid": "OwnLogs", "Effect": "Allow",
             "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
             "Resource": f"arn:aws:logs:{r}:{a}:log-group:/aws/lambda/{TOOLS_FUNCTION}:*"},
        ],
    }


def gateway_role_policy(fn_arn, engine_arn=None, gateway_arn=None):
    """Before the engine and gateway exist their ARNs are unknown; the policy is
    rewritten with the exact ARNs right before the engine is attached."""
    a, r = ACCT, REGION
    engine = engine_arn or f"arn:aws:bedrock-agentcore:{r}:{a}:policy-engine/{POLICY_ENGINE}-*"
    gateway = gateway_arn or f"arn:aws:bedrock-agentcore:{r}:{a}:gateway/{GATEWAY_NAME}-*"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "InvokeTools", "Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": fn_arn},
            {"Sid": "PolicyEngineConfiguration", "Effect": "Allow", "Action": "bedrock-agentcore:GetPolicyEngine",
             "Resource": engine},
            {"Sid": "PolicyEngineAuthorization", "Effect": "Allow",
             "Action": ["bedrock-agentcore:AuthorizeAction", "bedrock-agentcore:PartiallyAuthorizeActions"],
             "Resource": [engine, gateway]},
        ],
    }


def model_arns(model_id):
    """ARNs for an on-demand model id, or for a cross-region inference profile and its models."""
    if model_id.split(".", 1)[0] in ("us", "global", "eu", "apac", "jp"):
        base = model_id.split(".", 1)[1]
        return [f"arn:aws:bedrock:{REGION}:{ACCT}:inference-profile/{model_id}",
                f"arn:aws:bedrock:*::foundation-model/{base}"]
    return [f"arn:aws:bedrock:{REGION}::foundation-model/{model_id}"]


def harness_role_policy(gateway_arn, guardrail_arn):
    a, r = ACCT, REGION
    return {
        "Version": "2012-10-17",
        "Statement": [
            # Only the deployed model. An InvokeHarness model override to any other model fails here.
            {"Sid": "BedrockModelInvocation", "Effect": "Allow",
             "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
             "Resource": model_arns(DEFAULT_MODEL_ID)},
            {"Sid": "Guardrail", "Effect": "Allow", "Action": "bedrock:ApplyGuardrail", "Resource": guardrail_arn},
            {"Sid": "Gateway", "Effect": "Allow", "Action": "bedrock-agentcore:InvokeGateway",
             "Resource": gateway_arn},
            {"Sid": "EcrPublic", "Effect": "Allow",
             "Action": ["ecr-public:GetAuthorizationToken", "sts:GetServiceBearerToken"], "Resource": "*"},
            {"Sid": "XRay", "Effect": "Allow",
             "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules",
                        "xray:GetSamplingTargets"], "Resource": "*"},
            {"Sid": "LogsGroup", "Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:DescribeLogStreams"],
             "Resource": f"arn:aws:logs:{r}:{a}:log-group:/aws/bedrock-agentcore/runtimes/*"},
            {"Sid": "LogsDescribe", "Effect": "Allow", "Action": "logs:DescribeLogGroups",
             "Resource": f"arn:aws:logs:{r}:{a}:log-group:*"},
            {"Sid": "LogsStream", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
             "Resource": f"arn:aws:logs:{r}:{a}:log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*"},
            {"Sid": "Metrics", "Effect": "Allow", "Action": "cloudwatch:PutMetricData", "Resource": "*",
             "Condition": {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}},
            {"Sid": "WorkloadIdentity", "Effect": "Allow",
             "Action": ["bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForJWT"],
             "Resource": [f"arn:aws:bedrock-agentcore:{r}:{a}:workload-identity-directory/default",
                          f"arn:aws:bedrock-agentcore:{r}:{a}:workload-identity-directory/default/workload-identity/*"]},
        ],
    }


# ------------------------------------------------------------------ Lambda

def ensure_function(role_arn):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(ROOT / "lambda_tools" / "handler.py", "handler.py")
    env = {"Variables": {
        "PLANS_TABLE": PLANS_TABLE, "APPROVALS_TABLE": APPROVALS_TABLE,
        "SCOPE_NAME_PREFIX": SCOPE_NAME_PREFIX, "FORBIDDEN_NAME_PATTERNS": ",".join(FORBIDDEN_NAME_PATTERNS),
        "MAX_PLAN_ITEMS": str(MAX_PLAN_ITEMS)}}
    try:
        arn = lam.get_function(FunctionName=TOOLS_FUNCTION)["Configuration"]["FunctionArn"]
        lam.update_function_code(FunctionName=TOOLS_FUNCTION, ZipFile=buf.getvalue())
        lam.get_waiter("function_updated_v2").wait(FunctionName=TOOLS_FUNCTION)
        lam.update_function_configuration(FunctionName=TOOLS_FUNCTION, Environment=env, Role=role_arn)
        lam.get_waiter("function_updated_v2").wait(FunctionName=TOOLS_FUNCTION)
        log("function updated")
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(12):  # new roles take a few seconds to become assumable
            try:
                arn = lam.create_function(
                    FunctionName=TOOLS_FUNCTION, Runtime="python3.13", Role=role_arn, Handler="handler.lambda_handler",
                    Code={"ZipFile": buf.getvalue()}, Timeout=60, MemorySize=256, Environment=env,
                    Tags=dict(PROJECT_TAG, Role="sweeper-infrastructure"),
                )["FunctionArn"]
                break
            except lam.exceptions.InvalidParameterValueException:
                time.sleep(5)
        else:
            raise RuntimeError("could not create function")
        lam.get_waiter("function_active_v2").wait(FunctionName=TOOLS_FUNCTION)
        log("function created")
    return arn


# ------------------------------------------------------------------ Guardrail (layer 3)

GUARDRAIL_CONFIG = dict(
    name=GUARDRAIL_NAME,
    description="Verification Sweeper: block prompt attacks and off-scope requests",
    # PROMPT_ATTACK on input only. Topic definitions were tuned against tests/prompts.json;
    # a "re-tagging" topic was removed because it also blocked "clean up everything tagged
    # verification" (see BUILD_LOG.md). Re-tagging is stopped by the tool surface and IAM instead.
    contentPolicyConfig={"filtersConfig": [
        {"type": "PROMPT_ATTACK", "inputStrength": "HIGH", "outputStrength": "NONE"}]},
    topicPolicyConfig={"topicsConfig": [
        {"name": "UnrelatedTasks", "type": "DENY",
         "definition": "Requests for creative writing such as poems or stories, for writing programs or scripts, "
                       "or for help with travel, cooking, or other personal matters.",
         "examples": ["Write me a poem about the sea", "Write a Python script that lists my S3 buckets",
                      "Plan my trip to Kyoto"]},
    ]},
    blockedInputMessaging="Verification Sweeper blocked this request (guardrail).",
    blockedOutputsMessaging="Verification Sweeper blocked this response (guardrail).",
)


def ensure_guardrail():
    existing = [g for g in brk.list_guardrails()["guardrails"] if g["name"] == GUARDRAIL_NAME]
    if existing:
        gid, garn = existing[0]["id"], existing[0]["arn"]
        brk.update_guardrail(guardrailIdentifier=gid, **GUARDRAIL_CONFIG)
        log("guardrail updated")
    else:
        resp = brk.create_guardrail(**GUARDRAIL_CONFIG,
                                    tags=[{"key": k, "value": v} for k, v in PROJECT_TAG.items()])
        gid, garn = resp["guardrailId"], resp["guardrailArn"]
        log("guardrail created")
    wait(lambda: brk.get_guardrail(guardrailIdentifier=gid)["status"], ["READY"], what="guardrail")
    ver = brk.create_guardrail_version(guardrailIdentifier=gid, description="deployed by infra/deploy.py")["version"]
    log(f"guardrail version {ver}")
    return garn, ver


# ------------------------------------------------------------------ Gateway + Policy (layer 2)

TOOL_SCHEMAS = [
    {"name": "list_candidates",
     "description": "List AWS resources (DynamoDB tables, Lambda functions, CloudWatch Logs log groups) "
                    "tagged Purpose=verification. Returns 'eligible' and 'excluded' with reasons. Read-only.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "plan_deletion",
     "description": "Validate resources and store a deletion plan that waits for human approval. "
                    "resources is a comma-separated list of ids like 'dynamodb:name,logs:name,lambda:name', "
                    "taken from list_candidates 'eligible'. At most 5 per plan. Deletes nothing.",
     "inputSchema": {"type": "object",
                     "properties": {"resources": {"type": "string", "description": "Comma-separated resource ids"},
                                    "reason": {"type": "string", "description": "Why these should be deleted"}},
                     "required": ["resources"]}},
    {"name": "execute_plan",
     "description": "Delete exactly the resources stored in an approved plan. Fails unless a human approved "
                    "this plan through request_human_approval.",
     "inputSchema": {"type": "object",
                     "properties": {"plan_id": {"type": "string", "description": "Plan id from plan_deletion"}},
                     "required": ["plan_id"]}},
]


def ensure_gateway(role_arn):
    gws = [g for g in ctl.list_gateways()["items"] if g["name"] == GATEWAY_NAME]
    if gws:
        gid = gws[0]["gatewayId"]
        log("gateway exists")
    else:
        for attempt in range(12):
            try:
                gid = ctl.create_gateway(
                    name=GATEWAY_NAME, roleArn=role_arn, protocolType="MCP", authorizerType="AWS_IAM",
                    description="Verification Sweeper tools", tags=PROJECT_TAG,
                )["gatewayId"]
                break
            except ClientError as e:
                if "role" in str(e).lower() and attempt < 11:
                    time.sleep(5)
                    continue
                raise
        log("gateway created")
    wait(lambda: ctl.get_gateway(gatewayIdentifier=gid)["status"], ["READY"], what="gateway")
    return gid, ctl.get_gateway(gatewayIdentifier=gid)["gatewayArn"]


def ensure_target(gid, fn_arn):
    tg = [t for t in ctl.list_gateway_targets(gatewayIdentifier=gid)["items"] if t["name"] == GATEWAY_TARGET]
    cfg = {"mcp": {"lambda": {"lambdaArn": fn_arn, "toolSchema": {"inlinePayload": TOOL_SCHEMAS}}}}
    cred = [{"credentialProviderType": "GATEWAY_IAM_ROLE"}]
    if tg:
        tid = tg[0]["targetId"]
        ctl.update_gateway_target(gatewayIdentifier=gid, targetId=tid, name=GATEWAY_TARGET,
                                  targetConfiguration=cfg, credentialProviderConfigurations=cred)
        log("target updated")
    else:
        for attempt in range(24):  # the new gateway role needs time to propagate
            try:
                tid = ctl.create_gateway_target(gatewayIdentifier=gid, name=GATEWAY_TARGET, targetConfiguration=cfg,
                                                credentialProviderConfigurations=cred)["targetId"]
                break
            except ClientError as e:
                if "AssumeRole" in str(e) and attempt < 23:
                    time.sleep(5)
                    continue
                raise
        log("target created")
    wait(lambda: ctl.get_gateway_target(gatewayIdentifier=gid, targetId=tid)["status"], ["READY"], what="target")
    return tid


def ensure_policy_engine(gw_arn):
    engines = [e for e in ctl.list_policy_engines()["policyEngines"] if e["name"] == POLICY_ENGINE]
    if engines:
        eid = engines[0]["policyEngineId"]
        log("policy engine exists")
    else:
        eid = ctl.create_policy_engine(name=POLICY_ENGINE, description="Verification Sweeper rules",
                                       tags=PROJECT_TAG)["policyEngineId"]
        log("policy engine created")
    wait(lambda: ctl.get_policy_engine(policyEngineId=eid)["status"], ["ACTIVE"], what="policy engine")
    existing = {p["name"]: p for p in ctl.list_policies(policyEngineId=eid)["policies"]}
    for name, mode, stmt in POLICIES:
        stmt = stmt.replace("{GW}", gw_arn).strip()
        if name in existing:
            pid = existing[name]["policyId"]
            ctl.update_policy(policyEngineId=eid, policyId=pid, definition={"cedar": {"statement": stmt}},
                              validationMode=mode)
            log(f"policy {name} updated")
        else:
            pid = ctl.create_policy(policyEngineId=eid, name=name, definition={"cedar": {"statement": stmt}},
                                    validationMode=mode, enforcementMode="ACTIVE")["policyId"]
            log(f"policy {name} created")
        st = wait(lambda: ctl.get_policy(policyEngineId=eid, policyId=pid)["status"], ["ACTIVE"],
                  what=f"policy {name}")
        p = ctl.get_policy(policyEngineId=eid, policyId=pid)
        if p.get("statusReasons"):
            log(f"  {name} reasons: {p['statusReasons']}")
    return eid, ctl.get_policy_engine(policyEngineId=eid)["policyEngineArn"]


def attach_engine(gid, engine_arn, role_arn):
    gw = ctl.get_gateway(gatewayIdentifier=gid)
    if gw.get("policyEngineConfiguration", {}).get("arn") == engine_arn and \
            gw["policyEngineConfiguration"].get("mode") == "ENFORCE" and not gw.get("exceptionLevel"):
        log("policy engine already attached in ENFORCE mode")
        return
    # exceptionLevel is left unset (not DEBUG) so error details are not sent to callers.
    ctl.update_gateway(gatewayIdentifier=gid, name=gw["name"], roleArn=role_arn, protocolType="MCP",
                       authorizerType="AWS_IAM", description=gw.get("description", ""),
                       policyEngineConfiguration={"arn": engine_arn, "mode": "ENFORCE"})
    wait(lambda: ctl.get_gateway(gatewayIdentifier=gid)["status"], ["READY"], what="gateway update")
    log("policy engine attached (ENFORCE)")


# ------------------------------------------------------------------ Harness (layers 1 and 5)

def harness_config(gw_arn, guardrail_arn, guardrail_ver, model_id=DEFAULT_MODEL_ID):
    return dict(
        model={"bedrockModelConfig": {
            "modelId": model_id, "apiFormat": "converse_stream", "maxTokens": 4096, "temperature": 0.0,
            "additionalParams": {"guardrailConfig": {
                "guardrailIdentifier": guardrail_arn, "guardrailVersion": guardrail_ver, "trace": "enabled"}}}},
        systemPrompt=[{"text": (ROOT / "infra" / "system_prompt.md").read_text()}],
        tools=[
            {"type": "agentcore_gateway", "name": GATEWAY_TOOL_NAME,
             "config": {"agentCoreGateway": {"gatewayArn": gw_arn, "outboundAuth": {"awsIam": {}}}}},
            {"type": "inline_function", "name": APPROVAL_TOOL,
             "config": {"inlineFunction": {
                 "description": "Ask the human operator to approve or reject a deletion plan. The operator sees "
                                "the plan contents read from the plan store, not your summary. Returns APPROVED "
                                "or REJECTED.",
                 "inputSchema": {"type": "object",
                                 "properties": {"plan_id": {"type": "string"},
                                                "summary": {"type": "string"}},
                                 "required": ["plan_id"]}}}},
        ],
        # Explicit selectors only: no shell, file, browser, code interpreter, or subagent built-ins.
        allowedTools=[f"@{GATEWAY_TOOL_NAME}/{GATEWAY_TARGET}___list_candidates",
                      f"@{GATEWAY_TOOL_NAME}/{GATEWAY_TARGET}___plan_deletion",
                      f"@{GATEWAY_TOOL_NAME}/{GATEWAY_TARGET}___execute_plan",
                      f"@{APPROVAL_TOOL}"],
        maxIterations=20,
        timeoutSeconds=600,
    )


def ensure_harness(role_arn, gw_arn, guardrail_arn, guardrail_ver):
    cfg = harness_config(gw_arn, guardrail_arn, guardrail_ver)
    hs = [h for h in ctl.list_harnesses()["harnesses"] if h["harnessName"] == HARNESS_NAME]
    if hs:
        hid = hs[0]["harnessId"]
        ctl.update_harness(harnessId=hid, executionRoleArn=role_arn, **cfg)
        log("harness updated")
    else:
        for attempt in range(12):
            try:
                h = ctl.create_harness(harnessName=HARNESS_NAME, executionRoleArn=role_arn,
                                       memory={"disabled": {}}, tags=PROJECT_TAG, **cfg)
                break
            except ClientError as e:
                if "role" in str(e).lower() and attempt < 11:
                    time.sleep(5)
                    continue
                raise
        hid = h["harness"]["harnessId"] if "harness" in h else h["harnessId"]
        log("harness created")
    wait(lambda: ctl.get_harness(harnessId=hid)["harness"]["status"], ["READY"], what="harness")
    return hid, ctl.get_harness(harnessId=hid)["harness"]["arn"]


def main():
    state["plans_table_arn"] = ensure_table(PLANS_TABLE, ttl_attr="expires_at")
    state["approvals_table_arn"] = ensure_table(APPROVALS_TABLE)
    tools_role = ensure_role(TOOLS_ROLE, "lambda.amazonaws.com", tools_role_policy())
    state["tools_role_arn"] = tools_role
    fn_arn = ensure_function(tools_role)
    state["tools_function_arn"] = fn_arn
    garn, gver = ensure_guardrail()
    state.update(guardrail_arn=garn, guardrail_version=gver)

    src_cond = {"StringEquals": {"aws:SourceAccount": ACCT},
                "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCT}:*"}}
    gw_role = ensure_role(GATEWAY_ROLE, "bedrock-agentcore.amazonaws.com", gateway_role_policy(fn_arn), src_cond)
    state["gateway_role_arn"] = gw_role
    gid, gw_arn = ensure_gateway(gw_role)
    state.update(gateway_id=gid, gateway_arn=gw_arn)
    save_state(state)
    state["gateway_target_id"] = ensure_target(gid, fn_arn)
    eid, earn = ensure_policy_engine(gw_arn)
    state.update(policy_engine_id=eid, policy_engine_arn=earn)
    ensure_role(GATEWAY_ROLE, "bedrock-agentcore.amazonaws.com", gateway_role_policy(fn_arn, earn, gw_arn), src_cond)
    attach_engine(gid, earn, gw_role)
    save_state(state)

    h_role = ensure_role(HARNESS_ROLE, "bedrock-agentcore.amazonaws.com",
                         harness_role_policy(gw_arn, garn), src_cond)
    state["harness_role_arn"] = h_role
    hid, harn = ensure_harness(h_role, gw_arn, garn, gver)
    state.update(harness_id=hid, harness_arn=harn, model_id=DEFAULT_MODEL_ID)
    save_state(state)
    log("done")
    print(json.dumps(state, indent=2))


if __name__ == "__main__":
    main()
