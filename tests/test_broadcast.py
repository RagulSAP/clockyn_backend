"""DB-free tests of the marketing broadcasts (core_functions/broadcast_functions.py, router/gen_broadcast.py, router/broadcast.py):
filter validation, the audience SQL builder, the state machine, the send pipeline with fakes, the scheduler with a fake clock,
the push status mapping, the inbox / read functions on a scripted cursor, image validation and the route / auth classification.
The same SQL runs against a real PostgreSQL in tests/test_broadcast_pg.py (skipped without a configured test database).
Run: python -m pytest tests/test_broadcast.py -q
"""
import asyncio
import io
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core_functions import auth_policy as P  # noqa: E402
from core_functions import broadcast_functions as bc  # noqa: E402
from core_functions import operator_auth  # noqa: E402
from utils import rate_limit  # noqa: E402
from router import broadcast as app_router  # noqa: E402
from router import gen_broadcast as op_router  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
TODAY = date(2026, 12, 13)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 64


def run(coro):
    return asyncio.run(coro)


def code(sql):
    return " ".join(sql.split())


# ═════════════════════════════════════════════════════════════════════════════ filter validation
class TestNormaliseFilters:
    def test_empty_means_active_organisations_and_nothing_else(self):
        for raw in (None, {}):
            assert bc.normalise_filters(raw) == {"org_status": "active"}

    def test_no_constraint_forms(self):
        raw = {"states": None, "districts": [], "pincodes": ["ALL"], "plan_states": ["all"], "plan_ids": ["ALL"],
               "business_categories": ["x", "ALL"], "install_sources": [], "app_versions": None, "platforms": ["ALL"],
               "has_gst": "any", "has_paid": "any", "referral": "any", "field_staff": "any", "only_with_device": False,
               "ends_within_days": None, "staff_min": "", "registered_from": None}
        assert bc.normalise_filters(raw) == {"org_status": "active"}

    def test_every_key_is_kept_in_canonical_form(self):
        raw = {"org_status": "Inactive", "states": [" TamilNadu ", "tamilnadu", "__none__"], "districts": ["TamilNadu|Chennai"],
               "pincodes": ["600001", "600001"], "plan_states": ["paid_active", "no_plan"], "plan_ids": [1, "2", 1],
               "ends_within_days": 7, "expired_within_days": "3", "registered_from": "2026-01-01", "registered_to": "2026-12-31",
               "registered_within_days": 30, "staff_min": 1, "staff_max": 50, "branches_min": 2,
               "business_categories": [" Retail ", "retail"], "has_gst": "YES", "has_paid": "no",
               "platforms": ["Android", "ios"], "only_with_device": True, "app_versions": ["2.0.0", "2.0.0"],
               "active_within_days": 5, "inactive_for_days": 9, "install_sources": ["Google_Play"], "referral": "referred",
               "field_staff": "yes", "include_org_ids": ["a", "b"], "exclude_org_ids": ["c"]}
        out = bc.normalise_filters(raw)
        assert out == {"org_status": "inactive", "states": ["tamilnadu", "__none__"], "districts": ["tamilnadu|chennai"],
                       "pincodes": ["600001"], "plan_states": ["paid_active", "no_plan"], "plan_ids": [1, 2],
                       "ends_within_days": 7, "expired_within_days": 3, "registered_from": "2026-01-01",
                       "registered_to": "2026-12-31", "registered_within_days": 30, "staff_min": 1, "staff_max": 50,
                       "branches_min": 2, "business_categories": ["retail"], "has_gst": "yes", "has_paid": "no",
                       "platforms": ["android", "ios"], "only_with_device": True, "app_versions": ["2.0.0"],
                       "active_within_days": 5, "inactive_for_days": 9, "install_sources": ["google_play"],
                       "referral": "referred", "field_staff": "yes", "include_org_ids": ["a", "b"], "exclude_org_ids": ["c"]}
        assert bc.normalise_filters(out) == out                                    # idempotent
        json.dumps(out)                                                            # JSON-able (stored in a jsonb column)

    def test_unknown_keys_are_ignored(self):
        assert bc.normalise_filters({"colour": "red", "states": ["a"]}) == {"org_status": "active", "states": ["a"]}

    @pytest.mark.parametrize("raw", [
        "text", [], 5,
        {"org_status": "maybe"}, {"states": "tamilnadu"}, {"states": [5]}, {"states": ["a" * 201]}, {"states": ["a\x00"]},
        {"states": ["x"] * 501}, {"plan_states": ["gold"]}, {"plan_states": "paid_active"}, {"plan_ids": ["abc"]},
        {"plan_ids": [True]}, {"plan_ids": [-1]}, {"platforms": ["windows"]}, {"has_gst": "maybe"}, {"has_paid": 1},
        {"referral": "x"}, {"field_staff": "x"}, {"only_with_device": "yes"}, {"only_with_device": 1},
        {"ends_within_days": -1}, {"ends_within_days": 99999}, {"expired_within_days": 0}, {"registered_within_days": True},
        {"active_within_days": 1.5}, {"staff_min": "x"}, {"staff_min": 5, "staff_max": 2},
        {"registered_from": "13/12/2026"}, {"registered_from": "2026-13-45"}, {"registered_from": 20261201},
        {"registered_from": "2026-12-31", "registered_to": "2026-01-01"},
        {"include_org_ids": [1]}, {"app_versions": ["v" * 41]},
    ])
    def test_invalid_filters_are_refused(self, raw):
        with pytest.raises(bc.FilterError):
            bc.normalise_filters(raw)

    def test_clean_audience_turns_errors_into_http_400(self):
        assert bc.clean_audience(None, None) == ("admins", {"org_status": "active"})
        assert bc.clean_audience(" Everyone ", {}) == ("everyone", {"org_status": "active"})
        for role, filters in (("bosses", {}), ("admins", {"org_status": "x"}), ("admins", [])):
            with pytest.raises(HTTPException) as e:
                bc.clean_audience(role, filters)
            assert e.value.status_code == 400


# ═════════════════════════════════════════════════════════════════════════════ content validation
class TestContent:
    def test_title_body_limits(self):
        assert bc.clean_title("  Hi  ") == "Hi" and bc.clean_title("t" * 100) == "t" * 100
        assert bc.clean_body("b" * 1000) == "b" * 1000
        for call, value in ((bc.clean_title, "t" * 101), (bc.clean_title, "  "), (bc.clean_title, None), (bc.clean_title, 5),
                            (bc.clean_body, "b" * 1001), (bc.clean_body, ""), (bc.clean_body, None)):
            with pytest.raises(HTTPException) as e:
                call(value)
            assert e.value.status_code == 400
        assert bc.clean_title("a\x00b") == "ab"                                        # NUL cannot be stored by PostgreSQL

    def test_link_url_is_https_only_and_at_most_500_characters(self):
        assert bc.clean_link_url(None) is None and bc.clean_link_url("  ") is None
        assert bc.clean_link_url(" https://clockyn.com/offer?x=1 ") == "https://clockyn.com/offer?x=1"
        assert bc.clean_link_url("HTTPS://Clockyn.com") == "HTTPS://Clockyn.com"
        ok = "https://clockyn.com/" + "a" * 480
        assert bc.clean_link_url(ok) == ok
        for bad in ("http://clockyn.com", "javascript:alert(1)", "https://", "https://localhost", "ftp://x.com", "clockyn.com",
                    "https://clock yn.com", "https://clockyn.com/a\nb", "https://clockyn.com/" + "a" * 481, "//clockyn.com", 5):
            with pytest.raises(HTTPException) as e:
                bc.clean_link_url(bad)
            assert e.value.status_code == 400, bad

    def test_link_label_limit(self):
        assert bc.clean_link_label("x" * 60) == "x" * 60 and bc.clean_link_label("") is None
        with pytest.raises(HTTPException):
            bc.clean_link_label("x" * 61)

    def test_image_key_must_be_one_the_upload_returned(self):
        good = "broadcast_images/0b1f6a3e-5d2c-4c9a-8a47-1f3c5b7d9e21.png"
        assert bc.clean_image_key(good) == good and bc.clean_image_key(None) is None and bc.clean_image_key("") is None
        for bad in ("documents/0b1f6a3e-5d2c-4c9a-8a47-1f3c5b7d9e21.png", "broadcast_images/../x.png", "broadcast_images/abc.png",
                    "broadcast_images/0b1f6a3e-5d2c-4c9a-8a47-1f3c5b7d9e21.exe", "https://evil.test/x.png", 5):
            with pytest.raises(HTTPException) as e:
                bc.clean_image_key(bad)
            assert e.value.status_code == 400, bad

    def test_scheduled_at_parsing(self):
        assert bc.parse_scheduled_at("2026-12-14T10:00:00Z") == datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
        assert bc.parse_scheduled_at("2026-12-14T10:00:00+05:30") == datetime(2026, 12, 14, 4, 30, tzinfo=UTC)
        assert bc.parse_scheduled_at("2026-12-14T10:00:00") == datetime(2026, 12, 14, 4, 30, tzinfo=UTC)      # no offset = IST
        for bad in (None, "", "tomorrow", "2026-13-01T00:00:00Z", 5):
            with pytest.raises(HTTPException) as e:
                bc.parse_scheduled_at(bad)
            assert e.value.status_code == 400

    def test_push_text_helpers(self):
        assert bc.push_body("short") == "short"
        assert bc.push_body("x" * 180) == "x" * 180
        cut = bc.push_body("y" * 181)
        assert cut == "y" * 180 + "…"
        assert bc.image_content_type("broadcast_images/a.jpg") == "image/jpeg" and bc.image_content_type("k.webp") == "image/webp"
        assert bc.image_content_type("k.exe") is None and bc.image_content_type(None) is None

    @pytest.mark.parametrize("tokens, accepted, expected", [(0, 0, "no_device"), (0, 3, "no_device"), (1, 1, "sent"), (2, 1, "sent"),
                                                            (2, 2, "sent"), (1, 0, "failed"), (3, 0, "failed")])
    def test_push_status_mapping(self, tokens, accepted, expected):
        assert bc.push_status_for(tokens, accepted) == expected


