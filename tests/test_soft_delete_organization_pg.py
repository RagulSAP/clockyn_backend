"""Console > Organizations > Delete (soft / hard) and the Deleted tab, against a REAL PostgreSQL.

Soft delete only marks the organisation deleted (org_info.status = 2) and switches its people off (users.status = 0): nothing is removed, the
organisation leaves the main list and shows in the Deleted list, and Restore brings it back. Staff are set to 0, never 2, because users.status
= 2 means "removed by the owner" and the retention purge deletes those rows. Hard delete (`delete_organization`) still removes everything.

The companies here are shaped as registration really creates them: org_info.org_id is NOT the owner's users.user_id.

These tests SKIP cleanly unless a test database is configured EXPLICITLY with TEST_PG_HOST, TEST_PG_USER and TEST_PG_DBNAME (and optionally
TEST_PG_PORT / TEST_PG_PASSWORD); they never fall back to the DB_* application settings. Everything happens in a temporary schema
`clockyn_dev_test_<hex>` (clockyn_ddl_latest.sql with the qualifier rewritten); only that schema is dropped afterwards.
Run: TEST_PG_HOST=127.0.0.1 TEST_PG_USER=... TEST_PG_DBNAME=... python -m pytest tests/test_soft_delete_organization_pg.py -q
"""
import asyncio
import os
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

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
        from core_functions import db_function
        if db_function._connection_pool is not None:
            db_function._connection_pool.closeall()
            db_function._connection_pool = None
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


@pytest.fixture(scope="module")
def mods(schema):
    """The app's two modules, pointed at the scratch schema (the app reads DB_* and DB_SCHEMA from the environment)."""
    os.environ.update(DB_HOST=_CFG["host"], DB_PORT=str(_CFG["port"] or 5432), DB_USER=_CFG["user"],
                      DB_PASSWORD=_CFG["password"] or "", DB_NAME=_CFG["dbname"], DB_SCHEMA=schema)
    os.environ.pop("ACCOUNT_DELETE_ANONYMISE", None)             # the default: hard delete
    from core_functions import db_function
    db_function._connection_pool = None
    from core_functions import gen_dashboard_functions as gdf, company_functions as cf
    gdf.DB_SCHEMA = schema                                       # read once at import for the activity_tracking INSERT
    return gdf, cf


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


def make_user(schema, role_id, parent_id=None, status=1):
    _seq[0] += 1
    n = _seq[0]
    uid = "sd%d" % n
    sql(schema, "INSERT INTO users (user_id, org_id, name, emp_id, role_id, mobile_number, email, status, parent_id) "
                "VALUES (%s, %s, 'N', %s, %s, %s, %s, %s, %s)",
        (uid, None if parent_id else uid, "E%d" % n, role_id, "9198765%05d" % n, "sd%d@example.com" % n, status, parent_id))
    return uid


def make_org(schema, owner, name):
    """An organisation of `owner` as registration creates it: org_id is its own uuid-like value, never the owner's user_id."""
    _seq[0] += 1
    org = "sdorg-%d-%s" % (_seq[0], os.urandom(3).hex())
    sql(schema, "INSERT INTO org_info (org_id, org_name, org_address, org_latitude, org_longitude, parent_id, state, district, pincode) "
                "VALUES (%s, %s, 'x', 0, 0, %s, 'TN', 'Chennai', 600001)", (org, name, owner))
    return org


def make_company(schema, name, staff_statuses=(1, 1)):
    """owner + organisation + staff (one staff row per status given). The owner row's org_id is the organisation, like registration does."""
    owner = make_user(schema, 1)
    org = make_org(schema, owner, name)
    sql(schema, "UPDATE users SET org_id = %s WHERE user_id = %s", (org, owner))
    staff = [make_user(schema, 3, parent_id=org, status=st) for st in staff_statuses]
    return owner, org, staff


def status_of(schema, *user_ids):
    rows = sql(schema, "SELECT user_id, status FROM users WHERE user_id = ANY(%s)", (list(user_ids),), fetch=True)
    by = {r["user_id"]: r["status"] for r in rows}
    return [by.get(u, "gone") for u in user_ids]


