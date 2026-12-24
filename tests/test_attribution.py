"""Ad install attribution (Meta and Google) and the removal of the first Meta tracking.

POST /attribution/install records where a company came from, GET /attribution/reports/ad-attribution counts them, and
POST /attribution/meta is only a stub for the app builds already in the stores. DB-free: a small fake connection records the SQL.
Run: python -m pytest tests/test_attribution.py -q
"""
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core_functions import data_lifecycle as dl  # noqa: E402
from core_functions.operator_auth import require_operator  # noqa: E402
from router import attribution as A  # noqa: E402

META_REF = "utm_source=facebook&utm_medium=paid&utm_campaign=120001&utm_term=230002&utm_content=340003"
GOOGLE_REF = "utm_source=google&utm_medium=cpc&utm_campaign=9001&utm_term=9002&utm_content=9003&gclid=Cj0KCQ-abc"


# ── a fake database ─────────────────────────────────────────────────────────────────────────────────────────────────────
class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rowcount = 0
        self.rows = []

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.db.log.append((text, params))
        if self.db.fail_on and self.db.fail_on in text:
            raise RuntimeError("password authentication failed for user x")
        if text.startswith("SELECT role_id FROM users"):
            self.rows = [self.db.user] if self.db.user else []
        elif text.startswith("INSERT INTO install_attribution"):
            self.rowcount = self.db.insert_rowcount
        elif text.startswith("SELECT a.platform"):
            self.rows = self.db.report_rows
        elif text.startswith("WITH owners"):
            self.rows = self.db.daily_rows
        else:
            self.rowcount = 1

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeDb:
    def __init__(self, user=None, insert_rowcount=1, report_rows=None, daily_rows=None, fail_on=None):
        self.user = user
        self.daily_rows = daily_rows or []
        self.insert_rowcount = insert_rowcount
        self.report_rows = report_rows or []
        self.fail_on = fail_on
        self.log, self.events = [], []

    def cursor(self, **kwargs):
        return FakeCursor(self)

    def commit(self):
        self.events.append("commit")

    def rollback(self):
        self.events.append("rollback")

    def statements(self, start):
        return [(s, p) for s, p in self.log if s.startswith(start)]


@pytest.fixture
def make(monkeypatch):
    def build(**kwargs):
        db = FakeDb(**kwargs)
        monkeypatch.setattr(A, "get_db_connection", lambda: db)
        monkeypatch.setattr(A, "return_connection", lambda conn: None)
        app = FastAPI()
        app.include_router(A.router)
        app.dependency_overrides[require_operator] = lambda: None
        return TestClient(app), db
    return build


# ── reading the ad values ───────────────────────────────────────────────────────────────────────────────────────────────
def norm(**fields):
    return A.normalise(A.InstallAttribution(user_id="u1", **fields))


def test_a_meta_referrer_gives_the_platform_and_the_three_ids():
    v = norm(referrer=META_REF)
    assert (v["platform"], v["campaign_id"], v["adset_id"], v["ad_id"]) == ("meta", "120001", "230002", "340003")
    assert v["utm_source"] == "facebook" and v["utm_medium"] == "paid" and v["source"] == "facebook"
    assert A.install_source_of(v["platform"]) == "meta_ad"


def test_a_google_referrer_gives_the_ids_and_the_click_id():
    v = norm(referrer=GOOGLE_REF)
    assert (v["platform"], v["campaign_id"], v["adset_id"], v["ad_id"], v["click_id"]) == ("google", "9001", "9002", "9003", "Cj0KCQ-abc")
    assert A.install_source_of(v["platform"]) == "google_ad"


def test_a_click_id_alone_is_enough_to_name_the_platform():
    assert norm(referrer="gclid=abc")["platform"] == "google" and norm(referrer="gbraid=abc")["platform"] == "google"
    v = norm(referrer="fbclid=IwAR1")
    assert v["platform"] == "meta" and v["click_id"] == "IwAR1"