# ═════════════════════════════════════════════════════════════════════════════ audience SQL builder
def build(role="admins", filters=None, mode="recipients", today=TODAY):
    return bc.build_audience_query(role, filters, today, mode)


class TestAudienceSql:
    def test_the_placeholders_always_match_the_parameters(self):
        every = {"states": ["a", "__none__"], "districts": ["a|b"], "pincodes": ["600001"], "plan_states": list(bc.PLAN_STATES),
                 "plan_ids": [1, 2], "ends_within_days": 3, "expired_within_days": 4, "registered_from": "2026-01-01",
                 "registered_to": "2026-02-01", "registered_within_days": 5, "staff_min": 1, "staff_max": 9, "branches_min": 2,
                 "business_categories": ["x"], "has_gst": "yes", "has_paid": "no", "platforms": ["android"],
                 "only_with_device": True, "app_versions": ["1.0"], "active_within_days": 2, "install_sources": ["s"],
                 "referral": "referred", "field_staff": "yes", "include_org_ids": ["o1"], "exclude_org_ids": ["o2"]}
        for role in bc.AUDIENCE_ROLES:
            for mode in bc.AUDIENCE_MODES:
                for filters in ({}, every, {**every, "active_within_days": None, "inactive_for_days": 3}):
                    sql, params = build(role, filters, mode)
                    assert sql.count("%s") == len(params), (role, mode)
                    assert "%" not in sql.replace("%s", "")

    def test_defaults_active_orgs_and_eligible_users_only(self):
        sql, params = build("admins", {})
        sql = code(sql)
        assert "COALESCE(o.status, 1) = 1" in sql and params == []
        assert "(r.user_status = 1 OR (r.org_status NOT IN (1, 2) AND r.user_status = 0))" in sql          # never user status 2, never a soft-deleted organisation
        assert "JOIN users u ON u.org_id = g.org_id AND u.role_id = 1" in sql and "u.parent_id" not in sql   # admins only
        assert sql.startswith("WITH org AS (") and "SELECT r.user_id, r.org_id, r.role_id, r.org_name FROM rec r WHERE" in sql

    @pytest.mark.parametrize("role, staff_roles", [("admins", None), ("admins_managers", [2]), ("everyone", [2, 3])])
    def test_audience_role_selects_the_roles(self, role, staff_roles):
        sql, params = build(role, {})
        if staff_roles is None:
            assert "u.parent_id" not in sql and params == []
        else:
            assert "JOIN users u ON u.parent_id = g.org_id AND u.role_id = ANY(%s)" in code(sql) and params == [staff_roles]

    @pytest.mark.parametrize("status, fragment", [("active", "COALESCE(o.status, 1) = 1"), ("inactive", "COALESCE(o.status, 1) NOT IN (1, 2)")])
    def test_org_status(self, status, fragment):
        assert fragment in code(build("admins", {"org_status": status})[0])

    def test_org_status_all_has_no_status_condition(self):
        assert "COALESCE(o.status, 1)" not in code(build("admins", {"org_status": "all"})[0]).replace("COALESCE(o.status, 1) AS org_status", "")

    def test_all_empty_and_missing_add_no_condition(self):
        base = build("admins", {})
        for filters in ({"states": ["ALL"]}, {"states": []}, {"states": None}, {"plan_states": ["ALL"]}, {"app_versions": []}):
            assert build("admins", filters) == base

    def test_states_use_the_normalised_key_and_none_means_not_provided(self):
        sql, params = build("admins", {"states": ["Tamilnadu", "kerala"]})
        assert "regexp_replace(lower(COALESCE(o.state, '')), '[[:space:][:punct:]]+', '', 'g') = ANY(%s)" in code(sql)
        assert params == [["tamilnadu", "kerala"]]
        sql, params = build("admins", {"states": ["__none__"]})
        assert code(sql).count("regexp_replace(lower(COALESCE(o.state, '')), '[[:space:][:punct:]]+', '', 'g') = ''") == 1
        assert params == [] and "ANY(%s)" not in code(sql)                            # nothing but the "not provided" test
        sql, params = build("admins", {"states": ["kerala", "__none__"]})
        assert " OR " in code(sql) and "= ''" in code(sql) and params == [["kerala"]]    # "__none__" is never sent as a value

    def test_districts_and_pincodes(self):
        sql, params = build("admins", {"districts": ["bihar|aurangabad", "__none__"], "pincodes": ["600001", "__none__"]})
        sql = code(sql)
        assert "(regexp_replace(lower(COALESCE(o.state, '')), '[[:space:][:punct:]]+', '', 'g') || '|' || " in sql
        assert "COALESCE(NULLIF(o.pincode, 0)::bigint::text, '') = ANY(%s)" in sql and "COALESCE(NULLIF(o.pincode, 0)::bigint::text, '') = ''" in sql
        assert params == [["bihar|aurangabad"], ["600001"]]

    def test_plan_states(self):
        sql, params = build("admins", {"plan_states": ["paid_active", "paid_expired", "trial_active", "trial_expired", "no_plan"]})
        sql = code(sql)
        assert "LEFT JOIN LATERAL (SELECT s.id, s.plan_id, s.status, s.end_date FROM subscription s WHERE s.org_id = o.org_id " \
               "ORDER BY s.created_at DESC, s.id DESC LIMIT 1) sub ON true" in sql                      # the LATEST subscription
        assert "COALESCE(sub.status = 'ACTIVE' AND sub.end_date >= %s, false) AS paid_active" in sql    # ACTIVE and not past its end date
        assert "LEFT JOIN free_trial ft ON ft.org_id = o.org_id" in sql
        assert "pa.paid_active" in sql and "(sub.id IS NOT NULL AND NOT pa.paid_active)" in sql
        assert "(NOT pa.paid_active AND COALESCE(ft.end_date >= %s, false))" in sql
        assert "(NOT pa.paid_active AND COALESCE(ft.end_date < %s, false))" in sql
        assert "(sub.id IS NULL AND ft.id IS NULL)" in sql
        assert params == [TODAY, TODAY, TODAY]                                                         # IST today, never a client value

    def test_plan_ids_ends_and_expired_windows(self):
        sql, params = build("admins", {"plan_ids": [3, 4]})
        assert "sub.plan_id = ANY(%s)" in code(sql) and params == [TODAY, [3, 4]] and "free_trial" not in sql
        sql, params = build("admins", {"ends_within_days": 7})
        assert params == [TODAY, TODAY + timedelta(days=7), TODAY, TODAY + timedelta(days=7)]
        sql, params = build("admins", {"expired_within_days": 5})
        first = TODAY - timedelta(days=5)
        assert params == [TODAY, first, TODAY, first, TODAY]

    def test_registered_dates_are_ist_dates(self):
        sql, params = build("admins", {"registered_from": "2026-12-01", "registered_to": "2026-12-31", "registered_within_days": 3})
        assert code(sql).count("(o.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Kolkata')::date") == 3
        assert params == [date(2026, 12, 1), date(2026, 12, 31), TODAY - timedelta(days=3)]

    def test_staff_and_branches(self):
        sql, params = build("admins", {"staff_min": 2, "staff_max": 9, "branches_min": 3})
        sql = code(sql)
        assert "SELECT COUNT(*) AS n FROM users s WHERE s.parent_id = o.org_id AND s.role_id IN (2, 3) AND s.status = 1" in sql
        assert "SELECT COUNT(*) AS n FROM branch_info b WHERE b.org_id = o.org_id" in sql
        assert "COALESCE(sc.n, 0) >= %s" in sql and "COALESCE(sc.n, 0) <= %s" in sql and "COALESCE(bc.n, 0) >= %s" in sql
        assert params == [2, 9, 3]

    def test_lookups_in_other_tables(self):
        sql, params = build("admins", {"business_categories": ["retail"], "install_sources": ["meta_ad"], "has_gst": "yes",
                                       "has_paid": "yes", "referral": "referred"})
        sql = code(sql)
        assert "company_additional_info c WHERE c.org_id = o.org_id AND lower(btrim(c.business_category)) = ANY(%s)" in sql
        assert "users a WHERE a.org_id = o.org_id AND a.role_id = 1 AND lower(btrim(a.install_source)) = ANY(%s)" in sql
        assert "COALESCE(btrim(o.org_gst), '') <> ''" in sql
        assert "gen_payments p WHERE p.org_id = o.org_id AND p.status = 'PAID'" in sql
        assert "referral x WHERE x.referred_org_id = o.org_id" in sql
        assert params == [["retail"], ["meta_ad"]]
        no = code(build("admins", {"has_gst": "no", "has_paid": "no", "referral": "not_referred"})[0])
        assert "COALESCE(btrim(o.org_gst), '') = ''" in no and "NOT EXISTS (SELECT 1 FROM gen_payments" in no.replace("NOT EXISTS", "NOT EXISTS") or \
            "NOT EXISTS (SELECT 1 FROM gen_payments p" in no
        assert "NOT EXISTS (SELECT 1 FROM referral x" in no

    def test_activity_windows_are_ist_midnights_as_parameters(self):
        _sql, params = build("admins", {"active_within_days": 3})
        assert params == [datetime(2026, 12, 10, 0, 0, tzinfo=bc.IST)]
        sql, params = build("admins", {"inactive_for_days": 1})
        assert "NOT EXISTS (SELECT 1 FROM app_event e WHERE e.org_id = o.org_id AND e.event_time >= %s)" in code(sql)
        assert params == [datetime(2026, 12, 12, 0, 0, tzinfo=bc.IST)]

    def test_recipient_level_filters(self):
        sql, params = build("everyone", {"platforms": ["ios"], "only_with_device": True, "app_versions": ["2.0.0"], "field_staff": "yes"})
        sql = code(sql)
        assert "EXISTS (SELECT 1 FROM user_push_tokens t WHERE t.user_id = r.user_id AND lower(t.platform) = ANY(%s))" in sql
        assert "(EXISTS (SELECT 1 FROM user_push_tokens t WHERE t.user_id = r.user_id) OR r.legacy_token)" in sql
        assert "(SELECT e.app_version FROM app_event e WHERE e.user_id = r.user_id AND e.app_version IS NOT NULL ORDER BY e.event_time DESC LIMIT 1) = ANY(%s)" in sql
        assert "(r.role_id <> 3 OR r.is_field_staff = 1)" in sql
        assert params == [[2, 3], ["ios"], ["2.0.0"]]
        assert "(r.role_id <> 3 OR COALESCE(r.is_field_staff, 0) = 0)" in code(build("everyone", {"field_staff": "no"})[0])

    def test_include_and_exclude_org_ids(self):
        sql, params = build("admins", {"include_org_ids": ["a", "b"], "exclude_org_ids": ["c"]})
        assert "o.org_id = ANY(%s)" in code(sql) and "NOT (o.org_id = ANY(%s))" in code(sql)
        assert params == [["a", "b"], ["c"]]

    def test_modes(self):
        count = code(build("everyone", {}, "count")[0])
        for needle in ("COUNT(DISTINCT r.org_id) AS organizations", "COUNT(*) AS recipients", "AS with_device", "AS without_device",
                       "AS role_1", "AS role_2", "AS role_3", "AS android", "AS ios"):
            assert needle in count
        sample = code(build("admins", {}, "sample")[0])
        assert "SELECT DISTINCT r.org_name FROM rec r WHERE" in sample and sample.endswith("ORDER BY r.org_name LIMIT 5")
        with pytest.raises(ValueError):
            build("admins", {}, "everything")
        with pytest.raises(HTTPException):
            build("nobody", {})
        with pytest.raises(bc.FilterError):
            build("admins", {"org_status": "x"})

    HOSTILE = ["x'); DROP TABLE broadcast; --", "' OR '1'='1", "a%s", "\\", "1; SELECT pg_sleep(10)", "\"; --", "$$ x $$"]

    @pytest.mark.parametrize("key", ["states", "districts", "pincodes", "business_categories", "install_sources", "app_versions",
                                     "include_org_ids", "exclude_org_ids"])
    def test_values_are_always_parameters_never_part_of_the_sql_text(self, key):
        clean_sql, _ = build("everyone", {key: ["harmless"]}, "count")
        for value in self.HOSTILE:
            sql, params = build("everyone", {key: [value]}, "count")
            assert sql == clean_sql                                                    # the text does not depend on the value
            assert not any(part in sql for part in ("DROP", "pg_sleep", "OR '1'")) and sql.count("%s") == len(params)
            assert any(isinstance(p, list) and p and p[0] in (value, value.lower(), value.strip()) for p in params), (key, value)

    def test_lists_never_reach_the_database_empty(self):
        """`= ANY(ARRAY[])` has no type in PostgreSQL: an empty list must be dropped by the validation, never sent."""
        for filters in ({"states": [""]}, {"districts": ["  "]}, {"business_categories": [" "]}):
            sql, params = build("admins", filters)
            assert all(not (isinstance(p, list) and not p) for p in params)


