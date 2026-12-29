"""The Growth reports (registered / paying companies, revenue, first orders, plan mix, retention, revenue per day, Meta event health)
against a REAL PostgreSQL, through the real routes. This is what proves the SQL: the fake-cursor tests in test_attribution.py only check
its shape.

These tests SKIP cleanly unless a test database is configured EXPLICITLY with TEST_PG_HOST, TEST_PG_USER and TEST_PG_DBNAME (and
optionally TEST_PG_PORT / TEST_PG_PASSWORD), like tests/test_broadcast_pg.py. Everything happens in a temporary schema of that database
(clockyn_ddl_latest.sql with the qualifier rewritten); only that schema is dropped afterwards.
Run: TEST_PG_HOST=127.0.0.1 TEST_PG_USER=... TEST_PG_DBNAME=... python -m pytest tests/test_attribution_pg.py -q

The data (all UTC times; India days are +5:30):
  O1 meta C1/S1/A1  registered Nov 10, trial, 4 staff; paid Nov 12 (new, Core, 100) and Dec 12 (renew, Core, 100); used the app Nov 20 and Dec 15
  O2 meta C1/S1/A2  registered Nov 11, trial; paid nothing; used the app Nov 13 (before day 7)
  O3 google G1      registered Nov 5, trial; paid Nov 6 (new, Prime, 200) and Dec 5 (upgrade, Prime, 200)
  O4 no source      registered Nov 20 20:00 = Nov 21 India, trial; paid Nov 21 (new, Core, 100)
  O5 organic        registered Oct 15; paid Dec 10 (renew, Elite, 150) and Nov 30 19:00 = Dec 1 India (renew, Elite, 10)
  O6 meta C2        registered Oct 31 20:00 = Nov 1 India, no trial, never paid
  and a staff member that also has an install_attribution row (it must never count).
"""
import os
import sys
from datetime import date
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
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core_functions.operator_auth import require_operator  # noqa: E402


def _connect():
    return psycopg2.connect(host=_CFG["host"], port=int(_CFG["port"] or 5432), user=_CFG["user"], password=_CFG["password"] or None,
                            dbname=_CFG["dbname"], connect_timeout=15, options="-c timezone=UTC")


def run(schema, statement, params=None, fetch=False):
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


@pytest.fixture(scope="module")
def schema():
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)
    try:
        admin.cursor().execute(pg_scratch.rewrite_ddl((ROOT / "clockyn_ddl_latest.sql").read_text(encoding="utf-8"), name))
        seed(name)
        yield name
    finally:
        from core_functions import db_function
        if db_function._connection_pool is not None:
            db_function._connection_pool.closeall()
            db_function._connection_pool = None
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


