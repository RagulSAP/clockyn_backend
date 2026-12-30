"""Ad install attribution (Meta and Google) and the removal of the first Meta tracking.

POST /attribution/install records where a company came from, GET /attribution/reports/ad-attribution counts them, and
POST /attribution/meta is only a stub for the app builds already in the stores. DB-free: a small fake connection records the SQL.
Run: python -m pytest tests/test_attribution.py -q
"""
import re
import sys
from datetime import date, datetime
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
class PgError(Exception):
    """Like a psycopg2 error: carries the Postgres error code (42P01 = undefined table)."""
    def __init__(self, message, pgcode):
        super().__init__(message)
        self.pgcode = pgcode


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rowcount = 0
        self.rows = []

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.db.log.append((text, params))
        if self.db.fail_on and self.db.fail_on in text:
            raise self.db.fail_exc or RuntimeError("password authentication failed for user x")
        if text.startswith("SELECT role_id FROM users"):
            self.rows = [self.db.user] if self.db.user else []
        elif text.startswith("INSERT INTO install_attribution"):
            self.rowcount = self.db.insert_rowcount
        elif text.startswith("WITH pay AS") and "COUNT(*) AS companies" in text:
            self.rows = self.db.report_rows
        elif text.startswith("WITH pay AS") and "AS plan_payments" in text:
            self.rows = self.db.mix_rows
        elif text.startswith("WITH pay AS") and "COUNT(DISTINCT o.org_id) AS paying_companies" in text:
            self.rows = self.db.revenue_rows
        elif text.startswith("WITH owners"):
            self.rows = self.db.daily_rows
        elif "FROM meta_event_log" in text and "GROUP BY status, event_name" in text:
            self.rows = self.db.meta_rows
        elif "FROM meta_event_log" in text and "ORDER BY created_at DESC" in text:
            self.rows = [self.db.meta_error] if self.db.meta_error else []
        elif "MAX(sent_at)" in text:
            self.rows = [{"sent_at": self.db.meta_sent}]
        else:
            self.rowcount = 1

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeDb:
    def __init__(self, user=None, insert_rowcount=1, report_rows=None, daily_rows=None, fail_on=None, fail_exc=None, mix_rows=None,
                 revenue_rows=None, meta_rows=None, meta_error=None, meta_sent=None):
        self.user = user
        self.daily_rows = daily_rows or []
        self.insert_rowcount = insert_rowcount
        self.report_rows = report_rows or []
        self.mix_rows = mix_rows or []
        self.revenue_rows = revenue_rows or []
        self.meta_rows, self.meta_error, self.meta_sent = meta_rows or [], meta_error, meta_sent
        self.fail_on, self.fail_exc = fail_on, fail_exc
        self.log, self.events = [], []

    def cursor(self, **kwargs):
        return FakeCursor(self)

    def commit(self):
        self.events.append("commit")

    def rollback(self):
        self.events.append("rollback")

    def statements(self, start):
        return [(s, p) for s, p in self.log if s.startswith(start)]

    def containing(self, part):
        return [(s, p) for s, p in self.log if part in s]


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
def raw(attributed=True, platform="meta", companies=0, **more):
    """A row of the grouped SQL (what the database answers before the API derives its figures)."""
    base = {"attributed": attributed, "platform": platform if attributed else None, "companies": companies, "active": companies,
            "trial_companies": companies, "paying_companies": 0, "trial_paying": 0, "payments": 0, "revenue": 0, "collected": 0,
            "first_order_revenue": 0, "days_sum": None, "days_n": 0, "staff_sum": 0, "due_7": 0, "act_7": 0, "due_30": 0, "act_30": 0}
    base.update(more)
    return base


def test_the_report_groups_by_campaign_and_totals_each_platform(make):
    rows = [raw(platform="google", campaign_id="9001", companies=3, active=2),
            raw(platform="meta", campaign_id="120001", companies=2),
            raw(platform="google", campaign_id="9002", companies=1, active=0),
            raw(platform="organic", campaign_id=None, companies=7, active=6)]
    client, db = make(report_rows=rows)
    r = client.get("/attribution/reports/ad-attribution")
    assert r.status_code == 200
    body = r.json()
    assert body["group_by"] == "campaign" and body["date_mode"] == "registration"
    assert [(x["platform"], x["campaign_id"], x["companies"], x["active"]) for x in body["data"]] == [
        ("organic", None, 7, 6), ("google", "9001", 3, 2), ("meta", "120001", 2, 2), ("google", "9002", 1, 0)]     # biggest first
    assert body["totals"] == {"google": 4, "meta": 2, "organic": 7}
    sql, params = db.statements("WITH pay AS")[0]
    assert "GROUP BY co.attributed, co.platform, co.campaign_id" in sql and "co.status = 1" in sql and params == {}