# ═════════════════════════════════════════════════════════════════════════════ state machine
def row(**kw):
    base = {"broadcast_id": "b1", "title": "T", "body": "B", "image_key": None, "link_url": None, "link_label": None,
            "audience_role": "admins", "filters": {"org_status": "active"}, "status": "scheduled",
            "scheduled_at": NOW + timedelta(hours=2), "send_count": 0}
    base.update(kw)
    return base


KEY1 = "broadcast_images/0b1f6a3e-5d2c-4c9a-8a47-1f3c5b7d9e21.png"
KEY2 = "broadcast_images/1c2f6a3e-5d2c-4c9a-8a47-1f3c5b7d9e22.jpg"


class TestStateMachine:
    def test_create_now_is_due_immediately_and_starts_in_the_background(self):
        assert bc.plan_create("now", None, NOW) == (NOW, True)
        assert bc.plan_create(" NOW ", "ignored", NOW) == (NOW, True)

    def test_create_schedule_needs_a_time_at_least_a_minute_ahead(self):
        later = (NOW + timedelta(minutes=1)).isoformat()
        assert bc.plan_create("schedule", later, NOW) == (NOW + timedelta(minutes=1), False)
        for bad in (None, (NOW + timedelta(seconds=59)).isoformat(), (NOW - timedelta(hours=1)).isoformat(),
                    (NOW + timedelta(days=400)).isoformat(), "garbage"):
            with pytest.raises(HTTPException) as e:
                bc.plan_create("schedule", bad, NOW)
            assert e.value.status_code == 400
        for mode in (None, "later", ""):
            with pytest.raises(HTTPException):
                bc.plan_create(mode, None, NOW)

    def test_sending_cannot_be_edited(self):
        with pytest.raises(HTTPException) as e:
            bc.plan_update(row(status="sending"), {"title": "x"}, NOW)
        assert e.value.status_code == 409

    def test_edit_scheduled_changes_fields_and_keeps_status(self):
        plan = bc.plan_update(row(), {"title": " New ", "link_url": "https://clockyn.com/a", "link_label": "Go"}, NOW)
        assert plan.fields == {"title": "New", "link_url": "https://clockyn.com/a", "link_label": "Go"}
        assert plan.start is None and not plan.check_audience and not plan.reset_recipients

    def test_edit_without_a_real_change_is_a_noop(self):
        assert bc.plan_update(row(), {"title": "T", "body": "B"}, NOW).fields == {}
        assert bc.plan_update(row(status="sent", send_count=1), {"title": "T"}, NOW).start is None

    def test_removing_or_replacing_the_picture_marks_the_old_one_for_deletion(self):
        plan = bc.plan_update(row(image_key=KEY1), {"image_key": None}, NOW)
        assert plan.fields == {"image_key": None} and plan.drop_image_key == KEY1
        plan = bc.plan_update(row(image_key=KEY1), {"image_key": KEY2}, NOW)
        assert plan.fields == {"image_key": KEY2} and plan.drop_image_key == KEY1
        assert bc.plan_update(row(image_key=KEY1), {"image_key": KEY1}, NOW).drop_image_key is None
        assert bc.plan_update(row(image_key=None), {"image_key": KEY2}, NOW).drop_image_key is None

    def test_dropping_the_link_drops_its_label(self):
        plan = bc.plan_update(row(link_url="https://clockyn.com/x", link_label="Go"), {"link_url": None}, NOW)
        assert plan.fields == {"link_url": None, "link_label": None}

    def test_edit_validates_the_merged_content(self):
        for patch in ({"title": ""}, {"body": "x" * 1001}, {"link_url": "http://x.com"}, {"image_key": "documents/a.png"},
                      {"audience_role": "nobody"}, {"filters": {"org_status": "x"}}, {"send_mode": "later"}):
            with pytest.raises(HTTPException) as e:
                bc.plan_update(row(), patch, NOW)
            assert e.value.status_code == 400, patch

    def test_edit_scheduled_audience_needs_recipients_check(self):
        plan = bc.plan_update(row(), {"filters": {"states": ["kerala"]}}, NOW)
        assert plan.fields["filters"] == {"org_status": "active", "states": ["kerala"]} and plan.check_audience
        assert plan.audience == ("admins", {"org_status": "active", "states": ["kerala"]})
        plan = bc.plan_update(row(status="cancelled"), {"audience_role": "everyone"}, NOW)
        assert plan.fields == {"audience_role": "everyone"} and not plan.check_audience          # not going to be sent

    def test_send_now_from_every_unsent_status(self):
        for status in ("scheduled", "missed", "cancelled"):
            plan = bc.plan_update(row(status=status), {"send_mode": "now"}, NOW)
            assert plan.fields == {"status": "scheduled", "scheduled_at": NOW} and plan.start == "send_now" and plan.check_audience

    def test_schedule_and_reschedule(self):
        when = NOW + timedelta(hours=5)
        for status in ("scheduled", "missed", "cancelled"):
            plan = bc.plan_update(row(status=status), {"send_mode": "schedule", "scheduled_at": when.isoformat()}, NOW)
            assert plan.fields == {"status": "scheduled", "scheduled_at": when} and plan.start is None and plan.check_audience
        plan = bc.plan_update(row(), {"scheduled_at": when.isoformat()}, NOW)                         # only the time: still scheduled
        assert plan.fields == {"status": "scheduled", "scheduled_at": when}
        keep = bc.plan_update(row(), {"send_mode": "schedule"}, NOW)                                  # the existing future time is kept
        assert keep.fields == {"status": "scheduled", "scheduled_at": NOW + timedelta(hours=2)}

    def test_schedule_errors(self):
        with pytest.raises(HTTPException):                                                            # a missed message needs a NEW time
            bc.plan_update(row(status="missed", scheduled_at=NOW - timedelta(hours=9)), {"send_mode": "schedule"}, NOW)
        with pytest.raises(HTTPException):
            bc.plan_update(row(status="cancelled"), {"scheduled_at": (NOW + timedelta(hours=3)).isoformat()}, NOW)   # needs send_mode
        with pytest.raises(HTTPException):
            bc.plan_update(row(), {"send_mode": "schedule", "scheduled_at": (NOW + timedelta(seconds=5)).isoformat()}, NOW)

    def test_edit_of_a_sent_message_resends_to_the_same_recipients(self):
        plan = bc.plan_update(row(status="sent", send_count=1, last_sent_at=NOW), {"title": "Fixed typo"}, NOW)
        assert plan.start == "resend" and plan.reset_recipients and not plan.check_audience
        assert plan.fields == {"title": "Fixed typo", "status": "sending", "send_started_at": NOW, "push_sent": 0, "push_failed": 0,
                               "no_device": 0}
        assert "scheduled_at" not in plan.fields and "audience_role" not in plan.fields

    def test_a_sent_message_without_a_real_change_resends_only_when_asked(self):
        sent = row(status="sent", send_count=2)
        for patch in ({}, {"title": "T"}, {"send_mode": "now"}, {"resend": False}, {"audience_role": "admins"},
                      {"filters": {"org_status": "active"}}):
            plan = bc.plan_update(sent, patch, NOW)
            assert plan.start is None and plan.fields == {} and not plan.reset_recipients, patch
        forced = bc.plan_update(sent, {"resend": True}, NOW)
        assert forced.start == "resend" and forced.reset_recipients and forced.fields["status"] == "sending"

    def test_a_sent_message_keeps_its_audience_and_cannot_be_scheduled(self):
        sent = row(status="sent", send_count=1)
        for patch in ({"audience_role": "everyone"}, {"filters": {"states": ["kerala"]}}):
            with pytest.raises(HTTPException) as e:
                bc.plan_update(sent, patch, NOW)
            assert e.value.status_code == 400
        with pytest.raises(HTTPException) as e:
            bc.plan_update(sent, {"send_mode": "schedule", "scheduled_at": (NOW + timedelta(hours=3)).isoformat()}, NOW)
        assert e.value.status_code == 400