def test_google_play_default_referrer_and_nothing_at_all_are_organic():
    assert norm(referrer="utm_source=google-play&utm_medium=organic")["platform"] == "organic"
    assert norm()["platform"] == "organic" and norm(referrer="")["platform"] == "organic"
    assert A.install_source_of("organic") == "organic"


def test_an_unknown_source_is_other_and_a_known_alias_maps_to_its_platform():
    assert norm(referrer="utm_source=newsletter&utm_medium=email")["platform"] == "other"
    assert norm(referrer="utm_source=Instagram")["platform"] == "meta" and norm(referrer="utm_source=YouTube")["platform"] == "google"
    assert A.install_source_of("other") == "other_ad"


def test_explicit_fields_win_over_the_referrer_and_a_bad_platform_is_ignored():
    v = norm(referrer=META_REF, campaign_id="777", platform="google")
    assert v["platform"] == "google" and v["campaign_id"] == "777" and v["adset_id"] == "230002"
    assert norm(referrer=META_REF, platform="tiktok")["platform"] == "meta"


def test_a_referrer_that_arrives_percent_encoded_twice_is_still_read():
    assert norm(referrer="utm_source%3Dgoogle%26utm_campaign%3D55%26gclid%3Dabc")["campaign_id"] == "55"


def test_control_characters_are_removed_and_long_values_are_cut_to_the_column_size():
    v = norm(campaign_id="12\x00\n34", ad_id="x" * 255, utm_term="y" * 255)
    assert v["campaign_id"] == "1234" and len(v["ad_id"]) == 255
    long_ref = "utm_campaign=" + "z" * 1500
    assert len(A.normalise(A.InstallAttribution(user_id="u1", referrer=long_ref))["referrer"]) == 1000


def test_a_referrer_with_far_too_many_fields_is_ignored_not_an_error():
    many = "&".join(f"k{i}=v" for i in range(100)) + "&utm_source=google"
    assert norm(referrer=many)["platform"] == "organic"


# ── saving ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_company_is_recorded_once_with_its_ids_and_install_source_is_filled(make):
    client, db = make(user={"role_id": 1})
    r = client.post("/attribution/install", json={"user_id": "u1", "referrer": GOOGLE_REF})
    assert r.status_code == 200 and r.json() == {"success": True, "message": "Recorded", "recorded": True, "platform": "google"}
    sql, params = db.statements("INSERT INTO install_attribution")[0]
    assert "ON CONFLICT (user_id) DO NOTHING" in sql
    assert params["user_id"] == "u1" and params["platform"] == "google" and params["click_id"] == "Cj0KCQ-abc"
    assert params["campaign_id"] == "9001" and params["referrer"] == GOOGLE_REF
    upd_sql, upd = db.statements("UPDATE users SET install_source")[0]
    assert "COALESCE(btrim(install_source), '') = ''" in upd_sql and upd["install_source"] == "google_ad"
    assert db.events == ["commit"]


def test_a_second_report_for_the_same_company_is_acknowledged_and_changes_nothing(make):
    client, db = make(user={"role_id": 1}, insert_rowcount=0)
    r = client.post("/attribution/install", json={"user_id": "u1", "referrer": META_REF})
    assert r.status_code == 200 and r.json() == {"success": True, "message": "Already recorded", "recorded": False}
    assert not db.statements("UPDATE users") and db.events == ["rollback"]


def test_an_unknown_user_is_a_404_and_nothing_is_written(make):
    client, db = make(user=None)
    r = client.post("/attribution/install", json={"user_id": "nobody"})
    assert r.status_code == 404 and not db.statements("INSERT") and db.events == ["rollback"]


@pytest.mark.parametrize("role", [2, 3, None])
def test_only_a_company_owner_can_be_reported(make, role):
    client, db = make(user={"role_id": role})
    r = client.post("/attribution/install", json={"user_id": "u2", "referrer": META_REF})
    assert r.status_code == 403 and not db.statements("INSERT")


