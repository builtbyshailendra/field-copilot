"""PostgreSQL-backed stores used by the API: approvals, runs, audit, feedback, jobs."""
from __future__ import annotations

import json
import socket
from datetime import datetime, timezone
from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from fieldcopilot.agent.approvals import Approval, Status
from fieldcopilot.api.db import Database
from fieldcopilot.guard.pii import redact, redact_obj


class PgApprovalStore:
    def __init__(self, db: Database, tenant: str):
        self.db, self.tenant = db, tenant

    def next_id(self) -> str:
        with self.db.tenant(self.tenant) as conn:
            return f"APR-{conn.execute('SELECT nextval(%s)', ('approval_seq',)).fetchone()['nextval']:04d}"

    def save(self, a: Approval) -> None:
        with self.db.tenant(self.tenant) as conn:
            conn.execute(
                """INSERT INTO approvals (id, tenant, run_id, tool, args, summary, hash, status, created_at, expires_at,
                                          decided_by, decided_at, reason, outcome, operation_id, attempted_at,
                                          attempts, receipt, conflicts)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, decided_by = EXCLUDED.decided_by,
                     decided_at = EXCLUDED.decided_at, reason = EXCLUDED.reason, outcome = EXCLUDED.outcome,
                     operation_id = EXCLUDED.operation_id, attempted_at = EXCLUDED.attempted_at,
                     attempts = EXCLUDED.attempts, receipt = EXCLUDED.receipt, conflicts = EXCLUDED.conflicts""",
                (a.id, a.tenant, a.run_id, a.tool, Jsonb(a.args), a.summary, a.hash, a.status, a.created_at, a.expires_at,
                 a.decided_by, a.decided_at, a.reason, a.outcome, a.operation_id, a.attempted_at, a.attempts,
                 a.receipt, Jsonb(a.conflicts)))

    @staticmethod
    def _row(r: dict) -> Approval:
        return Approval(id=r["id"], tenant=r["tenant"], run_id=r["run_id"], tool=r["tool"], args=r["args"],
                        summary=r["summary"], hash=r["hash"], created_at=r["created_at"], expires_at=r["expires_at"],
                        status=r["status"], decided_by=r["decided_by"], decided_at=r["decided_at"], reason=r["reason"],
                        outcome=r["outcome"], operation_id=r["operation_id"], attempted_at=r["attempted_at"],
                        attempts=r["attempts"], receipt=r["receipt"], conflicts=r["conflicts"])

    def load(self, approval_id: str) -> Approval | None:
        with self.db.tenant(self.tenant) as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = %s", (approval_id,)).fetchone()
        return self._row(row) if row else None

    def decide(self, approval_id: str, status: Status, by: str | None = None, at: datetime | None = None,
               reason: str | None = None, args: dict | None = None) -> Approval | None:
        """Move a pending approval to `status`. None if it was already decided, or no longer asks for `args`.

        One UPDATE does the checks and the change. A second caller waits for the row, then finds
        it no longer pending and matches nothing, so this holds across threads and replicas."""
        with self.db.tenant(self.tenant) as conn:
            row = conn.execute(
                """UPDATE approvals SET status = %s, decided_by = %s, decided_at = %s, reason = %s
                   WHERE id = %s AND status = 'pending' AND args = coalesce(%s::jsonb, args) RETURNING *""",
                (status, by, at, reason, approval_id, None if args is None else Jsonb(args))).fetchone()
        return self._row(row) if row else None

    ADVANCE_COLUMNS = {"status", "reason", "outcome", "operation_id", "attempted_at", "attempts", "receipt", "conflicts"}

    def advance(self, approval_id: str, when_status: Status, when_attempts: int, **changes: Any) -> Approval | None:
        """Apply `changes` only if the row is still in `when_status` after `when_attempts`, in one UPDATE.

        Two workers reconciling the same approval both read attempts = n; the first UPDATE moves it
        to n + 1 and the second matches no row, so only one of them calls the provider."""
        unknown = set(changes) - self.ADVANCE_COLUMNS
        if unknown or not changes:
            raise ValueError(f"cannot advance {sorted(unknown) or 'nothing'}")
        values = [Jsonb(v) if k == "conflicts" else v for k, v in changes.items()]
        query = sql.SQL("UPDATE approvals SET {} WHERE id = %s AND status = %s AND attempts = %s RETURNING *").format(
            sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(k)) for k in changes))
        with self.db.tenant(self.tenant) as conn:
            row = conn.execute(query, (*values, approval_id, when_status, when_attempts)).fetchone()
        return self._row(row) if row else None

    def by_operation(self, operation_id: str) -> Approval | None:
        with self.db.tenant(self.tenant) as conn:
            row = conn.execute("SELECT * FROM approvals WHERE operation_id = %s", (operation_id,)).fetchone()
        return self._row(row) if row else None

    def list(self, tenant: str) -> list[Approval]:
        with self.db.tenant(self.tenant) as conn:
            return [self._row(r) for r in conn.execute("SELECT * FROM approvals ORDER BY created_at DESC LIMIT 200")]