def org_status(schema, org):
    rows = sql(schema, "SELECT status FROM org_info WHERE org_id = %s", (org,), fetch=True)
    return rows[0]["status"] if rows else "gone"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_live_sessions(monkeypatch):
    """No SSE sessions exist in a test: record who would be signed out instead of touching the registry."""
    from core_functions import session_registry
    logged_out = []

    async def fake(user_id):
        logged_out.append(user_id)
    monkeypatch.setattr(session_registry, "force_logout_user", fake)
    return logged_out


# -----------------------------------------------------------------------------------------------------------------------
def test_soft_delete_marks_the_org_and_switches_its_people_off_but_removes_nothing(schema, mods, no_live_sessions):
    gdf, _cf = mods
    owner, org, staff = make_company(schema, "Soft Co", staff_statuses=(1, 1, 0, 2))     # active, active, switched off one by one, removed by owner
    other_owner, other_org, other_staff = make_company(schema, "Other Co")

    out = run(gdf.soft_delete_organization(org, "9000000001"))
    assert out["success"] is True

    assert org_status(schema, org) == 2                                                 # marked deleted, the row is still there
    assert status_of(schema, *staff) == [0, 0, 0, 2]                                    # active -> 0 (never 2); the other two keep their state
    assert status_of(schema, owner) == [0]                                              # the owner's only organisation: the owner is switched off too
    assert sql(schema, "SELECT count(*) AS n FROM users WHERE user_id = ANY(%s)", ([owner] + staff,), fetch=True)[0]["n"] == 5   # nothing removed
    assert status_of(schema, other_owner, *other_staff) == [1, 1, 1] and org_status(schema, other_org) == 1     # another company untouched
    assert sorted(no_live_sessions) == sorted([staff[0], staff[1], owner])               # only people who were signed in get signed out
    log = sql(schema, "SELECT status, changed_by FROM activity_tracking WHERE org_id = %s", (org,), fetch=True)
    assert log == [{"status": 2, "changed_by": "9000000001"}]


def test_a_deleted_org_leaves_the_main_list_and_shows_in_the_deleted_list(schema, mods):
    gdf, _cf = mods
    owner, org, staff = make_company(schema, "Listed Co", staff_statuses=(1, 1, 0))
    keep_owner, keep_org, _ = make_company(schema, "Kept Co")
    run(gdf.soft_delete_organization(org, "9000000002"))

    main_ids = {o["org_id"] for o in run(gdf.get_all_organizations())}
    assert org not in main_ids and keep_org in main_ids

    deleted = {o["org_id"]: o for o in run(gdf.get_deleted_organizations())}
    assert keep_org not in deleted and org in deleted
    row = deleted[org]
    assert row["org_name"] == "Listed Co" and row["staff_count"] == 3                   # all three kept staff rows are counted
    assert row["email"].endswith("@example.com") and row["mobile"].startswith("91")
    assert row["deleted_by"] == "9000000002" and row["deleted_at"] != "—"
    assert row["total_paid"] == 0.0 and row["payments"] == 0 and row["plan_name"]


def test_a_deleted_org_cannot_be_activated_or_deactivated_and_cannot_be_soft_deleted_twice(schema, mods):
    gdf, _cf = mods
    _owner, org, _staff = make_company(schema, "Twice Co")
    run(gdf.soft_delete_organization(org, "ops"))
    for call in (lambda: gdf.soft_delete_organization(org, "ops"),):
        with pytest.raises(HTTPException) as e:
            run(call())
        assert e.value.status_code == 409
    for target in (0, 1):
        with pytest.raises(HTTPException) as e:
            run(gdf.update_org_status(org, target, "ops"))
        assert e.value.status_code == 400 and "Restore" in e.value.detail
    assert org_status(schema, org) == 2


