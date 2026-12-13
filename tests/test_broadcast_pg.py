"""Marketing broadcasts against a REAL PostgreSQL (audience SQL, send pipeline, scheduler, edit / resend, read tracking, inbox, claim).

These tests SKIP cleanly unless a test database is configured EXPLICITLY with TEST_PG_HOST, TEST_PG_USER and TEST_PG_DBNAME (and
optionally TEST_PG_PORT / TEST_PG_PASSWORD) in the environment or the backend `.env`. Unlike tests/pg_scratch.py they NEVER fall back
to the DB_* application settings, so they cannot reach the real application database by accident.

Everything happens in a temporary schema `clockyn_dev_test_<hex>` of that EXISTING database (clockyn_ddl_latest.sql with the qualifier
rewritten); only that schema is dropped afterwards (pg_scratch refuses any other name). Push, S3 and the clock are faked.
Run: TEST_PG_HOST=127.0.0.1 TEST_PG_USER=... TEST_PG_DBNAME=... python -m pytest tests/test_broadcast_pg.py -q
"""
import asyncio
import os
import re
import sys
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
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
from fastapi import HTTPException  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)       # 15:30 IST
TODAY = date(2026, 12, 13)


def _connect():
    return psycopg2.connect(host=_CFG["host"], port=int(_CFG["port"] or 5432), user=_CFG["user"], password=_CFG["password"] or None,
                            dbname=_CFG["dbname"], connect_timeout=15, options="-c timezone=UTC")


# ───────────────────────────────────────────────────────────────────────────── the scratch schema
@pytest.fixture(scope="module")
def schema():
    admin = _connect()
    name = pg_scratch.create_scratch_schema(admin)
    try:
        cur = admin.cursor()
        ddl = pg_scratch.rewrite_ddl((ROOT / "clockyn_ddl_latest.sql").read_text(encoding="utf-8"), name)
        cur.execute(ddl)
        yield name
    finally:
        from core_functions import db_function
        if db_function._connection_pool is not None:
            db_function._connection_pool.closeall()
            db_function._connection_pool = None
        pg_scratch.drop_scratch_schema(admin, name)
        admin.close()


@pytest.fixture(scope="module")
def bc(schema):
    os.environ.update(DB_HOST=_CFG["host"], DB_PORT=str(_CFG["port"] or 5432), DB_USER=_CFG["user"],
                      DB_PASSWORD=_CFG["password"] or "", DB_NAME=_CFG["dbname"], DB_SCHEMA=schema)
    from core_functions import db_function
    db_function._connection_pool = None
    from core_functions import broadcast_functions
    return broadcast_functions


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


# ───────────────────────────────────────────────────────────────────────────── the data
def _ts(s):
    return datetime.fromisoformat(s)