class Audit:
    """Append-only, redacted. Hooks into approvals, MCP calls and API actions."""

    def __init__(self, db: Database, tenant: str):
        self.db, self.tenant = db, tenant

    def __call__(self, event: str, data: dict[str, Any]) -> None:
        clean = redact_obj(json.loads(json.dumps(data, default=str)))
        with self.db.tenant(self.tenant) as conn:
            conn.execute("INSERT INTO audit_log (tenant, event, data) VALUES (%s, %s, %s)",
                         (self.tenant, event, Jsonb(clean)))


class Runs:
    def __init__(self, db: Database):
        self.db = db

    def save(self, tenant: str, run: dict[str, Any]) -> None:
        with self.db.tenant(tenant) as conn:
            conn.execute(
                """INSERT INTO runs (id, tenant, username, kind, question, route, status, answer, result, trace, cost_usd,
                                     idempotency_key, flags)
                   VALUES (%(id)s, %(tenant)s, %(username)s, %(kind)s, %(question)s, %(route)s, %(status)s, %(answer)s,
                           %(result)s, %(trace)s, %(cost_usd)s, %(idempotency_key)s, %(flags)s)""",
                {**run, "tenant": tenant, "result": Jsonb(run.get("result")), "trace": Jsonb(run.get("trace", [])),
                 "flags": Jsonb(run.get("flags", []))})

    def get(self, tenant: str, run_id: str) -> dict | None:
        with self.db.tenant(tenant) as conn:
            return conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()

    def by_key(self, tenant: str, username: str, key: str) -> dict | None:
        with self.db.tenant(tenant) as conn:
            return conn.execute("SELECT * FROM runs WHERE username = %s AND idempotency_key = %s", (username, key)).fetchone()

    def recent(self, tenant: str, limit: int = 50) -> list[dict]:
        with self.db.tenant(tenant) as conn:
            return list(conn.execute(
                "SELECT id, username, kind, question, route, status, cost_usd, created_at FROM runs ORDER BY created_at DESC LIMIT %s",
                (limit,)))


class Feedbacks:
    def __init__(self, db: Database):
        self.db = db

    def add(self, tenant: str, run_id: str, username: str, rating: str, comment: str) -> None:
        clean, _ = redact(comment)
        with self.db.tenant(tenant) as conn:
            conn.execute("INSERT INTO feedback (tenant, run_id, username, rating, comment) VALUES (%s,%s,%s,%s,%s)",
                         (tenant, run_id, username, rating, clean))


class Jobs:
    """A job queue in PostgreSQL. Workers claim with FOR UPDATE SKIP LOCKED, so two workers
    never take the same job and neither blocks on the other."""

    def __init__(self, db: Database, worker: str | None = None):
        self.db, self.worker = db, worker or socket.gethostname()

    def enqueue(self, tenant: str, kind: str, payload: dict | None = None) -> int:
        with self.db.tenant(tenant) as conn:
            return conn.execute("INSERT INTO jobs (tenant, kind, payload) VALUES (%s,%s,%s) RETURNING id",
                                (tenant, kind, Jsonb(payload or {}))).fetchone()["id"]

    def claim(self, tenant: str) -> dict | None:
        with self.db.tenant(tenant) as conn:
            return conn.execute(
                """UPDATE jobs SET status = 'running', attempts = attempts + 1, locked_by = %s, locked_at = now()
                   WHERE id = (SELECT id FROM jobs WHERE status = 'queued' AND run_after <= now()
                               ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
                   RETURNING *""", (self.worker,)).fetchone()

    def finish(self, tenant: str, job_id: int, result: dict, ok: bool = True, retry_in_seconds: int = 30,
               max_attempts: int = 3) -> None:
        with self.db.tenant(tenant) as conn:
            row = conn.execute("SELECT attempts FROM jobs WHERE id = %s", (job_id,)).fetchone()
            status = "done" if ok else ("failed" if row["attempts"] >= max_attempts else "queued")
            conn.execute(
                "UPDATE jobs SET status = %s, result = %s, locked_by = NULL, run_after = now() + make_interval(secs => %s) "
                "WHERE id = %s", (status, Jsonb(result), 0 if ok else retry_in_seconds, job_id))

    def get(self, tenant: str, job_id: int) -> dict | None:
        with self.db.tenant(tenant) as conn:
            return conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