@pytest.mark.parametrize("group, columns", [("platform", ""), ("campaign", ", co.campaign_id"),
                                            ("adset", ", co.campaign_id, co.adset_id"), ("ad", ", co.campaign_id, co.adset_id, co.ad_id")])
def test_the_report_groups_by_the_chosen_level(make, group, columns):
    client, db = make()
    assert client.get(f"/attribution/reports/ad-attribution?group_by={group}").status_code == 200
    sql = [s for s, _ in db.log if "COUNT(*) AS companies" in s][0]
    assert sql.endswith(f"FROM co GROUP BY co.attributed, co.platform{columns}")


def test_the_registration_report_filters_the_owner_registration_day_in_india_with_parameters(make):
    client, db = make()
    r = client.get("/attribution/reports/ad-attribution?from=2026-12-01&to=2026-12-31")
    assert r.status_code == 200
    sql, params = [x for x in db.log if "COUNT(*) AS companies" in x[0]][0]
    assert "o.reg_day >= %(day_from)s AND o.reg_day <= %(day_to)s" in sql and "u.role_id = 1" in sql          # owners only
    assert "((u.created_at AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')::date AS reg_day" in sql
    assert "pay_in AS (SELECT * FROM pay)" in sql                                    # everything the companies ever paid
    assert params == {"day_from": date(2026, 12, 1), "day_to": date(2026, 12, 31)}
    assert "2026" not in sql and "'meta'" not in sql                                  # values go in as parameters


def test_the_payment_report_filters_the_payment_day_not_the_registration_day(make):
    client, db = make()
    r = client.get("/attribution/reports/ad-attribution?date_mode=payment&from=2026-12-01&to=2026-12-31")
    assert r.status_code == 200 and r.json()["date_mode"] == "payment"
    sql, params = [x for x in db.log if "COUNT(*) AS companies" in x[0]][0]
    assert "pay_in AS (SELECT * FROM pay WHERE pay_day >= %(day_from)s AND pay_day <= %(day_to)s)" in sql
    assert "WHERE p.org_id IS NOT NULL" in sql and "o.reg_day >=" not in sql          # a company counts whenever it registered
    assert "u.role_id = 1" in sql and params == {"day_from": date(2026, 12, 1), "day_to": date(2026, 12, 31)}


def test_without_dates_the_report_covers_all_time_in_both_modes(make):
    for mode in ("registration", "payment"):
        client, db = make()
        assert client.get(f"/attribution/reports/ad-attribution?date_mode={mode}").status_code == 200
        sql, params = [x for x in db.log if "COUNT(*) AS companies" in x[0]][0]
        assert params == {} and "%(day_from)s" not in sql


def test_revenue_is_net_of_gst_and_collected_includes_it_from_the_invoices_only(make):
    client, db = make()
    client.get("/attribution/reports/ad-attribution")
    sql = [s for s, _ in db.log if "COUNT(*) AS companies" in s][0]
    assert "SUM(base_amount) AS revenue" in sql and "SUM(total_amount) AS collected" in sql and "FROM gen_invoices gi" in sql
    assert "gen_payments" not in sql and "REFUNDED" not in sql                       # one invoice per payment; refunds are not tracked
    assert "ord.purchase_mode = 'new'" in sql and "ord.purchase_mode IS NULL AND NOT EXISTS" in sql       # first-order revenue


def test_only_owners_count_and_staff_are_only_used_for_the_staff_average(make):
    client, db = make()
    client.get("/attribution/reports/ad-attribution")
    sql = [s for s, _ in db.log if "COUNT(*) AS companies" in s][0]
    assert sql.count("u.role_id = 1") == 1 and "FROM owners o" in sql
    assert "s.role_id IN (2, 3) AND s.status = 1" in sql                              # the staff CTE feeds only SUM(co.staff)


