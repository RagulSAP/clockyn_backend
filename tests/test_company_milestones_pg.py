"""Once-per-company milestones against a REAL PostgreSQL: migration 048 (twice), the table's constraints, the ON CONFLICT claim that is
once-only across two connections (and under concurrency), the real active-staff count, the best-effort helpers with real connections, the
the deletion with the account.

The company id here is what the app really sends and the database really holds in users.parent_id: org_info.org_id, which is NOT the owner's
users.user_id (see make_company). An earlier version of these tests used the owner's user id as the company id and so missed that a foreign key
to users(user_id) refused every real write.

These tests SKIP cleanly unless a test database is configured EXPLICITLY with TEST_PG_HOST, TEST_PG_USER and TEST_PG_DBNAME (and optionally
TEST_PG_PORT / TEST_PG_PASSWORD) in the environment; they never fall back to the DB_* application settings. Everything happens in a temporary
schema `clockyn_dev_test_<hex>` (clockyn_ddl_latest.sql with the qualifier rewritten); only that schema is dropped afterwards.
Run: TEST_PG_HOST=127.0.0.1 TEST_PG_USER=... TEST_PG_DBNAME=... python -m pytest tests/test_company_milestones_pg.py -q
"""
import os
import sys
import threading
from pathlib import Path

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
from core_functions import company_milestones as cm  # noqa: E402


def _connect(schema=None):
    conn = psycopg2.connect(host=_CFG["host"], port=int(_CFG["port"] or 5432), user=_CFG["user"], password=_CFG["password"] or None,
                            dbname=_CFG["dbname"], connect_timeout=15, options="-c timezone=UTC")
    if schema:
        cur = conn.cursor()
        cur.execute(f'SET search_path TO "{schema}"')
        conn.commit()
    return conn


@pytest.fixture(scope="module")
def schema():
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)
    try:
        admin.cursor().execute(pg_scratch.rewrite_ddl((ROOT / "clockyn_ddl_latest.sql").read_text(encoding="utf-8"), name))
        yield name
    finally:
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


def sql(schema, statement, params=None, fetch=False):
    conn = _connect(schema)
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(statement, params)
        out = cur.fetchall() if fetch else None
        conn.commit()
        return out
    finally:
        conn.close()


_seq = [0]


def make_user(schema, role_id, parent_id=None, manager_id=None, status=1):
    _seq[0] += 1
    n = _seq[0]
    uid = "ms%d" % n
    sql(schema, "INSERT INTO users (user_id, org_id, name, emp_id, role_id, mobile_number, email, status, parent_id, manager_id) "
                "VALUES (%s, %s, 'N', %s, %s, %s, %s, %s, %s, %s)",
        (uid, None if parent_id else uid, "E%d" % n, role_id, "9197654%05d" % n, "u%d@example.com" % n, status, parent_id, manager_id))
    return uid


def make_company(schema):
    """A company as registration creates it: an org id (org_info.org_id) that is NOT any user's user_id, an org_info row, and an owner whose
    users.org_id is that org id. Returns the org id: what add_staff and the face punch receive, and what staff rows hold in parent_id."""
    _seq[0] += 1
    org = "org-%d-%s" % (_seq[0], os.urandom(3).hex())
    owner = make_user(schema, 1)
    sql(schema, "UPDATE users SET org_id = %s WHERE user_id = %s", (org, owner))
    sql(schema, "INSERT INTO org_info (org_id, org_name, org_address, org_latitude, org_longitude, parent_id) VALUES (%s, 'Acme', 'x', 0, 0, %s)", (org, owner))
    return org


def milestones(schema, org):
    return [r["milestone"] for r in sql(schema, "SELECT milestone FROM company_milestone WHERE org_id = %s ORDER BY milestone", (org,), fetch=True)]


