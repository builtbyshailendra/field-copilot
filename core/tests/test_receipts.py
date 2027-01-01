"""Did the approved action actually run? Worker crashes around a call to another service.

The fake provider keeps a journal of every effect it commits. It deduplicates by the
operation ID while that key is live, can be slow to show a receipt, and sends callbacks
that may repeat, arrive late or disagree. A worker crash is a BaseException, so nothing
in the tool runner can catch it, just as nothing catches a killed process.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel

from fieldcopilot.agent.approvals import ApprovalService, MemoryApprovalStore, User
from fieldcopilot.agent.fake_provider import FakeProvider, WorkerCrash
from fieldcopilot.agent.tools import Tool, ToolRegistry

T0 = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
LEAD = User("ravi", "fleet", frozenset({"lead"}))


class Refund(BaseModel):
    order: str
    amount: int


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


class CrashBeforeOutcome(MemoryApprovalStore):
    """The worker dies after the provider returned, before the outcome is stored."""

    def __init__(self):
        super().__init__()
        self.armed = False

    def advance(self, approval_id, when_status, when_attempts, **changes):
        if self.armed and changes.get("status") in ("executed", "failed"):
            self.armed = False
            raise WorkerCrash("after_return")
        return super().advance(approval_id, when_status, when_attempts, **changes)


def setup(crash_at=None, visibility_delay=0, key_ttl=timedelta(hours=24), store=None):
    clock = Clock()
    provider = FakeProvider(clock, visibility_delay=timedelta(seconds=visibility_delay), key_ttl=key_ttl)
    provider.crash_at = crash_at
    tool = Tool("issue_refund", "Refund an order", Refund, provider.handler("refund"), side_effect="acts",
                receipt_lookup=provider.lookup, idempotency_window=key_ttl)
    service = ApprovalService(ToolRegistry([tool]), {"fleet": "lead"}, now=clock, store=store or MemoryApprovalStore())
    proposal = service.request("fleet", "run-1", "issue_refund", {"order": "A-17", "amount": 40}, "refund A-17")
    return clock, provider, service, proposal


@pytest.mark.parametrize("crash", ["before_call", "after_commit", "after_return"])
def test_recovery_after_a_crash_leaves_exactly_one_effect(crash):
    store = CrashBeforeOutcome() if crash == "after_return" else None
    clock, provider, service, proposal = setup(crash_at=None if crash == "after_return" else crash, store=store)
    if store:
        store.armed = True
    with pytest.raises(WorkerCrash):
        service.approve(proposal.id, LEAD, proposal.hash)
    stuck = service.get(proposal.id, "fleet")
    assert stuck.status == "executing" and stuck.operation_id  # the intent was stored before the call
    provider.crash_at = None
    clock.advance(seconds=30)
    done = service.reconcile(proposal.id, "fleet")
    assert done.status == "executed"
    assert provider.effects() == 1
    assert done.receipt == provider.journal[0]["receipt"]


def test_a_positive_receipt_is_reconciled_without_calling_the_provider_again():
    clock, provider, service, proposal = setup(crash_at="after_commit")
    with pytest.raises(WorkerCrash):
        service.approve(proposal.id, LEAD, proposal.hash)
    provider.crash_at = None
    service.reconcile(proposal.id, "fleet")
    assert provider.calls == 1


def test_an_inconclusive_lookup_holds_the_operation_for_review():
    clock, provider, service, proposal = setup(crash_at="after_commit")
    with pytest.raises(WorkerCrash):
        service.approve(proposal.id, LEAD, proposal.hash)
    provider.crash_at = None
    provider.lookup_fails = True
    held = service.reconcile(proposal.id, "fleet")
    assert held.status == "held" and "lookup" in held.reason
    assert provider.calls == 1 and provider.effects() == 1
    assert service.reconcile(proposal.id, "fleet").status == "held"  # a held operation is never retried on its own


def test_duplicate_late_and_conflicting_callbacks_do_not_change_the_recorded_outcome():
    clock, provider, service, proposal = setup()
    done, _ = service.approve(proposal.id, LEAD, proposal.hash)
    receipt = done.receipt
    for cb in provider.callbacks * 2:  # duplicate
        service.record_callback("fleet", cb["operation_id"], cb["status"], cb["receipt"])
    clock.advance(hours=3)  # late
    service.record_callback("fleet", done.operation_id, "succeeded", receipt)
    after = service.record_callback("fleet", done.operation_id, "failed", "RCPT-other")  # conflicting
    assert after.status == "executed" and after.receipt == receipt
    assert after.conflicts == [{"status": "failed", "receipt": "RCPT-other", "at": clock.t.isoformat()}]
    assert provider.effects() == 1


def test_a_callback_can_settle_an_operation_the_worker_never_recorded():
    clock, provider, service, proposal = setup(crash_at="after_commit")
    with pytest.raises(WorkerCrash):
        service.approve(proposal.id, LEAD, proposal.hash)
    cb = provider.callbacks[0]
    settled = service.record_callback("fleet", cb["operation_id"], cb["status"], cb["receipt"])
    assert settled.status == "executed" and settled.receipt == cb["receipt"]


def control(recover):
    """Receipt not visible before the retry deadline, key expired, then a conflicting callback."""
    clock, provider, service, proposal = setup(crash_at="after_commit", visibility_delay=7200, key_ttl=timedelta(hours=1))
    with pytest.raises(WorkerCrash):
        service.approve(proposal.id, LEAD, proposal.hash)
    provider.crash_at = None
    clock.advance(hours=1, minutes=5)  # past the key's lifetime, receipt still invisible
    result = recover(service, provider, proposal)
    service.record_callback("fleet", service.get(proposal.id, "fleet").operation_id, "failed", "RCPT-late")
    return provider, service.get(proposal.id, "fleet"), result


def test_control_blind_retry_causes_a_second_effect():
    def blind(service, provider, proposal):
        stuck = service.get(proposal.id, "fleet")
        return provider.handler("refund")(None, Refund(**stuck.args), operation_id=stuck.operation_id)

    provider, _, _ = control(blind)
    assert provider.effects() == 2  # what the reconcile path must avoid


def test_control_reconcile_holds_instead_of_retrying():
    provider, approval, result = control(lambda s, p, a: s.reconcile(a.id, "fleet"))
    assert provider.effects() == 1
    assert approval.status == "held" and "expired" in approval.reason
    assert approval.conflicts and approval.conflicts[0]["receipt"] == "RCPT-late"