# ═════════════════════════════════════════════════════════════════════════════ a scripted database
class Cur:
    def __init__(self, conn):
        self.conn, self.rows, self.rowcount = conn, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        text = code(sql)
        self.conn.log.append((text, params))
        for needle, result in self.conn.script:
            if needle in text:
                rows, count = result(text, params) if callable(result) else result
                self.rows, self.rowcount = list(rows), count
                return
        self.rows, self.rowcount = [], 0

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


class Conn:
    def __init__(self, script=()):
        self.script, self.log = list(script), []

    def cursor(self, **kw):
        return Cur(self)

    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def scripted(monkeypatch):
    """`bc._run` hands the function a scripted connection instead of a pooled one."""
    holder = {}

    def install(script=()):
        conn = Conn(script)
        holder["conn"] = conn
        monkeypatch.setattr(bc, "_run", lambda what, fn, **kw: fn(conn))
        return conn
    return install


class TestScriptedSql:
    def test_claim_uses_skip_locked_and_the_cutoffs_are_parameters(self, scripted):
        conn = scripted([("UPDATE broadcast SET status = 'sending'", ([{"broadcast_id": "b1"}], 1))])
        got = bc.claim_sync(conn, NOW)
        sql, params = conn.log[0]
        assert got == {"broadcast_id": "b1"}
        assert "WHERE id = ( SELECT id FROM broadcast" in sql and "FOR UPDATE SKIP LOCKED" in sql and sql.rstrip().endswith("RETURNING *")
        assert "AND broadcast_id =" not in sql
        assert params["now"] == NOW and params["late"] == NOW - timedelta(hours=6) and params["stale"] == NOW - timedelta(minutes=10)
        conn.log.clear()
        bc.claim_sync(conn, NOW, "b9")
        assert "AND broadcast_id = %(bid)s" in conn.log[0][0] and conn.log[0][1]["bid"] == "b9"

    def test_late_hours_come_from_the_environment(self, scripted, monkeypatch):
        conn = scripted()
        monkeypatch.setenv("BROADCAST_MAX_LATE_HOURS", "1.5")
        bc.mark_missed_sync(conn, NOW)
        sql, params = conn.log[0]
        assert "SET status = 'missed'" in sql and "status = 'scheduled'" in sql and "scheduled_at < %s" in sql
        assert params == (NOW, NOW - timedelta(hours=1.5))
        bc.claim_sync(conn, NOW)
        assert conn.log[1][1]["late"] == NOW - timedelta(hours=1.5)
        for bad in ("", "abc", "0", "-3"):
            monkeypatch.setenv("BROADCAST_MAX_LATE_HOURS", bad)
            assert bc.max_late_hours() == 6.0
        monkeypatch.delenv("BROADCAST_MAX_LATE_HOURS")
        assert bc.max_late_hours() == 6.0

    def test_inbox_maps_rows_and_pages(self, scripted, monkeypatch):
        monkeypatch.setattr(bc, "_s3_presign", lambda key: f"https://s3.test/{key}" if key else None)
        rows = [{"id": 30, "read_at": None, "created_at": NOW, "broadcast_id": "b3", "title": "C", "body": "c", "image_key": KEY1,
                 "link_url": "https://clockyn.com", "link_label": "Go", "last_sent_at": NOW + timedelta(days=1), "send_count": 2},
                {"id": 20, "read_at": NOW, "created_at": NOW, "broadcast_id": "b2", "title": "B", "body": "b", "image_key": None,
                 "link_url": None, "link_label": None, "last_sent_at": None, "send_count": 1},
                {"id": 10, "read_at": None, "created_at": NOW, "broadcast_id": "b1", "title": "A", "body": "a", "image_key": None,
                 "link_url": None, "link_label": None, "last_sent_at": NOW, "send_count": 1}]
        conn = scripted([("FROM broadcast_recipient r JOIN broadcast b", (rows, 0))])
        out = run(bc.app_inbox("u1", "o1", 2, 40))
        sql, params = conn.log[0]
        assert "r.user_id = %s AND r.org_id = %s" in sql and "b.deleted_at IS NULL AND b.status IN ('sending', 'sent')" in sql
        assert "AND r.id < %s" in sql and "ORDER BY r.id DESC LIMIT %s" in sql and params == ["u1", "o1", 40, 3]
        assert [i["broadcast_id"] for i in out["items"]] == ["b3", "b2"] and out["next_before_id"] == 20          # a third row exists
        assert out["items"][0] == {"broadcast_id": "b3", "title": "C", "body": "c", "image_url": f"https://s3.test/{KEY1}",
                                   "link_url": "https://clockyn.com", "link_label": "Go", "sent_at": "2026-12-14T10:00:00Z",
                                   "edited": True, "read": False}
        assert out["items"][1]["read"] is True and out["items"][1]["edited"] is False
        assert out["items"][1]["sent_at"] == "2026-12-13T10:00:00Z"                                              # not sent yet: the row's time
        last = run(bc.app_inbox("u1", "o1", 3, None))
        assert last["next_before_id"] is None and len(last["items"]) == 3

    def test_inbox_validates_ids(self):
        for user, org in (("", "o"), ("u", ""), ("  ", "o")):
            with pytest.raises(HTTPException) as e:
                run(bc.app_inbox(user, org))
            assert e.value.status_code == 400

    def test_unread_count_and_read_functions(self, scripted):
        conn = scripted([("SELECT COUNT(*) AS n FROM broadcast_recipient", ([{"n": 3}], 1)),
                         ("UPDATE broadcast_recipient r SET read_at = COALESCE", ([{"id": 1}], 1)),
                         ("AND r.read_at IS NULL AND b.deleted_at IS NULL", ([], 4))])
        assert run(bc.app_unread_count("u", "o")) == {"unread": 3}
        assert "r.read_at IS NULL AND b.deleted_at IS NULL AND b.status IN ('sending', 'sent')" in conn.log[0][0]
        assert run(bc.app_mark_read(bc.AppReadRequest(user_id="u", org_id="o", broadcast_id="b"))) == {"success": True}
        sql, params = conn.log[1]
        assert "r.broadcast_id = %s AND r.user_id = %s AND r.org_id = %s" in sql and params[1:] == ("b", "u", "o")   # only the caller's own row
        assert run(bc.app_mark_all_read(bc.AppReadAllRequest(user_id="u", org_id="o"))) == {"success": True, "updated": 4}

    def test_marking_a_foreign_or_deleted_broadcast_is_a_404(self, scripted):
        scripted([("UPDATE broadcast_recipient r SET read_at = COALESCE", ([], 0))])
        with pytest.raises(HTTPException) as e:
            run(bc.app_mark_read(bc.AppReadRequest(user_id="u", org_id="o", broadcast_id="b")))
        assert e.value.status_code == 404

    def test_tables_missing_degrades_the_app_reads_and_is_503_for_the_console(self, monkeypatch):
        class Missing(Exception):
            pgcode = "42P01"

        class Boom:
            def cursor(self, **kw):
                raise Missing("relation does not exist")

            def commit(self):
                pass

            def rollback(self):
                pass
        monkeypatch.setattr(bc, "get_db_connection", lambda: Boom())
        monkeypatch.setattr(bc, "return_connection", lambda c: None)
        assert run(bc.app_unread_count("u", "o")) == {"unread": 0}
        assert run(bc.app_inbox("u", "o")) == {"items": [], "next_before_id": None}
        with pytest.raises(HTTPException) as e:
            run(bc.op_list("all", None, 50, 0))
        assert e.value.status_code == 503

    def test_cancel_and_delete_errors(self, scripted):
        conn = scripted()
        with pytest.raises(HTTPException) as e:
            bc.cancel_sync(conn, "b", "op", NOW)
        assert e.value.status_code == 404
        conn = scripted([("UPDATE broadcast SET status = 'cancelled'", ([], 0)), ("SELECT status FROM broadcast WHERE", ([{"status": "sent"}], 1))])
        with pytest.raises(HTTPException) as e:
            bc.cancel_sync(conn, "b", "op", NOW)
        assert e.value.status_code == 409
        scripted()
        with pytest.raises(HTTPException) as e:
            run(bc.op_delete("b", "op"))
        assert e.value.status_code == 404

    def test_create_refuses_an_empty_audience_before_inserting(self, scripted):
        conn = scripted([("COUNT(*) AS recipients", ([{"recipients": 0}], 1))])
        p = {"title": "t", "body": "b", "image_key": None, "link_url": None, "link_label": None, "audience_role": "admins",
             "filters": {"org_status": "active"}, "scheduled_at": NOW}
        with pytest.raises(HTTPException) as e:
            bc.create_sync(conn, p, "op", NOW)
        assert e.value.status_code == 400 and not any("INSERT INTO broadcast" in sql for sql, _ in conn.log)