def seed(s):
    n = [0]

    def user(uid, org, role, created, parent=None, manager=None, status=1):
        n[0] += 1
        run(s, "INSERT INTO users (user_id, org_id, name, emp_id, role_id, parent_id, manager_id, mobile_number, email, status, created_at) "
               "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (uid, org, uid, uid, role, parent, manager, "9%09d" % n[0], uid.lower() + "@x.in", status, created))

    def attr(uid, platform, campaign=None, adset=None, ad=None):
        run(s, "INSERT INTO install_attribution (user_id, platform, campaign_id, adset_id, ad_id) VALUES (%s, %s, %s, %s, %s)",
            (uid, platform, campaign, adset, ad))

    def trial(org, uid):
        run(s, "INSERT INTO free_trial (org_id, user_id, start_date, end_date) VALUES (%s, %s, '2026-11-01', '2026-11-15')", (org, uid))

    seq = [0]

    def pay(org, uid, when, base, mode, plan):
        seq[0] += 1
        total = round(base * 1.18, 2)
        run(s, "INSERT INTO gen_orders (user_id, org_id, plan_id, razorpay_order_id, amount, status, purchase_mode) "
               "VALUES (%s, %s, 1, %s, %s, 'PAID', %s)", (uid, org, f"order_{seq[0]}", total, mode))
        run(s, "INSERT INTO gen_invoices (invoice_id, invoice_number, user_id, org_id, razorpay_payment_id, razorpay_order_id, plan_name, "
               "base_amount, cgst, sgst, total_amount, payment_date, valid_till) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '2027-01-01')",
            (f"inv{seq[0]}", f"INV{seq[0]}", uid, org, f"pay_{seq[0]}", f"order_{seq[0]}", plan, base, round(base * .09, 2), round(base * .09, 2), total, when))

    def event(uid, org, when):
        run(s, "INSERT INTO app_event (event_time, session_id, user_id, org_id, event_type, screen) VALUES (%s, 's', %s, %s, 'screen', 'Home')", (when, uid, org))

    user("O1", "org1", 1, "2026-11-10 10:00"); attr("O1", "meta", "C1", "S1", "A1"); trial("org1", "O1")
    user("S1a", None, 3, "2026-11-10 11:00", parent="org1"); user("S1b", None, 3, "2026-11-10 11:00", parent="org1")
    user("M1", None, 2, "2026-11-10 11:00", parent="org1"); user("S1c", None, 3, "2026-11-10 12:00", parent="M1", manager="M1")
    user("S1d", None, 3, "2026-11-10 12:00", parent="org1", status=0)                    # left: not counted
    attr("S1a", "google", "G9")                                                           # a staff member is never a company
    pay("org1", "O1", "2026-11-12 10:00", 100, "new", "Core"); pay("org1", "O1", "2026-12-12 10:00", 100, "renew", "Core")
    event("O1", "org1", "2026-11-20 10:00"); event("O1", "org1", "2026-12-15 10:00")
    user("O2", "org2", 1, "2026-11-11 10:00"); attr("O2", "meta", "C1", "S1", "A2"); trial("org2", "O2"); event("O2", "org2", "2026-11-13 10:00")
    user("O3", "org3", 1, "2026-11-05 10:00"); attr("O3", "google", "G1", "7", "5"); trial("org3", "O3")
    pay("org3", "O3", "2026-11-06 10:00", 200, "new", "Prime"); pay("org3", "O3", "2026-12-05 10:00", 200, "upgrade", "Prime")
    user("O4", "org4", 1, "2026-11-20 20:00"); trial("org4", "O4"); pay("org4", "O4", "2026-11-21 10:00", 100, "new", "Core")
    user("O5", "org5", 1, "2026-10-15 10:00"); attr("O5", "organic"); trial("org5", "O5")
    pay("org5", "O5", "2026-12-10 10:00", 150, "renew", "Elite"); pay("org5", "O5", "2026-11-30 19:00", 10, "renew", "Elite")
    user("O6", "org6", 1, "2026-10-31 20:00"); attr("O6", "meta", "C2")


@pytest.fixture(scope="module")
def client(schema):
    os.environ.update(DB_HOST=_CFG["host"], DB_PORT=str(_CFG["port"] or 5432), DB_USER=_CFG["user"],
                      DB_PASSWORD=_CFG["password"] or "", DB_NAME=_CFG["dbname"], DB_SCHEMA=schema)
    from core_functions import db_function
    db_function._connection_pool = None
    from router import attribution
    app = FastAPI()
    app.include_router(attribution.router)
    app.dependency_overrides[require_operator] = lambda: None
    return TestClient(app)


def report(client, **query):
    q = {"group_by": "platform", "from": "2026-11-01", "to": "2026-11-30", **query}
    r = client.get("/attribution/reports/ad-attribution", params=q)
    assert r.status_code == 200, r.text
    body = r.json()
    return body, {row["platform"]: row for row in body["data"]}


def test_by_registration_date_everything_a_company_ever_paid_counts_for_the_companies_registered_in_the_period(client):
    body, by = report(client)
    assert body["date_mode"] == "registration" and set(by) == {"meta", "google"}              # O5 registered in October, O4 has no source
    meta = by["meta"]                                                                          # O1, O2 and O6 (Nov 1 India time)
    assert (meta["registered"], meta["trial_companies"], meta["paying_companies"], meta["payments"]) == (3, 2, 1, 2)
    assert (meta["revenue"], meta["collected"], meta["first_order_revenue"]) == (200.0, 236.0, 100.0)     # the December renewal counts too
    assert meta["trial_to_paid_pct"] == 50.0 and meta["revenue_per_registered"] == 66.67
    assert meta["avg_days_to_first_payment"] == 2.0 and meta["avg_staff"] == 1.3                          # O1: 4 staff and managers (not the one who left)
    assert (meta["active_7"], meta["active_7_of"], meta["active_30"], meta["active_30_of"]) == (1, 3, 1, 3)
    assert meta["plan_mix"] == {"Core": 2}
    google = by["google"]                                                                      # O3 only: the staff member's row is not a company
    assert (google["registered"], google["paying_companies"], google["revenue"], google["first_order_revenue"]) == (1, 1, 400.0, 200.0)
    assert google["plan_mix"] == {"Prime": 2} and google["avg_days_to_first_payment"] == 1.0


def test_the_part_without_a_recorded_source_and_the_coverage(client):
    body, _ = report(client)
    assert body["unattributed"]["companies"] == 1 and body["unattributed"]["revenue"] == 100.0 and body["unattributed"]["plan_mix"] == {"Core": 1}
    s = body["summary"]
    assert (s["companies"], s["paying_companies"], s["revenue"], s["collected"]) == (5, 3, 700.0, 826.0)
    assert s["trial_to_paid_pct"] == 75.0 and s["revenue_per_registered"] == 140.0 and s["plan_mix"] == {"Core": 3, "Prime": 2}
    assert body["coverage"] == {"companies": 5, "tracked": 4, "not_tracked": 1, "tracked_pct": 80.0,
                                "revenue": 700.0, "revenue_not_tracked": 100.0, "revenue_tracked_pct": 85.7}


def test_the_registration_day_is_the_india_day(client):
    body, by = report(client, **{"from": "2026-10-31", "to": "2026-10-31"})
    assert body["summary"]["companies"] == 0                                                   # O6 registered at 20:00 UTC on Oct 31 = Nov 1 India
    body, by = report(client, **{"from": "2026-11-01", "to": "2026-11-01"})
    assert by["meta"]["registered"] == 1


def test_by_payment_date_only_the_payments_of_the_period_count_whenever_the_company_registered(client):
    body, by = report(client, date_mode="payment", **{"from": "2026-12-01", "to": "2026-12-31"})
    assert body["date_mode"] == "payment" and set(by) == {"meta", "google", "organic"}
    assert (by["meta"]["companies"], by["meta"]["payments"], by["meta"]["revenue"], by["meta"]["first_order_revenue"]) == (1, 1, 100.0, 0.0)   # O1's renewal only
    assert (by["google"]["revenue"], by["google"]["collected"]) == (200.0, 236.0)                                                                # O3's upgrade
    assert (by["organic"]["companies"], by["organic"]["payments"], by["organic"]["revenue"]) == (1, 2, 160.0)                                    # O5, Nov 30 19:00 UTC = Dec 1 India
    assert body["summary"]["revenue"] == 460.0 and body["summary"]["registered"] is None and by["meta"]["trial_to_paid_pct"] is None
    body, by = report(client, date_mode="payment", **{"from": "2026-11-01", "to": "2026-11-30"})
    assert body["summary"]["revenue"] == 400.0 and set(by) == {"meta", "google"} and body["unattributed"]["revenue"] == 100.0       # O1 + O3 + O4's first payments


def test_campaign_and_ad_levels_group_by_their_ids(client):
    body, _ = report(client, group_by="ad")
    keys = [(r["platform"], r["campaign_id"], r["adset_id"], r["ad_id"], r["registered"]) for r in body["data"]]
    assert ("meta", "C1", "S1", "A1", 1) in keys and ("meta", "C1", "S1", "A2", 1) in keys and ("meta", "C2", None, None, 1) in keys
    assert ("google", "G1", "7", "5", 1) in keys
    body, _ = report(client, group_by="campaign", platform="meta")
    assert [(r["campaign_id"], r["registered"]) for r in body["data"]] == [("C1", 2), ("C2", 1)]
    assert body["totals"] == {"meta": 3} and body["summary"]["companies"] == 5                # the summary ignores the platform filter


def test_revenue_per_day_by_registration_day_and_by_payment_day(client):
    r = client.get("/attribution/reports/revenue-daily", params={"from": "2026-11-01", "to": "2026-11-30"}).json()
    got = {d["day"]: d for d in r["days"] if d["revenue"]}
    assert set(got) == {"2026-11-05", "2026-11-10", "2026-11-21"} and len(r["days"]) == 30      # O3, O1, O4 (Nov 21 India)
    assert got["2026-11-05"]["revenue"] == 400.0 and got["2026-11-05"]["by_platform"]["google"] == 400.0
    assert got["2026-11-10"]["revenue"] == 200.0 and got["2026-11-10"]["payments"] == 2 and got["2026-11-10"]["first_order_revenue"] == 100.0
    assert got["2026-11-21"]["by_platform"]["unknown"] == 100.0 and r["totals"]["revenue"] == 700.0 and r["totals"]["collected"] == 826.0
    r = client.get("/attribution/reports/revenue-daily", params={"from": "2026-12-01", "to": "2026-12-31", "date_mode": "payment"}).json()
    got = {d["day"]: d["revenue"] for d in r["days"] if d["revenue"]}
    assert got == {"2026-12-01": 10.0, "2026-12-05": 200.0, "2026-12-10": 150.0, "2026-12-12": 100.0}
    assert r["totals"]["revenue"] == 460.0 and r["totals"]["by_platform"] == {"meta": 100.0, "google": 200.0, "other": 0.0, "organic": 160.0, "unknown": 0.0}


def test_event_health_without_the_table_and_with_it(client, schema):
    run(schema, "DROP TABLE IF EXISTS meta_event_log")
    r = client.get("/attribution/reports/meta-events", params={"from": "2026-12-01", "to": "2026-12-31"}).json()
    assert r["available"] is False and r["total"] == 0 and "does not exist yet" in r["note"]
    run(schema, "CREATE TABLE meta_event_log (id bigserial PRIMARY KEY, event_key varchar(100) UNIQUE NOT NULL, event_name varchar(50) NOT NULL, "
                "order_id int4, user_id varchar(36), org_id varchar(36), value numeric(12, 2), currency char(3) DEFAULT 'INR', "
                "status varchar(10) NOT NULL DEFAULT 'pending', attempts int4 NOT NULL DEFAULT 0, next_attempt_at timestamptz, last_error text, "
                "fbtrace_id varchar(100), created_at timestamptz DEFAULT now(), sent_at timestamptz)")
    run(schema, "INSERT INTO meta_event_log (event_key, event_name, value, status, attempts, last_error, created_at, sent_at) VALUES "
                "('a', 'Purchase', 118, 'sent', 1, NULL, '2026-12-05 10:00+00', '2026-12-05 10:01+00'),"
                "('b', 'Purchase', 100, 'failed', 3, '(#100) Invalid parameter', '2026-12-12 10:00+00', NULL),"
                "('c', 'Purchase', 50, 'pending', 0, NULL, '2026-12-31 19:00+00', NULL),"          # Jan 1 India: outside the period
                "('d', 'Purchase', 70, 'skipped', 0, NULL, '2026-11-30 19:00+00', NULL)")          # Dec 1 India: inside
    r = client.get("/attribution/reports/meta-events", params={"from": "2026-12-01", "to": "2026-12-31"}).json()
    assert r["available"] is True and r["counts"] == {"pending": 0, "sent": 1, "failed": 1, "skipped": 1} and r["total"] == 3
    assert r["sent_value"] == 118.0 and r["last_error"]["message"] == "(#100) Invalid parameter" and r["last_error"]["attempts"] == 3
    assert r["last_sent_at"].startswith("2026-12-05T10:01")


def test_the_daily_registration_report_still_works_on_the_same_data(client):
    r = client.get("/attribution/reports/daily", params={"from": "2026-11-01", "to": "2026-11-30"}).json()
    assert r["totals"]["registered"] == 5 and r["totals"]["meta"] == 3 and r["totals"]["google"] == 1 and r["totals"]["unknown"] == 1
    assert date.fromisoformat(r["days"][0]["day"]) == date(2026, 11, 1)