def test_restore_brings_back_the_org_and_the_people_the_soft_delete_switched_off(schema, mods):
    gdf, _cf = mods
    owner, org, staff = make_company(schema, "Back Co", staff_statuses=(1, 1, 2))
    run(gdf.soft_delete_organization(org, "ops"))
    assert status_of(schema, owner, *staff) == [0, 0, 0, 2]

    out = run(gdf.restore_organization(org, "9000000003"))
    assert out["success"] is True
    assert org_status(schema, org) == 1
    assert status_of(schema, owner, *staff) == [1, 1, 1, 2]                             # the staff removed by the owner stay removed
    assert org in {o["org_id"] for o in run(gdf.get_all_organizations())}
    assert org not in {o["org_id"] for o in run(gdf.get_deleted_organizations())}
    with pytest.raises(HTTPException) as e:
        run(gdf.restore_organization(org, "ops"))                                        # not deleted any more
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        run(gdf.restore_organization("no-such-org", "ops"))
    assert e.value.status_code == 404


def test_an_owner_of_two_orgs_stays_signed_in_until_the_last_active_org_is_deleted(schema, mods):
    gdf, _cf = mods
    owner = make_user(schema, 1)
    org_a, org_b = make_org(schema, owner, "Twin A"), make_org(schema, owner, "Twin B")
    sql(schema, "UPDATE users SET org_id = %s WHERE user_id = %s", (org_a, owner))
    staff_a = make_user(schema, 3, parent_id=org_a)
    staff_b = make_user(schema, 3, parent_id=org_b)

    run(gdf.soft_delete_organization(org_a, "ops"))
    assert status_of(schema, owner, staff_a, staff_b) == [1, 0, 1]                      # org B is still live, so the owner keeps working
    run(gdf.soft_delete_organization(org_b, "ops"))
    assert status_of(schema, owner, staff_a, staff_b) == [0, 0, 0]                      # nothing left active: the owner is switched off
    run(gdf.restore_organization(org_b, "ops"))
    assert status_of(schema, owner, staff_a, staff_b) == [1, 0, 1] and org_status(schema, org_a) == 2


def test_soft_deleted_staff_are_not_purged_by_the_retention_job(schema, mods):
    """The retention purge removes staff rows with status 2; the soft delete uses 0, so a deleted org stays restorable however long it waits."""
    from core_functions import data_lifecycle
    gdf, _cf = mods
    _owner, org, staff = make_company(schema, "Old Co", staff_statuses=(1, 1))
    run(gdf.soft_delete_organization(org, "ops"))
    sql(schema, "UPDATE users SET updated_at = now() - interval '5 years' WHERE user_id = ANY(%s)", (staff,))
    conn = _connect(schema)
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        data_lifecycle.purge_deleted_staff(cur, days=30, dry_run=False)
        conn.commit()
    finally:
        conn.close()
    assert status_of(schema, *staff) == [0, 0]


def test_hard_delete_still_removes_everything_including_a_soft_deleted_org(schema, mods):
    gdf, cf = mods
    owner, org, staff = make_company(schema, "Gone Co")
    run(gdf.soft_delete_organization(org, "ops"))
    out = run(cf.delete_organization(org, "ops"))                                         # "Delete permanently" on the Deleted tab
    assert out["success"] is True
    assert org_status(schema, org) == "gone" and status_of(schema, owner, *staff) == ["gone", "gone", "gone"]
    assert org not in {o["org_id"] for o in run(gdf.get_deleted_organizations())}
    with pytest.raises(HTTPException) as e:
        run(cf.delete_organization(org, "ops"))
    assert e.value.status_code == 404


def test_dashboard_counts_do_not_include_a_deleted_org(schema, mods):
    gdf, _cf = mods
    before = run(gdf.get_super_admin_stats())["total_orgs"]
    _owner, org, _staff = make_company(schema, "Counted Co")
    assert run(gdf.get_super_admin_stats())["total_orgs"] == before + 1
    assert org in {o["org_id"] for o in run(gdf.get_recent_orgs())}
    run(gdf.soft_delete_organization(org, "ops"))
    assert run(gdf.get_super_admin_stats())["total_orgs"] == before
    assert org not in {o["org_id"] for o in run(gdf.get_recent_orgs())}