# ═════════════════════════════════════════════════════════════════════════════ the send pipeline (no database, no FCM)
class Pipeline:
    """run_broadcast with every database function replaced: pages come from `pages`, results are recorded."""

    def __init__(self, monkeypatch, pages, send_count=0, resolved=3, tokens=None, accepted=None):
        self.pages, self.saved, self.calls, self.events = list(pages), [], [], []
        self.tokens = tokens or {}
        self.accepted = accepted or (lambda token: not token.startswith("bad"))
        monkeypatch.setattr(bc, "_run", lambda what, fn, **kw: fn(None))
        monkeypatch.setattr(bc, "_now", lambda: NOW)
        monkeypatch.setattr(bc, "resolve_recipients_sync", lambda c, r, n: (self.events.append("resolve"), resolved)[1])
        monkeypatch.setattr(bc, "next_page_sync", lambda c, bid, limit: self.pages.pop(0) if self.pages else [])
        monkeypatch.setattr(bc, "save_page_sync", lambda c, bid, st, n: self.saved.append(dict(st)))
        monkeypatch.setattr(bc, "finish_sync", lambda c, bid, n: (self.events.append("finish"), True)[1])
        monkeypatch.setattr(bc, "mark_no_audience_sync", lambda c, bid, n: self.events.append("missed"))
        monkeypatch.setattr(bc, "_s3_presign", lambda key: f"https://s3.test/{key}" if key else None)
        monkeypatch.setattr(bc.push_service, "get_users_tokens", lambda ids: {u: self.tokens[u] for u in ids if u in self.tokens})

        async def send(tokens, title, body, data=None, image_url=None, silent=False):
            self.calls.append({"tokens": list(tokens), "title": title, "body": body, "data": data, "image": image_url})
            return sum(1 for t in tokens if self.accepted(t))
        monkeypatch.setattr(bc.push_service, "send_push_to_tokens", send)
        self.row = {"broadcast_id": "b1", "title": "Offer", "body": "L" * 400, "link_url": "https://clockyn.com/x",
                    "image_key": KEY1, "send_count": send_count, "audience_role": "admins", "filters": {}}