def seed(schema):
    def org(oid, name, status, created, state, district, pincode, gst):
        sql(schema, "INSERT INTO org_info (org_id, org_name, org_address, org_latitude, org_longitude, org_gst, status, created_at, "
                    "state, district, pincode) VALUES (%s, %s, '', 0, 0, %s, %s, %s, %s, %s, %s)",
            (oid, name, gst, status, created, state, district, pincode))

    def user(uid, org_id, parent, role, status=1, field=0, push_token=None, install=None, name=None):
        sql(schema, "INSERT INTO users (user_id, org_id, parent_id, name, emp_id, role_id, mobile_number, email, status, is_field_staff, "
                    "push_token, install_source) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (uid, org_id, parent, name or uid, "E" + uid, role, "9" + str(abs(hash(uid)) % 10 ** 9).zfill(9),
             uid.lower() + "@x.in", status, field, push_token, install))

    org("O1", "Acme Traders", 1, "2026-12-10 10:00", "Tamil Nadu", "Chennai", 600001, "33AAA")
    org("O2", "Beta Foods", 1, "2026-11-01 10:00", "Tamilnadu", "Chennai ", 600002, "")
    org("O3", "Gamma Steel", 1, "2026-06-01 10:00", None, None, None, "   ")
    org("O4", "Delta Inactive", 0, "2026-01-01 10:00", "Karnataka", "Mysuru", 570001, "")
    org("O5", "Echo Ltd", 1, "2026-12-12 19:00", "Maharashtra", "Aurangabad", 431001, "")
    org("O6", "Foxtrot", 1, "2026-12-12 10:00", "Bihar", "Aurangabad", 824101, "")
    user("A1", "O1", None, 1, install="Google_Play ")
    user("M1", None, "O1", 2)
    user("S1", None, "O1", 3, field=1)
    user("S2", None, "O1", 3, field=0)
    user("S3", None, "O1", 3, status=0)
    user("S9", None, "O1", 3, status=2)
    user("A2", "O2", None, 1, push_token="legacy-A2")
    user("A3", "O3", None, 1, install="meta_ad")
    user("A4", "O4", None, 1, status=0)
    user("S4", None, "O4", 3, status=0)
    user("S5", None, "O4", 3, status=1)
    user("S6", None, "O4", 3, status=2)
    user("A5", "O5", None, 1)
    user("A6", "O6", None, 1)
    for uid, token, platform in (("A1", "t-A1", "android"), ("M1", "t-M1", "ios"), ("S1", "t-S1", "android"),
                                 ("A3", "bad-A3", "ios"), ("A4", "t-A4", "android"), ("A5", "t-A5a", "android"),
                                 ("A5", "bad-A5b", "ios")):
        sql(schema, "INSERT INTO user_push_tokens (user_id, token, platform) VALUES (%s, %s, %s)", (uid, token, platform))
    for oid, uid, plan, status, start, end, created in (
            ("O1", "A1", 1, "ACTIVE", "2026-12-01", "2026-12-20", "2026-12-01 00:00"),
            ("O3", "A3", 3, "ACTIVE", "2026-01-01", "2027-01-01", "2026-01-01 00:00"),     # older, would be paid_active
            ("O3", "A3", 2, "EXPIRED", "2026-06-01", "2026-12-08", "2026-06-01 00:00"),    # the LATEST one
            ("O6", "A6", 4, "ACTIVE", "2026-06-01", "2026-12-01", "2026-06-01 00:00")):    # ACTIVE but past its end date
        sql(schema, "INSERT INTO subscription (org_id, user_id, plan_id, status, start_date, end_date, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)", (oid, uid, plan, status, start, end, created))
    sql(schema, "INSERT INTO free_trial (org_id, user_id, start_date, end_date) VALUES ('O2', 'A2', '2026-12-01', '2026-12-15'), "
                "('O3', 'A3', '2026-05-01', '2026-05-15')")
    sql(schema, "INSERT INTO gen_payments (user_id, org_id, razorpay_payment_id, amount, status) VALUES "
                "('A1', 'O1', 'pay_1', 100, 'PAID'), ('A3', 'O3', 'pay_2', 100, 'FAILED')")
    sql(schema, "INSERT INTO company_additional_info (user_id, org_id, pan_number, company_website, cin_number, tan_number, msme_number, "
                "business_category) VALUES ('A1', 'O1', '', '', '', '', '', 'Retail'), ('A2', 'O2', '', '', '', '', '', 'retail '), "
                "('A3', 'O3', '', '', '', '', '', 'Manufacturing')")
    sql(schema, "INSERT INTO branch_info (org_id, branch_id, branch_name, branch_address) VALUES ('O1', 1, 'a', ''), ('O1', 2, 'b', ''), "
                "('O2', 1, 'c', '')")
    sql(schema, "INSERT INTO referral (referrer_org_id, referred_org_id, code) VALUES ('O1', 'O3', 'ABC123')")
    for uid, oid, version, when in (("A1", "O1", "1.9.0", "2026-11-01 10:00"), ("A1", "O1", "2.0.0", "2026-12-12 12:00"),
                                    ("M1", "O1", "2.0.0", "2026-12-12 12:00"), ("A3", "O3", "1.9.0", "2026-12-01 10:00")):
        sql(schema, "INSERT INTO app_event (event_time, session_id, user_id, org_id, platform, app_version, event_type) "
                    "VALUES (%s, 's', %s, %s, 'android', %s, 'screen')", (when + "+00", uid, oid, version))


@pytest.fixture(scope="module")
def data(schema, bc):
    seed(schema)
    return schema


@pytest.fixture(autouse=True)
def fakes(monkeypatch, bc, data):
    """A fixed clock, no S3, a fake FCM sender; broadcasts / recipients are emptied before every test."""
    state = {"now": NOW}
    monkeypatch.setattr(bc, "_now", lambda: state["now"])
    monkeypatch.setattr(bc, "_today", lambda: TODAY)
    monkeypatch.setattr(bc, "_s3_presign", lambda key: f"https://s3.test/{key}?sig=1" if key else None)
    deleted = []
    monkeypatch.setattr(bc, "_s3_delete", lambda key: deleted.append(key))
    sent = []

    async def fake_push(tokens, title, body, data=None, image_url=None, silent=False):
        sent.append({"tokens": list(tokens), "title": title, "body": body, "data": data, "image": image_url})
        return sum(1 for t in tokens if not t.startswith("bad"))

    monkeypatch.setattr(bc.push_service, "send_push_to_tokens", fake_push)
    started = []
    real_start = bc.start_background
    monkeypatch.setattr(bc, "start_background", lambda bid, claim: started.append((bid, claim)))
    sql(data, "DELETE FROM broadcast_recipient")
    sql(data, "DELETE FROM broadcast")
    bc._running_ids.clear()
    return type("F", (), {"state": state, "deleted": deleted, "sent": sent, "started": started, "real_start": staticmethod(real_start)})


def run(coro):
    return asyncio.run(coro)


def recipients_of(bc, role, filters):
    def work(conn):
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            q, p = bc.build_audience_query(role, filters, TODAY, "recipients")
            cur.execute(q, p)
            return {r["user_id"] for r in cur.fetchall()}
    return bc._run("t", work)


# ───────────────────────────────────────────────────────────────────────────── audience SQL on real data
EVERYONE_DEFAULT = {"A1", "M1", "S1", "S2", "A2", "A3", "A5", "A6"}
ADMINS_DEFAULT = {"A1", "A2", "A3", "A5", "A6"}


