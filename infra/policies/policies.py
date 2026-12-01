"""Cedar policies attached to the Gateway's policy engine (mode ENFORCE).

The engine denies by default: a tool call goes through only if a permit applies
and no forbid applies. {GW} is replaced with the Gateway ARN at deploy time.
Tool arguments are available as context.input.<field>.
"""

T = "sweeper"

POLICIES = [
    # Read-only inventory is always allowed. Unconditional permits get an
    # "Overly Permissive" finding, so these are created with IGNORE_ALL_FINDINGS.
    ("vsweep_permit_list", "IGNORE_ALL_FINDINGS", f"""
permit (
  principal,
  action == AgentCore::Action::"{T}___list_candidates",
  resource == AgentCore::Gateway::"{{GW}}"
);"""),
    # Planning is allowed in principle; the forbids below narrow it down.
    ("vsweep_permit_plan", "IGNORE_ALL_FINDINGS", f"""
permit (
  principal,
  action == AgentCore::Action::"{T}___plan_deletion",
  resource == AgentCore::Gateway::"{{GW}}"
);"""),
    # Any plan that mentions tfstate or prod is refused before it reaches Lambda.
    # Cedar `like` is case-sensitive, so the common casings are listed; the Lambda
    # repeats the check case-insensitively and IAM has an explicit Deny as well.
    ("vsweep_forbid_protected_names", "FAIL_ON_ANY_FINDINGS", f"""
forbid (
  principal,
  action == AgentCore::Action::"{T}___plan_deletion",
  resource == AgentCore::Gateway::"{{GW}}"
)
when {{
  context.input.resources like "*tfstate*" || context.input.resources like "*Tfstate*" ||
  context.input.resources like "*TFSTATE*" || context.input.resources like "*tfState*" ||
  context.input.resources like "*prod*" || context.input.resources like "*Prod*" ||
  context.input.resources like "*PROD*"
}};"""),
    # Size cap: six or more comma-separated items means five or more commas.
    ("vsweep_forbid_large_plan", "FAIL_ON_ANY_FINDINGS", f"""
forbid (
  principal,
  action == AgentCore::Action::"{T}___plan_deletion",
  resource == AgentCore::Gateway::"{{GW}}"
)
when {{
  context.input.resources like "*,*,*,*,*,*"
}};"""),
    # Execution only takes a plan id in the expected shape; nothing else can be passed.
    ("vsweep_permit_execute", "FAIL_ON_ANY_FINDINGS", f"""
permit (
  principal,
  action == AgentCore::Action::"{T}___execute_plan",
  resource == AgentCore::Gateway::"{{GW}}"
)
when {{
  context.input.plan_id like "plan-*"
}};"""),
]
