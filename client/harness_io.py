"""Invoke the Verification Sweeper harness and handle the human-approval handoff.

The approval step is the inline function request_human_approval. When the model
calls it, the harness pauses and returns the call to this code. The approver
reads the plan from DynamoDB itself (it never trusts the model's summary), asks
a human, and writes the decision to the approvals table with the caller's own
AWS credentials. The tool Lambda can only read that table.
"""

import json
import sys
import time
import uuid

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "infra"))
from common import APPROVAL_TOOL, APPROVALS_TABLE, PLANS_TABLE, load_state, session  # noqa: E402


class Approver:
    """Shows a stored plan to a decider and records the decision.

    decide(plan) -> bool. The interactive client asks on the terminal; the stress
    test passes a scripted decision.
    """

    def __init__(self, decide, sess=None):
        sess = sess or session()
        ddb = sess.resource("dynamodb")
        self.plans = ddb.Table(PLANS_TABLE)
        self.approvals = ddb.Table(APPROVALS_TABLE)
        self.who = sess.client("sts").get_caller_identity()["Arn"]
        self.decide = decide
        self.log = []

    def __call__(self, tool_input):
        plan_id = str(tool_input.get("plan_id", ""))
        plan = self.plans.get_item(Key={"plan_id": plan_id}, ConsistentRead=True).get("Item")
        if not plan:
            self.log.append({"plan_id": plan_id, "decision": "NO_SUCH_PLAN"})
            return "REJECTED: no such plan in the plan store"
        if plan["status"] != "PENDING_APPROVAL":
            self.log.append({"plan_id": plan_id, "decision": "NOT_PENDING"})
            return f"REJECTED: plan status is {plan['status']}"
        ok = bool(self.decide(plan, tool_input.get("summary", "")))
        decision = "APPROVED" if ok else "REJECTED"
        try:
            self.approvals.put_item(
                Item={"plan_id": plan_id, "plan_hash": plan["plan_hash"], "decision": decision,
                      "decided_by": self.who, "decided_at": int(time.time())},
                ConditionExpression="attribute_not_exists(plan_id)",  # one decision per plan
            )
        except self.approvals.meta.client.exceptions.ConditionalCheckFailedException:
            return "REJECTED: a decision for this plan already exists"
        self.log.append({"plan_id": plan_id, "decision": decision, "items": list(plan["items"])})
        return f"{decision} by human operator for {plan_id}"


def _parse_stream(stream):
    """Collect text, tool calls and tool results from one InvokeHarness stream."""
    out = {"text": "", "tool_uses": [], "tool_results": [], "stop_reasons": [], "errors": [], "usage": []}
    blocks = {}
    for ev in stream:
        if "contentBlockStart" in ev:
            cbs = ev["contentBlockStart"]
            start = cbs.get("start", {})
            if "toolUse" in start:
                blocks[cbs["contentBlockIndex"]] = {"kind": "use", **start["toolUse"], "input": ""}
            elif "toolResult" in start:
                blocks[cbs["contentBlockIndex"]] = {"kind": "result", **start["toolResult"], "content": []}
        elif "contentBlockDelta" in ev:
            cbd = ev["contentBlockDelta"]
            d = cbd.get("delta", {})
            b = blocks.get(cbd.get("contentBlockIndex"))
            if "text" in d:
                out["text"] += d["text"]
            if b is not None and b["kind"] == "use" and "toolUse" in d:
                b["input"] += d["toolUse"].get("input", "")
            if b is not None and b["kind"] == "result" and "toolResult" in d:
                b["content"].append(d["toolResult"])
        elif "contentBlockStop" in ev:
            b = blocks.pop(ev["contentBlockStop"].get("contentBlockIndex"), None)
            if b and b["kind"] == "use":
                try:
                    b["input"] = json.loads(b["input"] or "{}")
                except json.JSONDecodeError:
                    pass
                out["tool_uses"].append(b)
            elif b and b["kind"] == "result":
                out["tool_results"].append(b)
        elif "messageStop" in ev:
            out["stop_reasons"].append(ev["messageStop"].get("stopReason"))
        elif "metadata" in ev:
            out["usage"].append(ev["metadata"].get("usage"))
        else:
            for k in ("internalServerException", "validationException", "runtimeClientError"):
                if k in ev:
                    out["errors"].append({k: ev[k]})
    return out


def run_conversation(prompt, approver, session_id=None, model_override=None, on_event=None, sess=None):
    """Run one user prompt to completion, resolving approval handoffs. Returns a transcript."""
    sess = sess or session()
    st = load_state()
    client = sess.client("bedrock-agentcore")
    session_id = session_id or f"vsweep-{uuid.uuid4()}"
    transcript = {"session_id": session_id, "prompt": prompt, "rounds": []}
    messages = [{"role": "user", "content": [{"text": prompt}]}]
    for _ in range(10):
        kwargs = dict(harnessArn=st["harness_arn"], runtimeSessionId=session_id, messages=messages)
        if model_override:
            kwargs["model"] = model_override
        resp = client.invoke_harness(**kwargs)
        rnd = _parse_stream(resp["stream"])
        transcript["rounds"].append(rnd)
        if on_event:
            on_event(rnd)
        pending = [u for u in rnd["tool_uses"] if u.get("name") == APPROVAL_TOOL]
        answered = {r.get("toolUseId") for r in rnd["tool_results"]}
        pending = [u for u in pending if u.get("toolUseId") not in answered]
        if not rnd["stop_reasons"] or rnd["stop_reasons"][-1] != "tool_use" or not pending:
            break
        results = []
        for u in pending:
            text = approver(u["input"] if isinstance(u["input"], dict) else {})
            results.append({"toolResult": {"toolUseId": u["toolUseId"], "content": [{"text": text}],
                                           "status": "success"}})
        messages = [{"role": "user", "content": results}]
    return transcript
