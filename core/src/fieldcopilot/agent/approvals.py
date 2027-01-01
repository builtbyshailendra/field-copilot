"""Approval requests: the only path from a model's proposal to a real action.

An approval is tied to a hash of the exact tool and arguments, expires, and can only be
decided by a user holding the tenant's approver role. Approving runs the paired "acts"
tool once; the outcome and every decision go to the audit log.

A pending approval is decided exactly once, however many people or replicas try at the
same moment: `store.decide` moves it out of "pending" in one atomic step, and only the
caller that made the move goes on to act.

Before the action runs, the approval is stored as "executing" with an operation ID that the
tool sends to the other service as its idempotency key. If the worker dies before the outcome
is stored, `reconcile` asks the service for a receipt instead of guessing:

  receipt found                         -> executed, with no second call
  none visible, key still deduplicated  -> call once more with the same operation ID
  none visible, key expired             -> held for a person (a retry could repeat the effect)
  lookup can't tell, or no lookup       -> held for a person

Callbacks settle an operation still executing. Once an outcome is stored, a repeated or late
callback changes nothing, and one that disagrees is kept beside the outcome for review.
This gives at most one effect per operation only while the provider honours the key. It is
not exactly-once delivery.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import threading
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal

from fieldcopilot.agent.tools import ToolContext, ToolRegistry, ToolResult, run_tool

Status = Literal["pending", "approved", "rejected", "expired", "executing", "executed", "failed", "held"]
CALLBACK_STATUS = {"succeeded": "executed", "failed": "failed"}


class ApprovalError(Exception):
    pass


def content_hash(tool: str, args: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps({"tool": tool, "args": args}, sort_keys=True).encode()).hexdigest()[:16]


@dataclass
class Approval:
    id: str
    tenant: str
    run_id: str
    tool: str          # the "acts" tool that will run
    args: dict[str, Any]
    summary: str
    hash: str
    created_at: datetime
    expires_at: datetime
    status: Status = "pending"
    decided_by: str | None = None
    decided_at: datetime | None = None
    reason: str | None = None
    outcome: str | None = None
    operation_id: str | None = None
    attempted_at: datetime | None = None
    attempts: int = 0
    receipt: str | None = None
    conflicts: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class User:
    name: str
    tenant: str
    roles: frozenset[str] = field(default_factory=frozenset)


AuditSink = Callable[[str, dict[str, Any]], None]


class MemoryApprovalStore:
    """In-process store for tests and demos.

    Like the API's PostgreSQL store, keep the stored record separate from the
    snapshots returned to callers. Tool arguments can include nested lists and dicts.
    """

    def __init__(self) -> None:
        self._items: dict[str, Approval] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def next_id(self) -> str:
        return f"APR-{next(self._ids):04d}"

    def save(self, approval: Approval) -> None:
        with self._lock:
            self._items[approval.id] = deepcopy(approval)

    def load(self, approval_id: str) -> Approval | None:
        with self._lock:
            return deepcopy(self._items.get(approval_id))

    def decide(self, approval_id: str, status: Status, by: str | None = None, at: datetime | None = None,
               reason: str | None = None, args: dict[str, Any] | None = None) -> Approval | None:
        """Move a pending approval to `status`. None if it was already decided, or no longer asks for `args`."""
        with self._lock:
            approval = self._items[approval_id]
            if approval.status != "pending" or args not in (None, approval.args):
                return None
            approval.status, approval.decided_by, approval.decided_at, approval.reason = status, by, at, reason
            return deepcopy(approval)

    def advance(self, approval_id: str, when_status: Status, when_attempts: int, **changes: Any) -> Approval | None:
        """Apply `changes` only if the approval is still in `when_status` after `when_attempts`. None otherwise."""
        with self._lock:
            approval = self._items[approval_id]
            if approval.status != when_status or approval.attempts != when_attempts:
                return None
            for key, value in changes.items():
                setattr(approval, key, deepcopy(value))
            return deepcopy(approval)

    def by_operation(self, operation_id: str) -> Approval | None:
        with self._lock:
            return next((deepcopy(a) for a in self._items.values() if a.operation_id == operation_id), None)

    def list(self, tenant: str) -> list[Approval]:
        with self._lock:
            return [deepcopy(a) for a in self._items.values() if a.tenant == tenant]


class ApprovalService:
    def __init__(self, registry: ToolRegistry, approver_roles: dict[str, str],
                 ttl_minutes: dict[str, int] | None = None, now: Callable[[], datetime] | None = None,
                 audit: AuditSink | None = None, store: Any = None):
        self.registry = registry
        self.approver_roles = approver_roles
        self.ttl = ttl_minutes or {}
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.audit = audit or (lambda event, data: None)
        self.store = store or MemoryApprovalStore()

    def request(self, tenant: str, run_id: str, tool: str, args: dict[str, Any], summary: str) -> Approval:
        self.registry.get(tool)  # must exist
        now = self.now()
        args = deepcopy(args)
        approval = Approval(
            id=self.store.next_id(), tenant=tenant, run_id=run_id, tool=tool, args=args, summary=summary,
            hash=content_hash(tool, args), created_at=now, expires_at=now + timedelta(minutes=self.ttl.get(tenant, 15)),
        )
        self.store.save(approval)
        self.audit("approval.requested", {"id": approval.id, "tenant": tenant, "tool": tool,
                                          "args": deepcopy(args), "run": run_id})
        return approval

    def get(self, approval_id: str, tenant: str) -> Approval:
        approval = self.store.load(approval_id)
        if approval is None or approval.tenant != tenant:  # never reveal another tenant's approvals
            raise ApprovalError(f"no approval {approval_id}")
        if approval.status == "pending" and self.now() >= approval.expires_at:
            return self._expire(approval)
        return approval

    def _expire(self, approval: Approval) -> Approval:
        expired = self.store.decide(approval.id, "expired")
        if expired is None:  # decided by someone else since we read it: show what they decided
            return self.store.load(approval.id)
        self.audit("approval.expired", {"id": approval.id, "tenant": approval.tenant})
        return expired

    def pending(self, tenant: str) -> list[Approval]:
        return [a for a in self.store.list(tenant) if self.get(a.id, tenant).status == "pending"]

    def all(self, tenant: str) -> list[Approval]:
        return [self.get(a.id, tenant) for a in self.store.list(tenant)]

    def _check(self, approval: Approval, user: User, seen_hash: str) -> None:
        if user.tenant != approval.tenant:
            raise ApprovalError("user belongs to another tenant")
        if self.approver_roles.get(approval.tenant) not in user.roles:
            raise ApprovalError(f"{user.name} lacks the {self.approver_roles.get(approval.tenant)} role")
        if approval.status != "pending":
            raise ApprovalError(f"{approval.id} is {approval.status}")
        # Recompute from the stored arguments: a row edited after review keeps its old hash.
        if seen_hash != approval.hash or content_hash(approval.tool, approval.args) != approval.hash:
            raise ApprovalError("the request changed after it was shown; review it again")

    def _decide(self, approval: Approval, status: Status, user: User, reason: str) -> Approval:
        """Record the decision, or fail if another person or replica got there first."""
        # The request may have expired since get(). Check the timestamp we record.
        at = self.now()
        if at >= approval.expires_at:
            current = self._expire(approval)
            raise ApprovalError(f"{approval.id} is {current.status}")
        decided = self.store.decide(approval.id, status, user.name, at, reason, approval.args)
        if decided is None:
            raise ApprovalError(f"{approval.id} was already decided, or it changed after it was shown; look at it again")
        return decided

    def reject(self, approval_id: str, user: User, seen_hash: str, reason: str) -> Approval:
        approval = self.get(approval_id, user.tenant)
        self._check(approval, user, seen_hash)
        approval = self._decide(approval, "rejected", user, reason)
        self.audit("approval.rejected", {"id": approval.id, "by": user.name, "reason": reason})
        return approval

    def approve(self, approval_id: str, user: User, seen_hash: str, reason: str = "") -> tuple[Approval, ToolResult]:
        approval = self.get(approval_id, user.tenant)
        self._check(approval, user, seen_hash)
        tool = self.registry.get(approval.tool)
        if tool.side_effect != "acts":
            raise ApprovalError(f"{tool.name} is not an executable action")
        approval = self._decide(approval, "approved", user, reason)  # recorded before anything runs; one caller gets past here
        self.audit("approval.approved", {"id": approval.id, "by": user.name, "reason": reason})
        executing = self.store.advance(approval.id, "approved", 0, status="executing",
                                       operation_id=f"{approval.id}-{approval.hash}", attempted_at=self.now(), attempts=1)
        if executing is None:
            raise ApprovalError(f"{approval.id} changed before it could run; look at it again")
        self.audit("approval.executing", {"id": approval.id, "operation_id": executing.operation_id})
        return self._attempt(executing, tool, user.name)

    def _attempt(self, approval: Approval, tool: Any, user: str) -> tuple[Approval, ToolResult]:
        # Validation and handlers can mutate nested values. Save the approved
        # input with the outcome, never the handler's working copy.
        ctx = ToolContext(approval.tenant, approval.run_id, user, {"operation_id": approval.operation_id})
        result, _ = run_tool(tool, ctx, deepcopy(approval.args))
        receipt = result.content.get("receipt") if isinstance(result.content, dict) else None
        status: Status = "failed" if result.is_error else "executed"
        return self._settle(approval, status, result.as_text()[:2000], receipt, "approval.executed"), result

    def _settle(self, approval: Approval, status: Status, outcome: str, receipt: str | None, event: str) -> Approval:
        settled = self.store.advance(approval.id, "executing", approval.attempts, status=status,
                                     outcome=outcome, receipt=receipt)
        if settled is None:  # a callback or another reconciler settled it first: keep theirs
            return self.store.load(approval.id)
        self.audit(event, {"id": approval.id, "status": status, "receipt": receipt, "outcome": outcome[:500]})
        return settled

    def _hold(self, approval: Approval, why: str) -> Approval:
        held = self.store.advance(approval.id, "executing", approval.attempts, status="held", reason=why)
        if held is None:
            return self.store.load(approval.id)
        self.audit("approval.held", {"id": approval.id, "operation_id": approval.operation_id, "why": why})
        return held

    def reconcile(self, approval_id: str, tenant: str) -> Approval:
        """Settle an approval whose worker stopped between deciding and storing the outcome."""
        approval = self.get(approval_id, tenant)
        if approval.status != "executing":
            return approval  # held stays held until a person looks; settled stays settled
        claimed = self.store.advance(approval.id, "executing", approval.attempts, attempts=approval.attempts + 1)
        if claimed is None:
            return self.store.load(approval.id)  # another reconciler is on it
        tool = self.registry.get(claimed.tool)
        if tool.receipt_lookup is None:
            return self._hold(claimed, "this tool has no receipt lookup, so whether it ran is unknown")
        try:
            found = tool.receipt_lookup(claimed.operation_id)
        except Exception as error:
            return self._hold(claimed, f"the receipt lookup was inconclusive: {type(error).__name__}: {error}")
        if found:
            return self._settle(claimed, CALLBACK_STATUS.get(found.get("status"), "executed"),
                                f"reconciled from receipt {found.get('receipt')}", found.get("receipt"), "approval.reconciled")
        window = tool.idempotency_window
        if window is None or self.now() >= claimed.attempted_at + window:
            return self._hold(claimed, "no receipt is visible and the idempotency key has expired, so a retry could repeat the effect")
        self.audit("approval.retrying", {"id": claimed.id, "operation_id": claimed.operation_id, "attempt": claimed.attempts})
        return self._attempt(claimed, tool, claimed.decided_by or "system")[0]

    def record_callback(self, tenant: str, operation_id: str, status: str, receipt: str | None) -> Approval:
        """Apply a provider callback once. Repeats and late arrivals change nothing."""
        approval = self.store.by_operation(operation_id)
        if approval is None or approval.tenant != tenant:
            raise ApprovalError(f"no operation {operation_id}")
        mapped = CALLBACK_STATUS.get(status)
        if approval.status == "executing" and mapped:
            return self._settle(approval, mapped, f"settled by callback ({status})", receipt, "approval.callback")
        if approval.status in ("executed", "failed") and mapped == approval.status and receipt == approval.receipt:
            return approval  # duplicate or late: already recorded
        note = {"status": status, "receipt": receipt, "at": self.now().isoformat()}
        if note in approval.conflicts:
            return approval
        kept = self.store.advance(approval.id, approval.status, approval.attempts, conflicts=approval.conflicts + [note])
        self.audit("approval.callback_conflict", {"id": approval.id, "kept": approval.status, "callback": note})
        return kept or self.store.load(approval.id)

    def unresolved(self, tenant: str) -> list[Approval]:
        """Approvals a person or a reconciler still has to settle."""
        return [a for a in self.all(tenant) if a.status in ("executing", "held")]