# -----------------------------------------------------------------------------------------------------------------------
def test_the_migration_runs_twice_on_the_baseline_and_alone_on_a_minimal_schema(schema):
    migration = (ROOT / "migrations" / "048_company_milestone.sql").read_text(encoding="utf-8")
    sql(schema, migration)
    sql(schema, migration)                                                      # idempotent, on a schema that already has the table
    sql(schema, "DROP TABLE company_milestone")
    sql(schema, migration)
    sql(schema, migration)                                                      # created by the migration alone, then again
    cols = {r["column_name"]: r for r in sql(schema, "SELECT column_name, is_nullable, data_type FROM information_schema.columns "
                                                     "WHERE table_schema = %s AND table_name = 'company_milestone'", (schema,), fetch=True)}
    assert set(cols) == {"org_id", "milestone", "reached_at"} and all(c["is_nullable"] == "NO" for c in cols.values())
    assert cols["reached_at"]["data_type"] == "timestamp with time zone"
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)
    try:
        admin.cursor().execute(f'SET search_path TO "{name}"')          # an empty schema: the migration needs nothing else
        admin.cursor().execute(migration)
        cur = admin.cursor()
        cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = %s AND table_name = 'company_milestone'", (name,))
        assert cur.fetchone()[0] == 1
    finally:
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


def test_the_milestone_name_is_checked_and_there_is_no_foreign_key_to_users(schema):
    org = make_company(schema)
    with pytest.raises(psycopg2.errors.CheckViolation):
        sql(schema, "INSERT INTO company_milestone (org_id, milestone) VALUES (%s, 'anything_else')", (org,))
    sql(schema, "INSERT INTO company_milestone (org_id, milestone) VALUES (%s, 'first_punch_in')", (org,))   # a company id that is no user id: accepted
    fks = sql(schema, "SELECT conname FROM pg_constraint WHERE contype = 'f' AND conrelid = 'company_milestone'::regclass", fetch=True)
    assert fks == []


def test_migration_049_removes_the_wrong_foreign_key_that_048_first_had_and_keeps_the_rows(schema):
    repair = (ROOT / "migrations" / "049_company_milestone_drop_org_fk.sql").read_text(encoding="utf-8")
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)
    try:
        cur = admin.cursor()
        cur.execute(f'SET search_path TO "{name}"')
        cur.execute("CREATE TABLE users (user_id varchar(36) NOT NULL)")
        cur.execute("CREATE UNIQUE INDEX ON users (user_id)")
        cur.execute("CREATE TABLE company_milestone (org_id varchar(36) NOT NULL, milestone varchar(40) NOT NULL, "
                    "reached_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (org_id, milestone), "
                    "CONSTRAINT company_milestone_org_fkey FOREIGN KEY (org_id) REFERENCES users(user_id) ON DELETE CASCADE)")   # 048 as first published
        cur.execute("INSERT INTO users VALUES ('owner1')")
        cur.execute("INSERT INTO company_milestone (org_id, milestone) VALUES ('owner1', 'first_punch_in')")
        admin.commit()
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):                        # the bug: a real company id was refused
            cur.execute("INSERT INTO company_milestone (org_id, milestone) VALUES ('org-real', 'first_punch_in')")
        admin.rollback()
        cur = admin.cursor()
        cur.execute(f'SET search_path TO "{name}"')
        cur.execute(repair)
        cur.execute(repair)                                                              # idempotent
        cur.execute("INSERT INTO company_milestone (org_id, milestone) VALUES ('org-real', 'first_punch_in')")
        cur.execute("SELECT count(*) FROM company_milestone")
        assert cur.fetchone()[0] == 2                                                    # the existing row is untouched
        admin.commit()
    finally:
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


def test_the_claim_is_true_once_across_two_connections(schema):
    owner = make_company(schema)
    a, b = _connect(schema), _connect(schema)
    try:
        ca, cb = a.cursor(cursor_factory=RealDictCursor), b.cursor(cursor_factory=RealDictCursor)
        assert cm.claim(ca, owner, cm.FIRST_PUNCH_IN) is True
        a.commit()
        assert cm.claim(cb, owner, cm.FIRST_PUNCH_IN) is False                  # a second connection (a reinstall / another instance)
        b.commit()
        assert cm.claim(cb, owner, cm.COMPANY_ACTIVATED) is True                # the other milestone of the same company is independent
        b.commit()
        assert cm.claim(ca, owner, cm.COMPANY_ACTIVATED) is False
        a.commit()
    finally:
        a.close()
        b.close()
    assert milestones(schema, owner) == ["company_activated", "first_punch_in"]