class TestSendPipeline:
    def test_pages_statuses_payload_and_finish(self, monkeypatch):
        p = Pipeline(monkeypatch, [["a", "b", "c"], ["d"], []], tokens={"a": ["t1"], "b": ["bad1", "t2"], "c": ["bad2"]})
        assert run(bc.run_broadcast(p.row)) == "sent"
        assert p.events == ["resolve", "finish"]
        assert p.saved == [{"a": "sent", "b": "sent", "c": "failed"}, {"d": "no_device"}]
        assert len(p.calls) == 3
        call = next(c for c in p.calls if c["tokens"] == ["t1"])
        assert call["title"] == "Offer" and len(call["body"]) == 181 and call["body"].endswith("…")
        assert call["data"] == {"type": "broadcast", "broadcast_id": "b1", "url": "https://clockyn.com/x"}
        assert call["image"] == f"https://s3.test/{KEY1}"

    def test_no_picture_and_no_link(self, monkeypatch):
        p = Pipeline(monkeypatch, [["a"], []], tokens={"a": ["t1"]})
        p.row.update(image_key=None, link_url=None)
        run(bc.run_broadcast(p.row))
        assert p.calls[0]["image"] is None and p.calls[0]["data"]["url"] == ""

    def test_a_resend_keeps_the_recipients_it_has(self, monkeypatch):
        p = Pipeline(monkeypatch, [["a"], []], send_count=1, tokens={"a": ["t"]})
        run(bc.run_broadcast(p.row))
        assert "resolve" not in p.events and p.events == ["finish"]

    def test_a_deleted_broadcast_stops_between_pages(self, monkeypatch):
        p = Pipeline(monkeypatch, [["a"], None], tokens={"a": ["t"]})
        assert run(bc.run_broadcast(p.row)) == "stopped"
        assert p.saved == [{"a": "sent"}] and "finish" not in p.events                    # the first page was sent, nothing after it

    def test_nobody_to_send_to_is_marked_missed(self, monkeypatch):
        p = Pipeline(monkeypatch, [], resolved=0)
        assert run(bc.run_broadcast(p.row)) == "missed"
        assert p.events == ["resolve", "missed"] and p.calls == []

    def test_a_crash_leaves_the_row_for_the_recovery(self, monkeypatch):
        p = Pipeline(monkeypatch, [["a"], []], tokens={"a": ["t"]})
        monkeypatch.setattr(bc, "save_page_sync", lambda *a: (_ for _ in ()).throw(RuntimeError("db gone")))
        with pytest.raises(RuntimeError):
            run(bc.run_broadcast(p.row))
        assert "finish" not in p.events and "b1" not in bc._running_ids                  # not marked sent, not blocked in this process

    def test_the_same_broadcast_is_never_sent_twice_by_one_process(self, monkeypatch):
        p = Pipeline(monkeypatch, [["a"], []], tokens={"a": ["t"]})
        bc._running_ids.add("b1")
        try:
            assert run(bc.run_broadcast(p.row)) is None and p.calls == []
        finally:
            bc._running_ids.discard("b1")

    def test_push_concurrency_is_bounded_and_one_failure_does_not_stop_the_page(self, monkeypatch):
        state = {"now": 0, "max": 0}
        monkeypatch.setattr(bc.push_service, "get_users_tokens", lambda ids: {u: [f"t-{u}"] for u in ids})

        async def send(tokens, *a, **kw):
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            await asyncio.sleep(0.01)
            state["now"] -= 1
            if tokens == ["t-u7"]:
                raise RuntimeError("fcm exploded")
            return 1
        monkeypatch.setattr(bc.push_service, "send_push_to_tokens", send)
        ids = [f"u{i}" for i in range(40)]
        out = run(bc.push_page(ids, "t", "b", {}, None))
        assert state["max"] <= bc.PUSH_CONCURRENCY and state["max"] > 1
        assert out["u7"] == "failed" and sum(1 for s in out.values() if s == "sent") == 39 and len(out) == 40


# ═════════════════════════════════════════════════════════════════════════════ the scheduler with a fake clock
class TestScheduler:
    def test_tick_marks_late_ones_missed_and_sends_every_due_one(self, monkeypatch):
        due = [{"broadcast_id": "b1"}, {"broadcast_id": "b2"}]
        seen = {"missed_at": [], "claim_at": [], "ran": []}
        monkeypatch.setattr(bc, "_run", lambda what, fn, **kw: fn(None))
        monkeypatch.setattr(bc, "mark_missed_sync", lambda c, now: (seen["missed_at"].append(now), ["old"])[1])
        monkeypatch.setattr(bc, "claim_sync", lambda c, now, bid=None: (seen["claim_at"].append(now), due.pop(0) if due else None)[1])

        async def runner(r):
            seen["ran"].append(r["broadcast_id"])
        clock = NOW + timedelta(hours=3)
        out = run(bc.tick(clock, runner=runner, wait=True))
        assert out == {"missed": ["old"], "claimed": ["b1", "b2"]} and seen["ran"] == ["b1", "b2"]
        assert seen["missed_at"] == [clock] and seen["claim_at"] == [clock] * 3          # two rows, then nothing left
        assert run(bc.tick(clock + timedelta(seconds=30), runner=runner, wait=True))["claimed"] == []

    def test_a_failing_broadcast_does_not_stop_the_others(self, monkeypatch):
        due = [{"broadcast_id": "bad"}, {"broadcast_id": "good"}]
        monkeypatch.setattr(bc, "_run", lambda what, fn, **kw: fn(None))
        monkeypatch.setattr(bc, "mark_missed_sync", lambda c, now: [])
        monkeypatch.setattr(bc, "claim_sync", lambda c, now, bid=None: due.pop(0) if due else None)
        ran = []

        async def runner(r):
            if r["broadcast_id"] == "bad":
                raise RuntimeError("boom")
            ran.append(r["broadcast_id"])
        out = run(bc.tick(NOW, runner=runner, wait=True))
        assert out["claimed"] == ["bad", "good"] and ran == ["good"]

    def test_no_more_than_the_parallel_limit_is_started_per_process(self, monkeypatch):
        monkeypatch.setattr(bc, "_run", lambda what, fn, **kw: fn(None))
        monkeypatch.setattr(bc, "mark_missed_sync", lambda c, now: [])
        monkeypatch.setattr(bc, "claim_sync", lambda c, now, bid=None: {"broadcast_id": f"b{len(started)}"})
        started = []

        async def runner(r):
            started.append(r["broadcast_id"])
            await asyncio.sleep(0.05)

        async def go():
            out = await bc.tick(NOW, runner=runner)
            await asyncio.gather(*list(bc._running_tasks))
            return out
        out = run(go())
        assert len(out["claimed"]) == bc.MAX_PARALLEL_BROADCASTS

    def test_the_loop_survives_a_failing_tick_and_stops_on_cancel(self, monkeypatch):
        calls = []

        async def tick():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database down")

        monkeypatch.setattr(bc, "tick", tick)

        async def go():
            task = asyncio.get_running_loop().create_task(bc.scheduler_loop(interval=0.01))
            await asyncio.sleep(0.15)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        run(go())
        assert len(calls) >= 3                                                           # it kept ticking after the failure

    def test_start_scheduler_respects_the_switches_and_never_runs_under_pytest(self, monkeypatch):
        async def go():
            assert bc.start_scheduler() is None                                          # pytest is loaded right now
            monkeypatch.setattr(bc, "_under_pytest", lambda: False)
            monkeypatch.setenv("BROADCAST_SCHEDULER", "0")
            assert bc.start_scheduler() is None
            monkeypatch.setenv("BROADCAST_SCHEDULER", "1")
            monkeypatch.setattr(bc, "scheduler_loop", lambda interval=None: asyncio.sleep(3600))
            task = bc.start_scheduler()
            assert task is not None and bc.start_scheduler() is task
            await bc.stop_scheduler()
            assert task.cancelled() or task.done()
        run(go())

    def test_environment_settings(self, monkeypatch):
        for value, expected in (("", True), ("1", True), ("0", False), ("false", False), ("OFF", False), ("no", False)):
            monkeypatch.setenv("BROADCAST_SCHEDULER", value)
            assert bc.scheduler_enabled() is expected
        monkeypatch.delenv("BROADCAST_SCHEDULER")
        assert bc.scheduler_enabled() is True
        monkeypatch.delenv("BROADCAST_SCHEDULER_INTERVAL", raising=False)
        assert bc.scheduler_interval() == 30.0
        for value, expected in (("10", 10.0), ("0.2", 30.0), ("x", 30.0), ("", 30.0), ("90", 90.0)):
            monkeypatch.setenv("BROADCAST_SCHEDULER_INTERVAL", value)
            assert bc.scheduler_interval() == expected

    def test_pytest_never_starts_a_live_loop_through_the_app(self):
        import app as app_module
        with TestClient(app_module.app):                                                 # runs the real start-up hooks
            assert bc._scheduler_task is None