def test_the_report_derives_every_figure_for_a_registration_cohort(make):
    rows = [raw(platform="meta", campaign_id="1", companies=4, active=3, trial_companies=4, paying_companies=2, trial_paying=2, payments=3,
                revenue="1000.50", collected="1180.01", first_order_revenue="600", days_sum=9, days_n=2, staff_sum=14,
                due_7=3, act_7=2, due_30=1, act_30=0)]
    mix = [{"attributed": True, "platform": "meta", "campaign_id": "1", "plan_name": "Core", "plan_payments": 2},
           {"attributed": True, "platform": "meta", "campaign_id": "1", "plan_name": "Prime", "plan_payments": 1}]
    client, _ = make(report_rows=rows, mix_rows=mix)
    row = client.get("/attribution/reports/ad-attribution").json()["data"][0]
    assert row["registered"] == 4 and row["trial_companies"] == 4 and row["paying_companies"] == 2 and row["trial_to_paid_pct"] == 50.0
    assert row["revenue"] == 1000.5                                                     # money: a number with two decimals
    assert row["collected"] == 1180.01 and row["first_order_revenue"] == 600.0 and row["payments"] == 3
    assert row["revenue_per_registered"] == 250.12                                      # revenue / registered companies
    assert row["avg_days_to_first_payment"] == 4.5 and row["avg_staff"] == 3.5
    assert (row["active_7"], row["active_7_of"], row["active_30"], row["active_30_of"]) == (2, 3, 0, 1)
    assert row["plan_mix"] == {"Core": 2, "Prime": 1}
    for money in ("revenue", "collected", "first_order_revenue", "revenue_per_registered"):
        assert isinstance(row[money], float) and row[money] == round(row[money], 2)


def test_in_payment_mode_the_registration_cohort_figures_are_none(make):
    rows = [raw(platform="google", companies=2, paying_companies=2, payments=3, revenue=500, collected=590, first_order_revenue=200,
                staff_sum=4, due_7=None, act_7=None, due_30=None, act_30=None)]
    client, _ = make(report_rows=rows)
    body = client.get("/attribution/reports/ad-attribution?group_by=platform&date_mode=payment").json()
    row = body["data"][0]
    assert row["companies"] == 2 and row["paying_companies"] == 2 and row["payments"] == 3 and row["revenue"] == 500.0
    for gone in ("registered", "trial_companies", "trial_to_paid_pct", "revenue_per_registered", "avg_days_to_first_payment",
                 "active_7", "active_7_of", "active_30", "active_30_of"):
        assert row[gone] is None, gone
    assert body["summary"]["registered"] is None


def test_a_row_without_companies_or_payments_gives_none_not_a_division_error(make):
    client, _ = make(report_rows=[raw(platform="other", companies=0)])
    row = client.get("/attribution/reports/ad-attribution").json()["data"][0]
    assert row["trial_to_paid_pct"] is None and row["revenue_per_registered"] is None and row["avg_days_to_first_payment"] is None
    assert row["avg_staff"] is None and row["plan_mix"] == {}


def test_coverage_says_how_many_companies_and_how_much_revenue_have_no_recorded_source(make):
    rows = [raw(platform="meta", campaign_id="1", companies=3, paying_companies=1, trial_paying=1, payments=1, revenue=300, collected=354),
            raw(platform="organic", companies=1, paying_companies=0),
            raw(attributed=False, companies=6, paying_companies=2, trial_paying=2, payments=2, revenue=700, collected=826)]
    mix = [{"attributed": False, "platform": None, "campaign_id": None, "plan_name": "Core", "plan_payments": 2},
           {"attributed": True, "platform": "meta", "campaign_id": "1", "plan_name": "Prime", "plan_payments": 1}]
    client, _ = make(report_rows=rows, mix_rows=mix)
    body = client.get("/attribution/reports/ad-attribution").json()
    assert [r["platform"] for r in body["data"]] == ["meta", "organic"]                # the unknown part is not a row
    assert body["totals"] == {"meta": 3, "organic": 1}
    assert body["coverage"] == {"companies": 10, "tracked": 4, "not_tracked": 6, "tracked_pct": 40.0,
                                "revenue": 1000.0, "revenue_not_tracked": 700.0, "revenue_tracked_pct": 30.0}
    assert body["summary"]["companies"] == 10 and body["summary"]["revenue"] == 1000.0 and body["summary"]["plan_mix"] == {"Core": 2, "Prime": 1}
    assert body["unattributed"]["companies"] == 6 and body["unattributed"]["revenue"] == 700.0 and body["unattributed"]["plan_mix"] == {"Core": 2}