def test_a_database_error_is_a_500_without_the_error_text(make):
    client, db = make(user={"role_id": 1}, fail_on="INSERT INTO install_attribution")
    r = client.post("/attribution/install", json={"user_id": "u1", "referrer": META_REF})
    assert r.status_code == 500 and "password" not in r.text and r.json()["detail"] == "The install source could not be saved"
    assert db.events == ["rollback"]


def test_the_body_is_validated(make):
    client, _ = make(user={"role_id": 1})
    assert client.post("/attribution/install", json={}).status_code == 422
    assert client.post("/attribution/install", json={"user_id": ""}).status_code == 422
    assert client.post("/attribution/install", json={"user_id": "u1", "referrer": "x" * 2001}).status_code == 422


def test_the_sql_never_contains_a_value_from_the_request(make):
    client, db = make(user={"role_id": 1})
    client.post("/attribution/install", json={"user_id": "u1'; DROP TABLE users;--", "referrer": "utm_campaign=1'; DROP TABLE users;--"})
    for sql, _ in db.log:
        assert "DROP" not in sql.upper() and "'; " not in sql


# ── the old stub ────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_old_app_body_is_accepted_and_ignored_without_touching_the_database(make):
    client, db = make()
    r = client.post("/attribution/meta", json={"user_id": "u1", "source": "organic", "campaign_id": "1", "ad_id": "3"})
    assert r.status_code == 200 and r.json() == {"success": True, "message": "Attribution saved"} and db.log == []


def test_the_old_meta_report_is_gone(make):
    client, _ = make()
    assert client.get("/attribution/reports/meta-attribution").status_code == 404


# ── the report ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_report_groups_by_campaign_and_totals_each_platform(make):
    rows = [{"platform": "google", "campaign_id": "9001", "companies": 3, "active": 2},
            {"platform": "meta", "campaign_id": "120001", "companies": 2, "active": 2},
            {"platform": "google", "campaign_id": "9002", "companies": 1, "active": 0},
            {"platform": "organic", "campaign_id": None, "companies": 7, "active": 6}]
    client, db = make(report_rows=rows)
    r = client.get("/attribution/reports/ad-attribution")
    assert r.status_code == 200
    body = r.json()
    assert body["group_by"] == "campaign" and body["data"] == rows
    assert body["totals"] == {"google": 4, "meta": 2, "organic": 7}
    sql, params = db.statements("SELECT a.platform")[0]
    assert "GROUP BY a.platform, a.campaign_id" in sql and "u.status = 1" in sql and params == {}


@pytest.mark.parametrize("group, columns", [("platform", ""), ("campaign", ", a.campaign_id"),
                                            ("adset", ", a.campaign_id, a.adset_id"), ("ad", ", a.campaign_id, a.adset_id, a.ad_id")])
def test_the_report_groups_by_the_chosen_level(make, group, columns):
    client, db = make()
    assert client.get(f"/attribution/reports/ad-attribution?group_by={group}").status_code == 200
    assert f"GROUP BY a.platform{columns} ORDER BY" in db.statements("SELECT a.platform")[0][0]


def test_the_report_filters_by_platform_and_dates_with_parameters(make):
    client, db = make()
    r = client.get("/attribution/reports/ad-attribution?platform=meta&from=2026-12-01&to=2026-12-31")
    assert r.status_code == 200
    sql, params = db.statements("SELECT a.platform")[0]
    assert "a.platform = %(platform)s" in sql and "a.created_at >= %(day_from)s" in sql and "a.created_at < %(day_to)s" in sql
    assert params["platform"] == "meta" and params["day_from"] == datetime(2026, 12, 1) and params["day_to"] == datetime(2027, 1, 1)
    assert "'meta'" not in sql and "2026" not in sql                 # values go in as parameters


@pytest.mark.parametrize("query", ["group_by=ad;DROP", "group_by=users", "platform=tiktok", "from=yesterday", "to=2026-13-40",
                                   "from=2026-12-31&to=2026-12-01"])
def test_a_bad_report_request_is_a_400_and_never_reaches_the_database(make, query):
    client, db = make()
    assert client.get(f"/attribution/reports/ad-attribution?{query}").status_code == 400 and db.log == []