# ═════════════════════════════════════════════════════════════════════════════ image upload
def upload(data, name="x.bin"):
    return UploadFile(file=io.BytesIO(data), filename=name)


class TestImageUpload:
    @pytest.fixture(autouse=True)
    def s3(self, monkeypatch):
        self.puts = []
        monkeypatch.setattr(bc, "_s3_put", lambda key, data, ct: self.puts.append((key, data, ct)))
        monkeypatch.setattr(bc, "_s3_presign", lambda key: f"https://s3.test/{key}?sig")

    @pytest.mark.parametrize("data, ext, content_type", [(PNG, "png", "image/png"), (JPEG, "jpg", "image/jpeg"),
                                                         (WEBP, "webp", "image/webp"), (GIF, "gif", "image/gif")])
    def test_the_four_image_types_are_stored_under_a_random_key(self, data, ext, content_type):
        out = run(bc.op_upload_image(upload(data, "../../evil.exe")))                    # the client's name and type never matter
        assert re.fullmatch(rf"broadcast_images/[0-9a-f-]{{36}}\.{ext}", out["image_key"])
        assert out["image_url"] == f"https://s3.test/{out['image_key']}?sig"
        assert self.puts == [(out["image_key"], data, content_type)]
        assert bc.clean_image_key(out["image_key"]) == out["image_key"]                  # the key can be used in a broadcast

    @pytest.mark.parametrize("data", [b"%PDF-1.7\n" + b"x" * 40, b"MZ\x90\x00" + b"\x00" * 40, b"<html>x</html>",
                                      b"\x00\x00\x00\x18ftypheic" + b"\x00" * 40])
    def test_other_types_are_415_even_when_named_like_an_image(self, data):
        with pytest.raises(HTTPException) as e:
            run(bc.op_upload_image(upload(data, "photo.png")))
        assert e.value.status_code == 415 and self.puts == []

    def test_five_megabytes_at_most_and_not_empty(self):
        run(bc.op_upload_image(upload(PNG + b"\x00" * (5 * 1024 * 1024 - len(PNG)))))
        with pytest.raises(HTTPException) as e:
            run(bc.op_upload_image(upload(PNG + b"\x00" * (5 * 1024 * 1024))))
        assert e.value.status_code == 413
        with pytest.raises(HTTPException) as e:
            run(bc.op_upload_image(upload(b"")))
        assert e.value.status_code == 400 and len(self.puts) == 1

    def test_a_storage_failure_is_a_502_not_a_crash(self, monkeypatch):
        def boom(*a):
            raise OSError("S3 down")
        monkeypatch.setattr(bc, "_s3_put", boom)
        with pytest.raises(HTTPException) as e:
            run(bc.op_upload_image(upload(PNG)))
        assert e.value.status_code == 502

    def test_the_old_picture_is_deleted_quietly_unless_another_broadcast_uses_it(self, monkeypatch):
        deleted = []
        monkeypatch.setattr(bc, "_s3_delete", lambda key: deleted.append(key))
        monkeypatch.setattr(bc, "_run", lambda what, fn, **kw: True)                     # another live broadcast uses the key
        bc._delete_image_quietly(KEY1, keep_for="b1")
        assert deleted == []
        monkeypatch.setattr(bc, "_run", lambda what, fn, **kw: False)
        bc._delete_image_quietly(KEY1, keep_for="b1")
        bc._delete_image_quietly(None)
        assert deleted == [KEY1]
        monkeypatch.setattr(bc, "_s3_delete", lambda key: (_ for _ in ()).throw(OSError("S3 down")))
        bc._delete_image_quietly(KEY2, keep_for="b1")                                    # swallowed (logged as a warning)


# ═════════════════════════════════════════════════════════════════════════════ routes and authentication
class TestRoutes:
    @pytest.fixture
    def client(self, monkeypatch):
        self.calls = []

        def fake(name, result):
            async def f(*a, **kw):
                self.calls.append((name, a, kw))
                return result
            return f
        for name in ("op_filter_options", "op_audience_preview", "op_create", "op_list", "op_get", "op_update", "op_cancel",
                     "op_delete", "op_recipients", "op_upload_image", "app_inbox", "app_unread_count", "app_mark_read",
                     "app_mark_all_read"):
            monkeypatch.setattr(bc, name, fake(name, {"ok": name}))
        monkeypatch.delenv("OPERATOR_ENFORCE", raising=False)
        monkeypatch.delenv("REQUIRE_AUTH", raising=False)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "0")
        rate_limit.reset()
        app = FastAPI()
        app.include_router(op_router.router)
        app.include_router(app_router.router)
        yield TestClient(app)
        rate_limit.reset()

    OPERATOR_CALLS = [
        ("get", "/gen-dashboard/broadcasts/filter-options", {}),
        ("post", "/gen-dashboard/broadcasts/audience-preview", {"json": {"audience_role": "admins", "filters": {}}}),
        ("post", "/gen-dashboard/broadcasts/image", {"files": {"file": ("a.png", PNG, "image/png")}}),
        ("post", "/gen-dashboard/broadcasts", {"json": {"title": "t", "body": "b", "send_mode": "now"}}),
        ("get", "/gen-dashboard/broadcasts", {}),
        ("get", "/gen-dashboard/broadcasts/b1", {}),
        ("put", "/gen-dashboard/broadcasts/b1", {"json": {"title": "x"}}),
        ("post", "/gen-dashboard/broadcasts/b1/cancel", {}),
        ("delete", "/gen-dashboard/broadcasts/b1", {}),
        ("get", "/gen-dashboard/broadcasts/b1/recipients", {}),
    ]

    def test_every_operator_route_demands_the_operator_credential_when_enforced(self, client, monkeypatch):
        monkeypatch.setenv("OPERATOR_ENFORCE", "1")
        operator_auth.set_lookup(lambda who: 1 if who == "ops@clockyn.com" else None)
        try:
            for method, url, kw in self.OPERATOR_CALLS:
                assert getattr(client, method)(url, **kw).status_code == 403, url
                assert getattr(client, method)(url, headers={"x-admin-id": "intruder@evil.com"}, **kw).status_code == 403, url
            assert self.calls == []                                                          # nothing ran
            for method, url, kw in self.OPERATOR_CALLS:
                assert getattr(client, method)(url, headers={"x-admin-id": "ops@clockyn.com"}, **kw).status_code == 200, url
            assert len(self.calls) == len(self.OPERATOR_CALLS)
        finally:
            operator_auth.set_lookup(None)

    def test_fixed_paths_are_not_swallowed_by_the_id_route(self, client):
        client.get("/gen-dashboard/broadcasts/filter-options")
        client.post("/gen-dashboard/broadcasts/audience-preview", json={})
        assert [c[0] for c in self.calls] == ["op_filter_options", "op_audience_preview"]

    def test_the_operator_identity_reaches_the_functions(self, client):
        client.post("/gen-dashboard/broadcasts", json={"title": "t", "body": "b", "send_mode": "now"}, headers={"x-admin-id": "Ops@Clockyn.com"})
        name, args, _ = self.calls[-1]
        assert name == "op_create" and args[1] == "Ops@Clockyn.com" and args[0].send_mode == "now"
        client.put("/gen-dashboard/broadcasts/b1", json={"image_key": None, "title": "x"}, headers={"x-admin-id": "o@c.in"})
        name, args, _ = self.calls[-1]
        assert name == "op_update" and args[0] == "b1" and args[1].model_dump(exclude_unset=True) == {"image_key": None, "title": "x"}

    def test_query_parameters_are_validated(self, client):
        assert client.get("/gen-dashboard/broadcasts", params={"limit": 500}).status_code == 422
        assert client.get("/gen-dashboard/broadcasts", params={"offset": -1}).status_code == 422
        assert client.get("/gen-dashboard/broadcasts/b1/recipients", params={"limit": 501}).status_code == 422
        assert client.post("/gen-dashboard/broadcasts", json={"body": "b"}).status_code == 422          # title / send_mode missing
        assert client.get("/gen-dashboard/broadcasts", params={"status": "sent", "q": "x", "limit": 5, "offset": 2}).status_code == 200
        assert self.calls[-1][1] == ("sent", "x", 5, 2)

    def test_app_routes_pass_the_callers_ids(self, client):
        assert client.get("/broadcasts/inbox", params={"user_id": "u", "org_id": "o"}).status_code == 200
        assert self.calls[-1][1] == ("u", "o", 30, None)
        client.get("/broadcasts/inbox", params={"user_id": "u", "org_id": "o", "limit": 5, "before_id": 9})
        assert self.calls[-1][1] == ("u", "o", 5, 9)
        assert client.get("/broadcasts/inbox", params={"user_id": "u"}).status_code == 422
        assert client.get("/broadcasts/inbox", params={"user_id": "u", "org_id": "o", "limit": 101}).status_code == 422
        client.get("/broadcasts/unread-count", params={"user_id": "u", "org_id": "o"})
        assert self.calls[-1][:2] == ("app_unread_count", ("u", "o"))
        assert client.put("/broadcasts/read", json={"user_id": "u", "org_id": "o"}).status_code == 422   # broadcast_id missing
        client.put("/broadcasts/read", json={"user_id": "u", "org_id": "o", "broadcast_id": "b"})
        assert self.calls[-1][1][0].broadcast_id == "b"
        client.put("/broadcasts/read-all", json={"user_id": "u", "org_id": "o"})
        assert self.calls[-1][0] == "app_mark_all_read"

    def test_app_routes_are_not_operator_routes(self, client, monkeypatch):
        monkeypatch.setenv("OPERATOR_ENFORCE", "1")
        assert client.get("/broadcasts/unread-count", params={"user_id": "u", "org_id": "o"}).status_code == 200