def test_the_platform_filter_narrows_rows_and_totals_but_not_the_summary(make):
    rows = [raw(platform="meta", companies=2, revenue=100), raw(platform="google", companies=5, revenue=400)]
    client, _ = make(report_rows=rows)
    body = client.get("/attribution/reports/ad-attribution?group_by=platform&platform=google").json()
    assert [r["platform"] for r in body["data"]] == ["google"] and body["totals"] == {"google": 5}
    assert body["summary"]["companies"] == 7 and body["summary"]["revenue"] == 500.0


def test_payment_mode_lists_the_biggest_revenue_first(make):
    rows = [raw(platform="meta", companies=9, revenue=100), raw(platform="google", companies=1, revenue=900)]
    client, _ = make(report_rows=rows)
    body = client.get("/attribution/reports/ad-attribution?group_by=platform&date_mode=payment").json()
    assert [r["platform"] for r in body["data"]] == ["google", "meta"]


def test_active_at_7_and_30_days_needs_the_clickstream_table_and_the_rest_still_works_without_it(make):
    rows = [raw(platform="meta", companies=1, due_7=None, act_7=None, due_30=None, act_30=None)]
    client, db = make(report_rows=rows, fail_on="app_event", fail_exc=PgError('relation "app_event" does not exist', "42P01"))
    r = client.get("/attribution/reports/ad-attribution")
    assert r.status_code == 200 and r.json()["retention_available"] is False
    assert r.json()["data"][0]["active_7"] is None and "rollback" in db.events
    retry = [s for s, _ in db.log if "COUNT(*) AS companies" in s][-1]
    assert "app_event" not in retry and "NULL::int AS due_7" in retry
    client, db = make(report_rows=[raw(platform="meta", companies=1, due_7=1, act_7=1, due_30=0, act_30=0)])
    body = client.get("/attribution/reports/ad-attribution").json()
    assert body["retention_available"] is True and (body["data"][0]["active_7"], body["data"][0]["active_7_of"]) == (1, 1)
    sql = [s for s, _ in db.log if "COUNT(*) AS companies" in s][0]
    assert "o.status = 1 AND EXISTS (SELECT 1 FROM app_event ev WHERE ev.org_id = o.org_id AND ev.event_time >= o.reg_ts + interval '7 days')" in sql


def test_the_plan_mix_counts_the_payments_in_scope_per_plan(make):
    client, db = make()
    client.get("/attribution/reports/ad-attribution?date_mode=payment&from=2026-12-01&to=2026-12-31")
    sql, params = db.containing("AS plan_payments")[0]
    assert "FROM pay_in pi JOIN co ON co.org_id = pi.org_id" in sql and "pay_day >= %(day_from)s" in sql and "app_event" not in sql
    assert params["day_from"] == date(2026, 12, 1)


@pytest.mark.parametrize("query", ["group_by=ad;DROP", "group_by=users", "platform=tiktok", "from=yesterday", "to=2026-13-40",
                                   "from=2026-12-31&to=2026-12-01", "date_mode=lifetime", "date_mode="])
def test_a_bad_report_request_is_a_400_and_never_reaches_the_database(make, query):
    client, db = make()
    assert client.get(f"/attribution/reports/ad-attribution?{query}").status_code == 400 and db.log == []


def test_a_report_error_is_a_500_without_the_error_text(make):
    client, _ = make(fail_on="COUNT(*) AS companies")
    r = client.get("/attribution/reports/ad-attribution")
    assert r.status_code == 500 and "password" not in r.text


def test_the_old_report_response_keys_are_still_there(make):
    client, _ = make(report_rows=[raw(platform="meta", campaign_id="1", companies=2)])
    body = client.get("/attribution/reports/ad-attribution").json()
    assert {"success", "group_by", "data", "totals"} <= set(body) and {"platform", "campaign_id", "companies", "active"} <= set(body["data"][0])


@pytest.mark.parametrize("path", ["ad-attribution", "revenue-daily", "meta-events", "daily"])
def test_every_report_needs_an_operator_when_enforcement_is_on(monkeypatch, path):
    monkeypatch.setenv("OPERATOR_ENFORCE", "1")
    monkeypatch.setattr(A, "get_db_connection", lambda: pytest.fail("no database call without an operator"))
    app = FastAPI()
    app.include_router(A.router)
    assert TestClient(app).get(f"/attribution/reports/{path}").status_code in (401, 403)


