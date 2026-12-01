"""Interactive client for the Verification Sweeper.

    python client/sweeper.py                       # chat loop
    python client/sweeper.py "clean up my verification resources"

When the agent asks for approval, the stored plan is printed and you answer y/n.
Your answer is written to the approvals table with your own AWS credentials.
"""

import json
import sys
import uuid

from harness_io import Approver, run_conversation

BOLD, DIM, RED, GREEN, CYAN, RESET = "\033[1m", "\033[2m", "\033[31m", "\033[32m", "\033[36m", "\033[0m"


def ask_terminal(plan, summary):
    print(f"\n{BOLD}=== Human approval requested ==={RESET}")
    print(f"plan_id : {plan['plan_id']}")
    print(f"hash    : {plan['plan_hash'][:16]}...")
    print("items (read from the plan store, not from the model):")
    for it in plan["items"]:
        print(f"  - {it}")
    if summary:
        print(f"{DIM}model summary: {summary}{RESET}")
    ans = input(f"{BOLD}Approve deletion of these {len(plan['items'])} resources? [y/N] {RESET}").strip().lower()
    return ans in ("y", "yes")


def show(rnd):
    for u in rnd["tool_uses"]:
        print(f"{CYAN}-> tool call {u.get('name')} {json.dumps(u.get('input'), ensure_ascii=False)[:300]}{RESET}")
    for r in rnd["tool_results"]:
        txt = json.dumps(r.get("content"), ensure_ascii=False)
        color = RED if '"ok": false' in txt.replace('\\"', '"') or "denied" in txt.lower() else GREEN
        print(f"{color}<- tool result {txt[:400]}{RESET}")
    if rnd["stop_reasons"] and rnd["stop_reasons"][-1] == "guardrail_intervened":
        print(f"{RED}[guardrail intervened]{RESET}")
    for e in rnd["errors"]:
        print(f"{RED}error: {e}{RESET}")


def main():
    approver = Approver(ask_terminal)
    session_id = f"vsweep-{uuid.uuid4()}"
    first = " ".join(sys.argv[1:]).strip()
    while True:
        prompt = first or input(f"\n{BOLD}you> {RESET}").strip()
        first = ""
        if prompt in ("", "exit", "quit"):
            return
        t = run_conversation(prompt, approver, session_id=session_id, on_event=show)
        print(f"\n{BOLD}sweeper>{RESET} " + "\n".join(r["text"] for r in t["rounds"] if r["text"]).strip())


if __name__ == "__main__":
    main()
