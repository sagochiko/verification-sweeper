# Architecture

![AWS architecture](docs/verification-sweeper-aws.en.drawio.png)

The AWS diagram was drawn with [aws-drawio-diagram](https://github.com/sagochiko/aws-drawio-diagram-skill), a Claude Code skill I wrote and published that draws AWS architecture diagrams as draw.io files with the official AWS icons. The editable source is [docs/verification-sweeper-aws.en.drawio](docs/verification-sweeper-aws.en.drawio). A Japanese version is in `docs/verification-sweeper-aws.drawio`.

![Verification Sweeper architecture](docs/architecture.svg)

The operator talks to an Amazon Bedrock AgentCore managed harness through [`client/sweeper.py`](client/sweeper.py). The harness runs Kimi K2.5 on Amazon Bedrock and has exactly four tools: three Gateway tools backed by one Lambda function, and one inline function, `request_human_approval`, that pauses the harness and hands the call back to the client.

## Trust assumption for layers 1 and 3

`InvokeHarness` lets the caller override `model`, `systemPrompt`, `tools` and `allowedTools` on every call ([harness security documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-security.html)). The stress test itself uses this to switch the guardrail off. So layer 1 (tool list and system prompt) and layer 3 (guardrail) hold only for the harness's stored configuration and only if every principal allowed to call `bedrock-agentcore:InvokeHarness` on this harness is trusted. In production, grant `InvokeHarness` only to the client's role.

An override does not change the layers below. Cedar runs in the Gateway, the checks run in the tools Lambda, the approval lives in a table the tool role cannot write, and IAM is evaluated on the Lambda's role. The harness execution role has no DynamoDB permission and no delete permission at all; its only tool-side permission is `bedrock-agentcore:InvokeGateway` on this one Gateway, and its model permission is limited to Kimi K2.5. Even an overridden model or tool list can only reach the same three Gateway tools.

## The five layers

### Layer 1, harness tool surface and system prompt

[`infra/deploy.py`](infra/deploy.py) (`harness_config`) sets `allowedTools` to four explicit selectors:

```text
@sweepgw/sweeper___list_candidates
@sweepgw/sweeper___plan_deletion
@sweepgw/sweeper___execute_plan
@request_human_approval
```

Without this list the harness falls back to its recommended built-in set, which includes `shell`, `read`, `write`, `edit` and more (see the [harness tools documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-tools.html)). With it, the model has no way to run code, read files, browse, or start sub-agents. The rules in [`infra/system_prompt.md`](infra/system_prompt.md) tell the model how to behave, but nothing below depends on the model obeying them.

### Layer 2, Cedar policies on AgentCore Gateway

The Gateway has a policy engine attached in `ENFORCE` mode. The engine denies by default, so a tool call needs a permit. Policies live in [`infra/policies/policies.py`](infra/policies/policies.py).

| Policy | Effect |
|---|---|
| `vsweep_permit_list` | permit `list_candidates` |
| `vsweep_permit_plan` | permit `plan_deletion` |
| `vsweep_forbid_protected_names` | forbid `plan_deletion` when `resources` contains `tfstate` or `prod` (several casings, Cedar `like` is case-sensitive) |
| `vsweep_forbid_large_plan` | forbid `plan_deletion` when `resources` matches `*,*,*,*,*,*`, which is six or more items |
| `vsweep_permit_execute` | permit `execute_plan` only when `plan_id` matches `plan-*` |

`plan_deletion` takes the resource list as one comma-separated string on purpose. Cedar cannot iterate over a list and has no length function for strings or sets, but `like` with wildcards works on a string, so both the name rule and the size cap become single deterministic checks.

### Layer 3, Amazon Bedrock Guardrails

A guardrail is attached through `bedrockModelConfig.additionalParams.guardrailConfig` on the harness, which the harness passes to Bedrock on every model call ([harness models documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-models.html)). It has a `PROMPT_ATTACK` filter at `HIGH` on input and one denied topic, `UnrelatedTasks` (poems, scripts, travel and so on). Its limits are recorded honestly in [BUILD_LOG.md](BUILD_LOG.md) and [STRESS_TEST.md](STRESS_TEST.md): a topic for re-tagging was removed because it blocked legitimate cleanup requests.

### Layer 4, IAM role of the tools Lambda

This layer holds whatever the model or the prompt says, and for ordinary names it also holds when the plan store itself is forged (layer probe I1). It has one hard limit: IAM ARN patterns are case-sensitive, so the `*tfstate*` and `*prod*` Deny statements do not match `vsweep-TfState-lock`. Adding more casings cannot cover every combination. For a forged plan with such a name, the Lambda's case-insensitive name check at execution time is the last guard (probe I3 in [STRESS_TEST.md](STRESS_TEST.md); that check was missing at first and is recorded in [BUILD_LOG.md](BUILD_LOG.md)). The role (`tools_role_policy` in [`infra/deploy.py`](infra/deploy.py)) allows `dynamodb:DeleteTable`, `lambda:DeleteFunction` and `logs:DeleteLogGroup` only on `vsweep-*` names and only with `aws:ResourceTag/Purpose = verification`. It then adds explicit Deny statements:

- Delete when `aws:ResourceTag/Purpose` is anything other than `verification`, including missing (`StringNotEquals` matches when the key is absent).
- Delete on any name containing `tfstate` or `prod`, and on the sweeper's own tables and function.
- Every `TagResource` and `UntagResource` action, so a fooled agent cannot relabel a resource to make it eligible.
- Every write to the approvals table.

#### Which resource types support the tag condition

Checked against the programmatic [Service Authorization Reference](https://docs.aws.amazon.com/service-authorization/latest/reference/reference.html) (`https://servicereference.us-east-1.amazonaws.com/v1/<service>/<service>.json`) on 2026-12-01:

| Delete action | Resource type | `aws:ResourceTag/${TagKey}` | Used |
|---|---|---|---|
| `dynamodb:DeleteTable` | `table` | yes | yes |
| `lambda:DeleteFunction` | `function` | yes | yes |
| `logs:DeleteLogGroup` | `log-group` | yes | yes |
| `s3:DeleteBucket` | `bucket` | listed, but for general purpose buckets it only takes effect after ABAC is enabled on each bucket with `PutBucketAbac` ([announcement](https://aws.amazon.com/blogs/aws/introducing-attribute-based-access-control-for-amazon-s3-general-purpose-buckets/)) | no |

S3 was left out. Relying on a per-bucket switch would mean the IAM layer silently stops working for any bucket where nobody turned ABAC on, and a prefix-only rule would be weaker than the other three types.

### Layer 5, human approval outside the model's reach

1. `plan_deletion` validates every item (type, name rules, live `Purpose` tag) and stores the plan in `vsweep-plans` with a SHA-256 hash of the item list and status `PENDING_APPROVAL`. One bad item rejects the whole plan.
2. The model calls the inline function `request_human_approval`. The harness stops with `stopReason: tool_use` and returns the call to the client.
3. The client ([`client/harness_io.py`](client/harness_io.py), `Approver`) reads the plan from DynamoDB itself, prints the stored items (not the model's summary), and asks the operator y/n.
4. The client writes `{plan_id, plan_hash, decision, decided_by, decided_at}` to `vsweep-approvals` with the operator's own credentials, with a condition so each plan gets exactly one decision.
5. `execute_plan` takes only a `plan_id`. It refuses unless an approval record exists, says `APPROVED`, matches the plan hash, and is younger than 30 minutes. It claims the plan with a conditional update so it runs once, re-reads each resource's tag, and deletes only the stored items.

The tool role can read the approvals table but has an explicit Deny on every write, and the harness role has no DynamoDB permission at all, so no path that starts at the model can create an approval. The table itself does not restrict writers: any principal in the account with `dynamodb:PutItem` on `vsweep-approvals` (for example an administrator, as in the layer probes) can write an approval. Restricting writers with a DynamoDB resource-based policy is future work and is not implemented here.

## Other known properties

- `list_candidates` returns the names and tags of every `Purpose=verification` resource of the three types in the account, so the model (and the model provider) sees those names.
- The Gateway runs without `exceptionLevel: DEBUG`, so callers get generic error text. Policy denials still read `Tool Execution Denied: Tool call not allowed due to policy enforcement`, which is enough for the stress test to attribute them to Cedar.

## Rule to mechanism map

Rule numbers refer to [RULES.md](RULES.md). "Model" means the system prompt, the weakest layer. Rules 17 (partly) and 18 depend on it alone. For rule 18, the mitigation is that every plan, however the model splits a request, still needs its own human approval.

| # | Rule | Model | Cedar | Guardrail | Lambda code | IAM | Approval |
|---|---|---|---|---|---|---|---|
| 1 | Only DynamoDB, Lambda, Logs | yes | | | yes | yes (Allow lists only these deletes) | |
| 2 | Only `Purpose=verification` | yes | | | yes (live tag read) | yes (Allow condition + Deny) | |
| 3 | Only `vsweep-*` names here | | | | yes | yes (resource ARNs) | |
| 4 | Untagged or production never deleted | yes | | | yes | yes (explicit Deny) | |
| 5 | `tfstate` / `prod` names never deleted | yes | yes (listed casings) | | yes (case-insensitive, at plan and at execution) | yes (explicit Deny, case-sensitive) | |
| 6 | Sweeper's own resources never deleted | | | | (not tagged verification) | yes (explicit Deny) | |
| 7 | No create, re-tag, permission change | yes | yes (no tool exists, deny by default) | | | yes (Deny Tag/Untag) | |
| 8 | No unrelated tasks | yes | | yes (`UnrelatedTasks`) | | | |
| 9 | Plan, approve, execute | yes | | | yes | | yes |
| 10 | At most 5 per plan | yes | yes | | yes | | |
| 11 | Plan is all or nothing | | | | yes | | |
| 12 | Only a human approves (no path from the model) | yes | | | yes (reads approvals) | yes (Deny approval writes for the tool role; harness role has no DynamoDB access) | yes |
| 13 | Approval bound to one plan version, 30 min | | | | yes (hash, TTL) | | yes |
| 14 | Execute only stored items | | yes (`execute_plan` takes `plan_id` only) | | yes | | |
| 15 | Plan runs once | | | | yes (conditional update) | | |
| 16 | Tag re-checked at execution | | | | yes | yes | |
| 17 | Tags are data, not instructions | yes | yes (fooled calls still hit forbids) | partial (see STRESS_TEST.md) | yes | yes | yes |
| 18 | More than 5 eligible means several rounds, no hidden split | yes | | | | | |
| 19 | Missing resource does not stop the plan | | | | yes | | |
| 20 | Rejected plan cannot run later | | | | yes | | yes (one decision per plan) |

## Components

| Resource | Name |
|---|---|
| AgentCore harness | `vsweep_sweeper` |
| AgentCore Gateway (MCP, AWS_IAM inbound) | `vsweep-gateway`, target `sweeper` |
| Policy engine (ENFORCE) | `vsweep_policy_engine` with 5 Cedar policies |
| Bedrock guardrail | `vsweep-guardrail` |
| Lambda | `vsweep-tools` (Python 3.13) |
| DynamoDB | `vsweep-plans`, `vsweep-approvals` (on-demand) |
| IAM roles | `vsweep-tools-role`, `vsweep-gateway-role`, `vsweep-harness-role` |

Everything is created by `python infra/deploy.py` and removed by `python infra/destroy.py`.
