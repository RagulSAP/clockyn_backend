"""Meta Conversions API against a REAL PostgreSQL: the two new tables, the migration, ON CONFLICT exactly-once, the atomic claim, the
cascade on the user, the retry tick and the account-deletion cleanup. The Graph API is an httpx.MockTransport (no network).

These tests SKIP cleanly unless a test database is configured EXPLICITLY with TEST_PG_HOST, TEST_PG_USER and TEST_PG_DBNAME (and optionally
TEST_PG_PORT / TEST_PG_PASSWORD) in the environment or the backend `.env`; they never fall back to the DB_* application settings.
Everything happens in a temporary schema `clockyn_dev_test_<hex>` (clockyn_ddl_latest.sql with the qualifier rewritten); only that schema is
dropped afterwards (pg_scratch refuses any other name).
Run: TEST_PG_HOST=127.0.0.1 TEST_PG_USER=... TEST_PG_DBNAME=... python -m pytest tests/test_meta_capi_pg.py -q
"""
import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except Exception:                                               # pragma: no cover
    pytest.skip("psycopg2 is not installed", allow_module_level=True)

_CFG = {k: os.environ.get(f"TEST_PG_{k.upper()}") for k in ("host", "user", "dbname", "password", "port")}
if not (_CFG["host"] and _CFG["user"] and _CFG["dbname"]):
    pytest.skip("no test database configured (TEST_PG_HOST, TEST_PG_USER, TEST_PG_DBNAME)", allow_module_level=True)

import pg_scratch  # noqa: E402

PIXEL, TOKEN = "123456789012345", "EAAB-secret-token"


def _connect():
    return psycopg2.connect(host=_CFG["host"], port=int(_CFG["port"] or 5432), user=_CFG["user"], password=_CFG["password"] or None,
                            dbname=_CFG["dbname"], connect_timeout=15, options="-c timezone=UTC")


@pytest.fixture(scope="module")
def schema():
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)
    try:
        admin.cursor().execute(pg_scratch.rewrite_ddl((ROOT / "clockyn_ddl_latest.sql").read_text(encoding="utf-8"), name))
        yield name
    finally:
        from core_functions import db_function
        if db_function._connection_pool is not None:
            db_function._connection_pool.closeall()
            db_function._connection_pool = None
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


@pytest.fixture(scope="module")
def meta(schema):
    os.environ.update(DB_HOST=_CFG["host"], DB_PORT=str(_CFG["port"] or 5432), DB_USER=_CFG["user"],
                      DB_PASSWORD=_CFG["password"] or "", DB_NAME=_CFG["dbname"], DB_SCHEMA=schema)
    from core_functions import db_function
    db_function._connection_pool = None
    from services import meta_capi
    return meta_capi


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    for name in ("META_CAPI_TEST_EVENT_CODE", "META_CAPI_SEND_PII", "META_GRAPH_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("META_PIXEL_ID", PIXEL)
    monkeypatch.setenv("META_ACCESS_TOKEN", TOKEN)


def sql(schema, statement, params=None, fetch=False):
    conn = _connect()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f'SET search_path TO "{schema}"')
        cur.execute(statement, params)
        out = cur.fetchall() if fetch else None
        conn.commit()
        return out
    finally:
        conn.close()


class Graph:
    def __init__(self, *responses):
        self.responses = list(responses) or [(200, {"events_received": 1, "messages": [], "fbtrace_id": "TRACE1"})]
        self.requests = []
        self.lock = threading.Lock()

    def __call__(self, request):
        with self.lock:
            self.requests.append(json.loads(request.content))
            status, body = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return httpx.Response(status, json=body)

    @property
    def transport(self):
        return httpx.MockTransport(self)


OK = (200, {"events_received": 1, "messages": [], "fbtrace_id": "TRACE1"})
SERVER_ERROR = (500, {"error": {"message": "unknown", "code": 2, "fbtrace_id": "T500"}})
_seq = [0]