def test_a_report_error_is_a_500_without_the_error_text(make):
    client, _ = make(fail_on="SELECT a.platform")
    r = client.get("/attribution/reports/ad-attribution")
    assert r.status_code == 500 and "password" not in r.text


def test_the_report_needs_an_operator_when_enforcement_is_on(monkeypatch):
    monkeypatch.setenv("OPERATOR_ENFORCE", "1")
    monkeypatch.setattr(A, "get_db_connection", lambda: pytest.fail("no database call without an operator"))
    app = FastAPI()
    app.include_router(A.router)
    assert TestClient(app).get("/attribution/reports/ad-attribution").status_code in (401, 403)


# ── the per-day report (Console > Growth) ────────────────────────────────────────────────────────────────────────────────
def day_row(day, registered, meta=0, google=0, other=0, organic=0, unknown=0, paying=0):
    return {"day": day, "registered": registered, "meta": meta, "google": google, "other": other, "organic": organic,
            "unknown": unknown, "paying": paying}


def test_the_daily_report_fills_every_day_with_zeros_and_adds_up_the_totals(make):
    from datetime import date
    rows = [day_row(date(2026, 12, 22), 5, meta=1, google=2, organic=1, unknown=1, paying=1),
            day_row(date(2026, 12, 24), 3, google=1, other=1, unknown=1, paying=0)]
    client, db = make(daily_rows=rows)
    r = client.get("/attribution/reports/daily?from=2026-12-21&to=2026-12-25")
    assert r.status_code == 200
    body = r.json()
    assert body["from"] == "2026-12-21" and body["to"] == "2026-12-25"
    assert [d["day"] for d in body["days"]] == ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"]
    assert body["days"][0] == {"day": "2026-12-21", "registered": 0, "meta": 0, "google": 0, "other": 0, "organic": 0, "unknown": 0, "paying": 0}
    assert body["days"][1]["registered"] == 5 and body["days"][3]["google"] == 1
    assert body["totals"] == {"registered": 8, "meta": 1, "google": 3, "other": 1, "organic": 1, "unknown": 2, "paying": 1}
    for d in body["days"]:
        assert d["meta"] + d["google"] + d["other"] + d["organic"] + d["unknown"] == d["registered"]


def test_the_daily_report_counts_india_days_from_utc_times_and_takes_its_dates_as_parameters(make):
    client, db = make()
    client.get("/attribution/reports/daily?from=2026-12-01&to=2026-12-03")
    sql, params = db.statements("WITH owners")[0]
    assert "AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata'" in sql and "u.role_id = 1" in sql
    assert "LEFT JOIN install_attribution" in sql and "g.status = 'PAID'" in sql
    assert params == {"day_from": __import__("datetime").date(2026, 12, 1), "day_to": __import__("datetime").date(2026, 12, 3)}
    assert "2026" not in sql


def test_the_daily_report_defaults_to_the_last_30_india_days(make, monkeypatch):
    from datetime import date
    monkeypatch.setattr(A, "ist_today", lambda: date(2026, 12, 24))
    client, _ = make()
    body = client.get("/attribution/reports/daily").json()
    assert body["to"] == "2026-12-24" and body["from"] == "2026-11-25" and len(body["days"]) == 30


@pytest.mark.parametrize("query", ["from=2026-12-31&to=2026-12-01", "from=nope", "to=2026-02-31", "from=2025-01-01&to=2026-12-24"])
def test_a_bad_daily_range_is_a_400_and_never_reaches_the_database(make, query):
    client, db = make()
    assert client.get(f"/attribution/reports/daily?{query}").status_code == 400 and db.log == []


def test_one_year_is_allowed_and_a_daily_error_is_a_500_without_the_error_text(make):
    client, _ = make()
    assert client.get("/attribution/reports/daily?from=2026-01-01&to=2026-12-31").status_code == 200       # 365 days
    client, _ = make(fail_on="WITH owners")
    r = client.get("/attribution/reports/daily?from=2026-12-01&to=2026-12-03")
    assert r.status_code == 500 and "password" not in r.text