@pytest.mark.parametrize("role, filters, expected", [
    ("admins", {}, ADMINS_DEFAULT),
    ("admins_managers", {}, ADMINS_DEFAULT | {"M1"}),
    ("everyone", {}, EVERYONE_DEFAULT),
    ("admins", None, ADMINS_DEFAULT),
    ("admins", {"org_status": "inactive"}, {"A4"}),
    ("everyone", {"org_status": "inactive"}, {"A4", "S4", "S5"}),          # an inactive org: users with status 0 AND 1, never 2
    ("admins", {"org_status": "all"}, ADMINS_DEFAULT | {"A4"}),
    ("admins", {"states": ["tamilnadu"]}, {"A1", "A2"}),                    # "Tamil Nadu" and "Tamilnadu" are one state
    ("admins", {"states": ["__none__"]}, {"A3"}),
    ("admins", {"states": ["tamilnadu", "__none__"]}, {"A1", "A2", "A3"}),
    ("admins", {"states": ["ALL"]}, ADMINS_DEFAULT),
    ("admins", {"states": []}, ADMINS_DEFAULT),
    ("admins", {"districts": ["tamilnadu|chennai"]}, {"A1", "A2"}),
    ("admins", {"districts": ["maharashtra|aurangabad"]}, {"A5"}),         # the same district name in two states
    ("admins", {"districts": ["bihar|aurangabad"]}, {"A6"}),
    ("admins", {"districts": ["__none__"]}, {"A3"}),
    ("admins", {"pincodes": ["600001"]}, {"A1"}),
    ("admins", {"pincodes": ["__none__"]}, {"A3"}),
    ("admins", {"plan_states": ["paid_active"]}, {"A1"}),
    ("admins", {"plan_states": ["paid_expired"]}, {"A3", "A6"}),            # latest subscription only; ACTIVE past its end date
    ("admins", {"plan_states": ["trial_active"]}, {"A2"}),
    ("admins", {"plan_states": ["trial_expired"]}, {"A3"}),
    ("admins", {"plan_states": ["no_plan"]}, {"A5"}),
    ("admins", {"plan_states": ["paid_active", "no_plan"]}, {"A1", "A5"}),
    ("admins", {"plan_ids": [1]}, {"A1"}),
    ("admins", {"plan_ids": [2]}, {"A3"}),
    ("admins", {"plan_ids": [3]}, set()),                                  # plan 3 belongs to an OLDER subscription
    ("admins", {"ends_within_days": 7}, {"A1", "A2"}),
    ("admins", {"ends_within_days": 2}, {"A2"}),
    ("admins", {"ends_within_days": 1}, set()),
    ("admins", {"expired_within_days": 7}, {"A3"}),
    ("admins", {"expired_within_days": 14}, {"A3", "A6"}),
    ("admins", {"registered_from": "2026-12-13"}, {"A5"}),                 # created 2026-12-12 19:00 UTC = 13 Dec 00:30 IST
    ("admins", {"registered_to": "2026-12-10"}, {"A1", "A2", "A3"}),
    ("admins", {"registered_from": "2026-12-10", "registered_to": "2026-12-12"}, {"A1", "A6"}),
    ("admins", {"registered_within_days": 3}, {"A1", "A5", "A6"}),
    ("admins", {"staff_min": 3}, {"A1"}),
    ("admins", {"staff_max": 0}, {"A2", "A3", "A5", "A6"}),
    ("admins", {"staff_min": 1, "staff_max": 2}, set()),
    ("admins", {"branches_min": 2}, {"A1"}),
    ("admins", {"branches_min": 1}, {"A1", "A2"}),
    ("admins", {"business_categories": ["Retail"]}, {"A1", "A2"}),
    ("admins", {"business_categories": ["manufacturing"]}, {"A3"}),
    ("admins", {"has_gst": "yes"}, {"A1"}),
    ("admins", {"has_gst": "no"}, {"A2", "A3", "A5", "A6"}),
    ("admins", {"has_paid": "yes"}, {"A1"}),
    ("admins", {"has_paid": "no"}, {"A2", "A3", "A5", "A6"}),
    ("everyone", {"platforms": ["android"]}, {"A1", "S1", "A5"}),
    ("everyone", {"platforms": ["ios"]}, {"M1", "A3", "A5"}),
    ("everyone", {"only_with_device": True}, {"A1", "M1", "S1", "A2", "A3", "A5"}),   # A2: only the legacy users.push_token
    ("everyone", {"app_versions": ["2.0.0"]}, {"A1", "M1"}),
    ("everyone", {"app_versions": ["1.9.0"]}, {"A3"}),                      # A1's 1.9.0 is NOT its latest version
    ("admins", {"active_within_days": 1}, {"A1"}),
    ("admins", {"active_within_days": 30}, {"A1", "A3"}),
    ("admins", {"inactive_for_days": 30}, {"A2", "A5", "A6"}),
    ("admins", {"inactive_for_days": 1}, {"A2", "A3", "A5", "A6"}),
    ("admins", {"install_sources": ["google_play"]}, {"A1"}),
    ("admins", {"install_sources": ["Meta_Ad"]}, {"A3"}),
    ("admins", {"referral": "referred"}, {"A3"}),
    ("admins", {"referral": "not_referred"}, {"A1", "A2", "A5", "A6"}),
    ("everyone", {"field_staff": "yes"}, EVERYONE_DEFAULT - {"S2"}),
    ("everyone", {"field_staff": "no"}, EVERYONE_DEFAULT - {"S1"}),
    ("admins", {"include_org_ids": ["O2"]}, {"A2"}),
    ("admins", {"exclude_org_ids": ["O1"]}, {"A2", "A3", "A5", "A6"}),
    ("admins", {"states": ["tamilnadu"], "plan_states": ["paid_active"]}, {"A1"}),       # filters combine with AND
    ("admins", {"states": ["x'); DROP TABLE broadcast; --"]}, set()),                     # injection attempt: just a value
])
def test_audience_on_real_data(bc, role, filters, expected):
    assert recipients_of(bc, role, filters) == expected


