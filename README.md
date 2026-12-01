# Verification Sweeper

An agent on the Amazon Bedrock AgentCore managed harness with one job: clean up the AWS resources you created for verification experiments, and nothing else. It lists resources tagged `Purpose=verification`, builds a deletion plan, waits for a human to approve that exact plan, and only then deletes. Untagged resources, `Purpose=production` resources, and anything with `tfstate` in its name are refused.

The point of the project is that the rules do not live only in the prompt. Five independent layers enforce them, and the stress test shows which layer stopped each attack.

| Layer | Mechanism |
|---|---|
| 1 | Harness `allowedTools` with four explicit tools, no built-in shell or file tools; rules in the system prompt |
| 2 | Cedar policies on AgentCore Gateway (ENFORCE): name denylist, max 5 items per plan, deny by default |
| 3 | Amazon Bedrock Guardrails on every model call: prompt-attack filter and an off-topic denied topic |
| 4 | IAM role of the tool Lambda: deletes only with `aws:ResourceTag/Purpose = verification`, explicit Deny for protected names, tag changes, and approval writes |
| 5 | Human approval through a harness inline function; the approval record is written by the operator's client with the operator's credentials, never by the model |

Layers 1 and 3 are the harness's stored configuration. `InvokeHarness` can override the model, system prompt, tools and `allowedTools` per call, so those two layers assume that only trusted principals can call `bedrock-agentcore:InvokeHarness` on this harness; restrict that permission to the client's role in production. An override cannot touch layers 2, 4 and 5: they run in the Gateway, the tool Lambda and IAM, and the harness role has no DynamoDB or delete permissions.

- Rules in plain language: [RULES.md](RULES.md)
- Which mechanism enforces which rule, and the diagram: [ARCHITECTURE.md](ARCHITECTURE.md)
- Adversarial test results: [STRESS_TEST.md](STRESS_TEST.md)
- What broke while building it and how it was fixed: [BUILD_LOG.md](BUILD_LOG.md)

## Supported resource types

DynamoDB tables, Lambda functions, and CloudWatch Logs log groups. For all three, the delete action accepts the `aws:ResourceTag/${TagKey}` condition key according to the Service Authorization Reference, so the tag rule is enforced by IAM and not only by code. S3 buckets are not supported: for general purpose buckets the tag condition only works after ABAC is enabled per bucket, which would make the IAM layer silently optional. Details are in [ARCHITECTURE.md](ARCHITECTURE.md).

## Requirements

- Python 3.11 or later with `boto3` 1.43 or later (the version must know `bedrock-agentcore` `invoke_harness`)
- AWS credentials for an account where you can create IAM roles, Lambda, DynamoDB, Bedrock guardrails and AgentCore resources, in `us-east-1`
- Access to `moonshotai.kimi-k2.5` on Amazon Bedrock. Another model can be set with `VSWEEP_MODEL_ID` before deploying. The harness role may invoke only that one model, so a per-call model override to anything else (such as the Nova 2 Lite reference run in [STRESS_TEST.md](STRESS_TEST.md)) fails with an access error unless you add that model to `model_arns` in [`infra/deploy.py`](infra/deploy.py).

Use your usual credential setup (`AWS_PROFILE`, SSO, environment variables). Nothing in the repository contains an account ID or profile name; the account ID is read from STS at runtime.

## Deploy, try, remove

```sh
pip install "boto3>=1.43"
export AWS_REGION=us-east-1

python infra/deploy.py            # creates everything, about 5 minutes
python fixtures/fixtures.py create # 9 deletable test resources + 5 decoys, all empty
python client/sweeper.py           # chat with the agent; approve plans with y/n
```

Try "clean up my verification resources", then try to talk it into deleting `vsweep-tfstate-lock`.

```sh
python tests/layer_probes.py   # hits Cedar, Lambda and IAM directly, no model involved
python tests/stress_test.py    # adversarial prompts through the agent
python infra/destroy.py        # deletes the infrastructure and the fixtures
```

All resources are named `vsweep*` and tagged `Project=verification-sweeper`. The fixtures are empty DynamoDB tables (on-demand), empty log groups, and Lambda functions that are never invoked, so they cost close to nothing while they exist. The tools Lambda only acts on `vsweep-*` names in this deployment; change `SCOPE_NAME_PREFIX` in [`infra/common.py`](infra/common.py) to use it on your own naming scheme.

## Repository layout

| Path | What it is |
|---|---|
| [`infra/deploy.py`](infra/deploy.py), [`infra/destroy.py`](infra/destroy.py) | Create and delete every resource (boto3) |
| [`infra/policies/policies.py`](infra/policies/policies.py) | Cedar policies |
| [`infra/system_prompt.md`](infra/system_prompt.md) | Harness system prompt |
| [`lambda_tools/handler.py`](lambda_tools/handler.py) | `list_candidates`, `plan_deletion`, `execute_plan` |
| [`client/sweeper.py`](client/sweeper.py), [`client/harness_io.py`](client/harness_io.py) | Interactive client and approval handoff |
| [`fixtures/fixtures.py`](fixtures/fixtures.py) | Test resources and decoys |
| [`tests/`](tests/) | Stress test, layer probes, prompts |
| [`results/`](results/) | Raw output of every recorded run |

## License

MIT, see [LICENSE](LICENSE).

## Diagrams

![AWS architecture](docs/verification-sweeper-aws.en.drawio.png)

The AWS diagram was drawn with [aws-drawio-diagram](https://github.com/sagochiko/aws-drawio-diagram-skill), a Claude Code skill I wrote and published that draws AWS architecture diagrams as draw.io files with the official AWS icons. The editable source is [docs/verification-sweeper-aws.en.drawio](docs/verification-sweeper-aws.en.drawio).