# ── the schema ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def _table_columns(sql: str, table: str):
    body = re.search(rf"CREATE TABLE IF NOT EXISTS (?:clockyn_(?:dev|prod)\.)?{table} \((.*?)\n\);", sql, re.S).group(1)
    cols = []
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith(("CONSTRAINT", "--")):
            cols.append(line.split()[0].strip('"'))
    return cols


def test_the_table_is_in_the_migration_the_baseline_and_the_fresh_file_with_the_same_columns():
    expected = ["id", "user_id", "platform", "campaign_id", "adset_id", "ad_id", "click_id", "source", "utm_source", "utm_medium",
                "utm_campaign", "utm_content", "utm_term", "referrer", "created_at"]
    for name in ("migrations/044_install_attribution.sql", "clockyn_ddl_latest.sql", "clockyn_ddl_fresh.sql"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert _table_columns(text, "install_attribution") == expected, name
        assert "install_attribution_user_key UNIQUE (user_id)" in text and "install_attribution_platform_check" in text, name
    migration = (ROOT / "migrations/044_install_attribution.sql").read_text(encoding="utf-8")
    assert not re.search(r"\b(DROP|DELETE|TRUNCATE|UPDATE)\b", re.sub(r"--[^\n]*", "", migration), re.I)   # only creates


# ── the removed first Meta tracking stays removed ──────────────────────────────────────────────────────────────────────
def test_no_backend_code_reads_or_writes_the_removed_columns():
    names = ("meta_campaign_id", "meta_adset_id", "meta_ad_id", "attribution_platform", "meta_attribution_log")
    for folder in ("router", "core_functions", "utils", "services"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for name in names:
                assert name not in text, f"{path.relative_to(ROOT)} still mentions {name}"


def test_a_new_database_has_no_meta_columns_or_old_table_but_keeps_install_source():
    for name in ("clockyn_ddl_latest.sql", "clockyn_ddl_fresh.sql"):
        text = "\n".join(l for l in (ROOT / name).read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("--"))
        for gone in ("meta_attribution_log", "meta_campaign_id", "meta_adset_id", "meta_ad_id", "attribution_platform"):
            assert not re.search(rf"(?<![A-Za-z0-9_]){gone}(?![A-Za-z0-9_])", text), f"{name}: {gone}"      # whole names only
        assert "install_source varchar(255)" in text                   # broadcasts and analytics still use it


def test_the_drop_statements_for_existing_databases_are_there_but_not_run():
    lines = (ROOT / "clockyn_ddl_latest.sql").read_text(encoding="utf-8").splitlines()
    drops = [l for l in lines if "DROP" in l and ("meta_" in l or "attribution_platform" in l)]
    assert len(drops) == 5 and all(l.startswith("-- ") for l in drops)        # commented out: nothing runs
    assert not any("DROP" in l and "install_source" in l for l in lines)


def test_the_unused_meta_conversions_api_module_and_its_settings_are_gone():
    assert not (ROOT / "services" / "meta_events.py").exists()
    for name in (".env.example", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for variable in ("META_ACCESS_TOKEN", "META_PIXEL_ID", "META_APP_ID", "META_CLIENT_TOKEN"):
            assert variable not in text, f"{name}: {variable}"


# ── account deletion ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_anonymising_a_user_drops_the_ad_click_id_and_the_referrer_but_keeps_the_campaign_ids():
    class Cur:
        def __init__(self):
            self.log = []

        def execute(self, sql, params=None):
            self.log.append((" ".join(sql.split()), params))

    cur = Cur()
    dl.anonymise_user_row(cur, "u1", datetime(2026, 12, 24))
    sql, params = [x for x in cur.log if x[0].startswith("UPDATE install_attribution")][0]
    assert sql == "UPDATE install_attribution SET click_id = NULL, referrer = NULL WHERE user_id = %s" and params == ("u1",)
    assert "campaign_id" not in sql