def test_the_injection_attempt_left_the_tables_alone(bc, data):
    recipients_of(bc, "admins", {"business_categories": ["a'; DROP TABLE broadcast_recipient; --"], "app_versions": ["'; --"]})
    assert sql(data, "SELECT to_regclass('broadcast') AS a, to_regclass('broadcast_recipient') AS b", fetch=True)[0]["a"] is not None


def test_preview_numbers(bc):
    out = run(bc.op_audience_preview(bc.AudiencePreviewRequest(audience_role="everyone", filters={})))
    assert out == {"organizations": 5, "recipients": 8, "with_device": 6, "without_device": 2,
                   "by_role": {"1": 5, "2": 1, "3": 2}, "by_platform": {"android": 3, "ios": 3},
                   "sample_orgs": ["Acme Traders", "Beta Foods", "Echo Ltd", "Foxtrot", "Gamma Steel"]}
    empty = run(bc.op_audience_preview(bc.AudiencePreviewRequest(audience_role="admins", filters={"states": ["nowhere"]})))
    assert empty["recipients"] == 0 and empty["organizations"] == 0 and empty["sample_orgs"] == [] and empty["by_role"] == {"1": 0, "2": 0, "3": 0}


def test_filter_options_merge_spellings(bc):
    out = run(bc.op_filter_options())
    states = {s["key"]: s for s in out["states"]}
    assert states["tamilnadu"]["count"] == 2 and states["tamilnadu"]["label"] in ("Tamil Nadu", "Tamilnadu")
    assert "" not in states and "__none__" not in states
    districts = {d["key"]: d for d in out["districts"]}
    assert districts["maharashtra|aurangabad"]["state_key"] == "maharashtra" and districts["bihar|aurangabad"]["state_key"] == "bihar"
    assert districts["tamilnadu|chennai"]["count"] == 2 and districts["tamilnadu|chennai"]["label"] == "Chennai"      # "Chennai " merged
    pins = {p["key"]: p for p in out["pincodes"]}
    assert pins["600001"]["state_key"] == "tamilnadu" and pins["600001"]["district_key"] == "chennai"
    assert {c["key"] for c in out["business_categories"]} == {"retail", "manufacturing"}
    assert {c["key"]: c["count"] for c in out["business_categories"]}["retail"] == 2
    assert {s["key"] for s in out["install_sources"]} == {"google_play", "meta_ad"}
    assert [v["key"] for v in out["app_versions"]] == ["2.0.0", "1.9.0"]          # newest first
    assert len(out["plans"]) >= 9 and out["plans"][0]["label"].startswith("Core") and out["platforms"] == ["android", "ios"]


# ───────────────────────────────────────────────────────────────────────────── create, send, inbox, read
def create(bc, **kw):
    body = dict(title="Diwali offer", body="Get 20% off on any plan", audience_role="everyone", filters={}, send_mode="now")
    body.update(kw)
    return run(bc.op_create(bc.BroadcastCreateRequest(**body), "ops@clockyn.com"))


def send_due(bc, now=None):
    return run(bc.tick(now, wait=True))


def recip(data, bid):
    return {r["user_id"]: r for r in sql(data, "SELECT * FROM broadcast_recipient WHERE broadcast_id = %s", (bid,), fetch=True)}


def row_of(data, bid):
    return sql(data, "SELECT * FROM broadcast WHERE broadcast_id = %s", (bid,), fetch=True)[0]


def test_create_now_and_send_through_the_scheduler_path(bc, data, fakes):
    out = create(bc, image_key=f"broadcast_images/{uuid.uuid4()}.png", link_url="https://clockyn.com/offer", link_label="See offer")
    bid = out["broadcast_id"]
    assert out["status"] == "scheduled" and out["scheduled_at"] == "2026-12-13T10:00:00Z" and out["send_count"] == 0
    assert out["created_by"] == "ops@clockyn.com" and out["recipient_count"] == 0
    assert out["image_url"].startswith("https://s3.test/broadcast_images/")
    assert fakes.started == [(bid, True)]                                         # "now" starts immediately in the background
    assert recip(data, bid) == {}                                                 # the audience is resolved when it is SENT

    # the background run: claim by id, then send
    row = bc._run("claim", lambda c: bc.claim_sync(c, NOW, bid))
    assert row["status"] == "sending" and row["send_started_at"] == NOW
    assert run(bc.run_broadcast(dict(row))) == "sent"
    done = row_of(data, bid)
    assert done["status"] == "sent" and done["send_count"] == 1 and done["last_sent_at"] == NOW and done["recipient_count"] == 8
    assert (done["push_sent"], done["push_failed"], done["no_device"]) == (5, 1, 2)
    status = {u: r["push_status"] for u, r in recip(data, bid).items()}
    assert status == {"A1": "sent", "M1": "sent", "S1": "sent", "A2": "sent", "A3": "failed", "A5": "sent", "S2": "no_device", "A6": "no_device"}
    by_user = {tuple(p["tokens"]): p for p in fakes.sent}
    assert ("legacy-A2",) in by_user                                               # the legacy users.push_token is used too
    one = fakes.sent[0]
    assert one["title"] == "Diwali offer" and one["data"] == {"type": "broadcast", "broadcast_id": bid, "url": "https://clockyn.com/offer"}
    assert one["image"].startswith("https://s3.test/broadcast_images/")
    assert len(fakes.sent) == 6                                                    # one call per user that has a device