def make_order(schema, with_identity=True, invoice_base="6480.00", total="7646.00"):
    """A paid, activated order of a new owner. Returns (user_id, razorpay_order_id, gen_orders.id)."""
    _seq[0] += 1
    n = _seq[0]
    uid, rid = "own%d" % n, "order_%d" % n
    sql(schema, "INSERT INTO users (user_id, org_id, name, emp_id, role_id, mobile_number, email, status) "
                "VALUES (%s, %s, 'Owner', %s, 1, %s, %s, 1)", (uid, "org%d" % n, "E%d" % n, "9198765%05d" % n, "owner%d@example.com" % n))
    plan = sql(schema, "SELECT plan_id FROM gen_plans LIMIT 1", fetch=True)[0]["plan_id"]
    oid = sql(schema, "INSERT INTO gen_orders (user_id, org_id, plan_id, razorpay_order_id, amount, status, purchase_mode, base_amount, activated_at) "
                      "VALUES (%s, %s, %s, %s, %s, 'PAID', 'new', %s, now()) RETURNING id",
              (uid, "org%d" % n, plan, rid, total, invoice_base), fetch=True)[0]["id"]
    sql(schema, "INSERT INTO gen_invoices (invoice_id, invoice_number, user_id, org_id, razorpay_payment_id, razorpay_order_id, plan_name, "
                "base_amount, cgst, sgst, total_amount, payment_date, valid_till) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'Prime', %s, 583, 583, %s, now() - interval '1 hour', current_date + 365)",
        ("inv%d" % n, "INV-%d" % n, uid, "org%d" % n, "pay_%d" % n, rid, invoice_base, total))
    if with_identity:
        sql(schema, "INSERT INTO meta_identity (user_id, anon_id, platform, tracking_enabled) VALUES (%s, %s, 'android', true)", (uid, "anon-" + uid))
    return uid, rid, oid


def log_row(schema, key):
    rows = sql(schema, "SELECT * FROM meta_event_log WHERE event_key = %s", (key,), fetch=True)
    return rows[0] if rows else None


# ═════════════════════════════════════════════════════════════════════════
def test_the_two_tables_and_their_constraints_exist(schema):
    cols = sql(schema, "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = %s AND table_name IN "
                       "('meta_identity', 'meta_event_log')", (schema,), fetch=True)
    assert len(cols) == 11 + 15
    with pytest.raises(psycopg2.errors.CheckViolation):
        sql(schema, "INSERT INTO meta_event_log (event_key, event_name, status) VALUES ('x', 'Purchase', 'bogus')")
    with pytest.raises(psycopg2.errors.UniqueViolation):
        sql(schema, "INSERT INTO meta_event_log (event_key, event_name) VALUES ('dup', 'Purchase'), ('dup', 'Purchase')")
    with pytest.raises(psycopg2.errors.ForeignKeyViolation):
        sql(schema, "INSERT INTO meta_identity (user_id, anon_id, platform) VALUES ('no-such-user', 'a', 'ios')")
    row = log_row(schema, "none") or sql(schema, "INSERT INTO meta_event_log (event_key, event_name) VALUES ('defaults', 'Purchase') RETURNING *", fetch=True)[0]
    assert (row["status"], row["attempts"], row["currency"], row["value"]) == ("pending", 0, "INR", None)


def test_the_migration_runs_twice_on_the_baseline_and_alone_on_a_minimal_schema(schema):
    migration = (ROOT / "migrations" / "046_meta_capi.sql").read_text(encoding="utf-8")
    sql(schema, migration)
    sql(schema, migration)                                                      # idempotent
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)
    try:
        admin.cursor().execute(f'CREATE TABLE "{name}".users (user_id varchar(36) NOT NULL)')
        admin.cursor().execute(f'CREATE UNIQUE INDEX ON "{name}".users (user_id)')
        admin.cursor().execute(f'SET search_path TO "{name}"')
        admin.cursor().execute(migration)
        cur = admin.cursor()
        cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = %s AND table_name LIKE 'meta_%%'", (name,))
        assert cur.fetchone()[0] == 2
    finally:
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


def test_the_purchase_is_logged_once_and_sent_with_the_ex_gst_value(schema, meta):
    uid, rid, oid = make_order(schema)
    key = "purchase:%d" % oid
    assert meta.record_purchase(rid) == key and meta.record_purchase(rid) == key
    assert len(sql(schema, "SELECT 1 FROM meta_event_log WHERE event_key = %s", (key,), fetch=True)) == 1
    graph = Graph(OK)
    assert meta.process_event(key, transport=graph.transport) == "sent"
    assert meta.process_event(key, transport=graph.transport) is None
    row = log_row(schema, key)
    assert row["status"] == "sent" and row["attempts"] == 1 and row["fbtrace_id"] == "TRACE1" and row["sent_at"] is not None
    assert row["order_id"] == oid and row["user_id"] == uid and float(row["value"]) == 6480.0 and row["currency"].strip() == "INR"
    assert len(graph.requests) == 1
    event = graph.requests[0]["data"][0]
    assert event["event_id"] == key and event["custom_data"]["value"] == 6480.0 and event["custom_data"]["currency"] == "INR"
    assert event["custom_data"]["purchase_mode"] == "new" and event["custom_data"]["order_id"] == rid and event["custom_data"]["plan"]
    assert event["user_data"]["anon_id"] == "anon-" + uid and event["app_data"]["extinfo"][0] == "a2"