def test_concurrent_claims_have_exactly_one_winner(schema):
    owner = make_company(schema)
    results, barrier = [], threading.Barrier(8)

    def worker():
        conn = _connect(schema)
        try:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            barrier.wait(timeout=20)
            won = cm.claim(cur, owner, cm.FIRST_PUNCH_IN)
            conn.commit()
            results.append(won)
        finally:
            conn.close()
    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    assert sorted(results) == [False] * 7 + [True]
    assert milestones(schema, owner) == ["first_punch_in"]


def test_the_active_staff_count_matches_the_plan_limit_definition(schema):
    owner = make_company(schema)
    mgr = make_user(schema, 2, parent_id=owner)
    make_user(schema, 3, parent_id=owner)
    make_user(schema, 3, parent_id=owner, manager_id=mgr)
    make_user(schema, 3, parent_id=mgr, manager_id=mgr)          # created under a manager by the old code path: still counted once
    make_user(schema, 3, parent_id=owner, status=0)              # inactive: not counted
    make_user(schema, 3, parent_id=owner, status=2)              # deleted: not counted
    other = make_company(schema)
    make_user(schema, 3, parent_id=other)                        # another company
    conn = _connect(schema)
    try:
        assert cm.count_active_staff(conn.cursor(cursor_factory=RealDictCursor), owner) == 4
    finally:
        conn.close()


def test_company_activated_and_first_punch_in_are_reported_once_with_real_connections(schema, monkeypatch):
    monkeypatch.setattr(cm, "ACTIVATION_STAFF_THRESHOLD", 3)
    owner = make_company(schema)
    conn = _connect(schema)
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        seen = []
        for _ in range(4):
            make_user(schema, 3, parent_id=owner)
            seen.append(cm.record_staff_added(conn, cur, owner))
        assert seen == [(1, False), (2, False), (3, True), (4, False)]
        assert cm.record_punch_in(conn, cur, owner) is True and cm.record_punch_in(conn, cur, owner) is False
    finally:
        conn.close()
    sql(schema, "UPDATE users SET status = 2 WHERE parent_id = %s", (owner,))      # every staff member deleted ...
    make_user(schema, 3, parent_id=owner)
    conn = _connect(schema)
    try:
        assert cm.record_staff_added(conn, conn.cursor(cursor_factory=RealDictCursor), owner) == (1, False)
        for _ in range(3):
            make_user(schema, 3, parent_id=owner)
        assert cm.record_staff_added(conn, conn.cursor(cursor_factory=RealDictCursor), owner) == (4, False)   # ... and re-added: not again
    finally:
        conn.close()
    assert milestones(schema, owner) == ["company_activated", "first_punch_in"]


def test_a_database_error_in_the_helpers_is_swallowed_and_the_connection_stays_usable():
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)                                  # a schema with no tables at all: every statement fails
    try:
        conn = _connect(name)
        try:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            assert cm.record_punch_in(conn, cur, "org-x") is False                  # logged, rolled back, False
            assert cm.record_staff_added(conn, cur, "org-x") == (None, False)
            cur.execute("SELECT 1 AS one")                                          # not left in an aborted transaction
            assert cur.fetchone()["one"] == 1
        finally:
            conn.close()
    finally:
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


def test_the_milestones_go_with_the_account_deletion_and_only_that_companys(schema):
    from core_functions import data_lifecycle as dl
    org, other = make_company(schema), make_company(schema)
    owner = sql(schema, "SELECT parent_id FROM org_info WHERE org_id = %s", (org,), fetch=True)[0]["parent_id"]
    for o in (org, other):
        sql(schema, "INSERT INTO company_milestone (org_id, milestone) VALUES (%s, 'first_punch_in'), (%s, 'company_activated')", (o, o))
    conn = _connect(schema)
    try:
        dl.anonymise_account(conn.cursor(cursor_factory=RealDictCursor), owner)    # the real deletion, on the real tables
        conn.commit()
    finally:
        conn.close()
    assert milestones(schema, org) == []
    assert milestones(schema, other) == ["company_activated", "first_punch_in"]     # another company is untouched
