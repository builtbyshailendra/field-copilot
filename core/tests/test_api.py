"""API tests against a real PostgreSQL (local 5433, or the CI service). Skipped if none is reachable."""
import json
import os

import psycopg
import pytest

ADMIN_SERVER = os.environ.get("FIELD_TEST_ADMIN_SERVER_DSN", "postgresql://postgres@127.0.0.1:5433/postgres")
DB_NAME = "fieldcopilot_test"


def _server_up() -> bool:
    try:
        with psycopg.connect(ADMIN_SERVER, connect_timeout=2):
            return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _server_up(), reason="needs PostgreSQL")


@pytest.fixture(scope="module")
def dsns():
    with psycopg.connect(ADMIN_SERVER, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DB_NAME}")
    admin = ADMIN_SERVER.rsplit("/", 1)[0] + f"/{DB_NAME}"
    host = admin.split("@", 1)[1]
    return admin, f"postgresql://copilot_app:copilot-app-dev@{host}"


@pytest.fixture()
def client(dsns):
    from fastapi.testclient import TestClient

    from fieldcopilot.api.app import Settings, create_app

    admin, app_dsn = dsns
    app = create_app(Settings(admin_dsn=admin, app_dsn=app_dsn, demo_password="pw", jwt_secret="t" * 40, rate_per_minute=1000))
    return TestClient(app)