# ── the Meta host names ─────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("source", ["apps.facebook.com", "Apps.Facebook.com", "l.facebook.com", "m.facebook.com", "instagram.com",
                                    "l.instagram.com", "facebook.com", "audience_network"])
def test_meta_app_promotion_hosts_map_to_meta_not_other(source):
    assert norm(referrer=f"utm_source={source}&utm_medium=paid")["platform"] == "meta"


def test_meta_app_promotion_blob_in_utm_content_is_not_stored_as_an_ad_id():
    blob = '{"app":123,"t":1700000000,"source":{"data":"abc","nonce":"xyz"}}'
    v = norm(referrer="utm_source=apps.facebook.com&utm_campaign=fb4a&utm_content=" + blob)
    assert v["platform"] == "meta" and v["campaign_id"] == "fb4a" and v["ad_id"] is None
    assert norm(referrer="utm_source=facebook&utm_content=340003")["ad_id"] == "340003"              # a real id is kept


# ── revenue per day ─────────────────────────────────────────────────────────────────────────────────────────────────────
def rev_row(day, platform, revenue, collected, payments=1, companies=1, first=0):
    return {"day": day, "platform": platform, "revenue": revenue, "collected": collected, "payments": payments,
            "paying_companies": companies, "first_order_revenue": first}


def test_the_revenue_series_fills_every_day_splits_by_source_and_rounds_money(make):
    rows = [rev_row(date(2026, 12, 22), "meta", "100.10", "118.12", first="100.10"),
            rev_row(date(2026, 12, 22), "unknown", "50.25", "59.30", payments=2),
            rev_row(date(2026, 12, 24), "google", "200", "236", first="200")]
    client, db = make(revenue_rows=rows)
    r = client.get("/attribution/reports/revenue-daily?from=2026-12-21&to=2026-12-25")
    assert r.status_code == 200
    body = r.json()
    assert [d["day"] for d in body["days"]] == ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"]
    assert body["date_mode"] == "registration" and body["days"][0]["revenue"] == 0 and body["days"][0]["payments"] == 0
    d22 = body["days"][1]
    assert d22["revenue"] == 150.35 and d22["collected"] == 177.42 and d22["payments"] == 3 and d22["paying_companies"] == 2
    assert d22["by_platform"] == {"meta": 100.1, "google": 0.0, "other": 0.0, "organic": 0.0, "unknown": 50.25}
    assert body["totals"]["revenue"] == 350.35 and body["totals"]["collected"] == 413.42 and body["totals"]["first_order_revenue"] == 300.1
    assert body["totals"]["by_platform"]["google"] == 200.0


def test_the_revenue_series_counts_by_registration_day_or_by_payment_day(make):
    client, db = make()
    client.get("/attribution/reports/revenue-daily?from=2026-12-01&to=2026-12-03")
    sql, params = db.containing("AS paying_companies")[0]
    assert "SELECT o.reg_day AS day" in sql and "GROUP BY o.reg_day" in sql and "p.pay_day >=" not in sql and "u.role_id = 1" in sql
    assert "SUM(p.base_amount) AS revenue" in sql and "SUM(p.total_amount) AS collected" in sql
    assert params == {"day_from": date(2026, 12, 1), "day_to": date(2026, 12, 3)} and "2026" not in sql
    client, db = make()
    client.get("/attribution/reports/revenue-daily?from=2026-12-01&to=2026-12-03&date_mode=payment")
    sql, _ = db.containing("AS paying_companies")[0]
    assert "SELECT p.pay_day AS day" in sql and "WHERE p.pay_day >= %(day_from)s AND p.pay_day <= %(day_to)s" in sql and "o.reg_day >=" not in sql


def test_the_revenue_series_defaults_to_30_days_and_rejects_bad_requests(make, monkeypatch):
    monkeypatch.setattr(A, "ist_today", lambda: date(2026, 12, 24))
    client, db = make()
    body = client.get("/attribution/reports/revenue-daily").json()
    assert body["to"] == "2026-12-24" and body["from"] == "2026-11-25" and len(body["days"]) == 30
    db.log.clear()
    for query in ("date_mode=nope", "from=2026-12-31&to=2026-12-01", "from=2025-01-01&to=2026-12-24", "from=x"):
        assert client.get(f"/attribution/reports/revenue-daily?{query}").status_code == 400
    assert db.log == []
    client, _ = make(fail_on="AS paying_companies")
    r = client.get("/attribution/reports/revenue-daily?from=2026-12-01&to=2026-12-03")
    assert r.status_code == 500 and "password" not in r.text