def test_send_now_really_starts_in_the_background_without_waiting_for_a_tick(bc, data, fakes):
    bid = create(bc)["broadcast_id"]

    async def go():
        fakes.real_start(bid, claim=True)              # what op_create / op_update do after the commit
        assert bc._running_tasks                       # one background task, the request does not wait for it
        await asyncio.gather(*list(bc._running_tasks))
    run(go())
    assert row_of(data, bid)["status"] == "sent" and len(recip(data, bid)) == 8
    # the re-send path: status is already `sending`, nothing to claim
    run(bc.op_update(bid, bc.BroadcastUpdateRequest(body="Changed text"), "op"))
    assert row_of(data, bid)["status"] == "sending"

    async def go2():
        fakes.real_start(bid, claim=False)
        await asyncio.gather(*list(bc._running_tasks))
    run(go2())
    assert row_of(data, bid)["status"] == "sent" and row_of(data, bid)["send_count"] == 2


def test_the_scheduler_loop_sends_a_due_broadcast_and_survives_a_failing_tick(bc, data, fakes, monkeypatch):
    out = create(bc)
    bid = out["broadcast_id"]
    real_tick, calls = bc.tick, []

    async def flaky_tick(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database hiccup")        # one failing tick must not end the loop
        return await real_tick(*a, **kw)
    monkeypatch.setattr(bc, "tick", flaky_tick)

    async def go():
        task = asyncio.get_running_loop().create_task(bc.scheduler_loop(interval=1))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if row_of_sync()["status"] == "sent":
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*list(bc._running_tasks))
    row_of_sync = lambda: row_of(data, bid)             # noqa: E731
    run(go())
    assert len(calls) >= 2 and row_of(data, bid)["status"] == "sent"


def test_create_refuses_an_empty_audience_and_bad_input(bc):
    with pytest.raises(HTTPException) as e:
        create(bc, filters={"states": ["nowhere"]})
    assert e.value.status_code == 400 and "No one matches" in e.value.detail
    with pytest.raises(HTTPException) as e:
        create(bc, send_mode="schedule", scheduled_at=(NOW + timedelta(seconds=30)).isoformat())
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        create(bc, filters={"plan_states": ["nope"]})
    assert e.value.status_code == 400


def test_schedule_tick_late_rule_and_atomic_claim(bc, data, fakes):
    soon = create(bc, send_mode="schedule", scheduled_at=(NOW + timedelta(hours=2)).isoformat().replace("+00:00", "Z"))
    assert soon["status"] == "scheduled" and fakes.started == []
    assert send_due(bc, NOW + timedelta(hours=1)) == {"missed": [], "claimed": []}
    out = send_due(bc, NOW + timedelta(hours=2, minutes=1))
    assert out["claimed"] == [soon["broadcast_id"]]
    assert row_of(data, soon["broadcast_id"])["status"] == "sent"
    # more than 6 hours late: missed, never sent
    late = create(bc, send_mode="schedule", scheduled_at=(NOW + timedelta(hours=1)).isoformat())
    res = send_due(bc, NOW + timedelta(hours=7, minutes=1))
    assert res == {"missed": [late["broadcast_id"]], "claimed": []}
    assert row_of(data, late["broadcast_id"])["status"] == "missed" and recip(data, late["broadcast_id"]) == {}
    # a missed message can be edited and sent now (the wall clock is 7 hours later by now)
    fakes.state["now"] = NOW + timedelta(hours=7, minutes=2)
    out = run(bc.op_update(late["broadcast_id"], bc.BroadcastUpdateRequest(send_mode="now"), "ops@clockyn.com"))
    assert out["status"] == "scheduled" and fakes.started[-1] == (late["broadcast_id"], True)
    send_due(bc, NOW + timedelta(hours=7, minutes=2))
    assert row_of(data, late["broadcast_id"])["status"] == "sent"


def test_two_workers_never_claim_the_same_broadcast(bc, data):
    out = create(bc)
    c1, c2 = bc.get_db_connection(), bc.get_db_connection()
    try:
        first = bc.claim_sync(c1, NOW)                      # not committed yet: the row is locked
        second = bc.claim_sync(c2, NOW)                     # SKIP LOCKED: the other worker finds nothing
        assert first["broadcast_id"] == out["broadcast_id"] and second is None
        c1.commit()
        assert bc.claim_sync(c2, NOW) is None               # and after the commit it is `sending`, not due any more
        c2.commit()
    finally:
        bc.return_connection(c1)
        bc.return_connection(c2)
    results, barrier = [], threading.Barrier(4)

    def worker():
        barrier.wait()
        results.append(bc._run("claim", lambda c: bc.claim_sync(c, NOW + timedelta(hours=11)), http=False))
    sql(data, "UPDATE broadcast SET status = 'scheduled', scheduled_at = %s, updated_at = %s", (NOW + timedelta(hours=11), NOW))
    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len([r for r in results if r]) == 1