def login(client, user):
    r = client.post("/v1/auth/login", json={"username": user, "password": "pw"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_login_rejects_bad_passwords_and_requires_auth(client):
    assert client.post("/v1/auth/login", json={"username": "ravi", "password": "nope"}).status_code == 401
    assert client.get("/v1/me").status_code == 401
    me = client.get("/v1/me", headers=login(client, "ravi")).json()
    assert me["tenant"] == "corvane-freight" and "oncall-lead" in me["roles"]


def test_cookie_auth_needs_the_csrf_header_on_writes(client):
    login(client, "asha")  # sets the httpOnly cookie on the test client
    assert client.get("/v1/me").status_code == 200
    assert client.post("/v1/jobs/reindex").status_code == 403
    assert client.post("/v1/jobs/reindex", headers={"X-Requested-With": "field-copilot"}).status_code == 200


def test_investigation_streams_steps_then_answer_and_persists_the_run(client):
    headers = login(client, "asha")
    r = client.post("/v1/ask", json={"message": "shipment-api pods restarting in freight (service: shipment-api)"}, headers=headers)
    evs = events(r.text)
    kinds = [k for k, _ in evs]
    assert kinds[0] == "route" and "step" in kinds and kinds[-2:] == ["answer", "done"]
    answer = dict(evs)["answer"]
    assert answer["specialist"] == "investigate" and answer["approvals"]
    run = client.get(f"/v1/runs/{answer['run_id']}", headers=headers).json()
    assert run["route"] == "investigate_incident" and run["trace"] and run["result"]["hypotheses"][0]["cause"] == "bad_release"
    assert run["flags"] == answer["flags"]  # guardrail flags are kept with the run for audit


def test_approval_needs_the_right_role_and_runs_once(client):
    asha, ravi = login(client, "asha"), login(client, "ravi")
    client.post("/v1/ask", json={"message": "shipment-api pods restarting (service: shipment-api)"}, headers=asha)
    pending = [a for a in client.get("/v1/approvals", headers=ravi).json() if a["status"] == "pending"][-1]
    assert client.post(f"/v1/approvals/{pending['id']}/approve", json={"hash": pending["hash"]}, headers=asha).status_code == 403
    assert client.post(f"/v1/approvals/{pending['id']}/approve", json={"hash": "0" * 16}, headers=ravi).status_code == 409
    done = client.post(f"/v1/approvals/{pending['id']}/approve", json={"hash": pending["hash"], "reason": "drill"}, headers=ravi)
    assert done.status_code == 200 and done.json()["status"] == "executed" and done.json()["decided_by"] == "ravi"
    assert client.post(f"/v1/approvals/{pending['id']}/approve", json={"hash": pending["hash"]}, headers=ravi).status_code == 409


LEAD_ROLE = {"corvane-freight": "oncall-lead"}


def approval_replicas(dsn, count, ran, **service_args):
    """`count` copies of the approval service, each with its own connections, like API replicas.
    Every copy reads the approval before any copy may go on, so they all see it as pending."""
    import threading

    from pydantic import BaseModel

    from fieldcopilot.agent import ApprovalService, Tool, ToolRegistry, ToolResult
    from fieldcopilot.api.db import Database
    from fieldcopilot.api.stores import PgApprovalStore

    class Rollback(BaseModel):
        service: str
        to_revision: int

    everyone_has_read = threading.Barrier(count)

    class ReadTogether(PgApprovalStore):
        first = True

        def load(self, approval_id):
            approval = super().load(approval_id)
            if self.first:
                self.first = False
                everyone_has_read.wait(timeout=10)
            return approval

    tools = ToolRegistry([Tool("do_rollback", "Run a rollback", Rollback,
                               lambda ctx, a: ran.append(ctx.user) or ToolResult("rolled back"), side_effect="acts")])
    return [ApprovalService(tools, LEAD_ROLE, store=ReadTogether(Database(dsn), "corvane-freight"), **service_args)
            for _ in range(count)]


def all_at_once(calls):
    """Run the calls in parallel. Returns what each one returned or the ApprovalError it raised."""
    from concurrent.futures import ThreadPoolExecutor

    from fieldcopilot.agent import ApprovalError

    def attempt(call):
        try:
            return call()
        except ApprovalError as error:
            return error

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(attempt, calls))


def lead(name):
    from fieldcopilot.agent import User

    return User(name, "corvane-freight", frozenset({"oncall-lead"}))


def test_people_approving_at_the_same_moment_run_the_action_once(client, dsns):
    ran = []
    replicas = approval_replicas(dsns[1], 6, ran)
    a = replicas[0].request("corvane-freight", "run-race", "do_rollback", {"service": "x", "to_revision": 1}, "roll back x")
    results = all_at_once([lambda r=r, i=i: r.approve(a.id, lead(f"lead-{i}"), a.hash) for i, r in enumerate(replicas)])
    winners = [r for r in results if isinstance(r, tuple)]
    assert len(ran) == 1 and len(winners) == 1
    stored = replicas[0].get(a.id, "corvane-freight")
    assert stored.status == "executed" and stored.decided_by == ran[0]  # the record names the person whose click ran it


def test_approve_and_reject_at_the_same_moment_have_one_winner(client, dsns):
    for _ in range(10):  # either side may win; the record has to match what happened
        ran = []
        one, two = approval_replicas(dsns[1], 2, ran)
        a = one.request("corvane-freight", "run-race", "do_rollback", {"service": "x", "to_revision": 1}, "roll back x")
        results = all_at_once([lambda: one.approve(a.id, lead("yes"), a.hash), lambda: two.reject(a.id, lead("no"), a.hash, "not now")])
        assert sum(isinstance(r, Exception) for r in results) == 1
        assert one.get(a.id, "corvane-freight").status == ("executed" if ran else "rejected")


def test_a_slow_expiry_check_cannot_overwrite_a_finished_approval(client, dsns):
    from datetime import datetime, timedelta, timezone

    ran = []
    (on_time,) = approval_replicas(dsns[1], 1, ran)
    (late,) = approval_replicas(dsns[1], 1, ran, now=lambda: datetime.now(timezone.utc) + timedelta(minutes=16))
    a = on_time.request("corvane-freight", "run-race", "do_rollback", {"service": "x", "to_revision": 1}, "roll back x")
    read = late.store.load

    def read_just_before_the_approval(approval_id):
        approval = read(approval_id)
        if not ran:
            on_time.approve(a.id, lead("ravi"), a.hash)
        return approval

    late.store.load = read_just_before_the_approval
    seen = late.get(a.id, "corvane-freight")
    assert ran == ["ravi"] and seen.status == "executed"
    assert on_time.get(a.id, "corvane-freight").status == "executed"


def test_a_request_edited_between_the_check_and_the_decision_never_runs(client, dsns):
    ran = []
    (service,) = approval_replicas(dsns[1], 1, ran)
    a = service.request("corvane-freight", "run-race", "do_rollback", {"service": "x", "to_revision": 2}, "roll back x")
    decide = service.store.decide

    def edited_first(*args, **kwargs):
        with psycopg.connect(dsns[0]) as conn:
            conn.execute("UPDATE approvals SET args = %s WHERE id = %s", (json.dumps({"service": "x", "to_revision": 1}), a.id))
        return decide(*args, **kwargs)

    service.store.decide = edited_first
    (result,) = all_at_once([lambda: service.approve(a.id, lead("ravi"), a.hash)])
    assert isinstance(result, Exception) and ran == []
    assert service.get(a.id, "corvane-freight").status == "pending"  # nobody approved what the row says now


def test_tenants_cannot_see_each_others_runs_or_approvals(client):
    nurse = login(client, "j.patel")
    asha = login(client, "asha")
    run_id = dict(events(client.post("/v1/ask", json={"message": "what counts as a SEV1?"}, headers=asha).text))["done"]["run_id"]
    assert client.get(f"/v1/runs/{run_id}", headers=nurse).status_code == 404
    assert all(a["tool"] != "do_rollback" for a in client.get("/v1/approvals", headers=nurse).json())


def test_row_level_security_holds_even_without_a_where_clause(dsns):
    from fieldcopilot.api.db import Database

    db = Database(dsns[1])
    with db.tenant("corvane-freight") as conn:
        conn.execute("INSERT INTO feedback (tenant, run_id, username, rating) VALUES ('corvane-freight', 'r1', 'x', 'up')")
    with db.tenant("tallowmere-health") as conn:
        assert conn.execute("SELECT count(*) AS n FROM feedback").fetchone()["n"] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO feedback (tenant, run_id, username, rating) VALUES ('corvane-freight', 'r2', 'x', 'up')")


def test_audit_log_is_append_only_and_redacted(dsns, client):
    from fieldcopilot.api.db import Database
    from fieldcopilot.api.stores import Audit

    db = Database(dsns[1])
    Audit(db, "tallowmere-health")("test.event", {"member": "TM-55012", "note": "password: hunter2"})
    with db.tenant("tallowmere-health") as conn:
        row = conn.execute("SELECT data FROM audit_log WHERE event = 'test.event'").fetchone()
        assert "TM-55012" not in json.dumps(row["data"]) and "hunter2" not in json.dumps(row["data"])
    with db.tenant("tallowmere-health") as conn:
        with pytest.raises(psycopg.Error):
            conn.execute("DELETE FROM audit_log")


def test_idempotency_key_replays_instead_of_rerunning(client):
    headers = {**login(client, "asha"), "Idempotency-Key": "ask-123"}
    first = dict(events(client.post("/v1/ask", json={"message": "what counts as a SEV1?"}, headers=headers).text))
    second = dict(events(client.post("/v1/ask", json={"message": "what counts as a SEV1?"}, headers=headers).text))
    assert second["done"]["replayed"] is True and second["done"]["run_id"] == first["done"]["run_id"]


def test_feedback_and_jobs(client, dsns):
    from fieldcopilot.api.db import Database
    from fieldcopilot.api.worker import run_once

    headers = {**login(client, "j.patel")}
    run_id = dict(events(client.post("/v1/ask", json={"message": "how many PT visits need no authorization?"}, headers=headers).text))["done"]["run_id"]
    assert client.post("/v1/feedback", json={"run_id": run_id, "rating": "down", "comment": "wrong"}, headers=headers).status_code == 200
    assert client.post("/v1/feedback", json={"run_id": "run-nope", "rating": "up"}, headers=headers).status_code == 404
    job_id = client.post("/v1/jobs/reindex", headers=headers).json()["job_id"]
    assert run_once(Database(dsns[1])) >= 1
    job = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert job["status"] == "done" and job["result"]["chunks"] > 20


def test_metrics_endpoint_exposes_request_and_model_metrics(client):
    headers = login(client, "asha")
    client.post("/v1/ask", json={"message": "what counts as a SEV1?"}, headers=headers)
    text = client.get("/metrics").text
    assert 'fieldcopilot_http_requests_total{code="200",method="POST"}' in text
    assert "fieldcopilot_pending_approvals" in text and "fieldcopilot_canary_quality_score" in text


def test_rate_limit(dsns):
    from fastapi.testclient import TestClient

    from fieldcopilot.api.app import Settings, create_app

    app = create_app(Settings(admin_dsn=dsns[0], app_dsn=dsns[1], demo_password="pw", jwt_secret="t" * 40,
                              rate_per_minute=1, migrate_on_start=False))
    c = TestClient(app)
    headers = login(c, "asha")
    assert c.post("/v1/ask", json={"message": "what counts as a SEV1?"}, headers=headers).status_code == 200
    assert c.post("/v1/ask", json={"message": "what counts as a SEV1?"}, headers=headers).status_code == 429


def test_replicas_starting_together_migrate_without_errors():
    """Several copies start at once on a fresh database (the first kind deploy restarted pods
    2-3 times on this race). With the advisory lock in migrate() they take turns."""
    import threading

    from fieldcopilot.api.db import migrate

    name = "fieldcopilot_race"
    base = ADMIN_SERVER.rsplit("/", 1)[0]
    errors: list[str] = []
    try:
        for _ in range(4):
            with psycopg.connect(ADMIN_SERVER, autocommit=True) as conn:
                conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
                conn.execute(f"CREATE DATABASE {name}")
            start = threading.Barrier(6)

            def replica():
                start.wait()
                try:
                    migrate(f"{base}/{name}")
                except psycopg.Error as error:
                    errors.append(f"{type(error).__name__}: {error}".splitlines()[0])

            threads = [threading.Thread(target=replica) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        with psycopg.connect(ADMIN_SERVER, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    assert errors == []
