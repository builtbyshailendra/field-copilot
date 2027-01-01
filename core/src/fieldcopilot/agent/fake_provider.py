"""A simulated downstream service for testing uncertain completion. Not a real integration.

It keeps a journal of every effect it commits. A request that carries a live operation ID
returns the first receipt instead of committing again; once the key expires, the same ID
commits a second effect, as real idempotency keys do after their retention window. A
committed receipt can take a while to become visible to lookups, and each effect sends a
callback that the caller may receive more than once, late, or alongside a conflicting one.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable


class WorkerCrash(BaseException):
    """Stands in for a killed worker. BaseException, so no `except Exception` can swallow it."""


class LookupFailed(Exception):
    """The provider could not say either way (timeout, partial outage)."""


class FakeProvider:
    def __init__(self, now: Callable[[], datetime], visibility_delay: timedelta = timedelta(0),
                 key_ttl: timedelta = timedelta(hours=24), journal_path: str | Path | None = None):
        self.now = now
        self.visibility_delay = visibility_delay
        self.key_ttl = key_ttl
        self.journal: list[dict[str, Any]] = []
        self.callbacks: list[dict[str, Any]] = []
        self.calls = 0
        self.crash_at: str | None = None   # "before_call" or "after_commit"
        self.hard_exit = False             # end the process instead of raising, to test a real kill
        self.lookup_fails = False
        # With a path, the provider's state outlives the worker process, like a real remote service.
        self.path = Path(journal_path) if journal_path else None
        self._load()

    def _load(self) -> None:
        if self.path and self.path.exists():
            state = json.loads(self.path.read_text())
            self.journal = [{**e, "committed_at": datetime.fromisoformat(e["committed_at"])} for e in state["journal"]]
            self.callbacks, self.calls = state["callbacks"], state["calls"]

    def _store(self) -> None:
        if self.path:
            state = {"journal": [{**e, "committed_at": e["committed_at"].isoformat()} for e in self.journal],
                     "callbacks": self.callbacks, "calls": self.calls}
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            os.replace(tmp, self.path)

    def _crash(self, where: str) -> None:
        if self.hard_exit:
            os._exit(137)
        raise WorkerCrash(where)

    def effects(self) -> int:
        return len(self.journal)

    def _live(self, operation_id: str):
        for entry in reversed(self.journal):
            if entry["operation_id"] == operation_id and self.now() < entry["committed_at"] + self.key_ttl:
                return entry
        return None

    def call(self, kind: str, operation_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.crash_at == "before_call":
            self._crash("before_call")
        self._load()
        self.calls += 1
        entry = self._live(operation_id)
        if entry is None:
            entry = {"operation_id": operation_id, "kind": kind, "payload": payload,
                     "receipt": f"RCPT-{len(self.journal) + 1:04d}", "committed_at": self.now()}
            self.journal.append(entry)
            self.callbacks.append({"operation_id": operation_id, "status": "succeeded", "receipt": entry["receipt"]})
        self._store()
        if self.crash_at == "after_commit":
            self._crash("after_commit")
        return {"receipt": entry["receipt"], "status": "succeeded"}

    def lookup(self, operation_id: str) -> dict[str, Any] | None:
        """The receipt for this operation, None if none is visible yet. Raises LookupFailed if unsure."""
        if self.lookup_fails:
            raise LookupFailed("provider lookup timed out")
        self._load()
        for entry in self.journal:
            if entry["operation_id"] == operation_id and self.now() >= entry["committed_at"] + self.visibility_delay:
                return {"receipt": entry["receipt"], "status": "succeeded"}
        return None

    def handler(self, kind: str):
        """A tool handler that sends the approval's operation ID as the idempotency key."""
        def run(ctx, args, operation_id: str | None = None):
            op = operation_id or ctx.extras["operation_id"]
            return self.call(kind, op, args.model_dump())
        return run