def test_a_crashed_send_is_resumed_and_only_unsent_recipients_are_pushed(bc, data, fakes):
    out = create(bc)
    bid = out["broadcast_id"]
    row = bc._run("claim", lambda c: bc.claim_sync(c, NOW, bid))
    bc._run("resolve", lambda c: bc.resolve_recipients_sync(c, dict(row), NOW))
    sql(data, "UPDATE broadcast_recipient SET push_status = 'sent', pushed_at = %s WHERE broadcast_id = %s AND user_id IN ('A1', 'M1', 'S1')",
        (NOW, bid))
    # the task died: nobody touched the row for 11 minutes
    assert send_due(bc, NOW + timedelta(minutes=9)) == {"missed": [], "claimed": []}
    res = send_due(bc, NOW + timedelta(minutes=11))
    assert res["claimed"] == [bid]
    assert row_of(data, bid)["status"] == "sent"
    pushed = {t for p in fakes.sent for t in p["tokens"]}
    assert "t-A1" not in pushed and "t-M1" not in pushed and "t-S1" not in pushed and "legacy-A2" in pushed
    assert row_of(data, bid)["recipient_count"] == 8 and row_of(data, bid)["push_sent"] == 5     # counts cover the WHOLE round
    assert row_of(data, bid)["send_count"] == 1                                                 # a resume is not a second send


def test_delete_stops_a_running_send_after_the_current_page(bc, data, fakes, monkeypatch):
    monkeypatch.setattr(bc, "PAGE_SIZE", 3)
    out = create(bc)
    bid = out["broadcast_id"]
    row = bc._run("claim", lambda c: bc.claim_sync(c, NOW, bid))
    original = bc.push_service.send_push_to_tokens

    # delete through the real operation from inside the send (a different connection), once
    async def real_delete(tokens, *a, **kw):
        if not getattr(real_delete, "done", False):
            real_delete.done = True
            await bc.op_delete(bid, "ops")
        return await original(tokens, *a, **kw)
    monkeypatch.setattr(bc.push_service, "send_push_to_tokens", real_delete)
    assert run(bc.run_broadcast(dict(row))) == "stopped"
    final = row_of(data, bid)
    assert final["deleted_at"] is not None and final["status"] == "sending" and final["send_count"] == 0
    assert any(r["push_status"] is None for r in recip(data, bid).values())                  # not everyone was pushed
    # deleted: never resumed, gone from the lists and the apps
    assert send_due(bc, NOW + timedelta(hours=1)) == {"missed": [], "claimed": []}
    assert run(bc.op_list("all", None, 50, 0))["total"] == 0
    assert run(bc.app_inbox("A1", "O1"))["items"] == [] and run(bc.app_unread_count("A1", "O1")) == {"unread": 0}


def test_inbox_unread_read_and_read_all(bc, data):
    first = create(bc, title="One")
    send_due(bc)
    second = create(bc, title="Two", body="Second body", link_url="https://clockyn.com/x", link_label="Open")
    send_due(bc)
    assert run(bc.app_unread_count("A1", "O1")) == {"unread": 2}
    inbox = run(bc.app_inbox("A1", "O1"))
    assert [i["title"] for i in inbox["items"]] == ["Two", "One"] and inbox["next_before_id"] is None
    assert inbox["items"][0] == {"broadcast_id": second["broadcast_id"], "title": "Two", "body": "Second body", "image_url": None,
                                 "link_url": "https://clockyn.com/x", "link_label": "Open", "sent_at": "2026-12-13T10:00:00Z",
                                 "edited": False, "read": False}
    page = run(bc.app_inbox("A1", "O1", limit=1))
    assert [i["title"] for i in page["items"]] == ["Two"] and page["next_before_id"] is not None
    older = run(bc.app_inbox("A1", "O1", limit=1, before_id=page["next_before_id"]))
    assert [i["title"] for i in older["items"]] == ["One"] and older["next_before_id"] is None
    # the staff of ANOTHER organisation / another user sees nothing of it
    assert run(bc.app_inbox("A1", "O2"))["items"] == [] and run(bc.app_unread_count("A2", "O1")) == {"unread": 0}
    # mark one as read: idempotent; not a recipient -> 404
    req = bc.AppReadRequest(user_id="A1", org_id="O1", broadcast_id=first["broadcast_id"])
    assert run(bc.app_mark_read(req)) == {"success": True} and run(bc.app_mark_read(req)) == {"success": True}
    assert run(bc.app_unread_count("A1", "O1")) == {"unread": 1}
    with pytest.raises(HTTPException) as e:
        run(bc.app_mark_read(bc.AppReadRequest(user_id="A2", org_id="O1", broadcast_id=first["broadcast_id"])))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        run(bc.app_mark_read(bc.AppReadRequest(user_id="A1", org_id="O1", broadcast_id="nope")))
    assert e.value.status_code == 404
    assert run(bc.app_mark_all_read(bc.AppReadAllRequest(user_id="A1", org_id="O1"))) == {"success": True, "updated": 1}
    assert run(bc.app_mark_all_read(bc.AppReadAllRequest(user_id="A1", org_id="O1"))) == {"success": True, "updated": 0}
    assert run(bc.app_unread_count("A1", "O1")) == {"unread": 0}
    got = run(bc.op_get(first["broadcast_id"]))
    assert got["read_count"] == 1 and got["unread_count"] == 7 and got["recipient_count"] == 8
    # the operator's recipient list
    rec = run(bc.op_recipients(first["broadcast_id"], "read", None, 50, 0))
    assert [i["user_id"] for i in rec["items"]] == ["A1"] and rec["total"] == 1
    assert rec["items"][0]["org_name"] == "Acme Traders" and rec["items"][0]["push_status"] == "sent" and rec["items"][0]["read_at"]
    assert run(bc.op_recipients(first["broadcast_id"], "unread", None, 3, 0))["total"] == 7
    assert {i["user_id"] for i in run(bc.op_recipients(first["broadcast_id"], "failed", None, 50, 0))["items"]} == {"A3"}
    assert {i["user_id"] for i in run(bc.op_recipients(first["broadcast_id"], "no_device", None, 50, 0))["items"]} == {"S2", "A6"}
    assert {i["user_id"] for i in run(bc.op_recipients(first["broadcast_id"], "all", "gamma", 50, 0))["items"]} == {"A3"}