# ---------------------------------------------------------------------------------------------------- hard delete is complete
_FILL = {
    "character varying": "'x'", "text": "'x'", "character": "'x'", "integer": "1", "smallint": "1", "bigint": "1", "numeric": "1",
    "real": "1", "double precision": "1", "timestamp without time zone": "now()", "timestamp with time zone": "now()",
    "date": "current_date", "boolean": "false", "json": "'{}'::json", "jsonb": "'{}'::jsonb", "uuid": "gen_random_uuid()",
    "time without time zone": "'00:00'", "ARRAY": "'{}'",
}


_SEED_ERRORS = {}
# (table, column) -> SQL value, for columns with a CHECK constraint, an enum or a point type the generic filler cannot guess
_OVERRIDE = {
    ("attendance_rule", "consider_as"): "'Leave'",
    ("company_milestone", "milestone"): "'first_punch_in'",
    ("live_chat_message", "sender_type"): "'org'",
    ("salary_payments", "pay_year"): "2026",
    ("incentive_templates", "type"): "(enum_range(NULL::incentive_type))[1]",
    ("requests", "request_type"): "(enum_range(NULL::request_type_enum))[1]",
    ("staff_location_logs", "location"): "point(0, 0)",
    ("install_attribution", "platform"): "'meta'",
    ("meta_identity", "platform"): "'android'",
}
# cleared by referral_functions.delete_org_referral_data (it needs a referral row first), covered by tests/test_referral*.py
_NOT_SEEDED = {"referral_reward"}


def _org_keyed_tables(schema):
    rows = sql(schema, "SELECT DISTINCT table_name FROM information_schema.columns WHERE table_schema = %s AND column_name = 'org_id' "
                       "ORDER BY table_name", (schema,), fetch=True)
    return [r["table_name"] for r in rows]


def _seed_row(schema, table, org, user):
    """One row in `table` for the organisation (and user): every required column filled by its type. Returns False when the table has a
    constraint this generic filler cannot satisfy (the caller reports those)."""
    cols = sql(schema, "SELECT column_name, data_type, is_nullable, column_default, is_identity, is_generated, character_maximum_length "
                       "FROM information_schema.columns WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
               (schema, table), fetch=True)
    names, values, params = [], [], []
    for c in cols:
        name = c["column_name"]
        if c["is_identity"] == "YES" or c["is_generated"] != "NEVER":
            continue
        if name == "org_id":
            names.append('"org_id"'); values.append("%s"); params.append(org)
        elif name == "user_id":
            names.append('"user_id"'); values.append("%s"); params.append(user)
        elif (table, name) in _OVERRIDE:
            names.append('"%s"' % name); values.append(_OVERRIDE[(table, name)])
        elif c["is_nullable"] == "NO" and c["column_default"] is None:
            fill = _FILL.get(c["data_type"])
            if c["data_type"] in ("character varying", "character"):       # unique per row (invoice ids, payment ids ... are unique)
                fill = "substr(md5(random()::text), 1, %d)" % min(c["character_maximum_length"] or 12, 12)
            if fill is None:
                return False
            names.append('"%s"' % name); values.append(fill)
    conn = _connect(schema)
    try:
        cur = conn.cursor()
        cur.execute('INSERT INTO "%s" (%s) VALUES (%s)' % (table, ", ".join(names), ", ".join(values)), params)
        conn.commit()
        return True
    except Exception as exc:
        conn.rollback()
        _SEED_ERRORS[table] = str(exc).strip().splitlines()[0]
        return False
    finally:
        conn.close()


def _rows_left(schema, table, org):
    return sql(schema, 'SELECT count(*) AS n FROM "%s" WHERE org_id = %%s' % table, (org,), fetch=True)[0]["n"]


