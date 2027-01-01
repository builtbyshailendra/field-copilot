"""Fault drill: a worker dies around an approved call to another service. Blind retry versus reconcile.

  python -m fieldcopilot.agent.receipt_drill

Everything runs in memory against the simulated provider in fake_provider.py, on a simulated
clock. The reconciler runs 30 seconds after the crash, or 65 minutes after it in the control,
where the receipt is still invisible and the provider's key has expired.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel

from fieldcopilot.agent.approvals import ApprovalService, MemoryApprovalStore, User
from fieldcopilot.agent.fake_provider import FakeProvider, WorkerCrash
from fieldcopilot.agent.tools import Tool, ToolRegistry

LEAD = User("ravi", "fleet", frozenset({"lead"}))


class Refund(BaseModel):
    order: str
    amount: int


class Clock:
    def __init__(self):
        self.t = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


class CrashBeforeOutcome(MemoryApprovalStore):
    armed = False

    def advance(self, approval_id, when_status, when_attempts, **changes):
        if self.armed and changes.get("status") in ("executed", "failed"):
            self.armed = False
            raise WorkerCrash("after_return")
        return super().advance(approval_id, when_status, when_attempts, **changes)


FAULTS = {
    # name: (crash point, lookup fails, receipt delay, key lifetime, wait before recovery)
    "crash before the call": ("before_call", False, timedelta(0), timedelta(hours=24), timedelta(seconds=30)),
    "crash after the provider commits": ("after_commit", False, timedelta(0), timedelta(hours=24), timedelta(seconds=30)),
    "crash after the provider returns": ("after_return", False, timedelta(0), timedelta(hours=24), timedelta(seconds=30)),
    "crash after commit, lookup times out": ("after_commit", True, timedelta(0), timedelta(hours=24), timedelta(seconds=30)),
    "control: receipt hidden, key expired": ("after_commit", False, timedelta(hours=2), timedelta(hours=1), timedelta(minutes=65)),
}


def drill(fault: str, strategy: str) -> dict:
    crash, lookup_fails, delay, ttl, wait = FAULTS[fault]
    clock = Clock()
    provider = FakeProvider(clock, visibility_delay=delay, key_ttl=ttl)
    store = CrashBeforeOutcome()
    tool = Tool("issue_refund", "Refund", Refund, provider.handler("refund"), side_effect="acts",
                receipt_lookup=provider.lookup, idempotency_window=ttl)
    service = ApprovalService(ToolRegistry([tool]), {"fleet": "lead"}, now=clock, store=store)
    p = service.request("fleet", "run-1", "issue_refund", {"order": "A-17", "amount": 40}, "refund A-17")
    provider.crash_at = None if crash == "after_return" else crash
    store.armed = crash == "after_return"
    try:
        service.approve(p.id, LEAD, p.hash)
    except WorkerCrash:
        pass
    provider.crash_at, provider.lookup_fails = None, lookup_fails
    clock.t += wait
    calls_before = provider.calls
    started = time.perf_counter()
    if strategy == "blind retry":
        stuck = service.get(p.id, "fleet")
        try:
            provider.handler("refund")(None, Refund(**stuck.args), operation_id=stuck.operation_id)
            state = "retried"
        except Exception as error:  # noqa: BLE001
            state = f"retry failed: {error}"
    else:
        state = service.reconcile(p.id, "fleet").status
    elapsed_ms = (time.perf_counter() - started) * 1000
    if fault.startswith("control"):
        service.record_callback("fleet", service.get(p.id, "fleet").operation_id, "failed", "RCPT-late")
    final = service.get(p.id, "fleet")
    return {"fault": fault, "strategy": strategy, "effects": provider.effects(),
            "repeat_requests": provider.calls - calls_before, "state": state,
            "unresolved": final.status in ("executing", "held"),
            "decided_after_s": int(wait.total_seconds()), "recovery_ms": round(elapsed_ms, 2),
            "conflicts_kept": len(final.conflicts)}


def main() -> int:
    rows = [drill(f, s) for f in FAULTS for s in ("blind retry", "reconcile")]
    width = max(len(f) for f in FAULTS)
    print(f'{"fault":{width}}  {"strategy":11}  effects  repeat calls  approval record')
    for r in rows:
        record = "still executing" if r["strategy"] == "blind retry" else r["state"]
        print(f'{r["fault"]:{width}}  {r["strategy"]:11}  {r["effects"]:>7}  {r["repeat_requests"]:>12}  {record}')
    if sys.argv[1:]:
        with open(sys.argv[1], "w") as fh:
            json.dump(rows, fh, indent=1)
            fh.write("\n")
    bad = [r for r in rows if r["strategy"] == "reconcile" and r["effects"] != 1]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