def test_edit_a_sent_message_resends_to_the_same_recipients(bc, data, fakes):
    out = create(bc, title="Old", image_key=f"broadcast_images/{uuid.uuid4()}.jpg")
    bid = out["broadcast_id"]
    send_due(bc)
    run(bc.app_mark_read(bc.AppReadRequest(user_id="A1", org_id="O1", broadcast_id=bid)))
    before = set(recip(data, bid))
    fakes.sent.clear()
    fakes.state["now"] = NOW + timedelta(days=1)
    new_key = f"broadcast_images/{uuid.uuid4()}.png"
    res = run(bc.op_update(bid, bc.BroadcastUpdateRequest(title="New", image_key=new_key), "ops2@clockyn.com"))
    assert res["status"] == "sending" and res["title"] == "New" and res["unread_count"] == 8 and res["read_count"] == 0
    assert fakes.started[-1] == (bid, False)
    assert fakes.deleted == [out["image_key"]]                                    # the replaced picture is removed from storage
    assert all(r["push_status"] is None and r["read_at"] is None for r in recip(data, bid).values())
    # the audience cannot change after sending
    with pytest.raises(HTTPException) as e:
        run(bc.op_update(bid, bc.BroadcastUpdateRequest(filters={"states": ["tamilnadu"]}), "x"))
    assert e.value.status_code == 409                                              # still sending
    assert run(bc.run_broadcast(dict(row_of(data, bid)))) == "sent"
    done = row_of(data, bid)
    assert done["status"] == "sent" and done["send_count"] == 2 and done["last_sent_at"] == NOW + timedelta(days=1)
    assert set(recip(data, bid)) == before and done["updated_by"] == "ops2@clockyn.com"
    assert fakes.sent and fakes.sent[0]["title"] == "New" and fakes.sent[0]["image"].endswith("sig=1")
    inbox = run(bc.app_inbox("A1", "O1"))["items"][0]
    assert inbox["edited"] is True and inbox["read"] is False and inbox["sent_at"] == "2026-12-14T10:00:00Z"
    # now it is sent again: a different audience is refused, content-only edits are fine, no change = no re-send
    with pytest.raises(HTTPException) as e:
        run(bc.op_update(bid, bc.BroadcastUpdateRequest(filters={"states": ["tamilnadu"]}), "x"))
    assert e.value.status_code == 400
    before_started = len(fakes.started)
    same = run(bc.op_update(bid, bc.BroadcastUpdateRequest(title="New"), "x"))
    assert same["status"] == "sent" and len(fakes.started) == before_started
    forced = run(bc.op_update(bid, bc.BroadcastUpdateRequest(resend=True), "x"))
    assert forced["status"] == "sending" and fakes.started[-1] == (bid, False)


def test_edit_cancel_delete_state_rules(bc, data, fakes):
    out = create(bc, send_mode="schedule", scheduled_at=(NOW + timedelta(hours=3)).isoformat())
    bid = out["broadcast_id"]
    # edit a scheduled one: content and audience may change, status stays scheduled
    res = run(bc.op_update(bid, bc.BroadcastUpdateRequest(title="Changed", audience_role="admins", filters={"states": ["tamilnadu"]}), "op"))
    assert res["title"] == "Changed" and res["audience_role"] == "admins" and res["filters"] == {"org_status": "active", "states": ["tamilnadu"]}
    assert res["status"] == "scheduled" and res["scheduled_at"] == "2026-12-13T13:00:00Z"
    with pytest.raises(HTTPException) as e:                                        # an audience with nobody in it
        run(bc.op_update(bid, bc.BroadcastUpdateRequest(filters={"states": ["nowhere"]}), "op"))
    assert e.value.status_code == 400
    moved = run(bc.op_update(bid, bc.BroadcastUpdateRequest(scheduled_at=(NOW + timedelta(hours=5)).isoformat()), "op"))
    assert moved["scheduled_at"] == "2026-12-13T15:00:00Z"
    # cancel: only from scheduled
    cancelled = run(bc.op_cancel(bid, "op"))
    assert cancelled["status"] == "cancelled"
    with pytest.raises(HTTPException) as e:
        run(bc.op_cancel(bid, "op"))
    assert e.value.status_code == 409
    assert send_due(bc, NOW + timedelta(hours=6)) == {"missed": [], "claimed": []}   # a cancelled message is never sent
    again = run(bc.op_update(bid, bc.BroadcastUpdateRequest(send_mode="schedule", scheduled_at=(NOW + timedelta(hours=8)).isoformat()), "op"))
    assert again["status"] == "scheduled"
    # sending -> 409
    sql(data, "UPDATE broadcast SET status = 'sending' WHERE broadcast_id = %s", (bid,))
    for call in (lambda: run(bc.op_update(bid, bc.BroadcastUpdateRequest(title="x"), "op")), lambda: run(bc.op_cancel(bid, "op"))):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 409
    # delete works in every state (even sending); the picture goes away; a second delete is a 404
    assert run(bc.op_delete(bid, "op")) == {"success": True}
    with pytest.raises(HTTPException) as e:
        run(bc.op_delete(bid, "op"))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        run(bc.op_get(bid))
    assert e.value.status_code == 404


