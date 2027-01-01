"""Worker processes really die (os._exit) around the provider call; a new process reconciles from PostgreSQL.

Uses a disposable database named fieldcopilot_receipts_test. Skipped without PostgreSQL.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import psycopg
import pytest

ADMIN_SERVER = os.environ.get("FIELD_TEST_ADMIN_SERVER_DSN", "postgresql://postgres@127.0.0.1:5433/postgres")
DB_NAME = "fieldcopilot_receipts_test"
SRC = str(Path(__file__).resolve().parents[1] / "src")


def _server_up() -> bool:
    try:
        with psycopg.connect(ADMIN_SERVER, connect_timeout=2):
            return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _server_up(), reason="needs PostgreSQL")

COMMON = textwrap.dedent("""
    import sys
    from datetime import datetime, timedelta, timezone
    from pydantic import BaseModel
    from fieldcopilot.agent.approvals import ApprovalService, User
    from fieldcopilot.agent.fake_provider import FakeProvider
    from fieldcopilot.agent.tools import Tool, ToolRegistry
    from fieldcopilot.api.db import Database
    from fieldcopilot.api.stores import PgApprovalStore

    class Refund(BaseModel):
        order: str
        amount: int

    app_dsn, journal, crash = sys.argv[1], sys.argv[2], sys.argv[3]
    now = lambda: datetime.now(timezone.utc)
    provider = FakeProvider(now, journal_path=journal)
    provider.hard_exit = True

    class Store(PgApprovalStore):
        def advance(self, approval_id, when_status, when_attempts, **changes):
            if crash == "after_return" and changes.get("status") in ("executed", "failed"):
                import os; os._exit(137)
            return super().advance(approval_id, when_status, when_attempts, **changes)

    tool = Tool("issue_refund", "Refund", Refund, provider.handler("refund"), side_effect="acts",
                receipt_lookup=provider.lookup, idempotency_window=timedelta(hours=24))
    service = ApprovalService(ToolRegistry([tool]), {"fleet": "lead"}, store=Store(Database(app_dsn), "fleet"))
    lead = User("ravi", "fleet", frozenset({"lead"}))
""")

WORKER = COMMON + textwrap.dedent("""
    provider.crash_at = crash if crash != "after_return" else None
    p = service.request("fleet", "run-1", "issue_refund", {"order": "A-17", "amount": 40}, "refund A-17")
    print(p.id, flush=True)
    service.approve(p.id, lead, p.hash)
    print("finished", flush=True)
""")

RECONCILER = COMMON + textwrap.dedent("""
    crash = "none"
    a = service.reconcile(sys.argv[4], "fleet")
    print(a.status, a.receipt, provider.effects(), provider.calls)
""")


@pytest.fixture(scope="module")
def app_dsn():
    with psycopg.connect(ADMIN_SERVER, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DB_NAME}")
    admin = ADMIN_SERVER.rsplit("/", 1)[0] + f"/{DB_NAME}"
    from fieldcopilot.api.db import migrate
    migrate(admin)
    yield f"postgresql://copilot_app:copilot-app-dev@{admin.split('@', 1)[1]}"
    with psycopg.connect(ADMIN_SERVER, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")


def py(code, *args):
    env = {**os.environ, "PYTHONPATH": SRC}
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, env=env, timeout=60)


@pytest.mark.parametrize("crash", ["before_call", "after_commit", "after_return"])
def test_killed_worker_is_reconciled_to_one_effect(app_dsn, tmp_path, crash):
    journal = str(tmp_path / "provider.json")
    worker = py(WORKER, app_dsn, journal, crash)
    assert worker.returncode == 137, worker.stderr
    approval_id = worker.stdout.split()[0]
    assert "finished" not in worker.stdout
    status, receipt, effects, calls = py(RECONCILER, app_dsn, journal, "none", approval_id).stdout.split()
    assert (status, effects) == ("executed", "1")
    assert receipt == "RCPT-0001"
    # One request ever reached the provider: the retry after before_call, the original otherwise.
    assert calls == "1"
    again = py(RECONCILER, app_dsn, journal, "none", approval_id).stdout.split()
    assert again[:3] == ["executed", "RCPT-0001", "1"]


def test_two_reconcilers_at_once_call_the_provider_at_most_once(app_dsn, tmp_path):
    journal = str(tmp_path / "provider.json")
    worker = py(WORKER, app_dsn, journal, "before_call")
    approval_id = worker.stdout.split()[0]
    results = []
    threads = [threading.Thread(target=lambda: results.append(py(RECONCILER, app_dsn, journal, "none", approval_id)))
               for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    final = py(RECONCILER, app_dsn, journal, "none", approval_id).stdout.split()
    assert final[0] == "executed" and final[2] == "1" and final[3] == "1"