def test_every_table_with_an_org_id_is_cleared_by_the_hard_delete(schema, mods):
    """Seeds one row in EVERY table that has an org_id column (billing, milestones, Meta log, chat ...), hard-deletes the organisation, and
    checks that nothing of it is left anywhere. A table added to the schema later is seeded and checked too, so it cannot be forgotten."""
    gdf, cf = mods
    owner, org, staff = make_company(schema, "Everything Co")
    other_owner, other_org, other_staff = make_company(schema, "Bystander Co")
    seeded, unseeded = [], []
    for table in _org_keyed_tables(schema):
        if table in ("org_info", "users"):
            continue
        if _seed_row(schema, table, org, staff[0]) and _seed_row(schema, table, other_org, other_staff[0]):
            seeded.append(table)
        else:
            unseeded.append(table)
    # the tables that matter most must have been seeded, otherwise this test proves nothing about them
    for must in ("subscription", "gen_orders", "gen_invoices", "gen_payments", "free_trial", "company_milestone", "meta_event_log",
                 "live_chat_thread", "app_event"):
        assert must in seeded, "could not seed %s (unseeded: %s)" % (must, {t: _SEED_ERRORS.get(t) for t in unseeded})
    for table in seeded:
        assert _rows_left(schema, table, org) >= 1

    run(gdf.soft_delete_organization(org, "ops"))            # a soft-deleted organisation is hard-deleted from the Deleted tab
    run(cf.delete_organization(org, "ops"))

    leftovers = {t: _rows_left(schema, t, org) for t in seeded if _rows_left(schema, t, org)}
    assert leftovers == {}, "rows of the deleted organisation are still in: %s" % leftovers
    assert org_status(schema, org) == "gone" and status_of(schema, owner, *staff) == ["gone"] * 3
    # the other company is untouched: every table still has its row
    assert {t: _rows_left(schema, t, other_org) for t in seeded if not _rows_left(schema, t, other_org)} == {}
    assert org_status(schema, other_org) == 1 and status_of(schema, other_owner, *other_staff) == [1, 1, 1]
    assert set(unseeded) <= _NOT_SEEDED, "tables that could not be seeded (so not checked): %s" % {t: _SEED_ERRORS.get(t) for t in unseeded}


def test_the_hard_delete_of_one_of_two_orgs_also_clears_its_billing_and_keeps_the_owner(schema, mods):
    gdf, cf = mods
    owner = make_user(schema, 1)
    org_a, org_b = make_org(schema, owner, "Pair A"), make_org(schema, owner, "Pair B")
    sql(schema, "UPDATE users SET org_id = %s WHERE user_id = %s", (org_a, owner))
    staff_a, staff_b = make_user(schema, 3, parent_id=org_a), make_user(schema, 3, parent_id=org_b)
    for table in ("subscription", "gen_orders", "gen_invoices", "company_milestone"):
        assert _seed_row(schema, table, org_a, staff_a) and _seed_row(schema, table, org_b, staff_b), table
    run(cf.delete_organization(org_a, "ops"))
    assert [_rows_left(schema, t, org_a) for t in ("subscription", "gen_orders", "gen_invoices", "company_milestone")] == [0, 0, 0, 0]
    assert [_rows_left(schema, t, org_b) for t in ("subscription", "gen_orders", "gen_invoices", "company_milestone")] == [1, 1, 1, 1]
    assert status_of(schema, owner, staff_a, staff_b) == [1, "gone", 1] and org_status(schema, org_b) == 1


def test_the_hard_delete_also_clears_the_rows_that_are_keyed_by_user_only(schema, mods):
    gdf, cf = mods
    owner, org, staff = make_company(schema, "Users Co")
    other_owner, other_org, other_staff = make_company(schema, "Users Bystander")
    tables = ("install_attribution", "meta_identity", "user_push_tokens", "announcement_recipients")
    for table in tables:
        for uid in (owner, staff[0]):
            assert _seed_row(schema, table, None, uid), (table, _SEED_ERRORS.get(table))
        assert _seed_row(schema, table, None, other_staff[0]), table
    run(cf.delete_organization(org, "ops"))
    left = {t: sql(schema, 'SELECT count(*) AS n FROM "%s" WHERE user_id = ANY(%%s)' % t, ([owner] + staff,), fetch=True)[0]["n"] for t in tables}
    assert left == {t: 0 for t in tables}, left
    kept = {t: sql(schema, 'SELECT count(*) AS n FROM "%s" WHERE user_id = %%s' % t, (other_staff[0],), fetch=True)[0]["n"] for t in tables}
    assert kept == {t: 1 for t in tables}, kept