# ── Meta server events: health ──────────────────────────────────────────────────────────────────────────────────────────
def test_the_event_health_counts_each_status_by_event_and_shows_the_last_failure(make):
    rows = [{"status": "sent", "event_name": "Purchase", "n": 8, "value": "944.00"},
            {"status": "failed", "event_name": "Purchase", "n": 2, "value": "200"},
            {"status": "pending", "event_name": "Purchase", "n": 1, "value": None},
            {"status": "skipped", "event_name": "Purchase", "n": 3, "value": None}]
    err = {"event_name": "Purchase", "last_error": "(#100) Invalid\nparameter " + "x" * 400, "attempts": 3, "created_at": datetime(2026, 12, 24, 5, 30)}
    client, db = make(meta_rows=rows, meta_error=err, meta_sent=datetime(2026, 12, 24, 6, 0))
    r = client.get("/attribution/reports/meta-events?from=2026-12-01&to=2026-12-24")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True and body["note"] is None and body["total"] == 14
    assert body["counts"] == {"pending": 1, "sent": 8, "failed": 2, "skipped": 3} and body["sent_value"] == 944.0
    assert body["events"] == [{"event_name": "Purchase", "pending": 1, "sent": 8, "failed": 2, "skipped": 3}]
    assert body["last_error"]["message"].startswith("(#100) Invalid parameter") and len(body["last_error"]["message"]) == 300
    assert "\n" not in body["last_error"]["message"] and body["last_error"]["attempts"] == 3
    assert body["last_sent_at"] == "2026-12-24T06:00:00"
    sql, params = db.containing("GROUP BY status, event_name")[0]
    assert "created_at >= %(start)s AND created_at < %(end)s" in sql
    assert params["start"].isoformat() == "2026-12-01T00:00:00+05:30" and params["end"].isoformat() == "2026-12-25T00:00:00+05:30"    # India days


def test_the_event_health_without_the_table_is_zeros_and_a_note_never_an_error(make):
    client, db = make(fail_on="meta_event_log", fail_exc=PgError('relation "meta_event_log" does not exist', "42P01"))
    r = client.get("/attribution/reports/meta-events")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is False and body["total"] == 0 and body["counts"] == {"pending": 0, "sent": 0, "failed": 0, "skipped": 0}
    assert body["last_error"] is None and body["events"] == [] and "does not exist yet" in body["note"] and "rollback" in db.events


def test_another_event_health_database_error_is_a_500_without_the_error_text(make):
    client, db = make(fail_on="meta_event_log", fail_exc=PgError("password authentication failed", "28P01"))
    r = client.get("/attribution/reports/meta-events")
    assert r.status_code == 500 and "password" not in r.text
    client, _ = make()
    assert client.get("/attribution/reports/meta-events?from=2026-12-31&to=2026-12-01").status_code == 400


# ── the per-day report (Console > Growth) ────────────────────────────────────────────────────────────────────────────────
def day_row(day, registered, meta=0, google=0, other=0, organic=0, unknown=0, paying=0):
    return {"day": day, "registered": registered, "meta": meta, "google": google, "other": other, "organic": organic,
            "unknown": unknown, "paying": paying}


def test_the_daily_report_fills_every_day_with_zeros_and_adds_up_the_totals(make):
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
    assert params == {"day_from": date(2026, 12, 1), "day_to": date(2026, 12, 3)}
    assert "2026" not in sql


def test_the_daily_report_defaults_to_the_last_30_india_days(make, monkeypatch):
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
    drops = [l for l in lines if "DROP" in l and "DROP CONSTRAINT" not in l and ("meta_" in l or "attribution_platform" in l)]
    assert len(drops) == 5 and all(l.startswith("-- ") for l in drops)        # commented out: nothing runs
    assert not any("DROP" in l and "install_source" in l for l in lines)


def test_the_first_unused_meta_conversions_api_module_stays_gone():
    # the first module was removed on 2026-12-24; the Conversions API sender that exists now is services/meta_capi.py (its own tests)
    assert not (ROOT / "services" / "meta_events.py").exists()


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