class TestAuthPolicy:
    APP = [("GET", "/broadcasts/inbox"), ("GET", "/broadcasts/unread-count"), ("PUT", "/broadcasts/read"), ("PUT", "/broadcasts/read-all")]
    OPERATOR = [("GET", "/gen-dashboard/broadcasts/filter-options"), ("POST", "/gen-dashboard/broadcasts/audience-preview"),
                ("POST", "/gen-dashboard/broadcasts/image"), ("POST", "/gen-dashboard/broadcasts"), ("GET", "/gen-dashboard/broadcasts"),
                ("GET", "/gen-dashboard/broadcasts/{}"), ("PUT", "/gen-dashboard/broadcasts/{}"),
                ("POST", "/gen-dashboard/broadcasts/{}/cancel"), ("DELETE", "/gen-dashboard/broadcasts/{}"),
                ("GET", "/gen-dashboard/broadcasts/{}/recipients")]

    def test_the_routes_are_exactly_these(self):
        from test_route_table import mounted_routes
        routes = {(f, m, p) for f, m, p in mounted_routes() if f in ("broadcast.py", "gen_broadcast.py")}
        assert routes == ({("broadcast.py", m, p) for m, p in self.APP} | {("gen_broadcast.py", m, p) for m, p in self.OPERATOR})

    def test_classification(self):
        for m, p in self.OPERATOR:
            assert P.classify(m, p) == P.OPERATOR, (m, p)
            assert not P.evaluate(m, p, P.Identity("u", "o", 1)).allowed                    # an app token (even an admin's) never passes
        for m, p in self.APP:
            assert P.classify(m, p) == P.AUTHENTICATED, (m, p)
            rule = P.role_rule_for(m, p)
            assert rule is not None and set(rule.roles) == {1, 2, 3}                          # every role
            for role in (1, 2, 3):
                assert P.evaluate(m, p, P.Identity("u", "o", role)).allowed
            assert P.evaluate(m, p, None).status == 401

    def test_ids_of_the_app_routes_are_ownership_checked(self):
        me = P.Identity("u1", "org-A", 3)
        allowed = frozenset({"org-A"})
        ok = P.collect_ids({}, {"user_id": "u1", "org_id": "org-A"}, None)
        assert P.ownership_violation(me, ok, allowed, method="GET", path="/broadcasts/inbox") is None
        foreign_org = P.collect_ids({}, {"user_id": "u1", "org_id": "org-B"}, None)
        assert P.ownership_violation(me, foreign_org, allowed, method="GET", path="/broadcasts/inbox") == ("query", "org_id")
        other_user = P.collect_ids({}, {"user_id": "u2", "org_id": "org-A"}, None)
        assert P.ownership_violation(me, other_user, allowed, method="GET", path="/broadcasts/unread-count") == ("query", "user_id")
        body = P.collect_ids({}, {}, {"user_id": "u2", "org_id": "org-A", "broadcast_id": "b"})
        assert P.ownership_violation(me, body, allowed, method="PUT", path="/broadcasts/read") == ("body", "user_id")
        assert P.ownership_violation(me, P.collect_ids({}, {}, {"user_id": "u1", "org_id": "org-A", "broadcast_id": "b"}), allowed,
                                     method="PUT", path="/broadcasts/read") is None

    def test_with_require_auth_the_real_guard_applies_to_the_real_routes(self, monkeypatch):
        from auth_fakes import FakeDirectory, KEY, auth
        from core_functions import auth_dependency as ad
        monkeypatch.setenv("AUTH_TOKEN_SECRET", KEY)
        monkeypatch.setenv("REQUIRE_AUTH", "1")
        FakeDirectory({"stf": {"role": 3, "org": "org-A"}, "adm": {"role": 1, "org": "org-A"}, "oth": {"role": 1, "org": "org-B"}},
                      orgs_of_org_ids=("org-A", "org-B")).install()
        seen = []

        async def inbox(user_id, org_id, limit=30, before_id=None):
            seen.append((user_id, org_id))
            return {"items": [], "next_before_id": None}

        async def read(req):
            seen.append((req.user_id, req.org_id))
            return {"success": True}
        monkeypatch.setattr(bc, "app_inbox", inbox)
        monkeypatch.setattr(bc, "app_mark_read", read)
        app = FastAPI()
        ad.install(app)
        app.include_router(app_router.router)
        app.include_router(op_router.router)
        c = TestClient(app)
        try:
            assert c.get("/broadcasts/inbox", params={"user_id": "stf", "org_id": "org-A"}).status_code == 401           # no token
            staff = auth("stf", "org-A", 3)
            assert c.get("/broadcasts/inbox", params={"user_id": "stf", "org_id": "org-A"}, headers=staff).status_code == 200
            assert c.get("/broadcasts/inbox", params={"user_id": "stf", "org_id": "org-B"}, headers=staff).status_code == 403
            assert c.get("/broadcasts/inbox", params={"user_id": "adm", "org_id": "org-A"}, headers=staff).status_code == 403  # not their own id
            admin = auth("adm", "org-A", 1)
            assert c.get("/broadcasts/inbox", params={"user_id": "adm", "org_id": "org-A"}, headers=admin).status_code == 200
            assert c.put("/broadcasts/read", json={"user_id": "oth", "org_id": "org-B", "broadcast_id": "b"}, headers=admin).status_code == 403
            assert c.put("/broadcasts/read", json={"user_id": "adm", "org_id": "org-A", "broadcast_id": "b"}, headers=admin).status_code == 200
            assert seen == [("stf", "org-A"), ("adm", "org-A"), ("adm", "org-A")]
            for method, url, kw in TestRoutes.OPERATOR_CALLS:                               # an app token never opens an operator route
                assert getattr(c, method)(url, headers=admin, **kw).status_code in (401, 403), url
        finally:
            ad.reset_state()