def test_concurrent_senders_send_a_row_once(schema, meta):
    uid, rid, oid = make_order(schema)
    key = "purchase:%d" % oid
    meta.record_purchase(rid)
    graph = Graph(OK)
    results = []
    threads = [threading.Thread(target=lambda: results.append(meta.process_event(key, transport=graph.transport))) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("sent") == 1 and len(graph.requests) == 1


def test_missing_identity_and_unconfigured_rows_are_skipped(schema, meta, monkeypatch):
    uid, rid, oid = make_order(schema, with_identity=False)
    meta.record_purchase(rid)
    row = log_row(schema, "purchase:%d" % oid)
    assert (row["status"], row["last_error"]) == ("skipped", "no_meta_identity")
    uid, rid, oid = make_order(schema)
    monkeypatch.delenv("META_ACCESS_TOKEN")
    meta.record_purchase(rid)
    row = log_row(schema, "purchase:%d" % oid)
    assert (row["status"], row["last_error"]) == ("skipped", "meta_not_configured")


def test_retry_backoff_and_the_tick_on_a_real_database(schema, meta):
    uid, rid, oid = make_order(schema)
    key = "purchase:%d" % oid
    meta.record_purchase(rid)
    graph = Graph(SERVER_ERROR, OK)
    assert meta.process_event(key, transport=graph.transport) == "failed"
    row = log_row(schema, key)
    assert row["status"] == "failed" and row["attempts"] == 1 and row["fbtrace_id"] == "T500"
    delta = (row["next_attempt_at"] - datetime.now(timezone.utc)).total_seconds()
    assert 40 < delta <= 60
    assert meta.process_event(key, transport=graph.transport) is None            # not due
    sql(schema, "UPDATE meta_event_log SET next_attempt_at = now() - interval '1 second' WHERE event_key = %s", (key,))
    out = meta.tick(transport=graph.transport)
    assert out["sent"] >= 1 and log_row(schema, key)["status"] == "sent"


def test_the_tick_records_an_activated_order_whose_hook_never_ran(schema, meta):
    uid, rid, oid = make_order(schema)
    sql(schema, "UPDATE gen_orders SET activated_at = now() - interval '10 minutes' WHERE id = %s", (oid,))
    assert log_row(schema, "purchase:%d" % oid) is None
    graph = Graph(OK)
    out = meta.tick(transport=graph.transport)
    assert out["recorded"] >= 1 and log_row(schema, "purchase:%d" % oid)["status"] == "sent"


def test_deleting_the_user_removes_the_identity(schema):
    uid, rid, oid = make_order(schema)
    assert sql(schema, "SELECT 1 FROM meta_identity WHERE user_id = %s", (uid,), fetch=True)
    sql(schema, "DELETE FROM gen_invoices WHERE user_id = %s", (uid,))
    sql(schema, "DELETE FROM gen_orders WHERE user_id = %s", (uid,))
    sql(schema, "DELETE FROM users WHERE user_id = %s", (uid,))
    assert sql(schema, "SELECT 1 FROM meta_identity WHERE user_id = %s", (uid,), fetch=True) == []


def test_account_deletion_cleanup_on_a_real_database(schema, meta):
    from core_functions import data_lifecycle as dl
    uid, rid, oid = make_order(schema)
    meta.record_purchase(rid)                                                   # pending, user_id = uid
    conn = _connect()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f'SET search_path TO "{schema}"')
        dl.anonymise_user_row(cur, uid, datetime.now(timezone.utc))
        conn.commit()
    finally:
        conn.close()
    assert sql(schema, "SELECT 1 FROM meta_identity WHERE user_id = %s", (uid,), fetch=True) == []
    row = log_row(schema, "purchase:%d" % oid)
    assert row["user_id"] is None and row["org_id"] is None and (row["status"], row["last_error"]) == ("skipped", "account_deleted")
    assert float(row["value"]) == 6480.0 and row["order_id"] == oid                # the amount and order stay
    graph = Graph(OK)
    assert meta.process_event("purchase:%d" % oid, transport=graph.transport) is None and graph.requests == []