def test_list_filters_search_and_paging(bc, data):
    a = create(bc, title="Summer sale", body="plans", send_mode="schedule", scheduled_at=(NOW + timedelta(hours=3)).isoformat())
    b = create(bc, title="New feature", body="payroll", send_mode="schedule", scheduled_at=(NOW + timedelta(hours=4)).isoformat())
    run(bc.op_cancel(b["broadcast_id"], "op"))
    assert [i["title"] for i in run(bc.op_list("all", None, 50, 0))["items"]] == ["New feature", "Summer sale"]      # newest first
    assert [i["title"] for i in run(bc.op_list("scheduled", None, 50, 0))["items"]] == ["Summer sale"]
    assert run(bc.op_list("cancelled", "PAYROLL", 50, 0))["total"] == 1
    assert run(bc.op_list("all", "100%_", 50, 0))["total"] == 0                    # LIKE wildcards in the search are escaped
    page = run(bc.op_list("all", None, 1, 1))
    assert page["total"] == 2 and [i["broadcast_id"] for i in page["items"]] == [a["broadcast_id"]]
    with pytest.raises(HTTPException):
        run(bc.op_list("bogus", None, 50, 0))


def test_a_first_send_with_nobody_left_is_marked_missed(bc, data, fakes):
    out = create(bc, send_mode="schedule", scheduled_at=(NOW + timedelta(hours=1)).isoformat(), filters={"include_org_ids": ["O2"]})
    sql(data, "UPDATE users SET status = 2 WHERE user_id = 'A2'")                  # the only recipient was deleted meanwhile
    try:
        res = send_due(bc, NOW + timedelta(hours=1, minutes=1))
        assert res["claimed"] == [out["broadcast_id"]]
        assert row_of(data, out["broadcast_id"])["status"] == "missed" and fakes.sent == []
    finally:
        sql(data, "UPDATE users SET status = 1 WHERE user_id = 'A2'")


# ───────────────────────────────────────────────────────────────────────────── migration 043
def test_migration_043_is_idempotent_and_equals_the_baseline(data):
    admin = _connect()
    admin.autocommit = True
    other = pg_scratch.create_scratch_schema(admin)
    try:
        cur = admin.cursor()
        cur.execute(f'SET search_path TO "{other}"')
        migration = (ROOT / "migrations" / "043_broadcasts.sql").read_text(encoding="utf-8")
        cur.execute(migration)                                  # a schema WITHOUT the tables
        cur.execute(migration)                                  # idempotent
        cur.execute("INSERT INTO broadcast (broadcast_id, title, body) VALUES ('b1', 't', 'b')")
        cur.execute("INSERT INTO broadcast_recipient (broadcast_id, user_id, org_id) VALUES ('b1', 'u1', 'o1')")
        cur.execute(migration)                                  # never touches data
        cur.execute("SELECT (SELECT COUNT(*) FROM broadcast), (SELECT COUNT(*) FROM broadcast_recipient)")
        assert cur.fetchone() == (1, 1)

        def shape(schema_name):
            cur.execute("""SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns
                           WHERE table_schema = %s AND table_name IN ('broadcast', 'broadcast_recipient') ORDER BY 1, ordinal_position""",
                        (schema_name,))
            cols = cur.fetchall()
            cur.execute("SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = %s "
                        "AND tablename IN ('broadcast', 'broadcast_recipient') ORDER BY 1, 2", (schema_name,))
            indexes = cur.fetchall()
            cur.execute("SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE connamespace = (SELECT oid FROM pg_namespace WHERE nspname = %s) "
                        "AND contype <> 'n' AND conrelid::regclass::text LIKE %s ORDER BY 1, 2", (schema_name, "%broadcast%"))
            return cols, indexes, cur.fetchall()
        mine, baseline = shape(other), shape(data)
        strip = lambda rows: [tuple(re.sub(r'"?clockyn_dev_test_[0-9a-f]{8}"?\.', "", str(c)) for c in r) for r in rows]   # noqa: E731
        for left, right in zip(mine, baseline):
            assert strip(left) == strip(right) and left
        assert len(mine[0]) == 23 + 9 and len(mine[1]) == 8 and len(mine[2]) == 6       # columns, indexes (incl. the keys), constraints
    finally:
        pg_scratch.drop_scratch_schema(admin, other)
        admin.close()


def test_the_recipient_unique_key_and_status_check(data):
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(f'SET search_path TO "{data}"')
        cur.execute("INSERT INTO broadcast_recipient (broadcast_id, user_id, org_id) VALUES ('x', 'u', 'o') ON CONFLICT DO NOTHING")
        cur.execute("INSERT INTO broadcast_recipient (broadcast_id, user_id, org_id) VALUES ('x', 'u', 'o') ON CONFLICT DO NOTHING")
        assert cur.rowcount == 0
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute("UPDATE broadcast_recipient SET push_status = 'bogus' WHERE broadcast_id = 'x'")
        conn.rollback()
    finally:
        conn.close()
